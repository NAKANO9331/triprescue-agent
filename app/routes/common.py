from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from fastapi import HTTPException, Request
from pydantic import AwareDatetime, BaseModel, Field

from .. import config
from ..flights.status import ingest
from ..infra.telemetry import span

OPEN = ("executing", "awaiting_choice", "planning", "no_option", "failed", "expired", "needs_review")
PUBLIC = ("id", "status", "round", "planner", "impact", "options", "chosen", "trace", "messages", "flight_id", "notice", "excluded")


class FlightEvent(BaseModel):
    event_id: str = Field(min_length=1, max_length=200)
    flight_id: str
    source: Literal["airline", "airport", "tdx"] = "airline"
    status: Literal["scheduled", "delayed", "cancelled"]
    delay_min: int = Field(0, ge=-180, le=2880)
    observed_at: AwareDatetime            # 來源說這件事發生的時間；沒有它就無法分辨先後


async def record(req: Request, e: FlightEvent) -> dict:
    with span("flight event", source=e.source, status=e.status):
        async with req.app.state.pool.acquire() as con, con.transaction():
            out = await ingest(con, **e.model_dump())
    if out == "unknown_flight":
        raise HTTPException(404, "沒有這個航班")
    return {"outcome": out}


async def case_view(pool, cid: int, user: str) -> dict:
    r = await pool.fetchrow("SELECT * FROM cases WHERE id=$1 AND user_id=$2", cid, user)
    if r is None:
        raise HTTPException(404, "找不到案件")
    out = {k: r[k] for k in PUBLIC}
    legs = {x["id"] for o in r["options"] or [] for x in o["plan"]["itinerary"]["legs"]} | {r["flight_id"]}
    now = datetime.now(UTC)
    age = lambda t: int((now - t).total_seconds()) if t else None
    out["live"] = {f["id"]: {"age_s": age(f["checked_at"]), "source": f["source"], "status": f["status"], "conflict": f["conflict"], "code": f["code"]}
                   for f in await pool.fetch("SELECT id,code,checked_at,source,status,conflict FROM flights WHERE id=ANY($1)", list(legs))}
    out["refining"] = r["status"] == "awaiting_choice" and r["refined_at"] is None and bool(await pool.fetchval(
        "SELECT 1 FROM jobs WHERE key=$1 AND status IN ('queued','running')", f"refine:{cid}:{r['round']}"))
    out["checked_age_s"] = age(r["checked_at"])
    return out


def demo_only():
    if not config.DEMO_MODE:
        raise HTTPException(404)
