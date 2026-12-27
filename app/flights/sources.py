"""外部資料源轉接器：把各家格式轉成統一的 Snapshot，再交給 status.ingest 判定。

TDX 與桃機資料只涵蓋台灣機場這一端；抵達國外的時間以「起飛延誤多少」推算。
"""
from __future__ import annotations

import csv
import io
import re
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone

import httpx

from .. import config
from ..planning.planner import max_age
from .status import ingest

TPE = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class Snapshot:
    code: str                      # 去空白、去前導零，例如 BR198
    origin: str
    sched_dep: datetime
    est_dep: datetime | None
    status: str                    # scheduled / delayed / cancelled
    observed_at: datetime


def norm_code(airline: str, number: str) -> str:
    return airline.strip().upper() + number.strip().lstrip("0").upper()


def classify(remark: str, sched: datetime, est: datetime | None) -> str:
    r = remark.upper()
    if "取消" in r or "CANCEL" in r:
        return "cancelled"
    if est and est != sched:
        return "delayed"
    return "scheduled"


def _t(s: str | None) -> datetime | None:
    if not s or not s.strip():
        return None
    d = datetime.fromisoformat(s.strip())
    return d if d.tzinfo else d.replace(tzinfo=TPE)


class TDX:
    """https://tdx.transportdata.tw —— 需自行註冊取得金鑰。"""
    name = "tdx"
    BASE = "https://tdx.transportdata.tw"

    def __init__(self, client: httpx.AsyncClient | None = None):
        self.http = client or httpx.AsyncClient(base_url=self.BASE, timeout=20)
        self.token, self.until = "", 0.0

    async def _auth(self) -> dict:
        if time.monotonic() >= self.until:             # 換發權杖每個 IP 每分鐘限 20 次，所以要快取
            r = await self.http.post("/auth/realms/TDXConnect/protocol/openid-connect/token", data={
                "grant_type": "client_credentials", "client_id": config.TDX_CLIENT_ID, "client_secret": config.TDX_CLIENT_SECRET})
            r.raise_for_status()
            j = r.json()
            self.token, self.until = j["access_token"], time.monotonic() + max(30, int(j.get("expires_in", 3600)) - 60)
        return {"Authorization": f"Bearer {self.token}"}

    async def fetch(self, airport: str) -> list[Snapshot]:
        url = f"/api/basic/v2/Air/FIDS/Airport/Departure/{airport}"
        r = await self.http.get(url, params={"$format": "JSON"}, headers=await self._auth())
        if r.status_code == 401:                       # 權杖提早失效：重換一次
            self.until = 0
            r = await self.http.get(url, params={"$format": "JSON"}, headers=await self._auth())
        r.raise_for_status()
        out, now = [], datetime.now(UTC)
        for x in r.json():
            try:
                sched = _t(x.get("ScheduleDepartureTime"))
                if not sched or not x.get("AirlineID") or not x.get("FlightNumber"):
                    continue                           # 缺主鍵就跳過，不猜
                est = _t(x.get("ActualDepartureTime")) or _t(x.get("EstimatedDepartureTime"))
                out.append(Snapshot(norm_code(x["AirlineID"], str(x["FlightNumber"])), airport, sched, est,
                                    classify(x.get("DepartureRemark") or "", sched, est), _t(x.get("UpdateTime")) or now))
            except ValueError:
                continue                               # 單筆格式壞掉不影響其他航班
        return out


