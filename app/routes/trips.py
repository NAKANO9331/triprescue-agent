from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .. import config
from ..agent.importer import Confirmed, build_trip, extract
from ..agent.llm import LLMError
from ..auth import current_user, limit
from ..infra.store import insert_flights, insert_trip
from ..planning.domain import Leg, Prefs, Trip

r = APIRouter(prefix="/api")


class ImportText(BaseModel):
    text: str = Field(min_length=1, max_length=20000)


@r.post("/import")
async def import_text(req: Request, body: ImportText, user: str = Depends(current_user)):
    """只產生草稿，不存檔。"""
    await limit(req, f"import:{user}", 10, 3, "匯入太頻繁，請稍後再試")
    try:
        drafts, rejected = await extract(req.app.state.llm, body.text)
    except LLMError:
        raise HTTPException(502, "暫時無法解析信件，請稍後再試") from None
    return {"bookings": [d.model_dump() for d in drafts], "rejected": rejected}


class NewTrip(BaseModel):
    title: str = Field("我的行程", min_length=1, max_length=60)
    party: int = Field(1, ge=1, le=9)
    bookings: list[Confirmed] = Field(min_length=1, max_length=40)
    prefs: Prefs = Prefs()


@r.post("/trips", status_code=201)
async def new_trip(req: Request, body: NewTrip, user: str = Depends(current_user)):
    await limit(req, f"trip:{user}", 10, 10)
    tag, legs = secrets.token_hex(3), []
    # 展示模式的航班放在自己的市場，並附上模擬替代班次；正式模式共用 live 市場，由輪詢更新
    fid = (lambda d: f"{user}-{tag}-{d.flight_code}-{d.start[:10]}") if config.DEMO_MODE else \
        (lambda d: f"live:{d.flight_code.replace(' ', '')}:{d.start[:10]}")
    try:
        trip = build_trip(body.bookings, body.title, body.party, fid)
        trip.prefs = body.prefs
        Trip.model_validate(trip.model_dump())
    except (ValueError, KeyError, StopIteration) as e:
        raise HTTPException(422, str(e) if type(e) is ValueError else "行程資料有誤") from None
    src = {fid(d): d for d in body.bookings if d.kind == "flight"}
    for b in trip.bookings:
        for i in b.flight_ids:
            d = src[i]
            leg = Leg(id=i, code=d.flight_code, origin=d.origin, dest=d.dest, dep=b.start, arr=b.end)
            legs.append(leg)
            if config.DEMO_MODE:
                for n, (h, fare) in enumerate(((160, 1100), (260, 450), (420, 200), (1440, 0))):
                    w = timedelta(minutes=h)
                    legs.append(leg.model_copy(update={"id": f"{i}-alt{n}", "code": f"SIM {900 + n}", "dep": b.start + w, "arr": b.end + w,
                                                       "fare_diff": fare, "seats_left": 9, "bag_kg": 23, "checked_at": datetime.now(UTC)}))
    async with req.app.state.pool.acquire() as con, con.transaction():
        await insert_flights(con, legs, user if config.DEMO_MODE else "live")
        return {"trip_id": await insert_trip(con, user, trip)}
