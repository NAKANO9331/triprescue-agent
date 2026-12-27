import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from app import auth, config, workflow
from app.agent.llm import simulated
from app.flights.airline import SimAirline
from app.flights.status import ingest
from app.infra import store
from app.infra.jobs import Ctx, LeaseLost, Worker, enqueue
from app.planning.scenario import base_day, demo_trip, network
from tests.conftest import drain


async def event(http, h, status="cancelled", **kw):
    return (await http.post("/api/demo/event", json={"status": status, **kw}, headers=h)).json()["outcome"]


async def start(http, status="cancelled", **kw):
    h = {"Authorization": "Bearer " + (await http.post("/api/demo/start", json={})).json()["token"]}
    assert await event(http, h, status, **kw) == "applied"
    return h


async def me(http, h):
    return (await http.get("/api/me", headers=h)).json()


async def case(http, h):
    return (await me(http, h))["case"]


async def pick(http, h, c, i=0):
    return await http.post(f"/api/cases/{c['id']}/choose", json={"option_id": c["options"][i]["id"]}, headers=h)


def legs(c, i=0):
    return [x["id"] for x in c["options"][i]["plan"]["itinerary"]["legs"]]


async def seats(pool):
    return {r["id"]: r["seats_left"] for r in await pool.fetch("SELECT id, seats_left FROM flights")}


async def ready(http, clean, deps, *a, **kw):
    h = await start(http, *a, **kw)
    await drain(clean, deps)
    c = await case(http, h)
    assert c["status"] == "awaiting_choice", c
    return h, c


async def test_happy_path(http, clean, deps):
    h, c = await ready(http, clean, deps)
    assert c["planner"] == "agent" and 1 <= len(c["options"]) <= 3 and c["excluded"] == {"票價未知": 1}
    before = await seats(clean)
    for _ in range(3):      # 連點三次只訂一次
        assert (await pick(http, h, c)).status_code == 200
    await drain(clean, deps)
    m = await me(http, h)
    assert m["case"]["status"] == "done" and m["trip"]["version"] == 2 and m["case"]["messages"]
    after = await seats(clean)
    assert {k: before[k] - after[k] for k in before if before[k] != after[k]} == {i: 4 for i in legs(c)}    # 四個人就是四個位子
    assert {r["flight_id"] for r in await clean.fetch("SELECT flight_id FROM trip_flights")} >= set(legs(c))


# ---------- 及時性 ----------

async def test_late_delay_event_cannot_revive_cancelled_flight(http, clean, deps):
    h = await start(http)
    assert await event(http, h, "delayed", delay_min=60, minutes_ago=30) == "stale"
    await drain(clean, deps)
    c = await case(http, h)
    assert c["live"][c["flight_id"]]["status"] == "cancelled" and "own" not in [o["id"] for o in c["options"]]
    assert await clean.fetchval("SELECT count(*) FROM cases") == 1


async def test_updated_delay_supersedes_old_case(http, clean, deps):
    h, old = await ready(http, clean, deps, "delayed", delay_min=60)
    await event(http, h, "delayed", delay_min=90)
    await drain(clean, deps)
    assert (await http.get(f"/api/cases/{old['id']}", headers=h)).json()["status"] == "superseded"
    assert (await pick(http, h, old)).status_code == 409
    c = await case(http, h)
    assert c["id"] != old["id"] and c["status"] == "awaiting_choice"
    assert any(o["own"] for o in c["options"]) and all(o["plan"]["delay_min"] == 90 for o in c["options"] if o["own"])


async def test_reinstated_flight_resolves_case(http, clean, deps):
    h, _ = await ready(http, clean, deps)
    assert await event(http, h, "scheduled") == "applied"
    await drain(clean, deps)
    assert (await case(http, h))["status"] == "resolved"


async def test_conflicting_sources_are_flagged(http, clean, deps):
    h = await start(http, minutes_ago=20)
    assert await event(http, h, "scheduled", source="tdx") == "applied"        # 較新，但來源較不可信
    await drain(clean, deps)
    c = await case(http, h)
    assert c["live"][c["flight_id"]]["conflict"] and "說法不一" in c["notice"] and "own" not in [o["id"] for o in c["options"]]


async def test_small_delays_accumulate(http, clean, deps):
    h = {"Authorization": "Bearer " + (await http.post("/api/demo/start", json={})).json()["token"]}
    await event(http, h, "delayed", delay_min=6)
    await drain(clean, deps)
    assert await clean.fetchval("SELECT count(*) FROM cases") == 0
    await event(http, h, "delayed", delay_min=12)
    await drain(clean, deps)
    assert await clean.fetchval("SELECT count(*) FROM cases") == 1


