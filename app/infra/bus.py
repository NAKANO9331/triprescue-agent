"""Redis：全域 LLM 限流與即時事件。Redis 掛掉時系統變慢，但不會出錯。"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict

import redis.asyncio as aioredis
from redis.exceptions import RedisError

from .. import config

log = logging.getLogger("bus")

# 預約式令牌桶（GCRA）：一次往返就取得「該等多久」，不必反覆輪詢
_GCRA = """
local t = redis.call('TIME'); local now = t[1]*1000 + t[2]/1000
local gap, burst = tonumber(ARGV[1]), tonumber(ARGV[2])
local tat = math.max(tonumber(redis.call('GET', KEYS[1]) or now), now)
local wait = tat - burst*gap - now
if wait > tonumber(ARGV[3]) then return -1 end
redis.call('SET', KEYS[1], tat + gap, 'PX', math.ceil(tat + gap - now) + 1000)
return math.max(0, math.ceil(wait))
"""


class RateLimited(Exception):
    pass


class Bus:
    def __init__(self, url: str = config.REDIS_URL):
        self.r = aioredis.from_url(url, decode_responses=True, socket_timeout=5, socket_connect_timeout=2)
        self._gcra = self.r.register_script(_GCRA)
        self._local: dict[str, float] = {}
        self._subs: dict[str, set[asyncio.Queue]] = defaultdict(set)

    async def throttle(self, name: str, rpm: int, max_wait_ms: int = 60000) -> None:
        wait = await self._reserve(name, 60000 / rpm, max(1, rpm // 60), max_wait_ms, penalty=4)
        if wait:
            await asyncio.sleep(wait / 1000)

    async def limit(self, name: str, per_min: float, burst: int) -> None:
        """不排隊的限流：超過就拋 RateLimited。"""
        await self._reserve(name, 60000 / per_min, burst - 1, 0, penalty=1)

    async def reserve(self, name: str, per_min: float, burst: int, max_wait_s: float) -> float:
        """預約一個名額，回傳還要等幾秒。呼叫端應該把任務延後，而不是佔著 worker 等。"""
        return await self._reserve(name, 60000 / per_min, burst - 1, int(max_wait_s * 1000), penalty=4) / 1000

    async def _reserve(self, name: str, gap: float, burst: int, max_wait_ms: int, penalty: float) -> int:
        try:
            wait = int(await self._gcra(keys=[f"rl:{name}"], args=[gap, burst, max_wait_ms]))
        except (RedisError, OSError):
            # 降級：改用本機限流。LLM 額度是全體共用，所以速度壓到四分之一，避免多個 worker 加總後超標
            now, step = time.monotonic() * 1000, gap * penalty
            tat = max(self._local.get(name, now), now)
            w = tat - burst * gap - now
            wait = -1 if w > max_wait_ms else max(0, int(w))
            if wait >= 0:
                self._local[name] = tat + step
                if len(self._local) > 10000:                   # 不讓大量不同來源把記憶體吃光
                    self._local = {k: v for k, v in self._local.items() if v > now}
        if wait < 0:
            raise RateLimited(name)
        return wait

    async def publish(self, case_id: int, status: str) -> None:
        try:
            await self.r.publish("cases", json.dumps({"id": case_id, "status": status}))
        except (RedisError, OSError):
            log.warning("事件推送失敗；前端會靠定期重查補上")

    async def pump(self) -> None:
        """每個 API 行程只開一條 Redis 訂閱，再分送給本機的 SSE 連線。"""
        while True:
            try:
                async with aioredis.from_url(config.REDIS_URL, decode_responses=True).pubsub() as ps:
                    await ps.subscribe("cases")
                    async for m in ps.listen():
                        if m["type"] == "message":
                            self._wake(str(json.loads(m["data"])["id"]))
            except (RedisError, OSError):
                await asyncio.sleep(1)

    def subscribe(self, case_id: int) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=1)     # 只需要「有變動」，慢客戶端不會堆積
        self._subs[str(case_id)].add(q)
        return q

    def unsubscribe(self, case_id: int, q: asyncio.Queue) -> None:
        s = self._subs.get(str(case_id))
        if s:
            s.discard(q)
            if not s:
                self._subs.pop(str(case_id), None)

    async def watch(self, pool, every_s: float = 10) -> None:
        """補救漏掉的推送：整個行程每 10 秒只查一次，問「這些案件哪些變了」。

        所以資料庫負擔和連線數無關。xmin 是 Postgres 每次更新該列都會改變的版本號。
        """
        seen: dict[int, str] = {}
        while True:
            await asyncio.sleep(every_s)
            ids = [int(k) for k in self._subs]
            if not ids:
                seen.clear()
                continue
            try:
                now = {r["id"]: r["v"] for r in await pool.fetch("SELECT id, xmin::text v FROM cases WHERE id=ANY($1)", ids)}
            except Exception:                            # 資料庫短暫中斷時，下一輪再補
                log.warning("變動檢查失敗，稍後重試")
                continue
            for i in ids:
                if i in seen and seen[i] != now.get(i):
                    self._wake(str(i))
            seen = now

    def _wake(self, key: str) -> None:
        for q in list(self._subs.get(key, ())):
            if not q.full():
                q.put_nowait(1)
