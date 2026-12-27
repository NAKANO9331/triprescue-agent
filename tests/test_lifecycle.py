"""資料庫升級、清理、追蹤，以及 Duffel 走完主流程。"""
import json
from datetime import UTC, datetime, timedelta

import asyncpg
import httpx
import pytest

from app import auth, config
from app.flights.duffel import Duffel, DuffelAirline
from app.flights.status import ingest
from app.infra import db, store
from app.infra.jobs import enqueue
from app.planning.scenario import base_day, demo_trip, network
from tests.conftest import drain
from tests.test_flow import case, pick, ready


async def test_upgrade_from_previous_version(tmp_path, monkeypatch):
    """用上一版的結構和資料，升級後資料還在、規則生效，而且重跑不會出錯。"""
    base, name = config.DATABASE_URL.rsplit("/", 1)
    admin = await asyncpg.connect(base + "/postgres")
    await admin.execute("DROP DATABASE IF EXISTS triprescue_upgrade")
    await admin.execute("CREATE DATABASE triprescue_upgrade")
    con = await asyncpg.connect(base + "/triprescue_upgrade")
    try:
        await con.execute((db.MIGRATIONS / "001_init.sql").read_text())    # 上一版沒有遷移紀錄
        await con.execute("INSERT INTO trips (user_id, doc) VALUES ('old', '{\"title\":\"舊行程\"}')")
        await con.execute("INSERT INTO cases (trip_id,user_id,flight_id,rev,status) VALUES (1,'old','f',1,'executing')")
        assert await db.migrate(con) == sorted(f.name for f in db.MIGRATIONS.glob("*.sql"))
        assert await db.migrate(con) == []
        assert await con.fetchval("SELECT doc->>'title' FROM trips") == "舊行程"
        with pytest.raises(asyncpg.UniqueViolationError):                   # 同一行程不能同時訂兩筆
            await con.execute("INSERT INTO cases (trip_id,user_id,flight_id,rev,status) VALUES (1,'old','g',1,'executing')")
        for f in db.MIGRATIONS.glob("*.sql"):
            (tmp_path / f.name).write_text(f.read_text())
        (tmp_path / "001_init.sql").write_text("SELECT 1")
        monkeypatch.setattr(db, "MIGRATIONS", tmp_path)
        with pytest.raises(RuntimeError, match="不能再修改"):
            await db.migrate(con)
    finally:
        await con.close()
        await admin.execute("DROP DATABASE triprescue_upgrade")
        await admin.close()


async def test_cleanup_removes_only_old_data(http, clean, deps):
    h1, c1 = await ready(http, clean, deps)
    await pick(http, h1, c1)
    await drain(clean, deps)
    await clean.execute("UPDATE markets SET created_at=now()-interval '25 hours'")
    await clean.execute("UPDATE jobs SET done_at=now()-interval '8 days' WHERE status='done'")
    h2, c2 = await ready(http, clean, deps)
    keep = await clean.fetchval("SELECT count(*) FROM jobs WHERE done_at > now()-interval '1 day' OR status<>'done'")
    await enqueue(clean, "cleanup", "cleanup:x", {}, 0)
    await drain(clean, deps)
    assert (await case(http, h2))["status"] == "awaiting_choice"             # 新資料完全不受影響
    for t in ("trips", "cases", "markets"):
        assert await clean.fetchval(f"SELECT count(*) FROM {t}") == 1, t
    assert await clean.fetchval("SELECT count(*) FROM jobs") == keep + 1
    assert await clean.fetchval("SELECT count(*) FROM flights f WHERE NOT EXISTS (SELECT 1 FROM markets m WHERE m.id=f.market)") == 0
    await clean.execute("UPDATE jobs SET run_at=now() WHERE status='queued'")   # 舊案件殘留的任務遇到空資料要安靜結束
    await drain(clean, deps)
    assert await clean.fetchval("SELECT count(*) FROM jobs WHERE error IS NOT NULL") == 0


async def test_single_trace_from_event_to_booking(http, clean, deps):
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    mem = InMemorySpanExporter()
    p = TracerProvider()
    p.add_span_processor(SimpleSpanProcessor(mem))
    trace.set_tracer_provider(p)
    h, c = await ready(http, clean, deps)
    await pick(http, h, c)
    await drain(clean, deps)
    spans = {s.name: s for s in mem.get_finished_spans()}
    want = ["flight event", "job fanout", "job plan", "step plan", "choose", "job execute", "step book", "job refine", "step ask"]
    assert set(want) <= set(spans) and len({spans[n].context.trace_id for n in want}) == 1
    assert not any("東京" in str(s.attributes) for s in mem.get_finished_spans())


# ---------- Duffel 走主流程（假伺服器） ----------

def offer(oid, code, a, b, dep, arr, amount, checked=1, cur="GBP"):
    return {"id": oid, "live_mode": False, "total_amount": amount, "total_currency": cur, "passengers": [{"id": "p1"}, {"id": "p2"}],
            "expires_at": (datetime.now(UTC) + timedelta(minutes=25)).isoformat().replace("+00:00", "Z"),
            "slices": [{"segments": [{"origin": {"iata_code": a}, "destination": {"iata_code": b}, "departing_at": dep, "arriving_at": arr,
                                      "marketing_carrier": {"iata_code": code[:2]}, "marketing_carrier_flight_number": code[2:],
                                      "passengers": [{"baggages": [{"type": "checked", "quantity": checked}]}] * 2}]}]}


