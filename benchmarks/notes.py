"""「讀懂備註」評測：這是 LLM 該贏過規則引擎的地方。

每題附一句自由文字備註，並用程式判斷首選方案有沒有照做。只收「有方案符合、也有方案不符合」的題目，
所以亂選不會滿分。規則引擎看不到備註，它的分數就是要超越的基準線。

  python -m benchmarks.notes --n 40                                     # 只有基準線與模擬模型
  LLM_MODEL=openai:<模型名稱> OPENAI_API_KEY=... LLM_RPM=50 python -m benchmarks.notes --n 40
"""
import argparse
import asyncio
import json
import random
import sys

from app import config
from app.agent.graph import fallback, run_agent
from app.agent.llm import make_llm, simulated
from app.infra.bus import Bus
from app.planning.domain import impact
from app.planning.planner import find_itineraries, repair
from app.planning.scenario import base_day, network, random_trip


def cases_for(rng, trip, plans):
    """產生 (類型, 備註, 判斷函式)。判斷函式只看方案本身，不看模型怎麼說。"""
    first = min(p.itinerary.arr for p in plans)
    cheap = min(p.extra_cost + p.lost_value for p in plans)
    yield "求快", "同行有八十歲的長輩，身體撐不住，越早到越好，多花點錢沒關係。", lambda p: p.itinerary.arr == first
    yield "求省", "這趟預算真的很緊，晚一點到沒關係，總損失越少越好。", lambda p: p.extra_cost + p.lost_value <= cheap * 1.05
    yield "不轉機", "帶著嬰兒和很多行李，絕對不要轉機。", lambda p: len(p.itinerary.legs) == 1
    yield "指定機場", "朋友會到成田機場接我們，所以一定要降落成田。", lambda p: p.itinerary.dest == "NRT"
    acts = [b for b in trip.bookings if b.kind in ("activity", "meal")]
    b = rng.choice(acts)
    b.title = rng.choice(["外婆的慶生晚宴", "求婚餐廳", "偶像的告別演唱會"])
    yield "保住活動", f"「{b.title}」是這趟旅行的唯一目的，無論如何都要趕上，其他都可以放棄。", \
        lambda p: not any(c.booking_id == b.id and c.action == "drop" for c in p.changes)


async def main(n: int, seed: int) -> int:
    rng = random.Random(seed)
    llm = make_llm(Bus()) if config.LLM_MODEL != "mock" else simulated(latency_ms=0, fail_rate=0)
    score: dict[str, list[int]] = {}
    fell_back = total = 0
    while total < n:
        net = network(base_day(), "N", rng)
        trip = random_trip(rng, net)
        its, _ = find_itineraries(net["out"][1:], "TPE", "NRT", trip.party)
        plans = [p for i in its if (p := repair(trip, "f1", i))]
        for kind, note, ok in cases_for(rng, trip, plans):
            hits = [ok(p) for p in plans]
            if total >= n or all(hits) or not any(hits):
                continue
            total += 1
            trip.prefs.note = note
            rule = fallback(trip, "f1", its)[0][0]
            final, _, who = await run_agent(llm, trip, "f1", its, impact(trip, "f1"))
            fell_back += who != "agent"
            s = score.setdefault(kind, [0, 0, 0])
            s[0] += 1
            s[1] += ok(rule)
            s[2] += ok(final[0][0])
    pct = lambda a, b: f"{a}/{b}（{a / b:.0%}）"
    t = [sum(v[i] for v in score.values()) for i in range(3)]
    out = {"題數": t[0], "規則引擎（看不到備註）": pct(t[1], t[0]), "模型": llm.name, "模型首選照備註做": pct(t[2], t[0]),
           "改用備援的次數": fell_back, "分項（題數／規則引擎／模型）": score}
    print(json.dumps(out, ensure_ascii=False, indent=1))
    if llm.name == "mock":
        print("模擬模型不讀備註，分數只供確認評測流程可用。")
        return 0
    better = t[2] > t[1]
    print("模型優於規則引擎" if better else "模型沒有優於規則引擎：這種情況下，不值得為它付費")
    return 0 if better else 1


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--n", type=int, default=100)
    p.add_argument("--seed", type=int, default=7)
    a = p.parse_args()
    sys.exit(asyncio.run(main(a.n, a.seed)))
