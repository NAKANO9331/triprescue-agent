"""行程與訂單的寫入。和航班異動共用同一套鎖與版本，兩邊同時改也不會互相覆蓋。"""
from __future__ import annotations

import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from .. import config
from ..infra.store import insert_flights
from ..planning.domain import Booking, Leg, Trip
from .model import Confirmed


class Refused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def flight_ids(user: str) -> Callable[[Confirmed], str]:
    """展示模式的航班放在自己的市場；正式模式同一班機共用一筆，由輪詢更新。"""
    tag = secrets.token_hex(3)
    if config.DEMO_MODE:
        return lambda d: f"{user}-{tag}-{d.flight_code}-{d.start[:10]}"
    return lambda d: f"live:{d.flight_code.replace(' ', '').upper()}:{d.start[:10]}"


def legs_of(bookings: list[Booking], codes: dict[str, str]) -> list[Leg]:
    out = []
    for b in bookings:
        for i in b.flight_ids:
            if i not in codes:
                continue
            leg = Leg(id=i, code=codes[i], origin=b.origin, dest=b.dest, dep=b.start, arr=b.end)
            out.append(leg)
            if config.DEMO_MODE:                              # 附上模擬替代班次，才能示範改搭
                for n, (m, fare) in enumerate(((160, 1100), (260, 450), (420, 200), (1440, 0))):
                    w = timedelta(minutes=m)
                    out.append(leg.model_copy(update={"id": f"{i}-alt{n}", "code": f"SIM {900 + n}", "dep": b.start + w, "arr": b.end + w,
                                                      "fare_diff": fare, "seats_left": 9, "bag_kg": 23, "checked_at": datetime.now(UTC)}))
    return out


async def edit(con, user: str, trip_id: int, change: Callable[[Trip], Trip], codes: dict[str, str] | None = None) -> list[int]:
    """在一個交易內修改行程。回傳需要重新規劃的案件。"""
    from ..workflow import replan
    r = await con.fetchrow("SELECT doc, version FROM trips WHERE id=$1 AND user_id=$2 FOR NO KEY UPDATE", trip_id, user)
    if r is None:
        raise Refused(404, "找不到這趟行程")
    if await con.fetchval("SELECT 1 FROM cases WHERE trip_id=$1 AND status IN ('executing','needs_review') LIMIT 1", trip_id):
        raise Refused(409, "這趟行程正在訂位，或有一筆訂位還沒確認結果，處理完才能修改")
    new = change(Trip.model_validate(r["doc"]))
    if not new.bookings:
        raise Refused(422, "這是最後一筆訂單。要清空的話，請刪除整趟行程")
    new = Trip.model_validate(new.model_dump())
    new.topo()                                               # 依賴有循環就會在這裡失敗
    market = user if config.DEMO_MODE else "live"
    await insert_flights(con, legs_of(new.bookings, codes or {}), market)
    await con.execute("UPDATE trips SET doc=$2, version=version+1 WHERE id=$1", trip_id, new.model_dump(mode="json"))
    now = [i for b in new.bookings for i in b.flight_ids]
    await con.execute("DELETE FROM trip_flights WHERE trip_id=$1 AND flight_id<>ALL($2)", trip_id, now)
    await con.executemany("INSERT INTO trip_flights VALUES ($1,$2) ON CONFLICT DO NOTHING", [(i, trip_id) for i in now])
    cases = await con.fetch("SELECT id, round FROM cases WHERE trip_id=$1 AND status IN ('planning','awaiting_choice','no_option','expired','failed') ORDER BY id FOR UPDATE", trip_id)
    for c in cases:                                          # 舊方案是依舊行程算的
        await replan(con, c["id"], c["round"], "trip_changed")
    return [c["id"] for c in cases]


async def remove(con, user: str, trip_id: int) -> None:
    if not await con.fetchval("SELECT 1 FROM trips WHERE id=$1 AND user_id=$2 FOR UPDATE", trip_id, user):
        raise Refused(404, "找不到這趟行程")
    if await con.fetchval("SELECT 1 FROM cases WHERE trip_id=$1 AND status IN ('executing','needs_review') LIMIT 1", trip_id):
        raise Refused(409, "這趟行程正在訂位，或有一筆訂位還沒確認結果，處理完才能刪除")
    await con.execute("DELETE FROM cases WHERE trip_id=$1", trip_id)
    await con.execute("DELETE FROM trips WHERE id=$1", trip_id)
