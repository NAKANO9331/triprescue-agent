import os
from datetime import UTC, datetime, timedelta

os.environ.setdefault("TEST_DATABASE_URL", "postgresql://postgres@127.0.0.1:5432/triprescue_test")
os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"]    # 絕不碰開發資料庫
os.environ["REDIS_URL"] = os.environ.get("TEST_REDIS_URL", "redis://127.0.0.1:6379/9")
os.environ |= {"LEASE_S": "2", "MOCK_LATENCY_MS": "1", "LLM_RPM": "600000", "LLM_MODEL": "mock", "DEMO_MODE": "1", "DEMO_RPM": "100000"}

import httpx
import pytest_asyncio

from app import api, notify
from app.agent.llm import simulated
from app.flights.airline import SimAirline
from app.infra import db
from app.infra.bus import Bus
from app.infra.jobs import Worker
from app.live.info import Live
from app.workflow import HANDLERS, Deps, on_dead

TABLES = "chat_messages, accounts, contacts, verifications, notifications, flights, flight_obs, flight_events, trips, trip_flights, cases, airline_orders, markets, audit, jobs, job_steps"


def fake_live(req: httpx.Request) -> httpx.Response:
    """外部服務一律用假的，格式依實際回應。"""
    host, q = req.url.host, req.url.params
    if host == "open.er-api.com":
        return httpx.Response(200, json={"result": "success", "time_last_update_utc": "Sun, 27 Dec 2026 00:02:31 +0000", "rates": {"TWD": .2038, "USD": .0062, "JPY": 1}})
    if host == "geocoding-api.open-meteo.com":
        return httpx.Response(200, json={"results": [{"name": q["name"], "latitude": 35.02, "longitude": 135.75}]} if q["name"] != "亂打" else {})
    if host == "api.open-meteo.com":
        days = [(datetime.now(UTC).date() + timedelta(days=i)).isoformat() for i in range(16)]
        return httpx.Response(200, json={"daily": {"time": days, "weather_code": [61] * 16, "temperature_2m_max": [12.5] * 16, "temperature_2m_min": [4.0] * 16, "precipitation_probability_max": [80] * 16}})
    return httpx.Response(503)


@pytest_asyncio.fixture(scope="session")
async def pool():
    p = await db.connect(20)
    yield p
    await p.close()


@pytest_asyncio.fixture
async def clean(pool):
    await pool.execute(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE")
    return pool


@pytest_asyncio.fixture
async def deps(clean):
    bus = Bus()
    for k in await bus.r.keys("rl:*"):                            # 限流計數不能在測試之間互相影響
        await bus.r.delete(k)
    return Deps(bus, simulated(latency_ms=1, fail_rate=0), SimAirline(clean, lost_request=0, lost_response=0), notify.Sender())


@pytest_asyncio.fixture
async def http(clean, deps):
    api.app.state.pool, api.app.state.bus, api.app.state.airline, api.app.state.llm = clean, deps.bus, deps.airline, deps.llm
    api.app.state.sender, api.app.state.live = deps.sender, Live(httpx.AsyncClient(transport=httpx.MockTransport(fake_live)))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(api.app), base_url="http://t") as c:
        yield c


async def drain(pool, deps, name="w1", limit=300):
    """在測試裡同步跑完所有到期任務。"""
    w = Worker(pool, HANDLERS, deps, name, on_dead)
    for _ in range(limit):
        rows = await w.claim(10)
        if not rows:
            return
        for r in rows:
            await w._run(r)
