"""Duffel 測試模式用戶端：搜尋、重新報價、訂位、取消。

依官方文件：報價會過期；建立訂單「不可重試」，否則可能重複訂位；用戶端逾時至少 130 秒。
本檔拒絕任何正式環境的報價，不會動到真錢。
"""
from __future__ import annotations

import asyncio
import math
from datetime import datetime, timedelta, timezone

import httpx

from .. import config
from ..planning import airports
from ..planning.domain import Leg
from ..planning.ground import group
from .airline import ProviderTimeout, SourceDown


class DuffelError(Exception):
    pass


class LiveModeRefused(DuffelError):
    pass


class Duffel:
    idempotent = False

    def __init__(self, client: httpx.AsyncClient | None = None):
        self.http = client or httpx.AsyncClient(base_url="https://api.duffel.com", timeout=135)
        self.headers = {"Authorization": f"Bearer {config.DUFFEL_TOKEN}", "Duffel-Version": "v2", "Accept": "application/json"}

    async def _call(self, method: str, url: str, **kw) -> dict:
        r = await self.http.request(method, url, headers=self.headers, **kw)
        if r.status_code == 202:
            raise ProviderTimeout("訂單處理中，等待 webhook 結果")
        if r.status_code >= 500:
            raise ProviderTimeout(f"HTTP {r.status_code}")          # 對方是否已處理並不清楚
        if r.status_code >= 400:
            err = (r.json().get("errors") or [{}])[0]
            raise DuffelError(err.get("code") or f"HTTP {r.status_code}")
        return r.json()["data"]

    async def search(self, origin: str, dest: str, day: str, party: int) -> list[dict]:
        d = await self._call("POST", "/air/offer_requests?return_offers=true", json={"data": {
            "slices": [{"origin": origin, "destination": dest, "departure_date": day}],
            "passengers": [{"type": "adult"}] * party, "cabin_class": "economy", "max_connections": 0}})
        return d.get("offers", [])

    async def quote(self, offer_id: str) -> dict:
        o = await self._call("GET", f"/air/offers/{offer_id}")
        exp = datetime.fromisoformat(o["expires_at"].replace("Z", "+00:00"))
        if exp <= datetime.now(timezone.utc):
            raise DuffelError("offer_expired")
        return o

    async def book(self, offer_id: str, max_amount: str, passengers: list[dict]) -> dict:
        """只送一次。逾時拋 ProviderTimeout，呼叫端必須轉人工確認，不可重送。"""
        o = await self.quote(offer_id)
        if o.get("live_mode") is not False:
            raise LiveModeRefused("這個專案只允許測試模式訂位")
        if float(o["total_amount"]) > float(max_amount):
            raise DuffelError("price_changed")
        people = [{**p, "id": q["id"]} for p, q in zip(passengers, o["passengers"], strict=True)]
        try:
            return await self._call("POST", "/air/orders", json={"data": {
                "type": "instant", "selected_offers": [offer_id], "passengers": people,
                "payments": [{"type": "balance", "currency": o["total_currency"], "amount": o["total_amount"]}]}})
        except httpx.TransportError as e:
            raise ProviderTimeout(type(e).__name__) from e

    async def cancel(self, order_id: str) -> dict:
        c = await self._call("POST", "/air/order_cancellations", json={"data": {"order_id": order_id}})
        return await self._call("POST", f"/air/order_cancellations/{c['id']}/actions/confirm")


# 測試模式專用的虛構旅客。真實訂位需要另外設計旅客資料的取得同意、加密與保存期限。
TEST_PASSENGER = {"title": "mr", "gender": "m", "given_name": "Test", "family_name": "Traveller", "born_on": "1990-01-01",
                  "email": "test@example.com", "phone_number": "+442080160509"}


