"""輪詢與對帳行程：推送求快，輪詢負責補上漏掉的事件。可同時開多份，只有一份會工作。"""
import asyncio
import logging
from datetime import UTC, datetime

import asyncpg
import httpx

from .. import config
from ..infra import db
from .sources import make_sources, poll_interval, reconcile

log = logging.getLogger("poller")


async def tick(pool, sources, due: dict[tuple[str, str], float], clock: float) -> None:
    now = datetime.now(UTC)
    for airport in config.POLL_AIRPORTS:
        nearest = await pool.fetchval(
            "SELECT min(dep) FROM flights f WHERE (market='live' OR market LIKE 'offer:%') AND origin=$1 AND dep > now() AND EXISTS (SELECT 1 FROM trip_flights t WHERE t.flight_id=f.id)", airport)
        if nearest is None:
            continue                                      # 沒有人在意的機場不浪費額度
        for s in sources:
            if clock < due.get((s.name, airport), 0):
                continue
            wait = poll_interval(nearest, now)
            try:
                log.info("%s %s %s", s.name, airport, await reconcile(pool, s.name, airport, await s.fetch(airport)))
            except (httpx.HTTPError, ValueError, KeyError, RuntimeError, OSError) as e:
                log.warning("%s %s 失敗：%r", s.name, airport, e)   # 一個來源掛掉不影響其他來源
                wait = min(wait, 120)
            due[(s.name, airport)] = clock + wait


async def main() -> None:
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel("WARNING")
    sources = make_sources()
    if not sources:
        log.info("沒有設定 SOURCES，輪詢停用")
        await asyncio.Event().wait()
    pool, due = await db.connect(4), {}
    while True:
        try:
            async with pool.acquire() as leader:          # 主導權綁在連線上，行程死掉會自動釋放
                if await leader.fetchval("SELECT pg_try_advisory_lock(727002)"):
                    while True:
                        await leader.fetchval("SELECT 1")
                        await tick(pool, sources, due, asyncio.get_running_loop().time())
                        await asyncio.sleep(10)
        except (TimeoutError, OSError, asyncpg.PostgresError):
            log.exception("連線中斷，重新競選")
        await asyncio.sleep(10)


if __name__ == "__main__":
    asyncio.run(main())
