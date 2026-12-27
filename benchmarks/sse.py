"""大量即時連線：量測閒置時的資料庫負擔、API 的 CPU 與記憶體，以及更新送達時間。

用法：python -m benchmarks.sse 1000（需要 Linux，會自己啟動 API）
"""
import asyncio
import subprocess
import sys
import time

from app import auth
from app.infra import db, store
from app.infra.bus import Bus
from app.planning.scenario import base_day, demo_trip, network

PORT, IDLE_S = 8124, 20


async def main(n: int) -> None:
    pool, run = await db.connect(), f"sse{time.time_ns()}"
    net = network(base_day(), run)
    async with pool.acquire() as con, con.transaction():
        await con.execute("INSERT INTO markets (id) VALUES ($1)", run)
        await store.insert_flights(con, net["out"][:1], run)
        trip = await store.insert_trip(con, run, demo_trip(net))
        cid = await con.fetchval("INSERT INTO cases (trip_id, user_id, flight_id, rev, status) VALUES ($1,$2,$3,1,'planning') RETURNING id",
                                 trip, run, net["out"][0].id)
    web = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.api:app", "--port", str(PORT), "--log-level", "error"])
    try:
        await asyncio.sleep(3)
        token, ready, got = auth.make_token(run), 0, []

        async def listen():
            nonlocal ready
            r, w = await asyncio.open_connection("127.0.0.1", PORT)
            w.write(f"GET /api/cases/{cid}/stream HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {token}\r\n\r\n".encode())
            await w.drain()
            await r.readuntil(b"data: ")
            ready += 1
            while b'"no_option"' not in await r.readuntil(b"\n\n"):
                pass
            got.append(time.monotonic())

        t0 = time.monotonic()
        tasks = [asyncio.create_task(listen()) for _ in range(n)]
        while ready < n and time.monotonic() - t0 < 60:
            await asyncio.sleep(.1)
        print(f"{ready} 條連線建立完成：{time.monotonic() - t0:.1f} 秒")

        tx = lambda: pool.fetchval("SELECT xact_commit FROM pg_stat_database WHERE datname=current_database()")
        cpu = lambda: sum(map(int, open(f"/proc/{web.pid}/stat").read().split()[13:15]))        # 單位是 1/100 秒
        await asyncio.sleep(15)                              # 等建立連線時的查詢全部寫進統計
        a, c = await tx(), cpu()
        await asyncio.sleep(IDLE_S)
        rss = int(open(f"/proc/{web.pid}/statm").read().split()[1]) * 4 // 1024
        print(f"閒置：每秒 {(await tx() - a) / IDLE_S:.1f} 次交易，API CPU {(cpu() - c) / IDLE_S:.0f}%，記憶體 {rss} MB")

        await pool.execute("UPDATE cases SET status='no_option' WHERE id=$1", cid)
        t1 = time.monotonic()
        await Bus().publish(cid, "no_option")
        await asyncio.wait(tasks, timeout=30)
        g = sorted(x - t1 for x in got)
        print(f"推送：{len(g)} 條收到，P50 {g[len(g) // 2]:.2f} 秒，P99 {g[int(len(g) * .99)]:.2f} 秒")
    finally:
        web.kill()


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 1000))