def to_leg(o: dict, party: int) -> Leg | None:
    """把一個直飛報價轉成航段。看不懂或缺關鍵欄位就回傳 None，不猜。"""
    try:
        (sl,), exp = o["slices"], o["expires_at"]
        (g,) = sl["segments"]
        a, b = g["origin"]["iata_code"], g["destination"]["iata_code"]
        if not (airports.known(a) and airports.known(b)):
            return None
        rate = config.FX_TWD.get(o["total_currency"])          # 沒設定匯率就是票價未知，不會列入候選
        bags = [x.get("baggages") for x in g.get("passengers", [])]
        checked = None if not bags or None in bags else min(sum(y["quantity"] for y in x if y["type"] == "checked") for x in bags)
        datetime.fromisoformat(exp.replace("Z", "+00:00"))
        return Leg(id=f"offer:{o['id']}", code=f"{g['marketing_carrier']['iata_code']} {g['marketing_carrier_flight_number']}",
                   origin=a, dest=b, dep=airports.localize(datetime.fromisoformat(g["departing_at"]), airports.zone(a)),
                   arr=airports.localize(datetime.fromisoformat(g["arriving_at"]), airports.zone(b)),
                   fare_diff=None if rate is None else math.ceil(float(o["total_amount"]) * rate / party),
                   seats_left=party,                           # 這個報價就是依這個人數查的
                   bag_kg=None if checked is None else (1 if checked else 0),   # 只知道有沒有，不知道幾公斤
                   source="airline", checked_at=datetime.now(timezone.utc))
    except (KeyError, TypeError, ValueError):
        return None