class Server:
    def __init__(self, day):
        d = day.strftime("%Y-%m-%d")
        self.offers = {o["id"]: o for o in (
            offer("off_a", "ZZ100", "TPE", "NRT", f"{d}T13:20:00", f"{d}T17:30:00", "200.00"),
            offer("off_a2", "ZZ100", "TPE", "NRT", f"{d}T13:20:00", f"{d}T17:30:00", "350.00"),      # 同班機較貴的票
            offer("off_b", "ZZ200", "TPE", "HND", f"{d}T12:00:00", f"{d}T16:00:00", "400.00", 0),
            offer("off_c", "ZZ300", "TPE", "NRT", f"{d}T11:00:00", f"{d}T15:00:00", "90.00", 1, "USD"))}   # 沒設定匯率
        self.orders, self.cancelled, self.on_order = [], [], None

    def __call__(self, req):
        path, ok = req.url.path, lambda d: httpx.Response(200, json={"data": d})
        if path == "/air/offer_requests":
            s = json.loads(req.content)["data"]
            assert s["max_connections"] == 0 and len(s["passengers"]) == 2
            q = s["slices"][0]
            return ok({"offers": [o for o in self.offers.values() if (g := o["slices"][0]["segments"][0]) and g["origin"]["iata_code"] == q["origin"]
                                  and g["destination"]["iata_code"] == q["destination"] and g["departing_at"].startswith(q["departure_date"])]})
        if path.startswith("/air/offers/"):
            o = self.offers.get(path.rsplit("/", 1)[1])
            return ok(o) if o else httpx.Response(422, json={"errors": [{"code": "offer_no_longer_available"}]})
        if path == "/air/orders":
            self.orders.append(json.loads(req.content)["data"])
            return self.on_order(req) if self.on_order else ok({"id": "ord_1"})
        if path.endswith("confirm"):
            self.cancelled.append(path)
        return ok({"id": "ore_1"})


async def live(http, clean, deps, monkeypatch):
    monkeypatch.setattr(config, "DUFFEL_TOKEN", "duffel_test_x")
    monkeypatch.setattr(config, "FX_TWD", {"GBP": 40.0})
    net = network(base_day(), "live:x")
    srv = Server(net["out"][0].dep)
    deps.airline = DuffelAirline(clean, Duffel(httpx.AsyncClient(transport=httpx.MockTransport(srv), base_url="http://d")))
    from app import api
    api.app.state.airline = deps.airline
    trip = demo_trip(net)
    trip.party = 2
    async with clean.acquire() as con, con.transaction():
        await store.insert_flights(con, [net["out"][0], net["back"][0]], "live")
        await store.insert_trip(con, "u-live", trip)
        await ingest(con, event_id="e", flight_id=net["out"][0].id, source="airline", status="cancelled", observed_at=datetime.now(UTC))
    await drain(clean, deps)
    h = {"Authorization": "Bearer " + auth.make_token("u-live")}
    return h, await case(http, h), srv


async def test_duffel_end_to_end(http, clean, deps, monkeypatch):
    h, c, srv = await live(http, clean, deps, monkeypatch)
    by = {o["code"]: o["plan"] for o in c["options"]}
    assert set(by) == {"ZZ 100", "ZZ 200"} and c["excluded"] == {"票價未知": 1}
    assert next(x for x in by["ZZ 100"]["changes"] if x["action"] == "replace")["fee"] == 8000          # 200 英鎊 × 40，取較便宜的票
    assert any("託運行李" in w for w in by["ZZ 200"]["warnings"])
    i = [o["code"] for o in c["options"]].index("ZZ 100")
    await pick(http, h, c, i)
    await drain(clean, deps)
    assert (await case(http, h))["status"] == "done" and len(srv.orders) == 1 and len(srv.orders[0]["passengers"]) == 2
    assert await clean.fetchval("SELECT ref FROM airline_orders WHERE status='confirmed'") == "ord_1"
    # 改搭後的新航班也要繼續被輪詢監控
    from app.flights.sources import Snapshot, reconcile
    dep = datetime.fromisoformat(c["options"][i]["dep"])
    assert (await reconcile(clean, "tdx", "TPE", [Snapshot("ZZ100", "TPE", dep, None, "cancelled", datetime.now(UTC))]))["applied"] == 1


async def test_duffel_timeout_is_never_resent(http, clean, deps, monkeypatch):
    h, c, srv = await live(http, clean, deps, monkeypatch)
    srv.on_order = lambda r: httpx.Response(504)
    await pick(http, h, c)
    await drain(clean, deps)
    assert (await case(http, h))["status"] == "needs_review" and len(srv.orders) == 1
    await clean.execute("UPDATE cases SET status='executing'")               # 就算任務被重跑，也不會再送
    await clean.execute("DELETE FROM job_steps")
    await clean.execute("UPDATE jobs SET status='queued', run_at=now() WHERE kind='execute'")
    await drain(clean, deps)
    assert (await case(http, h))["status"] == "needs_review" and len(srv.orders) == 1


async def test_duffel_price_change_and_expired_offer(http, clean, deps, monkeypatch):
    h, c, srv = await live(http, clean, deps, monkeypatch)
    for o in srv.offers.values():
        o["total_amount"] = "999.00"
    await pick(http, h, c)
    await drain(clean, deps)
    n = await case(http, h)
    assert n["round"] == 2 and "漲價" in n["notice"] and not srv.orders
    srv.offers.clear()
    if n["status"] == "awaiting_choice":
        await pick(http, h, n)
        await drain(clean, deps)
    assert not srv.orders and (await case(http, h))["status"] in ("no_option", "awaiting_choice")


def test_duffel_refuses_live_key(monkeypatch):
    monkeypatch.setattr(config, "DUFFEL_TOKEN", "duffel_live_x")
    with pytest.raises(RuntimeError, match="測試模式"):
        DuffelAirline(None)
