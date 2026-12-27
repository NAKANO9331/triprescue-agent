"""航班狀態：多來源、可能亂序的說法，如何合併成一個可信的現況。

關鍵性質：最終結果只取決於「收到了哪些說法」，與到達順序無關（有排列測試）。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from ..infra.jobs import enqueue

AUTHORITY = {"airline": 3, "airport": 2, "tdx": 1}     # 數字越大越可信
MATERIAL_MIN = 10                                       # 時間變動多少分鐘才值得重排
FUTURE_SLACK = timedelta(minutes=5)


@dataclass(frozen=True)
class Obs:
    source: str
    status: str                  # scheduled / delayed / cancelled
    observed_at: datetime
    est_dep: str | None = None
    est_arr: str | None = None


@dataclass(frozen=True)
class State:
    status: str
    est_dep: str
    est_arr: str
    conflict: bool
    source: str


def resolve(obs: list[Obs], sched_dep: str, sched_arr: str) -> State:
    """obs 為每個來源的最新說法。

    有人說取消、有人說照飛時：
    - 說照飛的比較舊 → 只是還沒更新，採信取消。
    - 說照飛的比較新，而且來源不低於對方 → 採信恢復。
    - 說照飛的比較新，但來源較不可信 → 無法判斷。保守視為取消，並標記衝突。
    """
    if not obs:
        return State("scheduled", sched_dep, sched_arr, False, "schedule")
    rank = lambda o: (o.observed_at, AUTHORITY.get(o.source, 0), o.source)
    gone = [o for o in obs if o.status == "cancelled"]
    active = [o for o in obs if o.status != "cancelled"]
    if gone:
        c = max(gone, key=rank)
        newer = [o for o in active if o.observed_at > c.observed_at]
        if not any(AUTHORITY.get(o.source, 0) >= max(AUTHORITY.get(g.source, 0) for g in gone) for o in newer):
            return State("cancelled", sched_dep, sched_arr, bool(newer), c.source)
    a = max(active, key=rank)
    return State(a.status, a.est_dep or sched_dep, a.est_arr or sched_arr, False, a.source)


def shift_iso(iso: str, minutes: int) -> str:
    return (datetime.fromisoformat(iso) + timedelta(minutes=minutes)).isoformat()


async def ingest(con, *, event_id: str, flight_id: str, source: str, status: str, observed_at: datetime,
                 delay_min: int | None = None, est_dep: str | None = None) -> str:
    """收下一個說法。必須在交易中呼叫。回傳處理結果。"""
    f = await con.fetchrow("SELECT * FROM flights WHERE id=$1 FOR UPDATE", flight_id)   # 同一班機的事件排隊處理
    if f is None:
        return "unknown_flight"
    if await con.fetchval("SELECT 1 FROM flight_events WHERE id=$1", event_id):
        return "duplicate"
    now = datetime.now(UTC)

    async def log(outcome: str) -> str:
        await con.execute("INSERT INTO flight_events (id,flight_id,source,status,observed_at,outcome) VALUES ($1,$2,$3,$4,$5,$6)",
                          event_id, flight_id, source, status, observed_at, outcome)
        return outcome

    if observed_at > now + FUTURE_SLACK:                 # 時鐘錯誤的來源會讓後續正確資料全被當成過時
        return await log("future")
    if est_dep is not None and delay_min is None:
        delay_min = int((datetime.fromisoformat(est_dep) - datetime.fromisoformat(f["sched_dep"])).total_seconds() // 60)
    dep, arr = shift_iso(f["sched_dep"], delay_min or 0), shift_iso(f["sched_arr"], delay_min or 0)
    prev = await con.fetchrow("SELECT * FROM flight_obs WHERE flight_id=$1 AND source=$2", flight_id, source)
    if prev and prev["observed_at"] >= observed_at:
        same = (prev["status"], prev["est_dep"]) == (status, dep)
        return "no_change" if same else await log("stale")
    await con.execute(
        """INSERT INTO flight_obs (flight_id,source,status,est_dep,est_arr,observed_at) VALUES ($1,$2,$3,$4,$5,$6)
           ON CONFLICT (flight_id,source) DO UPDATE SET status=$3, est_dep=$4, est_arr=$5, observed_at=$6, received_at=now()""",
        flight_id, source, status, dep, arr, observed_at)
    await con.execute("UPDATE flights SET checked_at=greatest(checked_at, $2) WHERE id=$1", flight_id, now)
    repeated = prev is not None and (prev["status"], prev["est_dep"]) == (status, dep)

    # 即使說法沒變，時間變新也可能改變誰比較可信，所以一定要重新判定
    rows = await con.fetch("SELECT * FROM flight_obs WHERE flight_id=$1", flight_id)
    s = resolve([Obs(r["source"], r["status"], r["observed_at"], r["est_dep"], r["est_arr"]) for r in rows],
                f["sched_dep"], f["sched_arr"])
    moved = abs((datetime.fromisoformat(s.est_dep) - datetime.fromisoformat(f["notified_dep"])).total_seconds()) / 60
    flipped = (s.status == "cancelled") != (f["status"] == "cancelled")
    if (s.status, s.est_dep, s.conflict) == (f["status"], f["est_dep"], f["conflict"]):
        return "no_change" if repeated else await log("no_change")     # 輪詢常態：不留紀錄，資料表才不會一直長
    await con.execute(
        "UPDATE flights SET status=$2, est_dep=$3, est_arr=$4, conflict=$5, source=$6, dep=$7, rev=rev+1 WHERE id=$1",
        flight_id, s.status, s.est_dep, s.est_arr, s.conflict, s.source, datetime.fromisoformat(s.est_dep))
    if flipped or moved >= MATERIAL_MIN or s.conflict != f["conflict"]:
        await con.execute("UPDATE flights SET notified_dep=est_dep WHERE id=$1", flight_id)
        rev = f["rev"] + 1
        hours = int(max(0, (datetime.fromisoformat(f["sched_dep"]) - now).total_seconds() // 3600))
        # 越快起飛的越優先；扇出本身優先於個別規劃
        await enqueue(con, "fanout", f"fanout:{flight_id}:{rev}",
                      {"flight_id": flight_id, "rev": rev, "priority": 10 + min(hours, 500)}, priority=1)
    return await log("applied")
