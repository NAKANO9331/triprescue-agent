"""行程助理：答案必須來自工具，查不到要明說。"""
import json
from datetime import datetime, timedelta

import httpx
import pytest

from app.agent.assistant import unsupported
from app.agent.llm import LLM, simulated
from app.live.info import Live, LiveError
from tests.conftest import drain
from tests.test_agent import Script
from tests.test_flow import event, me, start


async def ask(http, h, tid, q):
    r = await http.post(f"/api/trips/{tid}/chat", json={"text": q}, headers=h)
    assert r.status_code == 200, r.text
    ev = [json.loads(x[6:]) for x in r.text.split("\n\n") if x]
    return ev[-1], [e["name"] for e in ev if e["type"] == "tool"], ev


@pytest.mark.parametrize("q,tool,want", [
    ("飯店的訂單編號是多少？", "list_orders", "KM-204817"), ("有哪些門票", "list_orders", "PK-7730419"), ("第二天有什麼行程", "list_orders", "樂園一日票"), ("我的機票座位", "list_orders", "32A"),
    ("接下來要去哪裡", "next_up", "SKY 801"), ("我的飛機會準時嗎", "flight_status", "照常"), ("總共花了多少錢", "spending", "103,400"), ("行程有沒有問題", "check_trip", "留意"),
    ("5000 日圓是多少台幣", "convert_currency", "1,019.00 TWD"), ("後天會下雨嗎", "weather", "降雨機率 80%"), ("京都明天的天氣", "weather", "京都"), ("現在有改搭方案嗎", "rebooking_options", "沒有需要處理")])
async def test_answers_come_from_tools(http, clean, deps, q, tool, want):
    h = await start(http)
    a, tools, _ = await ask(http, h, (await me(http, h))["trip"]["id"], q)
    assert tools == [tool] and want in a["text"], a["text"]
    assert a["note"] is None                                 # 每個數字都對得到工具結果


async def test_disruption_history_and_limits(http, clean, deps):
    h = await start(http)
    await event(http, h)
    await drain(clean, deps)
    m = await me(http, h)
    tid = m["trip"]["id"]
    a, _, _ = await ask(http, h, tid, "班機取消了怎麼辦")
    assert all(o["code"] in a["text"] for o in m["case"]["options"] if not o.get("hidden")) and "請在「處理」頁確認" in a["text"]
    a, tools, _ = await ask(http, h, tid, "唱首歌")
    assert not tools and "例如" in a["text"]
    past = (await http.get(f"/api/trips/{tid}/chat", headers=h)).json()["messages"]
    assert [x["role"] for x in past] == ["user", "assistant"] * 2 and past[1]["tools"][0]["label"] == "查看改搭方案"
    await http.delete(f"/api/trips/{tid}/chat", headers=h)
    assert (await http.get(f"/api/trips/{tid}/chat", headers=h)).json()["messages"] == []


async def test_model_failure_still_answers_with_real_data(http, clean, deps):
    from app import api
    h = await start(http)
    api.app.state.llm = simulated(latency_ms=0, fail_rate=1)
    a, tools, ev = await ask(http, h, (await me(http, h))["trip"]["id"], "飯店訂單編號")
    assert "KM-204817" in a["text"] and "固定規則" in a["note"] and any(e["type"] == "restart" for e in ev)


class Talk(Script):
    """劇本用完後，說出指定的話。"""
    say: str = ""

    async def _agenerate(self, messages, *a, **k):
        r = await super()._agenerate(messages, *a, **k)
        if not r.generations[0].message.tool_calls:
            r.generations[0].message.content = self.say
        return r


async def test_flags_numbers_the_model_made_up(http, clean, deps):
    from app import api
    h = await start(http)
    tid = (await me(http, h))["trip"]["id"]
    api.app.state.llm = LLM(Talk(turns=[[("list_orders", {"kind": "hotel"})]], seen=[], say="編號是 KM-999999，16:45 可以入住"), "x")
    a, _, _ = await ask(http, h, tid, "飯店編號")
    assert "KM-999999" in a["note"] and "16:45" in a["note"]
    api.app.state.llm = LLM(Talk(turns=[[("list_orders", {"kind": "不存在"})], [("drop_table", {})]], seen=[], say="查不到"), "x")       # 亂填參數、亂叫工具都不會中斷
    a, _, _ = await ask(http, h, tid, "飯店編號")
    assert a["text"] == "查不到"


def test_unsupported_allows_rounding_only():
    src = '{"cost": 1019.0, "start": "2027-03-05 09:30", "ref": "AB-1234"}'
    assert unsupported("約 1,019 元，9:30 開始，AB-1234", src) == [] and unsupported("1,200 元", src) == ["1,200"]


async def test_live_services_say_so_when_they_fail():
    n = 0

    def h(req):
        nonlocal n
        n += 1
        return httpx.Response(500)
    live = Live(httpx.AsyncClient(transport=httpx.MockTransport(h)))
    with pytest.raises(LiveError, match="連不上"):
        await live.rate("JPY", "TWD")
    now = datetime.now().astimezone()
    with pytest.raises(LiveError, match="昨天到明天"):
        await live.flight("BR 198", "TPE", now + timedelta(days=9))
    with pytest.raises(LiveError, match="台灣的機場"):
        await live.flight("BR 197", "NRT", now)
    assert n == 1


async def test_airport_board_is_cached_and_matched_by_day():
    import asyncio

    from app.flights.sources import TPE
    now, n = datetime.now(TPE), 0
    d = now.strftime("%Y/%m/%d")

    def h(req):
        nonlocal n
        n += 1
        return httpx.Response(200, content=f"1 ,D,BR ,長榮航空,198 ,A1,{d},09:00:00,{d},10:15:00,NRT,NARITA,成田,時間更改,77W,,,,,".encode("utf-8-sig"))
    live = Live(httpx.AsyncClient(transport=httpx.MockTransport(h)))
    got = await asyncio.gather(*(live.flight("BR 198", "TPE", now) for _ in range(20)))
    assert n == 1 and got[0]["status"] == "delayed" and "T10:15" in got[0]["estimated"]
    with pytest.raises(LiveError, match="找不到 CI 100"):
        await live.flight("CI 100", "TPE", now)


def test_tool_schemas_hide_the_runtime():
    from app.agent.assistant import TOOLS
    props = {t.name: set(t.tool_call_schema.model_json_schema().get("properties", {})) for t in TOOLS}
    assert props["list_orders"] == {"kind", "day", "text"} and props["weather"] == {"day", "city"} and not any("runtime" in p for p in props.values())
    assert set(props) == {"list_orders", "next_up", "check_trip", "spending", "flight_status", "rebooking_options", "weather", "convert_currency"}             # 沒有任何能改行程或花錢的工具
