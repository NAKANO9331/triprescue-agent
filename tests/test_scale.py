"""高併發：AI 額度不夠時仍要立刻有方案，而且花掉的額度不能白費。"""
import asyncio
from datetime import UTC, datetime

from app import auth, config
from app.flights.status import ingest
from app.infra import store
from app.planning.scenario import base_day, demo_trip, network
from tests.conftest import drain
from tests.test_flow import case, event, me, pick, ready


async def crowd(clean, n):
    net = network(base_day(), "C", seats=900)
    async with clean.acquire() as con, con.transaction():
        await store.insert_flights(con, net["out"] + net["back"], "C")
        for i in range(n):
            await store.insert_trip(con, f"c{i}", demo_trip(net))
        await ingest(con, event_id="c", flight_id="C-801", source="airline", status="cancelled", observed_at=datetime.now(UTC))


async def test_everyone_gets_options_while_ai_queues(http, clean, deps, monkeypatch):
    """100 人、每分鐘只有 30 次額度：全部立刻有方案；拿到名額的案件一定做完。"""
    monkeypatch.setattr(config, "LLM_RPM", 30)
    await crowd(clean, 100)
    await drain(clean, deps)
    assert await clean.fetchval("SELECT count(*) FROM cases WHERE status='awaiting_choice'") == 100
    done = await clean.fetchval("SELECT count(*) FROM cases WHERE planner='agent'")
    assert 1 <= done <= 3 and deps.llm.calls == done * 3                 # 沒有做到一半的案件
    waits = [r["s"] for r in await clean.fetch("SELECT extract(epoch FROM run_at-now())::float s FROM jobs WHERE kind='refine' AND status='queued' ORDER BY 1")]
    assert len(waits) >= 90 and all(b - a > 5 for a, b in zip(waits, waits[1:]))      # 錯開排隊，不會同時醒來搶
    assert await clean.fetchval("SELECT count(*) FROM jobs WHERE status='running'") == 0       # 排隊不佔 worker


async def test_gives_up_when_queue_is_too_long(http, clean, deps, monkeypatch):
    """排隊時間超過上限就不等 AI：安靜地留用規則引擎的方案，不算失敗。"""
    monkeypatch.setattr(config, "LLM_RPM", 30)
    monkeypatch.setattr(config, "REFINE_MAX_WAIT_S", 30)
    await crowd(clean, 20)
    await drain(clean, deps)
    assert await clean.fetchval("SELECT count(*) FROM jobs WHERE status='dead' OR attempts>1") == 0
    assert await clean.fetchval("SELECT count(*) FROM jobs WHERE kind='refine' AND status='queued'") <= 5
    assert await clean.fetchval("SELECT count(*) FROM cases WHERE planner='rules' AND refined_at IS NOT NULL") >= 12


async def test_no_ai_cost_after_user_has_chosen(http, clean, deps, monkeypatch):
    monkeypatch.setattr(config, "LLM_RPM", 3)
    await crowd(clean, 3)
    await drain(clean, deps)
    calls = deps.llm.calls
    for r in await clean.fetch("SELECT id, user_id, options FROM cases WHERE planner='rules'"):
        h = {"Authorization": "Bearer " + auth.make_token(r["user_id"])}
        assert (await http.post(f"/api/cases/{r['id']}/choose", json={"option_id": r["options"][0]["id"]}, headers=h)).status_code == 200
    await clean.execute("UPDATE jobs SET run_at=now() WHERE kind='refine'")
    await clean.execute("UPDATE job_steps SET result='0' WHERE name='slot'")           # 輪到它們了
    await drain(clean, deps)
    assert deps.llm.calls == calls and await clean.fetchval("SELECT count(*) FROM cases WHERE status='done'") >= 2


async def test_only_with_note(http, clean, deps, monkeypatch):
    monkeypatch.setattr(config, "REFINE_WHEN", "note")
    for note, planner in (("", "rules"), ("同行有長輩", "agent")):
        h = {"Authorization": "Bearer " + (await http.post("/api/demo/start", json={"note": note})).json()["token"]}
        await event(http, h)
        await drain(clean, deps)
        assert (await case(http, h))["planner"] == planner


