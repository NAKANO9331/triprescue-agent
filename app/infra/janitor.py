"""定期清理。每小時一次，任一 worker 執行；分批刪除，不會長時間鎖表。"""
from __future__ import annotations

import logging

from .. import config
from .jobs import Ctx

log = logging.getLogger("janitor")
BATCH = 1000

OLD = {
    "jobs": ("status='done' AND done_at < now() - $1 * interval '1 day'", "KEEP_JOBS_D"),
    "flight_events": ("received_at < now() - $1 * interval '1 day'", "KEEP_EVENTS_D"),
    "audit": ("at < now() - $1 * interval '1 day'", "KEEP_EVENTS_D"),
    "notifications": ("created_at < now() - $1 * interval '1 day'", "KEEP_EVENTS_D"),
    "chat_messages": ("created_at < now() - $1 * interval '1 day'", "KEEP_EVENTS_D"),
    "chat_summaries": ("updated_at < now() - $1 * interval '1 day'", "KEEP_EVENTS_D"),
    "verifications": ("expires_at < now() - $1 * interval '1 day'", None),
}


async def cleanup(ctx: Ctx) -> None:
    total = {}
    for table, (where, days) in OLD.items():
        while True:
            r = await ctx.pool.execute(f"DELETE FROM {table} WHERE ctid = ANY(ARRAY(SELECT ctid FROM {table} WHERE {where} LIMIT {BATCH}))",
                                       getattr(config, days) if days else 1)
            n = int(r.split()[-1])
            total[table] = total.get(table, 0) + n
            if n < BATCH:
                break
    # 展示資料：整個市場一起刪，不留下孤兒
    markets = [r["id"] for r in await ctx.pool.fetch(
        "SELECT id FROM markets WHERE created_at < now() - $1 * interval '1 hour' LIMIT 5000", config.KEEP_DEMO_H)]
    for i in range(0, len(markets), 100):
        await drop_markets(ctx.pool, markets[i:i + 100])
    total["展示行程"] = len(markets)
    log.info("清理完成：%s", {k: v for k, v in total.items() if v})


async def drop_markets(pool, ids: list[str]) -> None:
    async with pool.acquire() as con, con.transaction():
        trips = [r["id"] for r in await con.fetch(
            """SELECT id FROM trips WHERE user_id = ANY($1) UNION
               SELECT tf.trip_id FROM trip_flights tf JOIN flights f ON f.id=tf.flight_id WHERE f.market = ANY($1)""", ids)]
        await con.execute("DELETE FROM notifications WHERE user_id = ANY($1)", ids)
        await con.execute("DELETE FROM chat_messages WHERE user_id = ANY($1)", ids)
        await con.execute("DELETE FROM chat_summaries WHERE user_id = ANY($1)", ids)
        await con.execute("DELETE FROM memories WHERE user_id = ANY($1)", ids)
        await con.execute("DELETE FROM contacts WHERE user_id = ANY($1)", ids)
        await con.execute("DELETE FROM accounts WHERE user_id = ANY($1)", ids)
        await con.execute("DELETE FROM cases WHERE trip_id = ANY($1)", trips)
        await con.execute("DELETE FROM trips WHERE id = ANY($1)", trips)
        await con.execute("DELETE FROM airline_orders o USING flights f WHERE o.flight_id=f.id AND f.market = ANY($1)", ids)
        await con.execute("DELETE FROM flight_events e USING flights f WHERE e.flight_id=f.id AND f.market = ANY($1)", ids)
        await con.execute("DELETE FROM flights WHERE market = ANY($1)", ids)
        await con.execute("DELETE FROM markets WHERE id = ANY($1)", ids)
