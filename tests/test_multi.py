"""同一趟行程有多個案件、沒有方案時的自動重查。"""
import asyncio

from app import config
from tests.conftest import drain
from tests.test_flow import case, event, me, pick, ready, start


async def both(http, clean, deps):
    h = await start(http)
    await event(http, h, booking_id="f2")
    await drain(clean, deps)
    m = await me(http, h)
    assert [c["code"] for c in m["open_cases"]] == ["SKY 801", "SKY 822"] and m["case"]["id"] == m["open_cases"][0]["id"]   # 先飛的先處理
    a, b = [(await http.get(f"/api/cases/{c['id']}", headers=h)).json() for c in m["open_cases"]]
    return h, a, b


async def orders(pool):
    return [r["status"] for r in await pool.fetch("SELECT status FROM airline_orders WHERE key LIKE 'case:%' AND party>0")]


async def test_choosing_both_never_books_then_cancels(http, clean, deps):
    """以前：第二張票訂成功後立刻被取消。"""
    h, a, b = await both(http, clean, deps)
    assert (await pick(http, h, a)).json()["status"] == "executing"
    assert (await pick(http, h, b)).status_code == 409                  # 第一筆還在訂，第二筆要等
    await drain(clean, deps)
    m = await me(http, h)
    assert len(m["open_cases"]) == 1 and m["case"]["id"] == b["id"] and m["case"]["round"] == 2 and "另一班" in m["case"]["notice"]
    assert (await pick(http, h, m["case"])).json()["status"] == "executing"
    await drain(clean, deps)
    m = await me(http, h)
    assert m["open_cases"] == [] and m["trip"]["version"] == 3 and await orders(clean) == ["confirmed", "confirmed"]


async def test_simultaneous_choices(http, clean, deps):
    h, a, b = await both(http, clean, deps)
    rs = await asyncio.gather(pick(http, h, a), pick(http, h, b))
    assert sorted(r.status_code for r in rs) == [200, 409]
    await drain(clean, deps)
    assert await orders(clean) == ["confirmed"]


async def test_trip_changed_before_booking_sends_nothing(http, clean, deps):
    h, c = await ready(http, clean, deps)
    await pick(http, h, c)
    await clean.execute("UPDATE trips SET version=version+1")            # 選完之後、訂位之前行程變了
    await drain(clean, deps)
    assert await orders(clean) == [] and (await case(http, h))["round"] == 2


async def test_sibling_finishes_while_planning(http, clean, deps):
    """第二個案件規劃到一半，第一個案件改好了行程：不可以發布用舊行程算的方案。"""
    h, c = await ready(http, clean, deps)
    await event(http, h, booking_id="f2")
    from app import workflow
    orig, hit = workflow.candidates, []

    async def during(*a, **k):
        out = await orig(*a, **k)
        if not hit:
            hit.append(1)
            await clean.execute("UPDATE trips SET version=version+1")
        return out
    workflow.candidates = during
    try:
        await drain(clean, deps)
    finally:
        workflow.candidates = orig
    r = await clean.fetchrow("SELECT c.status, c.round, c.trip_version, t.version FROM cases c JOIN trips t ON t.id=c.trip_id ORDER BY c.id DESC LIMIT 1")
    assert (r["status"], r["round"]) == ("awaiting_choice", 2) and r["trip_version"] == r["version"]


async def test_no_option_is_rechecked_until_seats_appear(http, clean, deps):
    h = {"Authorization": "Bearer " + (await http.post("/api/demo/start", json={})).json()["token"]}
    await http.post("/api/demo/inject", json={"what": "sellout_all"}, headers=h)
    await event(http, h)
    await drain(clean, deps)
    assert (await case(http, h))["status"] == "no_option"
    calls = deps.llm.calls
    for n in (1, 2):                                                     # 還是沒位子：排下一次，間隔拉長，不呼叫 LLM
        await clean.execute("UPDATE jobs SET run_at=now() WHERE kind='recheck' AND status='queued'")
        await drain(clean, deps)
        d = await clean.fetchval("SELECT extract(epoch FROM run_at-now())::int FROM jobs WHERE kind='recheck' AND status='queued'")
        assert abs(d - config.RECHECK_S * 2 ** n) < 5
    assert deps.llm.calls == calls
    await http.post("/api/demo/inject", json={"what": "seats"}, headers=h)
    await drain(clean, deps)
    c = await case(http, h)
    assert c["status"] == "awaiting_choice" and "新的替代方案" in c["notice"]
