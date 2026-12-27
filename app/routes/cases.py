from __future__ import annotations

import asyncio
import json
import time

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from .. import config, workflow
from ..auth import bearer, current_user, limit, verify
from ..flights.airline import SourceDown
from ..infra.telemetry import span
from ..orders.checks import check_trip
from ..planning.domain import Trip
from .common import OPEN, case_view

r = APIRouter(prefix="/api")


def about(trip: Trip) -> dict:
    """檢查結果，以及哪些航班真的有資料來源在監控。"""
    watched = lambda b: config.DEMO_MODE or (bool(config.SOURCES) and b.origin in config.POLL_AIRPORTS)
    return {"checks": check_trip(trip), "unwatched": [b.id for b in trip.bookings if b.kind == "flight" and not watched(b)]}


@r.get("/me")
async def me(req: Request, case: int | None = None, trip: int | None = None, user: str = Depends(current_user)):
    p = req.app.state.pool
    if case and not trip:                                    # 從通知信進來：切到那個案件所屬的行程
        trip = await p.fetchval("SELECT trip_id FROM cases WHERE id=$1 AND user_id=$2", case, user)
    every = await p.fetch("SELECT id, doc->>'title' AS title, doc->'bookings'->0->>'start' AS start FROM trips WHERE user_id=$1 ORDER BY id DESC LIMIT 50", user)
    t = await p.fetchrow("SELECT id, doc, version FROM trips WHERE user_id=$1 ORDER BY (id=$2) DESC NULLS LAST, id DESC LIMIT 1", user, trip)
    rows = await p.fetch(
        """SELECT c.id, c.status, c.flight_id, f.code, f.origin, f.dest FROM cases c JOIN flights f ON f.id=c.flight_id
           WHERE c.user_id=$1 AND c.trip_id=$2 AND c.status=ANY($3) ORDER BY f.dep, c.id""", user, t and t["id"], list(OPEN))
    latest = await p.fetchval("SELECT max(id) FROM cases WHERE user_id=$1 AND trip_id=$2 AND status<>'superseded'", user, t and t["id"])
    cid = case or (rows[0]["id"] if rows else latest)
    return {"trip": t and {"id": t["id"], "version": t["version"], **t["doc"]}, "trips": [dict(x) for x in every], **(about(Trip.model_validate(t["doc"])) if t else {}),
            "case": cid and await case_view(p, cid, user),
            "open_cases": [dict(x) for x in rows], "latest_case": latest,
            "contacts": [dict(x) for x in await p.fetch("SELECT channel, address FROM contacts WHERE user_id=$1 AND channel='email' UNION ALL SELECT channel, '' FROM contacts WHERE user_id=$1 AND channel='line'", user)],
            "notifications": [dict(x) for x in await p.fetch(
                "SELECT id, channel, title, body, status, created_at FROM notifications WHERE user_id=$1 ORDER BY id DESC LIMIT 10", user)]}


@r.get("/cases/{cid}")
async def get_case(cid: int, req: Request, user: str = Depends(current_user)):
    return await case_view(req.app.state.pool, cid, user)


class Choice(BaseModel):
    option_id: str


@r.post("/cases/{cid}/choose")
async def choose(cid: int, body: Choice, req: Request, res: Response, user: str = Depends(current_user)):
    t0, st = time.monotonic(), req.app.state
    with span("choose", parent=await st.pool.fetchval("SELECT otel FROM cases WHERE id=$1 AND user_id=$2", cid, user), case_id=cid):
        try:
            await workflow.refresh_quotes(st.pool, st.airline, cid, user, body.option_id)
        except SourceDown:
            raise HTTPException(503, "目前無法確認最新票價和座位，所以沒有替你改票。請過幾分鐘再試，或直接聯絡航空公司") from None
        async with st.pool.acquire() as con, con.transaction():
            code, status = await workflow.choose(con, cid, user, body.option_id)
    if code != 200:
        raise HTTPException(code, {"busy": "同一趟行程的另一班飛機正在訂位，完成後就能繼續",
                                   "review_first": "同一趟行程有一筆訂位結果不明，請先向航空公司確認並回報結果"}.get(status, status))
    res.headers["X-Process-Ms"] = f"{(time.monotonic() - t0) * 1000:.1f}"   # 含重新確認票價、等連線、提交
    await st.bus.publish(cid, status)
    return {"status": status}


@r.post("/cases/{cid}/replan")
async def replan(cid: int, req: Request, user: str = Depends(current_user)):
    await limit(req, f"replan:{user}", 6, 6)                  # 每次重排都可能呼叫 LLM
    async with req.app.state.pool.acquire() as con, con.transaction():
        c = await con.fetchrow("SELECT status, round FROM cases WHERE id=$1 AND user_id=$2 FOR UPDATE", cid, user)
        if c is None:
            raise HTTPException(404, "找不到案件")
        if c["status"] not in ("expired", "no_option", "failed"):
            raise HTTPException(409, c["status"])
        await workflow.replan(con, cid, c["round"])
    return {"status": "planning"}


class Settle(BaseModel):
    booked: bool


@r.post("/cases/{cid}/settle")
async def settle(cid: int, body: Settle, req: Request, user: str = Depends(current_user)):
    """訂位結果不明時，由使用者回報航空公司的答覆。"""
    async with req.app.state.pool.acquire() as con, con.transaction():
        code, status = await workflow.settle(con, cid, user, body.booked)
    if code != 200:
        raise HTTPException(code, status)
    await req.app.state.bus.publish(cid, status)
    return {"status": status}


@r.get("/cases/{cid}/stream")
async def stream(cid: int, req: Request, user: str = Depends(current_user), token: str = Depends(bearer)):
    pool, bus = req.app.state.pool, req.app.state.bus
    await case_view(pool, cid, user)

    async def gen():
        q, last, checked = bus.subscribe(cid), None, time.monotonic()      # 先訂閱再讀，才不會漏掉中間的變動
        try:
            while True:
                data = json.dumps(await case_view(pool, cid, user), ensure_ascii=False)
                if data != last:
                    yield f"data: {data}\n\n"
                    last = data
                while q.empty():                     # 閒置時只送心跳，不碰資料庫
                    try:
                        await asyncio.wait_for(q.get(), 15)
                        break
                    except TimeoutError:
                        yield ": ping\n\n"
                    if time.monotonic() - checked > 60:                    # 登入過期或被撤銷，連線也要跟著斷
                        if await verify(pool, token) != user:
                            return
                        checked = time.monotonic()
                else:
                    q.get_nowait()
        finally:
            bus.unsubscribe(cid, q)
    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@r.get("/config")
async def public_config():
    """前端需要知道的開關；不含任何密鑰。"""
    return {"demo": config.DEMO_MODE, "ai": config.LLM_MODEL != "mock", "email": bool(config.SMTP_HOST),
            "line": config.LINE_BOT_ID if config.LINE_CHANNEL_TOKEN and config.LINE_CHANNEL_SECRET else None,
            "recheck_s": config.RECHECK_S}
