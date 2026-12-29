"""業務流程：航班變動 → 扇出 → 規劃 → 等使用者選 → 訂位 saga → 更新行程。

等待使用者時不佔用任何 worker：狀態存在 cases，使用者的選擇會建立下一個任務。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from . import config, notify
from .agent.graph import fallback, run_agent
from .agent.llm import LLM
from .agent.memory import recall, summarize
from .flights.airline import Airline, ProviderTimeout, SourceDown
from .flights.status import MATERIAL_MIN
from .infra.bus import Bus, RateLimited
from .infra.janitor import cleanup
from .infra.jobs import Ctx, enqueue
from .infra.telemetry import current
from .planning.domain import Itinerary, Leg, Plan, Trip, apply_plan, impact, validate
from .planning.ground import NAMES
from .planning.planner import find_itineraries, labels

FANOUT_BATCH = 500
NOTICE = {"sold_out": "你選的航班剛好沒位子了，這是重新規劃的結果。",
          "price_changed": "你選的航班漲價了，我們沒有替你訂。這是用最新票價重新規劃的結果。",
          "flight_changed": "你選的航班剛剛也有異動，這是重新規劃的結果。",
          "trip_changed": "你的行程在這段時間有變動，這是重新規劃的結果。",
          "rejected": "航空公司沒有接受這筆訂位，沒有訂成。這是重新規劃的結果。",
          "not_booked": "已記下這筆訂位沒有成立。這是重新規劃的結果。",
          "sibling": "你剛更新了同一趟行程的另一班飛機，這是依新行程重新規劃的結果。",
          "found": "剛剛出現新的替代方案。",
          "conflict": "不同來源對你的航班說法不一。先以取消處理，請同時向航空公司確認。"}


@dataclass
class Deps:
    bus: Bus
    llm: LLM
    airline: Airline
    sender: notify.Sender = field(default_factory=notify.Sender)


def row_leg(r) -> Leg:
    return Leg(id=r["id"], code=r["code"], origin=r["origin"], dest=r["dest"],
               dep=datetime.fromisoformat(r["est_dep"]), arr=datetime.fromisoformat(r["est_arr"]),
               fare_diff=r["fare_diff"], seats_left=r["seats_left"], bag_kg=r["bag_kg"], status=r["status"],
               conflict=r["conflict"], source=r["source"], checked_at=r["checked_at"], rev=r["rev"])


async def fanout(ctx: Ctx) -> None:
    """分批建立案件；中途死掉會從上一批的游標繼續。舊案件在同一交易內失效。"""
    fid, prio = ctx.payload["flight_id"], ctx.payload["priority"]
    async with ctx.pool.acquire() as con:
        cur = await con.fetchval("SELECT max((result->>'cursor')::bigint) FROM job_steps WHERE job_id=$1", ctx.id) or 0
    while True:
        async with ctx.tx() as con:
            rev = await con.fetchval("SELECT rev FROM flights WHERE id=$1", fid)   # 一律以最新狀態開案
            ids = [r["trip_id"] for r in await con.fetch(
                "SELECT trip_id FROM trip_flights WHERE flight_id=$1 AND trip_id>$2 ORDER BY trip_id LIMIT $3",
                fid, cur, FANOUT_BATCH)]
            if not ids:
                return
            old = await con.fetch(
                """UPDATE cases SET status='superseded' WHERE trip_id=ANY($1) AND flight_id=$2 AND rev<$3
                   AND status IN ('planning','awaiting_choice','no_option','expired','failed') RETURNING id""", ids, fid, rev)
            await open_cases(con, ids, fid, rev, prio)
            cur = ids[-1]
            await con.execute("INSERT INTO job_steps (job_id,name,result,attempt) VALUES ($1,$2,$3,$4) ON CONFLICT DO NOTHING",
                              ctx.id, f"batch:{cur}", {"cursor": cur}, ctx.token)
        for r in old:
            await ctx.deps.bus.publish(r["id"], "superseded")


async def open_cases(con, trip_ids: list[int], fid: str, rev: int, prio: int) -> None:
    await con.execute(
        """WITH c AS (INSERT INTO cases (trip_id, user_id, flight_id, rev, otel)
             SELECT t.id, t.user_id, $2, $3, $5 FROM trips t WHERE t.id = ANY($1) ON CONFLICT DO NOTHING RETURNING id)
           INSERT INTO jobs (kind, key, payload, priority, trace)
             SELECT 'plan', 'plan:'||id||':1', jsonb_build_object('case_id', id, 'round', 1), $4, $5 FROM c
           ON CONFLICT (key) DO NOTHING""", trip_ids, fid, rev, prio, current())


async def _lock_trip(con, case_id: int) -> None:
    """鎖的順序固定是「行程 → 案件 → 航班」，同一行程的動作排隊執行，也不會互相死結。

    用 NO KEY UPDATE：不擋外鍵檢查，扇出才能同時為這個行程開新案件。
    """
    await con.execute("SELECT 1 FROM trips t JOIN cases c ON c.trip_id=t.id WHERE c.id=$1 FOR NO KEY UPDATE OF t", case_id)


async def _load(con, case_id: int, lock: bool = False):
    return await con.fetchrow(
        f"""SELECT c.*, t.doc, t.version FROM cases c JOIN trips t ON t.id=c.trip_id
            WHERE c.id=$1 {'FOR UPDATE OF c' if lock else ''}""", case_id)


async def candidates(deps: Deps, pool, c) -> dict:
    """某個案件目前能搭的航程。broken 為 None 代表行程裡已經沒有這班飛機。"""
    trip = Trip.model_validate(c["doc"])
    broken = trip.by_flight(c["flight_id"])
    if broken is None:
        return {"trip": trip, "broken": None}
    mine = {r["id"]: row_leg(r) for r in await pool.fetch("SELECT * FROM flights WHERE id=ANY($1)", broken.flight_ids)}
    own = Itinerary(legs=[mine[i] for i in broken.flight_ids], own=True)
    back_to_normal = not own.problems(trip.party) and (own.dep, own.arr) == (broken.start, broken.end)
    market = await pool.fetchval("SELECT market FROM flights WHERE id=$1", c["flight_id"])
    if not back_to_normal and market.startswith(("live", "offer:")):
        try:
            await deps.airline.search(c["id"], own.origin, own.dest, broken.start, trip.party)
        except SourceDown:
            pass                                             # 查不到新報價就用手上還沒過期的
    rows = [row_leg(r) for r in await pool.fetch(
        """SELECT * FROM flights WHERE market=ANY($1) AND dep > greatest(now() + interval '1 hour', $2::timestamptz - interval '3 hours')
           AND dep < $2::timestamptz + interval '48 hours' AND id<>ALL($3)
           AND (offer_expires IS NULL OR offer_expires > now() + interval '3 minutes') ORDER BY dep LIMIT 200""",
        [market, f"offer:{c['id']}"], broken.start, broken.flight_ids)]
    its, excluded = find_itineraries(rows, own.origin, own.dest, trip.party)
    if not own.problems(trip.party):
        its.insert(0, own)
    return {"trip": trip, "broken": broken, "own": own, "normal": back_to_normal, "its": its, "excluded": excluded}


def to_options(final: list[tuple[Plan, str]]) -> list[dict]:
    plans = [p for p, _ in final]
    return [{"id": p.itinerary.id, "label": lb, "reason": why, "code": p.itinerary.code, "dep": p.itinerary.dep.isoformat(),
             "arr": p.itinerary.arr.isoformat(), "own": p.itinerary.own, "plan": p.model_dump(mode="json")}
            for (p, why), lb in zip(final, labels(plans))]


async def plan(ctx: Ctx) -> None:
    cid, rnd = ctx.payload["case_id"], ctx.payload["round"]

    async def compute() -> dict:
        async with ctx.pool.acquire() as con:
            c = await _load(con, cid)
        if c is None or c["status"] != "planning" or c["round"] != rnd:
            return {"skip": True}
        k = await candidates(ctx.deps, ctx.pool, c)
        if k["broken"] is None:                              # 已改搭別班，這個事件不再相關
            return {"status": "superseded", "version": c["version"]}
        trip, broken, own, its = k["trip"], k["broken"], k["own"], k["its"]
        base = {"version": c["version"], "planner": "fallback", "trace": [], "excluded": {}}
        if k["normal"]:
            return base | {"status": "resolved", "options": [], "impact": {"broken": broken.id, "at_risk": [], "value_at_risk": 0}}
        base |= {"impact": impact(trip, broken.id), "excluded": k["excluded"], "conflict": any(x.conflict for x in own.legs)}
        quick = fallback(trip, broken.id, its)               # 規則引擎毫秒級就有答案，先給使用者
        if not quick:
            return base | {"status": "no_option", "options": []}
        return base | {"status": "awaiting_choice", "planner": "rules", "options": to_options(quick)}

    out = await ctx.step("plan", compute)
    if out.get("skip"):
        return
    status = out["status"]
    async with ctx.tx(finish=True) as con:
        await _lock_trip(con, cid)
        c = await _load(con, cid, lock=True)
        if c is None or c["status"] != "planning" or c["round"] != rnd:
            return
        if c["version"] != out["version"]:                   # 規劃期間，同一行程的另一班飛機先改好了
            await replan(con, cid, rnd, "sibling")
            return
        await con.execute(
            """UPDATE cases SET status=$2, impact=$3, options=$4, trace=$5, planner=$6, trip_version=$7, excluded=$8,
                 notice=coalesce(notice, $9), options_at=now(), checked_at=now(), refined_at=NULL WHERE id=$1""",
            cid, status, out.get("impact"), out.get("options"), out.get("trace"), out.get("planner"),
            out["version"], out.get("excluded"), NOTICE["conflict"] if out.get("conflict") else None)
        if status == "awaiting_choice":
            await enqueue(con, "expire", f"expire:{cid}:{rnd}", {"case_id": cid, "round": rnd}, 200, config.CHOICE_TTL_S)
            note = Trip.model_validate(c["doc"]).prefs.note.strip() or await con.fetchval(
                "SELECT 1 FROM memories WHERE user_id=$1 AND (trip_id IS NULL OR trip_id=$2) LIMIT 1", c["user_id"], c["trip_id"])
            if len(out["options"]) > 1 and (note or config.REFINE_WHEN == "always"):
                await enqueue(con, "refine", f"refine:{cid}:{rnd}", {"case_id": cid, "round": rnd}, 100 + min(ctx.priority, 90))
            await notify.queue(con, cid, "action")
        elif status == "no_option":
            await _schedule_recheck(con, cid, rnd, 1)
            await notify.queue(con, cid, "no_option")
        elif status == "resolved" and await con.fetchval(
                "SELECT 1 FROM notifications n JOIN cases o ON o.id=n.case_id WHERE o.trip_id=$1 AND o.flight_id=$2 LIMIT 1", c["trip_id"], c["flight_id"]):
            await notify.queue(con, cid, "resolved")         # 沒通知過出事，就不必通知恢復
    await ctx.deps.bus.publish(cid, status)


async def refine(ctx: Ctx) -> None:
    """AI 在背景依備註重新排序。使用者手上早就有可用的方案，所以這一步慢、失敗、排不到都不影響他。

    額度以「案件」為單位預約：拿到名額的案件一定做得完。若讓所有案件一起搶額度，
    每件都只做到一半就逾時，錢花了卻沒有人用到 AI。
    """
    cid, rnd = ctx.payload["case_id"], ctx.payload["round"]

    async def slot() -> float:
        per_min = max(config.LLM_RPM / config.LLM_CALLS_PER_CASE, .1)
        try:
            return time.time() + await ctx.deps.bus.reserve("llm-cases", per_min, max(1, int(per_min / 6)), config.REFINE_MAX_WAIT_S)
        except RateLimited:
            return 0                                         # 0 表示排不到

    async def current(con=None, lock=False):
        c = await _load(con or ctx.pool, cid, lock)
        ok = c is not None and c["status"] == "awaiting_choice" and c["round"] == rnd and c["version"] == c["trip_version"]
        return c if ok else None

    if await current() is None:                              # 已經選好或已經重排，不必再花錢
        return
    at = await ctx.step("slot", slot)
    if not at:                                               # 排不到就算了，規則引擎的方案照樣能用
        await ctx.pool.execute("UPDATE cases SET refined_at=now() WHERE id=$1 AND round=$2", cid, rnd)
        await ctx.deps.bus.publish(cid, "awaiting_choice")
        return
    if (wait := at - time.time()) > .2:
        await ctx.postpone(wait)
        return
    c = await current()
    if c is None:
        return

    async def ask() -> dict:
        k = await candidates(ctx.deps, ctx.pool, c)
        if k["broken"] is None or not k["its"]:
            return {"planner": "fallback"}
        habits = [m["content"] for m in await recall(ctx.pool, c["user_id"], c["trip_id"])]
        final, trace, who = await run_agent(ctx.deps.llm, k["trip"], k["broken"].id, k["its"], c["impact"], habits)
        return {"planner": who, "trace": trace, "options": to_options(final) if who == "agent" else None}

    out = await ctx.step("ask", ask)                         # LLM 結果先落地，之後當機也不會重花錢
    async with ctx.tx(finish=True) as con:
        await _lock_trip(con, cid)
        c = await current(con, lock=True)
        if c is None:
            return
        opts = c["options"]
        if out.get("options"):
            ids = {o["id"] for o in out["options"]}          # 剛才顯示過的方案仍可選，避免按下去才發現不見了
            opts = out["options"] + [{**o, "hidden": True} for o in opts if o["id"] not in ids]
        await con.execute("UPDATE cases SET options=$2, planner=$3, trace=$4, refined_at=now() WHERE id=$1",
                          cid, opts, out["planner"], out.get("trace") or [])
    await ctx.deps.bus.publish(cid, "awaiting_choice")


async def _schedule_recheck(con, cid: int, rnd: int, n: int) -> None:
    delay = min(config.RECHECK_S * 2 ** min(n - 1, 6), 1800)
    await enqueue(con, "recheck", f"recheck:{cid}:{rnd}:{n}", {"case_id": cid, "round": rnd, "n": n}, 150, delay)


async def recheck(ctx: Ctx) -> None:
    """沒有方案的案件定期重查。只用規則引擎判斷有沒有解，有解才重新規劃，所以不花 LLM 費用。"""
    cid, rnd, n = ctx.payload["case_id"], ctx.payload["round"], ctx.payload["n"]
    async with ctx.pool.acquire() as con:
        c = await _load(con, cid)
    if c is None or c["status"] != "no_option" or c["round"] != rnd:
        return
    k = await candidates(ctx.deps, ctx.pool, c)
    if k["broken"] is None:
        return
    hit = k["normal"] or bool(fallback(k["trip"], k["broken"].id, k["its"]))
    over = datetime.now(UTC) > k["broken"].start + timedelta(hours=48)
    async with ctx.tx(finish=True) as con:
        await _lock_trip(con, cid)
        c = await _load(con, cid, lock=True)
        if c["status"] != "no_option" or c["round"] != rnd:
            return
        await con.execute("UPDATE cases SET checked_at=now() WHERE id=$1", cid)
        if hit:
            await replan(con, cid, rnd, "found")
        elif not over:
            await _schedule_recheck(con, cid, rnd, n + 1)
    await ctx.deps.bus.publish(cid, "planning" if hit else "no_option")


async def replan(con, cid: int, rnd: int, why: str | None = None) -> None:
    await con.execute("UPDATE cases SET status='planning', round=$2, chosen=NULL, options=NULL, notice=$3 WHERE id=$1",
                      cid, rnd + 1, NOTICE.get(why))
    await enqueue(con, "plan", f"plan:{cid}:{rnd + 1}", {"case_id": cid, "round": rnd + 1}, priority=5,
                  trace=await con.fetchval("SELECT otel FROM cases WHERE id=$1", cid))


async def refresh_quotes(pool, airline: Airline, case_id: int, user_id: str, option_id: str) -> None:
    """改搭前確認票價與座位夠新。確認不了就拋 SourceDown，不拿舊資料替使用者花錢。"""
    c = await pool.fetchrow("SELECT options FROM cases WHERE id=$1 AND user_id=$2 AND status='awaiting_choice'", case_id, user_id)
    opt = next((o for o in (c and c["options"]) or [] if o["id"] == option_id), None)
    if not opt or opt["own"]:
        return
    ids = [x["id"] for x in opt["plan"]["itinerary"]["legs"]]
    oldest = await pool.fetchval("SELECT min(coalesce(checked_at, 'epoch')) FROM flights WHERE id=ANY($1)", ids)
    if datetime.now(UTC) - oldest > timedelta(seconds=config.QUOTE_MAX_AGE_S):
        try:
            await airline.quote(ids)
        except SourceDown:
            await pool.execute("INSERT INTO audit (kind) VALUES ('stale_blocked')")
            raise


async def choose(con, case_id: int, user_id: str, option_id: str) -> tuple[int, str]:
    """只記下決定；真正訂位由 worker 執行。回傳 (HTTP 狀態碼, 案件狀態)。"""
    await _lock_trip(con, case_id)
    c = await _load(con, case_id, lock=True)
    if c is None or c["user_id"] != user_id:
        return 404, "not_found"
    if c["status"] in ("executing", "done"):                 # 連點兩下或網路重送
        return (200 if c["chosen"] == option_id else 409), c["status"]
    if c["status"] != "awaiting_choice":
        return 409, c["status"]
    if not any(o["id"] == option_id for o in c["options"]):
        return 422, "unknown_option"
    if c["version"] != c["trip_version"]:                    # 行程已經變了：先重排，不要拿舊方案去花錢
        await replan(con, case_id, c["round"], "trip_changed")
        return 200, "planning"
    other = await con.fetchval("SELECT status FROM cases WHERE trip_id=$1 AND status IN ('executing','needs_review') LIMIT 1", c["trip_id"])
    if other:                                                # 同一行程一次只訂一筆；結果不明的要先釐清
        return 409, "busy" if other == "executing" else "review_first"
    await con.execute("UPDATE cases SET status='executing', chosen=$2, chosen_at=now() WHERE id=$1", case_id, option_id)
    await enqueue(con, "execute", f"execute:{case_id}:{c['round']}", {"case_id": case_id, "round": c["round"]}, priority=2, trace=c["otel"])
    return 200, "executing"


async def settle(con, case_id: int, user_id: str, booked: bool) -> tuple[int, str]:
    """訂位結果不明時，由使用者回報航空公司的答覆。"""
    await _lock_trip(con, case_id)
    c = await _load(con, case_id, lock=True)
    if c is None or c["user_id"] != user_id:
        return 404, "找不到案件"
    if c["status"] != "needs_review":
        return 409, "這個案件已經處理過了"
    await con.execute("UPDATE airline_orders SET status=$2, reason='traveller' WHERE key LIKE $1 AND status IN ('pending','unknown')",
                      f"case:{case_id}:{c['round']}:%", "confirmed" if booked else "rejected")
    if not booked:
        await replan(con, case_id, c["round"], "not_booked")
        return 200, "planning"
    await con.execute("UPDATE cases SET status='executing' WHERE id=$1", case_id)
    await enqueue(con, "settle", f"settle:{case_id}:{c['round']}", {"case_id": case_id, "round": c["round"]}, 2, trace=c["otel"])
    return 200, "executing"


async def record_booking(ctx: Ctx) -> None:
    """使用者確認已經訂成功：只更新行程，不再向航空公司送任何請求。"""
    cid = ctx.payload["case_id"]
    async with ctx.pool.acquire() as con:
        c = await _load(con, cid)
    if c is None or c["status"] != "executing":
        return
    p = Plan.model_validate(next(o for o in c["options"] if o["id"] == c["chosen"])["plan"])
    async with ctx.tx() as con:
        done = await _commit(ctx, con, cid, Trip.model_validate(c["doc"]), p, True)
        if done is None:                                     # 訂好了但行程對不上：不能擅自改，留給人處理
            await con.execute("UPDATE cases SET status='needs_review' WHERE id=$1", cid)
            await ctx.finish(con)
    for i in [cid, *(done or [])]:
        await ctx.deps.bus.publish(i, "changed")


def draft_messages(trip: Trip, p: Plan) -> list[dict]:
    """給店家的訊息用模板：時間錯一個字就會出事，這裡不需要 LLM 的文采。"""
    out, f = [], p.itinerary
    why = f"我們一行 {trip.party} 人因航班異動，改搭 {f.code}，預計 {f.arr:%m/%d %H:%M} 抵達{NAMES.get(f.dest, f.dest)}"
    for c in p.changes:
        if c.kind in ("flight", "transfer"):
            continue
        if c.action == "shift" and c.kind == "hotel":
            t = f"您好，{why}。會晚到，預計 {c.new_start:%m/%d %H:%M} 左右入住，請協助保留房間，謝謝。"
        elif c.action == "shift":
            t = f"您好，{why}。想將 {c.old_start:%m/%d %H:%M} 的預約改到 {c.new_start:%m/%d %H:%M}，請問方便嗎？謝謝。"
        else:
            t = f"您好，{why}，趕不上 {c.old_start:%m/%d %H:%M} 的預約，需要取消。請問是否能退款或改期？謝謝。"
        out.append({"to": c.title, "text": t, "sent": False})
    return out


async def _commit(ctx: Ctx, con, cid: int, trip: Trip, p: Plan, rebooked: bool) -> list[int] | None:
    """訂位成立後更新行程，並在同一交易完成任務。回傳需要重排的其他案件；行程已被改過就回傳 None，由呼叫端補償。"""
    await _lock_trip(con, cid)
    c = await _load(con, cid, lock=True)
    broken = c["impact"]["broken"]
    # 鎖住航班列：和「航班異動」排隊，要嘛這裡看得到新狀態，要嘛那邊的扇出看得到這位旅客
    now = {r["id"]: r for r in await con.fetch(
        "SELECT id, rev, status, est_dep FROM flights WHERE id=ANY($1) ORDER BY id FOR SHARE", [x.id for x in p.itinerary.legs])}
    if c["version"] != c["trip_version"] or validate(trip, p, broken):
        return None
    r = await con.execute("UPDATE trips SET doc=$2, version=version+1 WHERE id=$1 AND version=$3",
                          c["trip_id"], apply_plan(trip, p).model_dump(mode="json"), c["trip_version"])
    if r.endswith(" 0"):
        return None
    if rebooked:
        old = trip.get(broken).flight_ids
        await con.execute("DELETE FROM trip_flights WHERE trip_id=$1 AND flight_id=ANY($2)", c["trip_id"], old)
        await con.executemany("INSERT INTO trip_flights VALUES ($1,$2) ON CONFLICT DO NOTHING",
                              [(x.id, c["trip_id"]) for x in p.itinerary.legs])
        await enqueue(con, "release", f"release:{cid}", {"case_id": cid, "legs": old, "party": trip.party}, 50)
    await con.execute("UPDATE cases SET status='done', messages=$2, done_at=now() WHERE id=$1", cid, draft_messages(trip, p))
    for x in p.itinerary.legs:                               # 規劃之後又有明顯異動：補開一案
        f = now[x.id]
        if f["status"] == "cancelled" or abs(datetime.fromisoformat(f["est_dep"]) - x.dep) >= timedelta(minutes=MATERIAL_MIN):
            await open_cases(con, [c["trip_id"]], x.id, f["rev"], 5)
    # 同一趟行程的其他案件是依舊行程算的，全部重排
    others = await con.fetch("""SELECT id, round FROM cases WHERE trip_id=$1 AND id<>$2 AND flight_id<>ALL($3)
                                AND status IN ('planning','awaiting_choice','no_option','expired','failed') ORDER BY id FOR UPDATE""",
                             c["trip_id"], cid, [x.id for x in p.itinerary.legs] if rebooked else [])
    for o in others:
        await replan(con, o["id"], o["round"], "sibling")
    await ctx.finish(con)
    return [o["id"] for o in others]


async def execute(ctx: Ctx) -> None:
    """訂位 saga：逐段訂位 → 更新行程；任何一步不成立，就取消已訂的部分。"""
    cid, rnd, air = ctx.payload["case_id"], ctx.payload["round"], ctx.deps.airline
    async with ctx.pool.acquire() as con:
        c = await _load(con, cid)
        started = await con.fetchval("SELECT 1 FROM job_steps WHERE job_id=$1 LIMIT 1", ctx.id)
    if c is None or c["status"] != "executing" or c["round"] != rnd:
        return
    changed = c["version"] != c["trip_version"]
    if changed and ctx.token == 1 and not started:           # 還沒花錢就發現行程變了
        async with ctx.tx(finish=True) as con:
            await replan(con, cid, rnd, "trip_changed")
        await ctx.deps.bus.publish(cid, "planning")
        return
    trip = Trip.model_validate(c["doc"])
    p = Plan.model_validate(next(o for o in c["options"] if o["id"] == c["chosen"])["plan"])
    legs = [] if p.itinerary.own else p.itinerary.legs
    key = lambda x: f"case:{cid}:{rnd}:{x.id}"

    failed = "trip_changed" if changed else None             # 重試時才發現：前一次可能已經訂了，走補償
    for x in legs if failed is None else []:
        async def call(x=x):
            for _i in range(3):
                try:
                    return await air.book(key(x), x, trip.party)
                except ProviderTimeout:
                    if not air.idempotent:
                        return {"status": "unknown"}         # 不可重送：可能會訂到兩張
            raise ProviderTimeout(key(x))                    # 交給任務重試，仍用同一個 key
        r = await ctx.step(f"book:{x.id}", call)
        if r["status"] == "unknown":
            async with ctx.tx(finish=True) as con:
                await con.execute("UPDATE cases SET status='needs_review' WHERE id=$1", cid)
                await notify.queue(con, cid, "needs_review")
            await ctx.deps.bus.publish(cid, "needs_review")
            return
        if r["status"] != "confirmed":
            failed = r["reason"] or "flight_changed"
            break

    if failed is None:
        async with ctx.tx() as con:
            done = await _commit(ctx, con, cid, trip, p, bool(legs))
        if done is not None:
            for i in [cid, *done]:
                await ctx.deps.bus.publish(i, "done" if i == cid else "planning")
            return
        failed = "trip_changed"

    for x in legs:                                           # 補償：取消可重複執行，沒訂到的也留下作廢紀錄
        async def undo(x=x):
            for _ in range(5):
                try:
                    await air.cancel(key(x))
                    return True
                except ProviderTimeout:
                    pass
            raise ProviderTimeout(key(x))
        await ctx.step(f"cancel:{x.id}", undo)
    async with ctx.tx(finish=True) as con:
        await replan(con, cid, rnd, failed)
    await ctx.deps.bus.publish(cid, "planning")


async def compensate(ctx: Ctx) -> None:
    """訂位任務重試耗盡時的收尾：確定沒有留下孤兒訂位，才告訴使用者失敗。"""
    for k in ctx.payload["keys"]:
        await ctx.deps.airline.cancel(k)
    async with ctx.tx(finish=True) as con:
        r = await con.execute("UPDATE cases SET status='failed' WHERE id=$1 AND status='executing'", ctx.payload["case_id"])
        if r.endswith("1"):
            await notify.queue(con, ctx.payload["case_id"], "failed")
    await ctx.deps.bus.publish(ctx.payload["case_id"], "failed")


async def release(ctx: Ctx) -> None:
    for i in ctx.payload["legs"]:
        await ctx.deps.airline.release(f"release:{ctx.payload['case_id']}:{i}", i, ctx.payload["party"])


async def expire(ctx: Ctx) -> None:
    async with ctx.tx(finish=True) as con:
        r = await con.execute("UPDATE cases SET status='expired' WHERE id=$1 AND round=$2 AND status='awaiting_choice'",
                              ctx.payload["case_id"], ctx.payload["round"])
    if r.endswith("1"):
        await ctx.deps.bus.publish(ctx.payload["case_id"], "expired")


async def on_dead(con, job: dict) -> None:
    cid = job["payload"].get("case_id")
    if job["kind"] == "plan":
        await con.execute("UPDATE cases SET status='failed' WHERE id=$1 AND status='planning'", cid)
    elif job["kind"] == "execute":
        c = await con.fetchrow("SELECT options, chosen, round FROM cases WHERE id=$1", cid)
        opt = next(o for o in c["options"] if o["id"] == c["chosen"])
        keys = [] if opt["own"] else [f"case:{cid}:{c['round']}:{x['id']}" for x in opt["plan"]["itinerary"]["legs"]]
        await enqueue(con, "compensate", f"compensate:{cid}:{c['round']}", {"case_id": cid, "keys": keys}, 2)
    elif job["kind"] == "settle":
        await con.execute("UPDATE cases SET status='needs_review' WHERE id=$1 AND status='executing'", cid)
    elif job["kind"] == "compensate":                        # 連取消都確認不了：不能說「沒訂到」
        r = await con.execute("UPDATE cases SET status='needs_review' WHERE id=$1 AND status='executing'", cid)
        if r.endswith("1"):
            await notify.queue(con, cid, "needs_review")
    elif job["kind"] == "notify":
        await con.execute("UPDATE notifications SET status='failed' WHERE id=$1 AND status='queued'", job["payload"]["notification_id"])


HANDLERS = {"fanout": fanout, "plan": plan, "execute": execute, "compensate": compensate, "release": release, "expire": expire,
            "recheck": recheck, "refine": refine, "settle": record_booking, "notify": notify.deliver, "cleanup": cleanup,
            "summarize": summarize}
