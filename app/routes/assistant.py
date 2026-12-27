"""行程助理的對話端點。以串流回報查詢過程，再給出答案。"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ..agent.assistant import ask
from ..auth import current_user, limit
from ..planning.domain import Trip

r = APIRouter(prefix="/api/trips/{tid}/chat")
HISTORY = 8                                                  # 只帶最近幾句，避免越聊越貴


async def _trip(req: Request, tid: int, user: str) -> Trip:
    doc = await req.app.state.pool.fetchval("SELECT doc FROM trips WHERE id=$1 AND user_id=$2", tid, user)
    if doc is None:
        raise HTTPException(404, "找不到這趟行程")
    return Trip.model_validate(doc)


@r.get("")
async def history(tid: int, req: Request, user: str = Depends(current_user)):
    await _trip(req, tid, user)
    rows = await req.app.state.pool.fetch("SELECT id, role, content, tools FROM chat_messages WHERE trip_id=$1 AND user_id=$2 ORDER BY id DESC LIMIT 50", tid, user)
    return {"messages": [{"id": x["id"], "role": x["role"], "text": x["content"], **(x["tools"] or {})} for x in reversed(rows)]}


class Question(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


@r.post("")
async def send(tid: int, body: Question, req: Request, user: str = Depends(current_user)):
    await limit(req, f"chat:{user}", 20, 10, "問得太快了，請稍等一下再問")
    trip, s = await _trip(req, tid, user), req.app.state
    past = await s.pool.fetch("SELECT role, content FROM chat_messages WHERE trip_id=$1 AND user_id=$2 ORDER BY id DESC LIMIT $3", tid, user, HISTORY)

    async def gen():
        async for e in ask(s.llm, s.pool, s.live, user, tid, trip, [(x["role"], x["content"]) for x in reversed(past)], body.text):
            if e["type"] == "answer":
                await s.pool.executemany("INSERT INTO chat_messages (user_id,trip_id,role,content,tools) VALUES ($1,$2,$3,$4,$5)",
                                         [(user, tid, "user", body.text, None), (user, tid, "assistant", e["text"], {"tools": e["tools"], "note": e["note"]})])
            yield f"data: {json.dumps(e, ensure_ascii=False)}\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@r.delete("")
async def clear(tid: int, req: Request, user: str = Depends(current_user)):
    await req.app.state.pool.execute("DELETE FROM chat_messages WHERE trip_id=$1 AND user_id=$2", tid, user)
    return {"ok": True}
