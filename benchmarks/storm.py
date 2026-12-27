"""端到端風暴測試：一班機取消，N 位旅客同時需要重排，接著同時搶位。

會自己啟動 API 與 worker 行程；--kill 會在規劃途中對一個 worker 送 SIGKILL。
用法：python -m benchmarks.storm --trips 1000 --workers 2 --kill
"""
import argparse
import asyncio
import json
import os
import random
import signal
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime

import httpx

from app import auth
from app.infra import db, store
from app.planning.scenario import base_day, network, random_trip

PORT = 8123


def pct(xs, q):
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(len(xs) * q))], 2) if xs else None


async def main(a):
    pool = await db.connect()
    env = os.environ | {"LOG_LEVEL": "ERROR", "MOCK_LATENCY_MS": str(a.latency), "LLM_RPM": str(a.rpm),
                        "WORKER_CONCURRENCY": str(a.concurrency),
                        "FAULT_LOST_REQUEST": str(a.faults), "FAULT_LOST_RESPONSE": str(a.faults)}
    procs = [subprocess.Popen([sys.executable, "-m", "app.worker"], env=env | {"WORKER_ROLE": "core" if a.agent_workers else "all"}) for _ in range(a.workers)]
    procs += [subprocess.Popen([sys.executable, "-m", "app.worker"], env=env | {"WORKER_ROLE": "agent"}) for _ in range(a.agent_workers)]
    web = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.api:app", "--port", str(PORT), "--log-level", "error", "--workers", str(a.api)], env=env)
    try:
        run = uuid.uuid4().hex[:8]
        rng = random.Random(1)
        net = network(base_day(), run, rng, seats=max(4, int(a.trips * a.seats / 4)))
        main_f = net["out"][0]
        trips = [random_trip(rng, net) for _ in range(a.trips)]
        people = sum(t.party for t in trips)
        async with pool.acquire() as con, con.transaction():
            await con.execute("INSERT INTO markets (id) VALUES ($1)", run)      # 讓測試資料也會被定期清掉
            await store.insert_flights(con, net["out"], run)
            for i, t in enumerate(trips):
                await store.insert_trip(con, f"{run}-u{i}", t)
        seats0 = await pool.fetchval("SELECT sum(seats_left) FROM flights WHERE market=$1 AND id<>$2", run, main_f.id)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{PORT}", timeout=60,
                                     limits=httpx.Limits(max_connections=100, keepalive_expiry=3)) as http:
            for _ in range(100):
                try:
                    if (await http.get("/healthz")).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(.1)
            body = json.dumps({"event_id": run, "flight_id": main_f.id, "status": "cancelled",
                               "observed_at": datetime.now(UTC).isoformat()}).encode()
            t0 = time.monotonic()
            # 上游重送三次，結果仍應只處理一次
            rs = await asyncio.gather(*[http.post("/api/events/flight", content=body, headers={"x-signature": auth.sign(body)}) for _ in range(3)])
            ack_ms = (time.monotonic() - t0) * 1000
            assert sum(r.json()["outcome"] == "applied" for r in rs) == 1
            killed = None
            Q = "SELECT count(*) n, count(*) FILTER (WHERE status<>'planning') ready FROM cases WHERE flight_id=$1"
            while True:
                r = await pool.fetchrow(Q, main_f.id)
                if a.kill and killed is None and r["ready"] >= a.trips * .25:
                    inflight = await pool.fetchval("SELECT count(*) FROM jobs WHERE status='running' AND worker LIKE '%:'||$1", str(procs[0].pid))
                    procs[0].send_signal(signal.SIGKILL)
                    killed = inflight
                if r["n"] == a.trips and r["ready"] == a.trips:
                    break
                if time.monotonic() - t0 > a.timeout:
                    raise SystemExit(f"逾時：{dict(r)}")
                await asyncio.sleep(.1)
            plan_s = time.monotonic() - t0
            lat = [x["s"] for x in await pool.fetch(
                "SELECT extract(epoch FROM c.options_at-e.received_at)::float s FROM cases c JOIN flight_events e ON e.flight_id=c.flight_id WHERE e.id=$1", run)]

            await asyncio.sleep(a.linger)                    # 使用者看方案的時間，AI 在這段期間陸續調整
            ai = await pool.fetchrow("SELECT count(*) FILTER (WHERE planner='agent') n, count(*) FILTER (WHERE trace::text<>'[]' AND planner<>'agent') wasted FROM cases WHERE flight_id=$1", main_f.id)

            # 所有人一直選第一名，被搶光就等重排後再選
            choose_ms, net_retry = [], []

            gate = asyncio.Semaphore(100)                    # httpx 的連線池在數千個請求排隊時會自己吃滿 CPU，先在外面擋住

            async def call(method, url, **kw):
                """斷線就重送：所有端點都是冪等的，所以重送是安全的。"""
                for i in range(5):
                    try:
                        async with gate:
                            return await http.request(method, url, **kw)
                    except httpx.TransportError:
                        net_retry.append(1)
                        await asyncio.sleep(.2 * 2 ** i)
                raise SystemExit("API 連續五次無回應")

            async def traveller(cid, user):
                h = {"Authorization": "Bearer " + auth.make_token(user)}
                await asyncio.sleep(random.uniform(0, 3))
                while True:
                    c = (await call("GET", f"/api/cases/{cid}", headers=h)).json()
                    if c["status"] in ("done", "no_option", "failed", "needs_review"):
                        return c["status"]
                    if c["status"] == "awaiting_choice":
                        r = await call("POST", f"/api/cases/{cid}/choose", json={"option_id": c["options"][0]["id"]}, headers=h)
                        choose_ms.append(float(r.headers.get("x-process-ms", 0)))
                        assert r.status_code == 200, r.text
                    await asyncio.sleep(random.uniform(.5, 1.5))
            t1 = time.monotonic()
            who = await pool.fetch("SELECT id, user_id FROM cases WHERE flight_id=$1", main_f.id)
            ends = await asyncio.gather(*[traveller(r["id"], r["user_id"]) for r in who])
            settle = time.monotonic() - t1
        done = ends.count("done")
        left = await pool.fetchval("SELECT sum(seats_left) FROM flights WHERE market=$1 AND id<>$2", run, main_f.id)
        dup = await pool.fetchval("SELECT count(*) FROM (SELECT trip_id FROM cases WHERE flight_id=$1 GROUP BY 1 HAVING count(*)>1) x", main_f.id)
        planners = {r["planner"]: r["n"] for r in await pool.fetch("SELECT planner, count(*) n FROM cases WHERE flight_id=$1 GROUP BY 1", main_f.id)}
        recovered = await pool.fetchval(
            "SELECT count(*) FROM jobs j JOIN cases c ON c.id=(j.payload->>'case_id')::bigint WHERE c.flight_id=$1 AND j.kind='plan' AND j.attempts>1 AND j.status='done'", main_f.id)
        moved = await pool.fetch("SELECT (doc->>'party')::int p, doc->'bookings'->0->'flight_ids' f FROM trips WHERE user_id LIKE $1 AND version=2", run + "-%")
        used = sum(r["p"] * len(r["f"]) for r in moved)
        orphan = await pool.fetchval("""SELECT count(*) FROM airline_orders o JOIN cases c ON o.key LIKE 'case:'||c.id||':%'
                                        WHERE c.flight_id=$1 AND o.status='confirmed' AND c.status<>'done'""", main_f.id)
        book = [x["s"] for x in await pool.fetch(
            "SELECT extract(epoch FROM done_at-chosen_at)::float*1000 s FROM cases WHERE flight_id=$1 AND status='done'", main_f.id)]
        out = {"旅客組數": a.trips, "API 行程數": a.api, "worker 數": a.workers, "AI worker 數": a.agent_workers, "每個 worker 併發": a.concurrency, "模擬 LLM 平均延遲毫秒": a.latency,
               "webhook 回應毫秒": round(ack_ms, 1), "全部規劃完成秒": round(plan_s, 2),
               "方案就緒 P50/P95/P99 秒": [pct(lat, q) for q in (.5, .95, .99)],
               "改搭請求數": len(choose_ms), "網路重送": len(net_retry), "改搭請求處理 P50/P95/P99 毫秒": [pct(choose_ms, q) for q in (.5, .95, .99)],
               "全部塵埃落定秒": round(settle, 1), "總人數": people, "總座位": seats0, "成功改票組數": done, "用掉座位（人×航段）": used, "孤兒訂位": orphan,
               "按下到訂妥 P50/P95 毫秒": [pct(book, .5), pct(book, .95)], "無可行方案": ends.count("no_option"),
               "失敗": ends.count("failed"), "剩餘座位": left, "重複案件": dup, "規劃來源": planners,
               "使用者選擇前 AI 已調整的案件": ai["n"], "呼叫了 AI 卻沒用上": ai["wasted"]}
        if a.kill:
            out |= {"被殺 worker 手上的任務": killed, "由別人接手完成的任務": recovered}
        assert seats0 - left == used, "座位帳不平"
        assert orphan == 0, "有孤兒訂位"
        assert dup == 0 and ends.count("failed") + ends.count("needs_review") == 0
        print(json.dumps(out, ensure_ascii=False, indent=1))
    finally:
        for p in [*procs, web]:
            p.terminate()
        for p in [*procs, web]:
            p.wait()
        await pool.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--trips", type=int, default=1000)
    p.add_argument("--workers", type=int, default=2)
    p.add_argument("--agent-workers", type=int, default=1, help="專做 AI 任務的 worker；0 表示不分開")
    p.add_argument("--api", type=int, default=1, help="API 行程數")
    p.add_argument("--concurrency", type=int, default=64)
    p.add_argument("--latency", type=int, default=800)
    p.add_argument("--rpm", type=int, default=60000)
    p.add_argument("--seats", type=float, default=1.0, help="每班座位＝旅客組數×此值÷4")
    p.add_argument("--linger", type=float, default=0, help="方案就緒後等幾秒才開始選")
    p.add_argument("--timeout", type=int, default=240)
    p.add_argument("--faults", type=float, default=0, help="航空公司請求／回應各自遺失的機率")
    p.add_argument("--kill", action="store_true")
    asyncio.run(main(p.parse_args()))
