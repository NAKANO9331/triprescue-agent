"""組裝應用程式。各端點在 routes/，商業流程在 workflow.py。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import config, notify
from .agent import mcp_server
from .agent.llm import make_llm
from .flights.airline import make_airline
from .infra import db, telemetry
from .infra.bus import Bus
from .live.info import Live
from .routes import account, assistant, cases, demo, ops, trips

STATIC = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    telemetry.setup("triprescue-api")
    s = app.state
    s.pool, s.bus = await db.connect(), Bus()
    s.airline, s.llm, s.sender = make_airline(s.pool), make_llm(s.bus), notify.Sender()
    s.live = Live()
    background = [asyncio.create_task(s.bus.pump()), asyncio.create_task(s.bus.watch(s.pool))]
    async with mcp_app.router.lifespan_context(mcp_app):
        yield
    for t in background:
        t.cancel()
    await s.pool.close()


class SecurityHeaders:
    """純 ASGI 寫法，不會緩衝回應，所以不影響即時串流。"""
    HEADERS = [(k.encode(), v.encode()) for k, v in {
        "content-security-policy": "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; connect-src 'self'; img-src 'self' data:; "
                                   "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        "x-content-type-options": "nosniff", "referrer-policy": "no-referrer", "x-frame-options": "DENY",
        "permissions-policy": "camera=(), microphone=(), geolocation=()",
        **({"strict-transport-security": "max-age=31536000"} if config.PUBLIC_URL.startswith("https://") else {}),
    }.items()]

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        async def wrapped(m):
            if m["type"] == "http.response.start":
                m = {**m, "headers": [*m.get("headers", []), *self.HEADERS]}
            await send(m)
        await self.app(scope, receive, wrapped if scope["type"] == "http" else send)


app = FastAPI(title="TripRescue", lifespan=lifespan, docs_url=None, redoc_url=None,
              openapi_url="/openapi.json" if config.DEMO_MODE else None)
app.add_middleware(SecurityHeaders)
app.mount("/static", StaticFiles(directory=STATIC), name="static")
mcp_app = mcp_server.asgi(app.state)
app.mount("/mcp", mcp_server.Gate(mcp_app, app.state))
for m in (cases, trips, assistant, demo, account, ops):
    app.include_router(m.r)


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")
