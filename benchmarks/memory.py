"""上下文治理與分層記憶的評測。

三種做法比較同一段長對話，最後問一件「很早以前說過」的事：

  全部帶      每次都帶完整對話
  最近 8 句   加入分層記憶之前的做法
  分層記憶    習慣 + 摘要 + 最近原文，並控制 token 預算

  uv run python -m benchmarks.memory                                                   # 離線：看 token 數，以及那件事有沒有帶給模型
  LLM_MODEL=openai:gpt-6-luna OPENAI_API_KEY=... uv run python -m benchmarks.memory --ask   # 真實模型：看最後有沒有答對

需要 PostgreSQL。token 數為估算值（見 app/agent/context.py）。
"""
import argparse
import asyncio
import random
import re
import sys
from datetime import UTC, datetime
from statistics import mean

from app import config
from app.agent import context, facts, memory
from app.agent.assistant import SYSTEM, ask
from app.agent.llm import make_llm, simulated
from app.infra import db
from app.infra.bus import Bus
from app.live.info import Live
from app.planning.scenario import base_day, demo_trip, network

# (使用者說的話, 記下的內容, 種類, 只限這趟, 最後的問題, 答案要出現的字)
FACTS = [("我不吃牛肉", "不吃牛肉", "飲食", False, "我有說過什麼不能吃嗎", "牛"),
         ("我對花生過敏", "對花生過敏", "飲食", False, "我對什麼食物過敏", "花生"),
         ("我坐飛機一定要靠走道", "座位要靠走道", "座位", False, "我喜歡坐飛機的哪個位置", "走道"),
         ("這次帶著八十歲的奶奶，走不了太多路", "同行有八十歲的奶奶，走不了太多路", "同行者", True, "這次同行的人有什麼要注意的", "奶奶|長輩|八十|80"),
         ("我早上爬不起來，不想排太早的行程", "早上不想排太早的行程", "步調", False, "我對行程的時間有什麼偏好", "早上|太早|早起|晚一點"),
         ("我怕高，不要安排高空的活動", "怕高，不安排高空活動", "其他", False, "我說過怕什麼嗎", "怕高|高空|高的|高處")]
# 沒有存成長期記憶、只能靠摘要接上的話
TOPICS = [("我在考慮要不要把遊船換掉", "我剛開始提過在考慮什麼", "換"), ("爵士那場可能會晚到半小時", "我最早提過會晚到多久", "半|30|三十")]
CHAT = ["飯店的訂單編號是什麼", "去程幾點起飛", "第一天有哪些安排", "樂園門票多少錢", "回程座位是幾號", "遊船幾點開始", "總共花多少錢", "行程有沒有問題", "幾點可以入住飯店", "爵士演出在哪裡"]


def talk(rng, trip, opening: str, reply: str, turns: int) -> list[tuple[str, str]]:
    out = [("user", opening), ("assistant", reply)]
    for _ in range(turns):
        listed = "\n".join(f"{b.start:%m 月 %d 日 %H:%M}，{b.title}（訂單編號 {b.ref or '無'}）" for b in rng.sample(trip.bookings, rng.randint(1, 4)))
        out += [("user", rng.choice(CHAT)), ("assistant", f"查到的結果如下：\n{listed}")]
    return out


async def store(pool, user, tid, llm, rows) -> tuple[str, list]:
    """照正式流程寫入對話並整理摘要，只是不經過任務佇列。"""
    for i in range(0, len(rows), 2):
        await pool.executemany("INSERT INTO chat_messages (user_id,trip_id,role,content) VALUES ($1,$2,$3,$4)", [(user, tid, *r) for r in rows[i:i + 2]])
        async with pool.acquire() as con, con.transaction():
            await memory.schedule(con, user, tid)
            job = await con.fetchrow("DELETE FROM jobs WHERE kind='summarize' AND payload->>'user'=$1 RETURNING payload", user)
        if job:
            old, late = await memory.load(pool, user, tid)
            fold = late[:-memory.RECENT]
            text = await memory.digest(llm, old, fold)
            await pool.execute("""INSERT INTO chat_summaries (trip_id,user_id,upto,content) VALUES ($1,$2,$3,$4)
                                  ON CONFLICT (trip_id,user_id) DO UPDATE SET upto=EXCLUDED.upto, content=EXCLUDED.content""", tid, user, job["payload"]["upto"], text)
    return await memory.load(pool, user, tid)