async def test_minor_change_does_not_lose_pending_fanout(http, clean, deps):
    h = await start(http, "delayed", delay_min=240)
    await event(http, h, "delayed", delay_min=243)       # 扇出還沒跑，又來一個小變動
    await drain(clean, deps)
    assert (await case(http, h))["status"] == "awaiting_choice"


async def test_future_timestamp_rejected(http, clean, deps):
    await http.post("/api/demo/start", json={})
    fid = await clean.fetchval("SELECT flight_id FROM trip_flights LIMIT 1")
    async with clean.acquire() as con, con.transaction():
        assert await ingest(con, event_id="x", flight_id=fid, source="tdx", status="cancelled",
                            observed_at=datetime.now(UTC) + timedelta(hours=1)) == "future"
    assert await clean.fetchval("SELECT status FROM flights WHERE id=$1", fid) == "scheduled"


async def test_price_rise_never_charges_silently(http, clean, deps):
    h, c = await ready(http, clean, deps)
    before = await seats(clean)
    await http.post("/api/demo/inject", json={"what": "price", "leg_id": legs(c)[0]}, headers=h)
    await pick(http, h, c)
    await drain(clean, deps)
    n = await case(http, h)
    assert n["status"] == "awaiting_choice" and n["round"] == 2 and "漲價" in n["notice"]
    assert await seats(clean) == before and (await me(http, h))["trip"]["version"] == 1


async def test_source_down_blocks_booking(http, clean, deps):
    h, c = await ready(http, clean, deps)
    await http.post("/api/demo/inject", json={"what": "down"}, headers=h)
    assert (await pick(http, h, c)).status_code == 503
    assert (await case(http, h))["status"] == "awaiting_choice"
    assert "triprescue_stale_choices_blocked 1.0" in (await http.get("/metrics")).text
    await http.post("/api/demo/inject", json={"what": "up"}, headers=h)
    assert (await pick(http, h, c)).status_code == 200


async def test_sold_out_triggers_replan(http, clean, deps):
    h, c = await ready(http, clean, deps)
    await http.post("/api/demo/inject", json={"what": "sellout", "leg_id": legs(c)[0]}, headers=h)
    await pick(http, h, c)
    await drain(clean, deps)
    n = await case(http, h)
    assert n["round"] == 2 and "沒位子" in n["notice"] and c["options"][0]["id"] not in [o["id"] for o in n["options"]]


# ---------- 完整度 ----------

async def test_return_flight_is_monitored(http, clean, deps):
    h, c = await ready(http, clean, deps, booking_id="f2")
    assert c["impact"]["broken"] == "f2"
    await pick(http, h, c)
    await drain(clean, deps)
    assert (await case(http, h))["status"] == "done"


async def test_delay_can_keep_original_flight(http, clean, deps):
    h, c = await ready(http, clean, deps, "delayed", delay_min=60)
    i = next(i for i, o in enumerate(c["options"]) if o["own"])
    before = await seats(clean)
    await pick(http, h, c, i)
    await drain(clean, deps)
    assert (await case(http, h))["status"] == "done" and await seats(clean) == before


# ---------- 訂位 saga ----------

async def connecting(http, clean, deps):
    """只留下轉機方案，讓 saga 必須訂兩段。"""
    h = {"Authorization": "Bearer " + (await http.post("/api/demo/start", json={})).json()["token"]}
    await clean.execute("UPDATE flights SET seats_left=0 WHERE code = ANY($1)", [f"SKY {n}" for n in (803, 805, 807, 809, 813, 815)])
    await event(http, h)
    await drain(clean, deps)
    c = await case(http, h)
    assert len(legs(c)) == 2
    return h, c


async def test_second_leg_fails_first_leg_is_cancelled(http, clean, deps):
    h, c = await connecting(http, clean, deps)
    a, b = legs(c)
    before = await seats(clean)
    await http.post("/api/demo/inject", json={"what": "sellout", "leg_id": b}, headers=h)
    await pick(http, h, c)
    await drain(clean, deps)
    assert (await seats(clean))[a] == before[a]            # 第一段的位子有還回去
    assert (await case(http, h))["status"] == "no_option"
    st = {r["flight_id"]: r["status"] for r in await clean.fetch("SELECT * FROM airline_orders WHERE party>0")}
    assert st[a] == "cancelled" and "confirmed" not in st.values()


async def test_lost_responses_never_double_book(http, clean, deps):
    """回應一直弄丟，但其實每次都有處理：同一把 key 重送，只會扣一次位子。"""
    h, c = await ready(http, clean, deps)
    before = await seats(clean)
    deps.airline.lost_response = .7
    await pick(http, h, c)
    for _ in range(config.MAX_ATTEMPTS + 2):
        await drain(clean, deps)
        await clean.execute("UPDATE jobs SET run_at=now() WHERE status='queued' AND kind<>'expire'")
    deps.airline.lost_response = 0
    await drain(clean, deps)
    st = (await case(http, h))["status"]
    used = sum(before[k] - v for k, v in (await seats(clean)).items() if before[k] is not None)
    assert (st, used) in (("done", 4 * len(legs(c))), ("failed", 0))


