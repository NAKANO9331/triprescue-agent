"""連線池與資料庫遷移。

遷移檔依編號執行、每個只跑一次，並記下內容雜湊；已經套用的檔案被改過就拒絕啟動。
"""
import hashlib
import json
from pathlib import Path

import asyncpg

from .. import config

MIGRATIONS = Path(__file__).parent / "migrations"


async def _init(con: asyncpg.Connection) -> None:
    await con.set_type_codec("jsonb", encoder=lambda v: json.dumps(v, ensure_ascii=False, default=str),
                             decoder=json.loads, schema="pg_catalog")


async def migrate(con: asyncpg.Connection) -> list[str]:
    ran = []
    async with con.transaction():                            # 全部成功才生效
        await con.execute("SELECT pg_advisory_xact_lock(727001)")   # 多個行程同時啟動時只跑一次
        await con.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, sha text NOT NULL, at timestamptz NOT NULL DEFAULT now())")
        done = {r["name"]: r["sha"] for r in await con.fetch("SELECT * FROM schema_migrations")}
        for f in sorted(MIGRATIONS.glob("*.sql")):
            sql = f.read_text(encoding="utf-8")
            sha = hashlib.sha256(sql.encode()).hexdigest()
            if f.name in done:
                if done[f.name] != sha:
                    raise RuntimeError(f"{f.name} 已經套用過，不能再修改；請新增一個遷移檔")
                continue
            await con.execute(sql)
            await con.execute("INSERT INTO schema_migrations (name, sha) VALUES ($1,$2)", f.name, sha)
            ran.append(f.name)
    return ran


async def connect(max_size: int = 10) -> asyncpg.Pool:
    pool = await asyncpg.create_pool(config.DATABASE_URL, min_size=2, max_size=max_size, init=_init, command_timeout=30)
    async with pool.acquire() as con:
        await migrate(con)
    return pool
