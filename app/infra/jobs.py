"""以 Postgres 實作的持久化任務引擎。

保證：
- 任務至少執行一次；行程死掉後，租約到期由別人接手。
- 已完成的步驟不重做（job_steps）。
- 失去租約的舊 worker 寫不進任何東西（以 attempts 當 fencing token）。
- 業務資料與「任務完成」在同一個交易提交，所以資料庫內的效果恰好一次。
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import asyncpg

from .. import config
from . import telemetry

log = logging.getLogger("jobs")


class LeaseLost(Exception):
    pass


async def enqueue(con, kind: str, key: str, payload: dict, priority: int = 100, delay_s: float = 0,
                  trace: str | None = None) -> bool:
    r = await con.execute(
        """INSERT INTO jobs (kind, key, payload, priority, run_at, trace)
           VALUES ($1,$2,$3,$4, now() + $5 * interval '1 second', $6) ON CONFLICT (key) DO NOTHING""",
        kind, key, payload, priority, delay_s, trace or telemetry.current())
    return r.endswith("1")


class Ctx:
    def __init__(self, pool: asyncpg.Pool, row, deps: Any):
        self.pool, self.id, self.payload, self.token, self.deps = pool, row["id"], row["payload"], row["attempts"], deps
        self.priority = row["priority"]

    @asynccontextmanager
    async def tx(self, finish: bool = False):
        """受 fencing 保護的交易。finish=True 時同時把任務標成完成。"""
        async with self.pool.acquire() as con, con.transaction():
            ok = await con.fetchval(
                "SELECT 1 FROM jobs WHERE id=$1 AND attempts=$2 AND status='running' FOR UPDATE", self.id, self.token)
            if not ok:
                raise LeaseLost(self.id)
            yield con
            if finish:
                await self.finish(con)

    async def finish(self, con) -> None:
        await con.execute("UPDATE jobs SET status='done', done_at=now(), lease_until=NULL WHERE id=$1", self.id)

    async def postpone(self, seconds: float) -> None:
        """還沒輪到就放回佇列，讓出 worker 去做別的事。"""
        await self.pool.execute(
            """UPDATE jobs SET status='queued', lease_until=NULL, run_at=now() + $3 * interval '1 second'
               WHERE id=$1 AND attempts=$2 AND status='running'""", self.id, self.token, seconds)

    async def step(self, name: str, fn: Callable[[], Awaitable[Any]]) -> Any:
        """執行一次並記錄結果；重試或換 worker 時直接回傳紀錄。"""
        async with self.pool.acquire() as con:
            row = await con.fetchrow("SELECT result FROM job_steps WHERE job_id=$1 AND name=$2", self.id, name)
        if row:
            return row["result"]
        with telemetry.span(f"step {name.split(':')[0]}"):
            result = await fn()
        async with self.tx() as con:
            await con.execute("INSERT INTO job_steps (job_id,name,result,attempt) VALUES ($1,$2,$3,$4)",
                              self.id, name, result, self.token)
        return result


Handler = Callable[[Ctx], Awaitable[None]]


class Worker:
    def __init__(self, pool, handlers: dict[str, Handler], deps: Any, name: str,
                 on_dead: Callable[[Any, dict], Awaitable[None]] | None = None, role: str = "all"):
        self.agent_only = {"all": None, "core": False, "agent": True}[role]     # 分開執行，AI 再忙也不會拖慢訂位
        self.pool, self.handlers, self.deps, self.name, self.on_dead = pool, handlers, deps, name, on_dead
        self.running: dict[int, tuple[asyncio.Task, int]] = {}
        self.stop = asyncio.Event()
        self._hour = ""

    async def claim(self, n: int):
        return await self.pool.fetch(
            """UPDATE jobs SET status='running', attempts=attempts+1, worker=$2,
                      lease_until=now() + $3 * interval '1 second'
               WHERE id IN (SELECT id FROM jobs WHERE status='queued' AND run_at <= now() AND ($4::bool IS NULL OR (kind IN ('refine','summarize')) = $4)
                            ORDER BY priority, run_at LIMIT $1 FOR UPDATE SKIP LOCKED)
               RETURNING *""", n, self.name, config.LEASE_S, self.agent_only)

    async def _run(self, row) -> None:
        ctx = Ctx(self.pool, row, self.deps)
        try:
            with telemetry.span(f"job {row['kind']}", parent=row["trace"], job_id=row["id"], attempt=row["attempts"],
                                case_id=row["payload"].get("case_id", 0)):
                await self.handlers[row["kind"]](ctx)
            # 處理函式通常已在自己的交易裡完成任務；沒有的話在這裡收尾
            await self.pool.execute(
                "UPDATE jobs SET status='done', done_at=now(), lease_until=NULL WHERE id=$1 AND attempts=$2 AND status='running'",
                row["id"], row["attempts"])
        except LeaseLost:
            log.warning("job %s 租約已失效，放棄結果", row["id"])
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("job %s (%s) 失敗", row["id"], row["kind"])
            await self._fail(row, e)

    async def _fail(self, row, e: Exception) -> None:
        dead = row["attempts"] >= config.MAX_ATTEMPTS
        backoff = min(60, 2 ** row["attempts"]) * random.uniform(.5, 1)
        async with self.pool.acquire() as con, con.transaction():
            r = await con.execute(
                """UPDATE jobs SET status=$3, error=$4, lease_until=NULL, run_at=now() + $5 * interval '1 second'
                   WHERE id=$1 AND attempts=$2 AND status='running'""",
                row["id"], row["attempts"], "dead" if dead else "queued", repr(e)[:500], backoff)
            if dead and r.endswith("1") and self.on_dead:
                await self.on_dead(con, dict(row))

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(config.LEASE_S / 3)
            try:
                own = {i: tok for i, (_, tok) in self.running.items()}
                if own:
                    alive = await self.pool.fetch(
                        """UPDATE jobs j SET lease_until=now() + $3 * interval '1 second'
                           FROM unnest($1::bigint[], $2::int[]) AS o(id, tok)
                           WHERE j.id=o.id AND j.attempts=o.tok AND j.status='running' RETURNING j.id""",
                        list(own), list(own.values()), config.LEASE_S)
                    for lost in set(own) - {r["id"] for r in alive}:
                        t = self.running.get(lost)
                        if t and t[1] == own[lost]:
                            # 可能只是剛好完成；真的失去租約時寫入也會被 fencing 擋下
                            log.debug("job %s 不再持有租約", lost)
                # 每個 worker 都兼任回收者：把死掉同伴的任務放回佇列
                n = await self.pool.execute(
                    """UPDATE jobs SET status='queued', run_at=now(), lease_until=NULL
                       WHERE id IN (SELECT id FROM jobs WHERE status='running' AND lease_until < now()
                                    LIMIT 500 FOR UPDATE SKIP LOCKED)""")
                if not n.endswith(" 0"):
                    log.warning("回收逾時任務：%s", n)
                hour = time.strftime("%Y%m%d%H", time.gmtime())
                if "cleanup" in self.handlers and hour != self._hour:
                    await enqueue(self.pool, "cleanup", f"cleanup:{hour}", {}, 300)     # 同一小時只會有一份
                    self._hour = hour
            except (TimeoutError, OSError, asyncpg.PostgresError):
                log.exception("心跳失敗，稍後重試")

    async def run(self) -> None:
        hb = asyncio.create_task(self._heartbeat())
        try:
            while not self.stop.is_set():
                free = config.WORKER_CONCURRENCY - len(self.running)
                rows = []
                if free > 0:
                    try:
                        rows = await self.claim(min(free, 16))
                    except (TimeoutError, OSError, asyncpg.PostgresError):
                        log.exception("取任務失敗，稍後重試")
                        await asyncio.sleep(1)
                for row in rows:
                    t = asyncio.create_task(self._run(row))
                    self.running[row["id"]] = (t, row["attempts"])
                    t.add_done_callback(lambda _, i=row["id"], tok=row["attempts"]: self._forget(i, tok))
                if not rows:
                    await asyncio.sleep(random.uniform(.05, .15))
            if self.running:       # 優雅關閉：做完手上的再走
                await asyncio.wait([t for t, _ in self.running.values()], timeout=config.LEASE_S)
        finally:
            hb.cancel()

    def _forget(self, i: int, tok: int) -> None:
        if i in self.running and self.running[i][1] == tok:
            del self.running[i]
