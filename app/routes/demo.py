"""展示專用端點：正式模式全部關閉，而且只能動自己的市場。"""
from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .. import config
from ..auth import client_ip, current_user, limit, make_token
from ..infra.store import insert_flights, insert_trip
from ..planning.scenario import base_day, demo_trip, network
from .common import FlightEvent, demo_only, record

r = APIRouter(prefix="/api/demo", dependencies=[Depends(demo_only)])


class DemoStart(BaseModel):
    note: str = Field("", max_length=500)


@r.post("/start")
async def start(req: Request, body: DemoStart):
    await limit(req, f"demo:{client_ip(req)}", config.DEMO_RPM, config.DEMO_RPM, "建立太多展示行程了，請一分鐘後再試")
    user = "demo-" + secrets.token_hex(6)
    net = network(base_day(), user)
    async with req.app.state.pool.acquire() as con, con.transaction():
        await con.execute("INSERT INTO markets (id) VALUES ($1)", user)
        await insert_flights(con, net["out"] + net["back"], user)
        await insert_trip(con, user, demo_trip(net, body.note))
    return {"token": make_token(user, config.KEEP_DEMO_H * 3600)}


class DemoEvent(BaseModel):
    booking_id: str = "f1"
    status: Literal["scheduled", "delayed", "cancelled"] = "cancelled"
    delay_min: int = Field(0, ge=0, le=1440)
    source: Literal["airline", "airport", "tdx"] = "airline"
    minutes_ago: int = Field(0, ge=0, le=600)


@r.post("/event")
async def event(req: Request, body: DemoEvent, user: str = Depends(current_user)):
    await limit(req, f"event:{user}", 60, 30)
    doc = await req.app.state.pool.fetchval("SELECT doc FROM trips WHERE user_id=$1 ORDER BY id DESC LIMIT 1", user)
    b = next((b for b in (doc or {}).get("bookings", []) if b["id"] == body.booking_id and b["flight_ids"]), None)
    if b is None:
        raise HTTPException(404, "行程裡沒有這班飛機")
    return await record(req, FlightEvent(
        event_id=f"demo:{secrets.token_hex(8)}", flight_id=b["flight_ids"][0], source=body.source, status=body.status,
        delay_min=body.delay_min, observed_at=datetime.now(UTC) - timedelta(minutes=body.minutes_ago)))


class DemoInject(BaseModel):
    what: Literal["sellout", "sellout_all", "seats", "price", "down", "up"]
    leg_id: str = ""


@r.post("/inject")
async def inject(req: Request, body: DemoInject, user: str = Depends(current_user)):
    p = req.app.state.pool
    match body.what:
        case "sellout":
            await p.execute("UPDATE flights SET seats_left=0 WHERE id=$1 AND market=$2", body.leg_id, user)
        case "sellout_all":
            await p.execute("UPDATE flights SET seats_left=0 WHERE market=$1", user)
        case "seats":                                  # 有人退票，並讓下一次自動重查提早到現在
            await p.execute("UPDATE flights SET seats_left=9 WHERE market=$1", user)
            await p.execute("""UPDATE jobs SET run_at=now() WHERE kind='recheck' AND status='queued'
                               AND (payload->>'case_id')::bigint IN (SELECT id FROM cases WHERE user_id=$1)""", user)
        case "price":
            await p.execute("UPDATE flights SET fare_diff=fare_diff+1500 WHERE id=$1 AND market=$2", body.leg_id, user)
        case _:
            await p.execute("UPDATE markets SET down=$2 WHERE id=$1", user, body.what == "down")
            if body.what == "down":                    # 同時讓資料變舊，才會觸發重新確認
                await p.execute("UPDATE flights SET checked_at=now()-interval '20 minutes' WHERE market=$1", user)
    return {"ok": True}
