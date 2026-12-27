"""MCP server：讓支援 MCP 的 AI 助理查詢行程與改搭方案。

只有唯讀工具。改票要花錢，必須由使用者本人在網頁上確認，所以這裡只給確認頁的連結。
每個請求都要帶唯讀權杖；它和網頁登入權杖分開簽章，外流也不能拿來訂位。
"""
from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.responses import JSONResponse

from .. import auth, config
from ..planning.domain import Trip
from . import facts

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


def _token(headers) -> str:
    return (headers or {}).get("authorization", "").removeprefix("Bearer ")


def build(state) -> MCPServer:
    """state 是 FastAPI 的 app.state，在服務啟動後才會有連線池。"""
    from ..routes.common import OPEN, case_view
    m = MCPServer("triprescue", instructions="查詢使用者的行程、航班異動與改搭方案。只能查詢，不能訂票；要改票時，請把 confirm_url 交給使用者自己確認。", log_level="WARNING")
    who = lambda ctx: auth.subject(_token(ctx.headers))

    async def _latest(ctx) -> Trip | None:
        doc = await state.pool.fetchval("SELECT doc FROM trips WHERE user_id=$1 ORDER BY id DESC LIMIT 1", who(ctx))
        return doc and Trip.model_validate(doc)

    @m.tool(annotations=READ)
    async def get_trip(ctx: Context) -> dict[str, Any]:
        """取得使用者最新一趟行程的所有訂單：機票、火車、巴士、住宿、門票、餐廳，含訂單編號與花費。"""
        t = await _latest(ctx)
        return {"trip": t and {"title": t.title, "party": t.party, "orders": facts.orders(t)["orders"], **facts.spending(t)}}

    @m.tool(annotations=READ)
    async def check_trip(ctx: Context) -> dict[str, Any]:
        """檢查最新一趟行程的問題：時間重疊、銜接太趕、缺住宿、免費取消快到期。"""
        t = await _latest(ctx)
        return facts.checks(t) if t else {"problems": []}

    @m.tool(annotations=READ)
    async def list_disruptions(ctx: Context) -> dict[str, Any]:
        """列出還沒處理完的航班異動。"""
        rows = await state.pool.fetch(
            """SELECT c.id, c.status, f.code, f.origin, f.dest, f.status AS flight_status FROM cases c JOIN flights f ON f.id=c.flight_id
               WHERE c.user_id=$1 AND c.status=ANY($2) ORDER BY f.dep""", who(ctx), list(OPEN))
        return {"disruptions": [dict(r) for r in rows]}

    @m.tool(annotations=READ)
    async def get_options(case_id: int, ctx: Context) -> dict[str, Any]:
        """取得某個異動的改搭方案：抵達時間、多付金額、會放棄什麼，以及讓使用者確認的連結。"""
        try:
            c = await case_view(state.pool, case_id, who(ctx))
        except HTTPException as e:
            raise ToolError(e.detail) from None
        return {"status": c["status"], "confirm_url": f"{config.PUBLIC_URL}/#case={case_id}", "options": [
            {"flight": o["code"], "depart": o["dep"], "arrive": o["arr"], "why": o["reason"], "extra_cost_twd": o["plan"]["extra_cost"],
             "forfeited_twd": o["plan"]["lost_value"], "warnings": o["plan"]["warnings"],
             "changes": [{"title": x["title"], "action": x["action"], "new_start": x["new_start"]} for x in o["plan"]["changes"]]}
            for o in c["options"] or [] if not o.get("hidden")]}
    return m


def asgi(state):
    host = config.PUBLIC_URL.split("://", 1)[-1].split("/")[0]                # 只接受自己的網域，防止 DNS rebinding
    return build(state).streamable_http_app(
        streamable_http_path="/", stateless_http=True, json_response=True,    # 無狀態，才能放在多個 API 行程後面
        transport_security=TransportSecuritySettings(allowed_hosts=[host, "127.0.0.1:*", "localhost:*"], allowed_origins=[config.PUBLIC_URL]))


class Gate:
    """進入 MCP 前先驗證權杖，沒有權杖連工具清單都看不到。"""

    def __init__(self, app, state):
        self.app, self.state = app, state

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            token = _token({k.decode().lower(): v.decode("latin-1") for k, v in scope["headers"]})
            if await auth.verify(self.state.pool, token, "mcp") is None:
                await JSONResponse({"error": "invalid_token"}, 401, {"WWW-Authenticate": "Bearer"})(scope, receive, send)
                return
        await self.app(scope, receive, send)

