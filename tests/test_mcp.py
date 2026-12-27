"""MCP：用官方用戶端走完整的 HTTP 流程。"""
from contextlib import asynccontextmanager

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from app import api, auth
from app.agent import mcp_server
from tests.test_flow import ready


@pytest.fixture
def connect(http):
    @asynccontextmanager
    async def _connect(token):
        inner = mcp_server.asgi(api.app.state)
        gate = httpx2.ASGITransport(mcp_server.Gate(inner, api.app.state))
        async with inner.router.lifespan_context(inner), httpx2.AsyncClient(transport=gate, headers={"Authorization": f"Bearer {token}"}) as c:
            async with Client(streamable_http_client("http://localhost:8000/", http_client=c)) as m:
                yield m
    return _connect


async def test_assistant_can_read_but_not_book(http, clean, deps, connect):
    h, c = await ready(http, clean, deps)
    t = (await http.post("/api/mcp-token", headers=h)).json()
    async with connect(t["token"]) as m:
        tools = (await m.list_tools()).tools
        assert {x.name for x in tools} == {"get_trip", "check_trip", "list_disruptions", "get_options"} and all(x.annotations.read_only_hint for x in tools)
        assert len((await m.call_tool("get_trip", {})).structured_content["trip"]["orders"]) > 5
        d = (await m.call_tool("list_disruptions", {})).structured_content["disruptions"]
        assert [x["id"] for x in d] == [c["id"]]
        o = (await m.call_tool("get_options", {"case_id": c["id"]})).structured_content
        assert [x["flight"] for x in o["options"]] == [x["code"] for x in c["options"]] and o["confirm_url"].endswith(f"#case={c['id']}")
    # 唯讀權杖不能拿來呼叫網頁的 API，也就不能訂位
    r = await http.post(f"/api/cases/{c['id']}/choose", json={"option_id": c["options"][0]["id"]}, headers={"Authorization": f"Bearer {t['token']}"})
    assert r.status_code == 401


async def test_other_people_and_bad_tokens(http, clean, deps, connect):
    h, c = await ready(http, clean, deps)
    login = h["Authorization"].removeprefix("Bearer ")
    for bad in ("", "x", login, auth.make_token("u", -1, kind="mcp")):
        assert (await http.post("/mcp/", json={}, headers={"Authorization": f"Bearer {bad}"})).status_code == 401
    async with connect(auth.make_token("stranger", kind="mcp")) as m:
        assert (await m.call_tool("get_options", {"case_id": c["id"]})).is_error
        assert (await m.call_tool("get_trip", {})).structured_content == {"trip": None}
    await http.post("/api/logout-everywhere", headers=h)                     # 撤銷後 MCP 權杖一併失效
    old = auth.make_token(auth.subject(login), kind="mcp", now=1)
    assert (await http.post("/mcp/", json={}, headers={"Authorization": f"Bearer {old}"})).status_code == 401
