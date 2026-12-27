"""行程與訂單：匯入、建立、修改、檢查、匯出。"""
from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel, Field

from .. import config
from ..agent.importer import import_all
from ..agent.llm import LLMError
from ..auth import current_user, limit
from ..infra.bus import RateLimited
from ..infra.store import insert_flights, insert_trip
from ..orders import service
from ..orders.build import attach, build_trip, detach, new_id, to_booking
from ..orders.calendar import to_ics
from ..orders.files import MAX_BYTES
from ..orders.model import Confirmed
from ..planning.domain import Prefs, Trip

r = APIRouter(prefix="/api")
MAX_FILES = 10


async def _import(req: Request, user: str, docs: list[tuple[str, bytes]], text: str) -> dict:
    await limit(req, f"import:{user}", 10, 5, "匯入太頻繁，請稍後再試")
    try:
        drafts, rejected = await import_all(req.app.state.llm, req.app.state.live, docs, text)
    except (LLMError, RateLimited):
        raise HTTPException(502, "暫時無法解析，請稍後再試，或改用手動加入") from None
    return {"bookings": [d.model_dump() for d in drafts], "rejected": rejected}


class ImportText(BaseModel):
    text: str = Field(min_length=1, max_length=20000)


@r.post("/import")
async def import_text(req: Request, body: ImportText, user: str = Depends(current_user)):
    """只產生草稿，不存檔。"""
    return await _import(req, user, [], body.text)


@r.post("/import/files")
async def import_files(req: Request, files: list[UploadFile] = File(...), text: str = Form("", max_length=20000), user: str = Depends(current_user)):
    """上傳的檔案只在記憶體中解析，不保存。"""
    if len(files) > MAX_FILES:
        raise HTTPException(422, f"一次最多 {MAX_FILES} 個檔案")
    return await _import(req, user, [(f.filename or "檔案", await f.read(MAX_BYTES + 1)) for f in files], text)


class NewTrip(BaseModel):
    title: str = Field("我的行程", min_length=1, max_length=60)
    party: int = Field(1, ge=1, le=9)
    bookings: list[Confirmed] = Field(min_length=1, max_length=60)
    prefs: Prefs = Prefs()


@r.post("/trips", status_code=201)
async def new_trip(req: Request, body: NewTrip, user: str = Depends(current_user)):
    await limit(req, f"trip:{user}", 10, 10)
    fid = service.flight_ids(user)
    try:
        trip = build_trip(body.bookings, body.title, body.party, fid)
        trip.prefs = body.prefs
        trip = Trip.model_validate(trip.model_dump())
    except (ValueError, KeyError) as e:
        raise HTTPException(422, str(e) if type(e) is ValueError else "行程資料有誤，請檢查日期和時間") from None
    async with req.app.state.pool.acquire() as con, con.transaction():
        await insert_flights(con, service.legs_of(trip.bookings, {fid(d): d.flight_code for d in body.bookings if d.kind == "flight"}), user if config.DEMO_MODE else "live")
        return {"trip_id": await insert_trip(con, user, trip)}


async def _edit(req: Request, user: str, tid: int, change, codes=None) -> dict:
    await limit(req, f"edit:{user}", 60, 30)
    try:
        async with req.app.state.pool.acquire() as con, con.transaction():
            cases = await service.edit(con, user, tid, change, codes)
    except service.Refused as e:
        raise HTTPException(e.status, str(e)) from None
    except (ValueError, KeyError) as e:
        raise HTTPException(422, str(e) if type(e) is ValueError else "訂單資料有誤，請檢查日期和時間") from None
    for c in cases:
        await req.app.state.bus.publish(c, "planning")
    return {"ok": True}


class Add(BaseModel):
    bookings: list[Confirmed] = Field(min_length=1, max_length=40)


@r.post("/trips/{tid}/bookings", status_code=201)
async def add(tid: int, body: Add, req: Request, user: str = Depends(current_user)):
    fid = service.flight_ids(user)

    def change(trip: Trip) -> Trip:
        if len(trip.bookings) + len(body.bookings) > 100:
            raise service.Refused(422, "一趟行程最多 100 筆訂單")
        for d in sorted(body.bookings, key=lambda d: (d.kind != "flight", d.start)):
            trip = attach(trip, to_booking(d, new_id(), trip, body.bookings, fid))
        return trip
    return await _edit(req, user, tid, change, {fid(d): d.flight_code for d in body.bookings if d.kind == "flight"})


@r.put("/trips/{tid}/bookings/{bid}")
async def change_one(tid: int, bid: str, body: Confirmed, req: Request, user: str = Depends(current_user)):
    fid = service.flight_ids(user)

    def change(trip: Trip) -> Trip:
        old = next((b for b in trip.bookings if b.id == bid), None)
        if old is None:
            raise service.Refused(404, "找不到這筆訂單")
        same = lambda a, b: a == b.replace(tzinfo=None).isoformat(timespec="minutes")
        if old.kind == body.kind and same(body.start, old.start) and same(body.end, old.end) and (body.origin, body.dest) == (old.origin, old.dest):
            # 時間地點沒變：只更新訂單資料，不動依賴關係，也不會重新開始監控
            keep = {k: getattr(body, k) for k in ("ref", "vendor", "seat", "place", "price", "currency", "cost", "priority")}
            if old.kind != "flight":
                keep |= {"title": body.title, "latest_start": old.start + timedelta(minutes=body.flexible_min) if body.flexible_min else None}
            keep["cancel_by"] = datetime.fromisoformat(body.cancel_by).replace(tzinfo=old.start.tzinfo) if body.cancel_by else None
            return trip.model_copy(update={"bookings": [b.model_copy(update=keep) if b.id == bid else b for b in trip.bookings]})
        rest = detach(trip, bid)
        return attach(rest, to_booking(body, bid, rest, [], fid))
    return await _edit(req, user, tid, change, {fid(body): body.flight_code} if body.kind == "flight" else None)


@r.delete("/trips/{tid}/bookings/{bid}")
async def remove_one(tid: int, bid: str, req: Request, user: str = Depends(current_user)):
    def change(trip: Trip) -> Trip:
        if not any(b.id == bid for b in trip.bookings):
            raise service.Refused(404, "找不到這筆訂單")
        return detach(trip, bid)
    return await _edit(req, user, tid, change)


@r.delete("/trips/{tid}")
async def remove_trip(tid: int, req: Request, user: str = Depends(current_user)):
    try:
        async with req.app.state.pool.acquire() as con, con.transaction():
            await service.remove(con, user, tid)
    except service.Refused as e:
        raise HTTPException(e.status, str(e)) from None
    return {"ok": True}


@r.get("/trips/{tid}/calendar.ics")
async def calendar(tid: int, req: Request, user: str = Depends(current_user)):
    doc = await req.app.state.pool.fetchval("SELECT doc FROM trips WHERE id=$1 AND user_id=$2", tid, user)
    if doc is None:
        raise HTTPException(404, "找不到這趟行程")
    return Response(to_ics(Trip.model_validate(doc), tid), media_type="text/calendar; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="trip.ics"'})