class DuffelAirline:
    """接進主流程的實作。只接受測試模式金鑰；每個案件的報價放在自己的市場，互不共用。

    沒有把原機票的退款算進差價：在航空公司確認退款前，那筆錢不能當成已經拿回來。
    """
    idempotent = False

    def __init__(self, pool, client: Duffel | None = None):
        if not config.DUFFEL_TOKEN.startswith("duffel_test_"):
            raise RuntimeError("AIRLINE=duffel 只接受 duffel_test_ 開頭的測試模式金鑰")
        self.pool, self.api = pool, client or Duffel()

    async def search(self, case_id, origin, dest, dep, party) -> None:
        days = sorted({(dep + timedelta(days=i)).date().isoformat() for i in (0, 1)})
        jobs = [self.api.search(a, b, d, party) for a in group(origin) for b in group(dest) for d in days]
        found = await asyncio.gather(*jobs, return_exceptions=True)
        if all(isinstance(x, Exception) for x in found):
            raise SourceDown
        best: dict[tuple, tuple[Leg, dict]] = {}               # 同一班機有多種票價，只留最便宜的
        for o in (o for x in found if not isinstance(x, Exception) for o in x):
            if (leg := to_leg(o, party)) and o.get("live_mode") is False:
                k = (leg.code, leg.dep)
                if k not in best or (leg.fare_diff or 1e12) < (best[k][0].fare_diff or 1e12):
                    best[k] = (leg, o)
        async with self.pool.acquire() as con, con.transaction():
            await con.executemany(
                """INSERT INTO flights (id,code,origin,dest,sched_dep,sched_arr,est_dep,est_arr,notified_dep,dep,fare_diff,seats_left,
                     bag_kg,checked_at,market,source,offer_id,offer_expires)
                   VALUES ($1,$2,$3,$4,$5,$6,$5,$6,$5,$7,$8,$9,$10,now(),$11,'airline',$12,$13) ON CONFLICT (id) DO NOTHING""",
                [(x.id, x.code, x.origin, x.dest, x.dep.isoformat(), x.arr.isoformat(), x.dep, x.fare_diff, x.seats_left, x.bag_kg,
                  f"offer:{case_id}", o["id"], datetime.fromisoformat(o["expires_at"].replace("Z", "+00:00"))) for x, o in best.values()])

    async def quote(self, leg_ids: list[str]) -> None:
        for r in await self.pool.fetch("SELECT id, offer_id, seats_left FROM flights WHERE id=ANY($1) AND offer_id IS NOT NULL", leg_ids):
            try:
                o = await self.api.quote(r["offer_id"])
            except (ProviderTimeout, httpx.TransportError):
                raise SourceDown from None
            except DuffelError:                                # 報價失效：標成沒位子，訂位時會自動重新規劃
                await self.pool.execute("UPDATE flights SET seats_left=0 WHERE id=$1", r["id"])
                continue
            leg = to_leg(o, max(r["seats_left"], 1))
            if leg:
                await self.pool.execute("UPDATE flights SET fare_diff=$2, checked_at=now() WHERE id=$1", r["id"], leg.fare_diff)

    async def book(self, key: str, leg: Leg, party: int) -> dict:
        """先記下「準備要送」，再送出。之後不管在哪一步當機，都看得出結果不明，絕不會送第二次。"""
        async with self.pool.acquire() as con, con.transaction():
            new = await con.fetchval(
                "INSERT INTO airline_orders (key,flight_id,party,status) VALUES ($1,$2,$3,'pending') ON CONFLICT DO NOTHING RETURNING 1", key, leg.id, party)
            if not new:
                r = await con.fetchrow("SELECT status, reason FROM airline_orders WHERE key=$1", key)
                return {"status": "unknown" if r["status"] in ("pending", "unknown") else r["status"], "reason": r["reason"]}
            f = await con.fetchrow("SELECT * FROM flights WHERE id=$1", leg.id)
        done = lambda status, reason=None, ref=None: self.pool.execute(
            "UPDATE airline_orders SET status=$2, reason=$3, ref=$4 WHERE key=$1", key, status, reason, ref)
        why = "flight_changed" if f["status"] == "cancelled" or f["conflict"] else "sold_out" if f["seats_left"] < party else None
        if why is None:
            try:
                o = await self.api.quote(f["offer_id"])
                now = to_leg(o, party)
                if now is None or now.fare_diff is None or now.fare_diff > leg.fare_diff:
                    why = "price_changed"
            except DuffelError:
                why = "sold_out"
            except (ProviderTimeout, httpx.TransportError):
                why = "rejected"                               # 還沒送出訂單，可以確定沒有訂到
        if why:
            await done("rejected", why)
            return {"status": "rejected", "reason": why}
        try:
            r = await self.api.book(f["offer_id"], o["total_amount"], [TEST_PASSENGER] * party)
        except ProviderTimeout:
            await done("unknown")
            raise
        except DuffelError as e:
            why = "price_changed" if "price" in str(e) else "sold_out" if "offer" in str(e) else "rejected"
            await done("rejected", why)
            return {"status": "rejected", "reason": why}
        await done("confirmed", None, r["id"])
        return {"status": "confirmed", "reason": None}

    async def cancel(self, key: str) -> None:
        r = await self.pool.fetchrow(
            """INSERT INTO airline_orders (key,flight_id,party,status,reason) VALUES ($1,'',0,'cancelled','tombstone')
               ON CONFLICT (key) DO UPDATE SET key=EXCLUDED.key RETURNING status, ref""", key)
        if r["status"] in ("pending", "unknown"):
            raise ProviderTimeout(key)                         # 不知道有沒有訂到，不能說已取消
        if r["status"] == "confirmed":
            await self.api.cancel(r["ref"])
            await self.pool.execute("UPDATE airline_orders SET status='cancelled' WHERE key=$1", key)

    async def release(self, key: str, flight_id: str, party: int) -> None:
        """原機票不是在這裡買的，退票要由旅客向原航空公司辦理。"""


async def _check() -> None:
    """用你自己的測試金鑰實際打一次：DUFFEL_TOKEN=... python -m app.flights.duffel"""
    day = (datetime.now(timezone.utc) + timedelta(days=30)).date().isoformat()
    d = Duffel()
    for name, o, t in (("一般搜尋", "TPE", "NRT"), ("報價失效", "LGW", "LHR"), ("報價漲價", "LHR", "STN")):
        try:
            offers = await d.search(o, t, day, 1)
            print(f"{name} {o}→{t}：{len(offers)} 個報價", end="")
            q = await d.quote(offers[0]["id"]) if offers else None
            print(f"，搜尋價 {offers[0]['total_amount']}，重新報價 {q['total_amount']} {q['total_currency']}" if q else "")
        except (DuffelError, ProviderTimeout) as e:
            print(f"，被擋下：{e}")


if __name__ == "__main__":
    if not config.DUFFEL_TOKEN:
        raise SystemExit("請先設定 DUFFEL_TOKEN（測試模式金鑰）")
    asyncio.run(_check())