class Taoyuan:
    """桃園機場即時航班 CSV（政府資料開放平臺 26194）。沒有逐筆更新時間，以下載時間代替。"""
    name = "airport"

    def __init__(self, client: httpx.AsyncClient | None = None):
        self.http = client or httpx.AsyncClient(timeout=20)

    async def fetch(self, airport: str) -> list[Snapshot]:
        if airport != "TPE":
            return []
        if not config.TAOYUAN_CSV_URL:
            raise RuntimeError("請設定 TAOYUAN_CSV_URL（資料集頁面的 CSV 連結）")
        r = await self.http.get(config.TAOYUAN_CSV_URL)
        r.raise_for_status()
        return self.parse(r.content, datetime.now(UTC))

    @staticmethod
    def parse(raw: bytes, at: datetime) -> list[Snapshot]:
        for enc in ("utf-8-sig", "cp950"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise ValueError("無法辨識的編碼")
        out = []
        # 欄位順序依資料集說明：航廈,種類,航空公司代碼,航空公司中文,班次,機門,表訂日期,表訂時間,預計日期,預計時間,…,航班狀態(14)
        for row in csv.reader(io.StringIO(text)):
            c = [x.strip() for x in row]
            if len(c) < 14 or c[1].upper() != "D" or not re.fullmatch(r"\d{4}/\d{1,2}/\d{1,2}", c[6]):
                continue                               # 只要出境；標題列也會在這裡被略過
            when = lambda d, t: datetime.strptime(f"{d} {t[:5]}", "%Y/%m/%d %H:%M").replace(tzinfo=TPE)
            try:
                sched = when(c[6], c[7])
                est = when(c[8], c[9]) if c[8] and c[9] else None
            except ValueError:
                continue
            out.append(Snapshot(norm_code(c[2], c[4]), "TPE", sched, est, classify(" ".join([c[13], *c[18:20]]), sched, est), at))
        return out


async def reconcile(pool, source: str, airport: str, snaps: list[Snapshot]) -> dict[str, int]:
    """對帳：只處理有人在監控的航班。快照裡找不到的航班不更新確認時間，讓它自然變「過舊」。"""
    by = {(s.code, s.sched_dep.astimezone(TPE).date()): s for s in snaps}
    count: dict[str, int] = {}
    for r in await pool.fetch(
            """SELECT id, code, sched_dep FROM flights WHERE (market='live' OR (market LIKE 'offer:%' AND EXISTS (SELECT 1 FROM trip_flights t WHERE t.flight_id=flights.id)))
               AND origin=$1 AND dep > now() - interval '3 hours'""", airport):
        sched = datetime.fromisoformat(r["sched_dep"])
        day: date = sched.astimezone(TPE).date()
        m = re.fullmatch(r"([A-Z0-9]{2,3}?)\s*0*(\d{1,4}[A-Z]?)", r["code"].upper())
        s = by.get((norm_code(m[1], m[2]), day)) if m else None
        if s is None:
            count["missing"] = count.get("missing", 0) + 1
            continue
        # 對方改了表定時間時，我們的基準不變，差距視為延誤，旅客才會收到通知
        est = (s.est_dep or s.sched_dep).isoformat()
        st = "delayed" if s.status == "scheduled" and datetime.fromisoformat(est) != sched else s.status
        async with pool.acquire() as con, con.transaction():
            out = await ingest(con, event_id=f"{source}:{r['id']}:{s.observed_at.isoformat()}", flight_id=r["id"], source=source,
                               status=st, observed_at=s.observed_at, est_dep=est)
        count[out] = count.get(out, 0) + 1
    return count


def poll_interval(dep: datetime, now: datetime) -> float:
    """越接近起飛查得越密，且一定快過「資料過舊」的門檻。"""
    return max(60.0, max_age(dep, now).total_seconds() / 3)


def make_sources() -> list:
    out = []
    for s in config.SOURCES:
        if s == "tdx":
            if not (config.TDX_CLIENT_ID and config.TDX_CLIENT_SECRET):
                raise RuntimeError("SOURCES 含 tdx，但沒有設定 TDX_CLIENT_ID / TDX_CLIENT_SECRET")
            out.append(TDX())
        elif s == "taoyuan":
            out.append(Taoyuan())
        else:
            raise RuntimeError(f"不認識的資料源 {s}")
    return out