async def test_airline_unreachable_leaves_no_orphan(http, clean, deps):
    h, c = await ready(http, clean, deps)
    before = await seats(clean)
    deps.airline.lost_response = 1                          # 每次都訂到了，但我們永遠收不到回應
    await pick(http, h, c)
    for _ in range(config.MAX_ATTEMPTS + 1):
        await clean.execute("UPDATE jobs SET run_at=now() WHERE status='queued' AND kind<>'expire'")
        await drain(clean, deps)
    await drain(clean, deps)
    assert (await case(http, h))["status"] == "failed" and await seats(clean) == before
    assert await clean.fetchval("SELECT count(*) FROM airline_orders WHERE status='confirmed'") == 0


async def test_non_idempotent_airline_is_never_retried(http, clean, deps):
    h, c = await ready(http, clean, deps)
    deps.airline = SimAirline(clean, idempotent=False, lost_request=0, lost_response=1)
    n, real = 0, deps.airline.book

    async def counted(*a):
        nonlocal n
        n += 1
        return await real(*a)
    deps.airline.book = counted
    await pick(http, h, c)
    await drain(clean, deps)
    assert n == 1 and (await case(http, h))["status"] == "needs_review"


async def test_cancel_before_request_arrives(clean, deps):
    """取消先到、原請求後到：遲到的請求必須被擋掉。"""
    net = network(base_day(), "Z")
    async with clean.acquire() as con:
        await store.insert_flights(con, net["out"], "Z")
    await deps.airline.cancel("k")
    assert (await deps.airline.book("k", net["out"][1], 2))["status"] == "cancelled"
    assert (await seats(clean))[net["out"][1].id] == 9


async def test_no_oversell_under_contention(http, clean, deps):
    """60 組（每組 1–3 人）同時搶 20 個位子。"""
    net = network(base_day(), "X")
    f = net["out"][1]
    f.seats_left = 20
    async with clean.acquire() as con:
        await store.insert_flights(con, [net["out"][0], f, net["back"][0]], "X")
        for i in range(60):
            t = demo_trip(net)
            t.party = i % 3 + 1
            await store.insert_trip(con, f"u{i}", t)
        async with con.transaction():
            await ingest(con, event_id="e", flight_id=net["out"][0].id, source="airline", status="cancelled", observed_at=datetime.now(UTC))
    await drain(clean, deps)
    rows = await clean.fetch("SELECT id, user_id FROM cases WHERE status='awaiting_choice'")
    assert len(rows) == 60
    await asyncio.gather(*[http.post(f"/api/cases/{r['id']}/choose", json={"option_id": f.id},
                                     headers={"Authorization": "Bearer " + auth.make_token(r["user_id"])}) for r in rows])
    ws = [Worker(clean, workflow.HANDLERS, deps, f"w{i}", workflow.on_dead) for i in range(4)]

    async def work(w):
        while rows := await w.claim(8):
            await asyncio.gather(*[w._run(r) for r in rows])
    await asyncio.gather(*[work(w) for w in ws])
    await drain(clean, deps)
    left = (await seats(clean))[f.id]
    sold = await clean.fetchval("SELECT sum((doc->>'party')::int) FROM trips WHERE version=2")
    assert left + sold == 20 and left < 3
    assert await clean.fetchval("SELECT count(*) FROM cases WHERE status NOT IN ('done','no_option')") == 0


# ---------- 任務引擎與權限 ----------

async def test_tenant_isolation(http, clean, deps):
    h1, c = await ready(http, clean, deps)
    h2 = await start(http)
    assert (await http.get(f"/api/cases/{c['id']}", headers=h2)).status_code == 404
    assert (await pick(http, h2, c)).status_code == 404
    await http.post("/api/demo/inject", json={"what": "sellout", "leg_id": legs(c)[0]}, headers=h2)
    assert (await seats(clean))[legs(c)[0]] == 9
    assert (await http.get("/api/me", headers={"Authorization": "Bearer demo-x.deadbeef"})).status_code == 401
    assert (await http.get("/api/me")).status_code == 401


