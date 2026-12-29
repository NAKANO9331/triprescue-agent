"""行程助理的對話端點。以串流回報查詢過程，再給出答案。"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ..agent import memory
from ..agent.assistant import ask
from ..auth import current_user, limit
from ..planning.domain import Trip

r = APIRouter(prefix="/api/trips/{tid}")


async def _trip(req: Request, tid: int, user: str) -> Trip:
    doc = await req.app.state.pool.fetchval("SELECT doc FROM trips WHERE id=$1 AND user_id=$2", tid, user)
    if doc is None:
        raise HTTPException(404, "找不到這趟行程")
    return Trip.model_validate(doc)


@r.get("/chat")
async def history(tid: int, req: Request, user: str = Depends(current_user)):
    await _trip(req, tid, user)
    rows = await req.app.state.pool.fetch("SELECT id, role, content, tools FROM chat_messages WHERE trip_id=$1 AND user_id=$2 ORDER BY id DESC LIMIT 50", tid, user)
    return {"messages": [{"id": x["id"], "role": x["role"], "text": x["content"], **(x["tools"] or {})} for x in reversed(rows)]}


class Question(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


@r.post("/chat")
async def send(tid: int, body: Question, req: Request, user: str = Depends(current_user)):
    await limit(req, f"chat:{user}", 20, 10, "問得太快了，請稍等一下再問")
    trip, s = await _trip(req, tid, user), req.app.state
    (summary, past), known = await memory.load(s.pool, user, tid), await memory.recall(s.pool, user, tid)

    async def gen():
        async for e in ask(s.llm, s.pool, s.live, user, tid, trip, past, body.text, known, summary):
            if e["type"] == "answer":
                async with s.pool.acquire() as con, con.transaction():
                    await con.executemany("INSERT INTO chat_messages (user_id,trip_id,role,content,tools) VALUES ($1,$2,$3,$4,$5)",
                                          [(user, tid, "user", body.text, None), (user, tid, "assistant", e["text"], {"tools": e["tools"], "note": e["note"]})])
                    await memory.schedule(con, user, tid)
            yield f"data: {json.dumps(e, ensure_ascii=False)}\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@r.delete("/chat")
async def clear(tid: int, req: Request, user: str = Depends(current_user)):
    """清除對話與摘要。記下的習慣另外刪除，因為其他行程也用得到。"""
    async with req.app.state.pool.acquire() as con, con.transaction():
        await memory.clear(con, user, tid)
    return {"ok": True}


@r.get("/memories")
async def memories(tid: int, req: Request, user: str = Depends(current_user)):
    await _trip(req, tid, user)
    return {"memories": await memory.recall(req.app.state.pool, user, tid)}


@r.delete("/memories/{mid}")
async def drop_memory(tid: int, mid: int, req: Request, user: str = Depends(current_user)):
    await req.app.state.pool.execute("DELETE FROM memories WHERE id=$1 AND user_id=$2", mid, user)
    return {"ok": True}