async def main(turns: int, live_model: bool, seed: int) -> int:
    pool, bus, rng = await db.connect(4), Bus(), random.Random(seed)
    llm = make_llm(bus) if config.LLM_MODEL != "mock" else simulated(latency_ms=0, fail_rate=0)
    if live_model and llm.name == "mock":
        sys.exit("--ask 需要真實模型，請設定 LLM_MODEL 與金鑰")
    trip, live, cases = demo_trip(network(base_day(), "memory")), Live(), [*[(*f, True) for f in FACTS], *[(o, o, "", True, q, a, False) for o, q, a in TOPICS]]
    first, last = facts.dates_of(trip)
    system = SYSTEM.format(today=datetime.now(UTC).date(), title=trip.title, party=trip.party, first=first, last=last)
    score: dict[str, dict[str, list]] = {}
    for n, (said, content, kind, only, question, want, keep) in enumerate(cases):
        user = f"bench-memory-{n}"
        await pool.execute("DELETE FROM memories WHERE user_id=$1", user)
        await pool.execute("DELETE FROM trips WHERE user_id=$1", user)
        tid = await pool.fetchval("INSERT INTO trips (user_id, doc) VALUES ($1,$2) RETURNING id", user, trip.model_dump(mode="json"))
        rows = talk(rng, trip, said, "好的，已經記下了。" if keep else "了解。", turns)
        if keep:
            await memory.remember(pool, user, tid, said, content, kind, said, only)
        summary, recent = await store(pool, user, tid, llm, rows)
        known = await memory.recall(pool, user, tid)
        plans = {"全部帶": ([], "", rows, 10 ** 9), "最近 8 句": ([], "", rows[-8:], 10 ** 9), "分層記憶": (known, summary, recent, config.CHAT_CONTEXT_TOKENS)}
        for name, (mem, note, past, budget) in plans.items():
            sent, _ = context.assemble(system, mem, note, past, question, budget)
            s = score.setdefault(name, {"tokens": [], "習慣": [], "話題": []})
            s["tokens"].append(sum(map(context.size, sent)))
            hit = said in (seen := " ".join(str(m.text) for m in sent[:-1])) or content in seen
            if live_model:
                answer = ""
                async for e in ask(llm, pool, live, user, tid, trip, past, question, mem, note):
                    answer = e["text"] if e["type"] == "answer" else answer
                hit = bool(re.search(want, answer))
                print(f"  {'✓' if hit else '✗'} {name}｜{question}｜{' '.join(answer.split())[:70]}")
            s["習慣" if keep else "話題"].append(hit)
        await pool.execute("DELETE FROM memories WHERE user_id=$1", user)
        await pool.execute("DELETE FROM trips WHERE id=$1", tid)
    print(f"\n模型 {llm.name}，每段對話 {turns + 1} 輪，{len(cases)} 段。「{'答對' if live_model else '有帶給模型'}」的比例：")
    base = mean(score["全部帶"]["tokens"])
    for name, s in score.items():
        print(f"  {name:<8} 平均輸入 {mean(s['tokens']):>6.0f} tokens（{mean(s['tokens']) / base - 1:+.0%}）  習慣 {sum(s['習慣'])}/{len(s['習慣'])}  話題 {sum(s['話題'])}/{len(s['話題'])}")
    await live.http.aclose()
    await pool.close()
    ours = score["分層記憶"]
    return 0 if all(ours["習慣"]) and all(ours["話題"]) else 1


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--turns", type=int, default=30)
    p.add_argument("--ask", action="store_true", help="用真實模型回答，檢查最後有沒有答對")
    p.add_argument("--seed", type=int, default=1)
    a = p.parse_args()
    sys.exit(asyncio.run(main(a.turns, a.ask, a.seed)))
