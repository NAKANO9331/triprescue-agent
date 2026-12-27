"""航空公司訂位介面，以及可注入故障的模擬版。

逾時不等於失敗：對方可能已經訂成功。所以：
- 支援冪等鍵的航空公司：用同一個 key 重送，或用同一個 key 取消。
- 不支援的（例如 Duffel 建立訂單）：不可重送，要轉人工確認。
"""
from __future__ import annotations

import random
from typing import Protocol

from .. import config
from ..planning.domain import Leg


class ProviderTimeout(Exception):
    """結果不明。"""


class SourceDown(Exception):
    """目前無法確認票價與座位。"""


class Airline(Protocol):
    idempotent: bool
    async def quote(self, leg_ids: list[str]) -> None: ...
    async def book(self, key: str, leg: Leg, party: int) -> dict: ...
    async def cancel(self, key: str) -> None: ...
    async def release(self, key: str, flight_id: str, party: int) -> None: ...
    async def search(self, case_id: int, origin: str, dest: str, dep, party: int) -> None: ...


class SimAirline:
    def __init__(self, pool, idempotent: bool = True, lost_request: float | None = None, lost_response: float | None = None):
        self.pool, self.idempotent = pool, idempotent
        self.lost_request = config.FAULT_LOST_REQUEST if lost_request is None else lost_request
        self.lost_response = config.FAULT_LOST_RESPONSE if lost_response is None else lost_response

    async def search(self, case_id, origin, dest, dep, party) -> None:
        """模擬版的班次已經在資料庫裡，不必另外查。"""

    async def quote(self, leg_ids: list[str]) -> None:
        """重新確認票價與座位；模擬版的資料就在本地，所以只更新確認時間。"""
        if await self.pool.fetchval(
                "SELECT bool_or(m.down) FROM markets m JOIN flights f ON f.market=m.id WHERE f.id=ANY($1)", leg_ids):
            raise SourceDown
        await self.pool.execute("UPDATE flights SET checked_at=now() WHERE id=ANY($1)", leg_ids)

    async def book(self, key: str, leg: Leg, party: int) -> dict:
        if random.random() < self.lost_request:
            raise ProviderTimeout(key)
        async with self.pool.acquire() as con, con.transaction():
            # 先佔住 key：同一個 key 的並行重送會在這裡排隊
            new = await con.fetchval(
                "INSERT INTO airline_orders (key,flight_id,party,status) VALUES ($1,$2,$3,'confirmed') ON CONFLICT DO NOTHING RETURNING 1",
                key, leg.id, party)
            if new:
                # 一個條件式 UPDATE 同時檢查座位、狀態、票價，中間沒有空隙
                ok = await con.fetchval(
                    """UPDATE flights SET seats_left=seats_left-$2
                       WHERE id=$1 AND seats_left>=$2 AND status<>'cancelled' AND NOT conflict AND fare_diff<=$3 RETURNING 1""",
                    leg.id, party, leg.fare_diff)
                if not ok:
                    f = await con.fetchrow("SELECT * FROM flights WHERE id=$1", leg.id)
                    why = "flight_changed" if f["status"] == "cancelled" or f["conflict"] else \
                        "sold_out" if (f["seats_left"] or 0) < party else "price_changed"
                    await con.execute("UPDATE airline_orders SET status='rejected', reason=$2 WHERE key=$1", key, why)
            r = await con.fetchrow("SELECT status, reason FROM airline_orders WHERE key=$1", key)
        if random.random() < self.lost_response:
            raise ProviderTimeout(key)
        return {"status": r["status"], "reason": r["reason"]}

    async def cancel(self, key: str) -> None:
        """可重複呼叫。即使原請求還沒到，也先留下作廢紀錄，之後才到的請求會被擋掉。"""
        if random.random() < self.lost_request:
            raise ProviderTimeout(key)
        async with self.pool.acquire() as con, con.transaction():
            await con.execute(
                "INSERT INTO airline_orders (key,flight_id,party,status,reason) VALUES ($1,'',0,'cancelled','tombstone') ON CONFLICT DO NOTHING", key)
            r = await con.fetchrow("SELECT * FROM airline_orders WHERE key=$1 FOR UPDATE", key)
            if r["status"] == "confirmed":
                await con.execute("UPDATE airline_orders SET status='cancelled' WHERE key=$1", key)
                await con.execute("UPDATE flights SET seats_left=seats_left+$2 WHERE id=$1", r["flight_id"], r["party"])

    async def release(self, key: str, flight_id: str, party: int) -> None:
        """退掉原本持有、但已不需要的位子（例如放棄延誤的原班機）。"""
        async with self.pool.acquire() as con, con.transaction():
            if await con.fetchval(
                    "INSERT INTO airline_orders (key,flight_id,party,status,reason) VALUES ($1,$2,$3,'cancelled','release') ON CONFLICT DO NOTHING RETURNING 1",
                    key, flight_id, party):
                await con.execute("UPDATE flights SET seats_left=seats_left+$2 WHERE id=$1 AND status<>'cancelled'", flight_id, party)


def make_airline(pool) -> Airline:
    if config.AIRLINE == "duffel":
        from .duffel import DuffelAirline
        return DuffelAirline(pool)
    return SimAirline(pool)
