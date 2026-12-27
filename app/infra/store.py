"""行程與航班的寫入，供各個端點、測試與壓測共用。"""
from __future__ import annotations

from ..planning.domain import Leg, Trip


async def insert_flights(con, legs: list[Leg], market: str) -> None:
    await con.executemany(
        """INSERT INTO flights (id,code,origin,dest,sched_dep,sched_arr,est_dep,est_arr,notified_dep,dep,fare_diff,seats_left,bag_kg,checked_at,market)
           VALUES ($1,$2,$3,$4,$5,$6,$5,$6,$5,$7,$8,$9,$10,$11,$12) ON CONFLICT (id) DO NOTHING""",
        [(f.id, f.code, f.origin, f.dest, f.dep.isoformat(), f.arr.isoformat(), f.dep, f.fare_diff, f.seats_left, f.bag_kg,
          f.checked_at, market) for f in legs])


async def insert_trip(con, user: str, trip: Trip) -> int:
    tid = await con.fetchval("INSERT INTO trips (user_id, doc) VALUES ($1,$2) RETURNING id", user, trip.model_dump(mode="json"))
    await con.executemany("INSERT INTO trip_flights VALUES ($1,$2)", [(i, tid) for b in trip.bookings for i in b.flight_ids])
    return tid
