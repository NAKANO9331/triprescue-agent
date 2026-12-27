"""離線評測：乾淨資料與髒資料兩組情境。

預設用模擬 LLM，只能驗證流程與規則；要評真實模型：
  LLM_MODEL=openai:<模型名稱> OPENAI_API_KEY=... LLM_RPM=50 python -m benchmarks.evals --n 50
"""
import argparse
import asyncio
import json
import random
import statistics as st
import sys
from datetime import UTC, datetime, timedelta

from app import config
from app.agent.graph import fallback, run_agent
from app.agent.llm import make_llm, simulated
from app.infra.bus import Bus
from app.planning.domain import impact, validate
from app.planning.planner import find_itineraries, is_stale
from app.planning.scenario import base_day, network, random_trip


def pollute(rng, legs):
    """模擬真實資料的毛病。回傳被弄髒的段數。"""
    n = 0
    for x in legs:
        r = rng.random()
        if r < .12:
            x.fare_diff = None
        elif r < .22:
            x.seats_left = None
        elif r < .32:
            x.seats_left = 0
        elif r < .42:
            x.status = "cancelled"
        elif r < .50:
            x.conflict, x.status = True, "scheduled"
        elif r < .60:
            x.bag_kg = None
        elif r < .72:
            x.checked_at = datetime.now(UTC) - timedelta(days=2)
        else:
            n -= 1
        n += 1
    return n


def naive_pick(legs, party):
    """對照組：只看票價，不檢查座位、取消與來源衝突，選最便宜的直飛。"""
    c = [x for x in legs if x.origin == "TPE" and x.dest == "NRT" and x.fare_diff is not None]
    return min(c, key=lambda x: (x.fare_diff, x.dep), default=None)


async def suite(name, n, seed, llm, dirty):
    rng = random.Random(seed)
    solvable = agent_ok = empty = hard = silent = hit = naive_bad = polluted = 0
    regret = []
    for _ in range(n):
        net = network(base_day(), "E", rng)
        trip, legs = random_trip(rng, net), net["out"][1:]
        if dirty:
            polluted += pollute(rng, legs)
            x = naive_pick(legs, trip.party)
            naive_bad += x is not None and ((x.seats_left or 0) < trip.party or x.status == "cancelled" or x.conflict)
        its, _ = find_itineraries(legs, "TPE", "NRT", trip.party)
        best = fallback(trip, "f1", its)
        if not best:
            continue
        solvable += 1
        final, _, who = await run_agent(llm, trip, "f1", its, impact(trip, "f1"))
        agent_ok += who == "agent"
        empty += not final
        now = datetime.now(UTC)
        for p, _ in final:
            hard += bool(validate(trip, p, "f1"))
            w = " ".join(p.warnings)
            silent += any(is_stale(x, now) for x in p.itinerary.legs) and "較舊" not in w
            silent += trip.prefs.needs_checked_bag and p.itinerary.bag_kg is None and "行李" not in w
        regret.append(final[0][0].score - min(p.score for p, _ in best))
        hit += regret[-1] < 1e-6
    out = {"情境": name, "數量": n, "有解": solvable, "agent 自行完成率": round(agent_ok / solvable, 3), "空手而回": empty,
           "違反硬性限制的方案": hard, "資料有疑慮卻沒提醒": silent, "首選等於計分最佳": round(hit / solvable, 3),
           "首選平均遺憾值": round(st.mean(regret), 1)}
    if dirty:
        out |= {"被弄髒的航段": polluted, "對照組會推薦到不能訂的航班": f"{naive_bad}/{n}"}
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return hard == silent == empty == 0 and agent_ok / solvable >= .95


async def main(a) -> int:
    llm = make_llm(Bus()) if config.LLM_MODEL != "mock" else simulated(latency_ms=0, fail_rate=0)
    print("模型：", llm.name)
    ok = [await suite("乾淨資料", a.n, a.seed, llm, False), await suite("髒資料", a.n, a.seed + 1, llm, True)]
    print("通過" if all(ok) else "未通過")
    return 0 if all(ok) else 1


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--n", type=int, default=200)
    p.add_argument("--seed", type=int, default=42)
    sys.exit(asyncio.run(main(p.parse_args())))