async def test_option_seen_before_reordering_can_still_be_chosen(http, clean, deps):
    h, c = await ready(http, clean, deps)
    keep = c["options"][1]
    others = [o for o in c["options"] if o["id"] != keep["id"]] + [keep | {"hidden": True}]
    await clean.execute("UPDATE cases SET options=$1", others)
    r = await http.post(f"/api/cases/{c['id']}/choose", json={"option_id": keep["id"]}, headers=h)
    assert r.json()["status"] == "executing"
    await drain(clean, deps)
    assert (await case(http, h))["status"] == "done"


async def unknown(http, clean, deps):
    from app.flights.airline import SimAirline
    h, c = await ready(http, clean, deps)
    good = deps.airline
    deps.airline = SimAirline(clean, idempotent=False, lost_request=0, lost_response=1)
    await pick(http, h, c)
    await drain(clean, deps)
    deps.airline = good
    assert (await case(http, h))["status"] == "needs_review"
    return h, c


async def test_traveller_settles_unknown_booking(http, clean, deps):
    h, c = await unknown(http, clean, deps)
    await event(http, h, booking_id="f2")                                # 釐清之前，不能再訂同一行程的其他票
    await drain(clean, deps)
    other = next(x for x in (await me(http, h))["open_cases"] if x["id"] != c["id"])
    o = (await http.get(f"/api/cases/{other['id']}", headers=h)).json()
    r = await pick(http, h, o)
    assert r.status_code == 409 and "先向航空公司確認" in r.json()["detail"]
    n = await clean.fetchval("SELECT count(*) FROM airline_orders")
    stranger = {"Authorization": "Bearer " + auth.make_token("x")}
    assert (await http.post(f"/api/cases/{c['id']}/settle", json={"booked": True}, headers=stranger)).status_code == 404
    assert (await http.post(f"/api/cases/{c['id']}/settle", json={"booked": True}, headers=h)).status_code == 200
    await drain(clean, deps)
    m = await me(http, h)
    assert m["trip"]["version"] == 2 and (await http.get(f"/api/cases/{c['id']}", headers=h)).json()["status"] == "done"
    assert await clean.fetchval("SELECT count(*) FROM airline_orders WHERE key LIKE 'case:%'") == n        # 沒有再送訂位
    assert (await http.post(f"/api/cases/{c['id']}/settle", json={"booked": True}, headers=h)).status_code == 409


async def test_traveller_says_not_booked(http, clean, deps):
    h, c = await unknown(http, clean, deps)
    await http.post(f"/api/cases/{c['id']}/settle", json={"booked": False}, headers=h)
    await drain(clean, deps)
    n = await case(http, h)
    assert n["status"] == "awaiting_choice" and "沒有成立" in n["notice"]


async def test_missed_push_is_recovered_with_one_query(http, clean, deps):
    """推送全部遺失時，靠整批比對補上；查詢次數和連線數無關。"""
    await crowd(clean, 20)
    await drain(clean, deps)
    ids = [r["id"] for r in await clean.fetch("SELECT id FROM cases ORDER BY id")]
    qs = {i: deps.bus.subscribe(i) for i in ids}
    n = 0

    class Counting:
        async def fetch(self, *a):
            nonlocal n
            n += 1
            return await clean.fetch(*a)
    t = asyncio.create_task(deps.bus.watch(Counting(), .1))
    await asyncio.sleep(.35)
    await clean.execute("UPDATE cases SET notice='x' WHERE id=$1", ids[7])
    await asyncio.wait_for(qs[ids[7]].get(), 2)
    t.cancel()
    assert n <= 6 and all(q.empty() for i, q in qs.items() if i != ids[7])


async def test_agent_work_is_isolated_from_booking(http, clean, deps):
    """AI 任務由專屬 worker 執行，core worker 不會領到，所以 AI 再忙也不拖慢訂位。"""
    from app.infra.jobs import Worker
    from app.workflow import HANDLERS
    await crowd(clean, 5)
    core, ai = (Worker(clean, HANDLERS, deps, r, role=r) for r in ("core", "agent"))
    while rows := await core.claim(10):
        assert all(r["kind"] != "refine" for r in rows)
        for r in rows:
            await core._run(r)
    assert await clean.fetchval("SELECT count(*) FROM cases WHERE status='awaiting_choice' AND planner='rules'") == 5
    rows = await ai.claim(20)
    assert len(rows) == 5 and {r["kind"] for r in rows} == {"refine"}