async def test_webhook_signature_and_duplicate(http, clean, deps):
    await http.post("/api/demo/start", json={})
    fid = await clean.fetchval("SELECT flight_id FROM trip_flights LIMIT 1")
    e = {"event_id": "e", "flight_id": fid, "status": "cancelled", "observed_at": datetime.now(UTC).isoformat()}
    body = json.dumps(e).encode()
    post = lambda b, s: http.post("/api/events/flight", content=b, headers={"x-signature": s})
    assert (await post(body, "x")).status_code == 401
    assert (await post(body, auth.sign(body))).json()["outcome"] == "applied"
    assert (await post(body, auth.sign(body))).json()["outcome"] == "duplicate"
    del e["observed_at"]
    body = json.dumps(e).encode()
    assert (await post(body, auth.sign(body))).status_code == 422
    await drain(clean, deps)
    assert await clean.fetchval("SELECT count(*) FROM cases") == 1


async def test_llm_down_falls_back(http, clean, deps):
    deps.llm = simulated(latency_ms=1, fail_rate=1)
    _, c = await ready(http, clean, deps)
    assert c["planner"] == "fallback" and c["options"]


async def test_crash_after_llm_does_not_call_again(http, clean, deps):
    """AI 結果落地後、發布前當機：接手者直接用紀錄，不重花費用。"""
    h = await start(http)
    w = Worker(clean, workflow.HANDLERS, deps, "a")
    for _ in range(2):                                       # fanout、plan
        await w._run((await w.claim(1))[0])
    assert (await case(http, h))["status"] == "awaiting_choice" and deps.llm.calls == 0      # 還沒問 AI，使用者就有方案了
    row = (await w.claim(1))[0]
    assert row["kind"] == "refine"
    ctx = Ctx(clean, row, deps)
    real_tx = ctx.tx

    def dying(finish=False):
        if finish:
            raise SystemError("斷電")
        return real_tx(finish)
    ctx.tx = dying
    with pytest.raises(SystemError):
        await workflow.refine(ctx)
    calls = deps.llm.calls
    assert calls > 0
    await clean.execute("UPDATE jobs SET status='queued' WHERE id=$1", row["id"])     # 租約到期後的回收
    await drain(clean, deps, "b")
    assert deps.llm.calls == calls and (await case(http, h))["planner"] == "agent"


async def test_zombie_worker_is_fenced(clean, deps):
    async with clean.acquire() as con:
        await enqueue(con, "x", "k", {})
    w = Worker(clean, {}, deps, "a")
    old = Ctx(clean, (await w.claim(1))[0], deps)
    await clean.execute("UPDATE jobs SET status='queued'")
    await w.claim(1)                                        # 第二個 worker 接手
    with pytest.raises(LeaseLost):
        async with old.tx():
            pass


async def test_poison_job_goes_dead_then_recovers(http, clean, deps):
    h = await start(http)

    async def boom(ctx):
        raise RuntimeError("壞資料")
    w = Worker(clean, {**workflow.HANDLERS, "plan": boom}, deps, "a", workflow.on_dead)
    for _ in range(config.MAX_ATTEMPTS + 1):
        for r in await w.claim(5):
            await w._run(r)
        await clean.execute("UPDATE jobs SET run_at=now() WHERE status='queued' AND kind='plan'")
    c = await case(http, h)
    assert c["status"] == "failed"
    assert (await http.post(f"/api/cases/{c['id']}/replan", headers=h)).status_code == 200
    await drain(clean, deps)
    assert (await case(http, h))["status"] == "awaiting_choice"


async def test_trip_edited_while_waiting(http, clean, deps):
    h, c = await ready(http, clean, deps)
    before = await seats(clean)
    await clean.execute("UPDATE trips SET version=version+1")
    await pick(http, h, c)
    await drain(clean, deps)
    n = await case(http, h)
    assert n["round"] == 2 and "行程" in n["notice"] and await seats(clean) == before      # 位子有還回去


async def test_new_flight_cancelled_right_after_choosing(http, clean, deps):
    h, c = await ready(http, clean, deps)
    await pick(http, h, c)
    row = await clean.fetchrow("UPDATE jobs SET status='running', attempts=1 WHERE kind='execute' RETURNING *")
    ctx = Ctx(clean, row, deps)
    real = deps.airline.book

    async def then_cancelled(*a):
        r = await real(*a)
        async with clean.acquire() as con, con.transaction():
            await ingest(con, event_id="late", flight_id=legs(c)[0], source="airline", status="cancelled", observed_at=datetime.now(UTC))
        await drain(clean, deps, "other")                   # 扇出先跑完，掃不到這位旅客
        return r
    deps.airline.book = then_cancelled
    await workflow.execute(ctx)
    await drain(clean, deps)
    n = await case(http, h)
    assert n["id"] != c["id"] and n["flight_id"] == legs(c)[0]


async def test_expire(http, clean, deps):
    h, _ = await ready(http, clean, deps)
    await clean.execute("UPDATE jobs SET run_at=now() WHERE kind='expire'")
    await drain(clean, deps)
    assert (await case(http, h))["status"] == "expired"
