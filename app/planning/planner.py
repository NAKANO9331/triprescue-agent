"""確定性規劃器：給定替代航程，用分支定界找出損失最小的下游調整。

LLM 不負責算時間和錢。每個延不下去的預訂只有兩條路（延後或放棄），
而貪婪地「能延就延」並不正確：延後晚餐可能害更重要的表演趕不上。
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from .domain import MIN_CONNECT, Booking, Change, Hours, Itinerary, Leg, Plan, Trip, in_hours, validate
from .ground import LINKS, NAMES, group

DROP_WEIGHT = 700          # 每一級重要度的懲罰
DELAY_PER_HOUR = 150
LATE_ARRIVAL = 2500
OVERNIGHT = 3000           # 要在機場等到天亮
CONNECTION = 600           # 每多轉一次
BAG_UNKNOWN, BAG_NONE, STALE = 800, 2500, 1000
MAX_LAYOVER = timedelta(hours=6)


def _ceil15(t: datetime) -> datetime:
    extra = (t.minute % 15) * 60 + t.second + t.microsecond / 1e6
    return t if extra == 0 else t + timedelta(seconds=900 - extra)


def next_slot(hours: Hours | None, t: datetime) -> datetime:
    """t 之後最早可以開始的時間；末班車過了就等到隔天首班。"""
    t = _ceil15(t)
    if in_hours(hours, t):
        return t
    for day in range(3):
        base = t.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=day)
        for a, _ in sorted(hours):
            c = base + timedelta(hours=int(a[:2]), minutes=int(a[3:]))
            if c >= t:
                return c
    raise ValueError("營運時段是空的")


def drop_cost(b: Booking) -> int:
    return b.cost + b.priority * DROP_WEIGHT


def max_age(dep: datetime, now: datetime) -> timedelta:
    """離起飛越近，能容忍的資料年齡越短。"""
    h = (dep - now).total_seconds() / 3600
    return timedelta(hours=6) if h > 48 else timedelta(hours=1) if h > 24 else \
        timedelta(minutes=15) if h > 6 else timedelta(minutes=5)


def is_stale(leg: Leg, now: datetime) -> bool:
    return leg.checked_at is None or now - leg.checked_at > max_age(leg.dep, now)


def find_itineraries(legs: list[Leg], origin: str, dest: str, party: int) -> tuple[list[Itinerary], dict[str, int]]:
    """直飛、鄰近機場、一次轉機。回傳 (可用航程, 被排除的原因統計)。"""
    src, dst = set(group(origin)), set(group(dest))
    cand = [Itinerary(legs=[x]) for x in legs if x.origin in src and x.dest in dst]
    second: dict[str, list[Leg]] = {}
    for y in legs:
        if y.dest in dst and y.origin not in src:
            second.setdefault(y.origin, []).append(y)
    for x in legs:
        if x.origin in src and x.dest not in dst:
            for y in second.get(x.dest, []):
                if timedelta(minutes=MIN_CONNECT) <= y.dep - x.arr <= MAX_LAYOVER:
                    cand.append(Itinerary(legs=[x, y]))
    ok, why = [], {}
    for c in cand:
        p = c.problems(party)
        if p:
            why[p[0]] = why.get(p[0], 0) + 1
        else:
            ok.append(c)
    return ok, why


def repair(trip: Trip, broken_id: str, it: Itinerary, now: datetime | None = None) -> Plan | None:
    if it.problems(trip.party):
        return None
    now = now or datetime.now(UTC)
    order, preds = trip.topo(), trip.preds()
    broken = trip.get(broken_id)
    before = {e.src for e in trip.edges if e.dst == broken_id}
    after = {e.dst for e in trip.edges if e.src == broken_id}
    best: tuple[float, list[Change]] | None = None

    def ground(b: Booking):
        """接送的機場若和新航程不同，要換成另一條路線。回傳 None 表示沒有資料。"""
        port = it.dest if b.id in after else it.origin if b.id in before else None
        if b.kind != "transfer" or not b.airport or port in (None, b.airport):
            return False
        return LINKS.get((port, b.area)) and (port, LINKS[(port, b.area)])

    def walk(i: int, end: dict[str, datetime], cost: float, ch: list[Change]) -> None:
        nonlocal best
        if best is not None and cost >= best[0]:
            return
        if i == len(order):
            best = (cost, ch)
            return
        b = order[i]
        base = {"booking_id": b.id, "title": b.title, "kind": b.kind, "old_start": b.start, "old_end": b.end}
        # end[x]：x 結束的時間；若 x 被放棄，則是前一站結束的時間（不必再移動到 x）
        ready = max((end[e.src] + timedelta(minutes=e.buffer_min) for e in preds[b.id]), default=None)
        if b.id == broken_id:
            if ready is not None and it.dep < ready:
                return
            c = Change(**base, action="replace", new_start=it.dep, new_end=it.arr, fee=it.fare_diff * trip.party,
                       new_title=f"{it.code} {NAMES.get(it.origin, it.origin)} → {NAMES.get(it.dest, it.dest)}")
            walk(i + 1, end | {b.id: it.arr}, cost, ch + [c])
            return
        g = ground(b)
        if g is None:
            return                                   # 換了機場卻不知道怎麼進城：不猜
        if g is False and (ready is None or b.start >= ready):
            walk(i + 1, end | {b.id: b.end}, cost, ch)
            return
        hours = g[1].hours if g else b.hours
        want = b.start if ready is None else max(ready, b.start)
        new = b.start if want == b.start and in_hours(hours, want) else next_slot(hours, want.astimezone(b.start.tzinfo))
        if new == b.start or (b.latest_start is not None and new <= b.latest_start):
            wait = OVERNIGHT if b.kind == "transfer" and new - want > timedelta(hours=3) else 0
            if g:
                port, link = g
                new_end, fee = new + timedelta(minutes=link.minutes), link.cost * trip.party
                c = Change(**base, action="swap", new_start=new, new_end=new_end, fee=fee, airport=port,
                           hours=link.hours, new_title=f"{link.title}到{b.area}" if b.id in after else f"{b.area}到{link.title}")
                add = fee + b.cost
            else:
                new_end = b.end if b.kind == "hotel" else new + (b.end - b.start)
                c = Change(**base, action="shift", new_start=new, new_end=new_end, fee=b.change_fee)
                add = b.change_fee
            if new_end > new:
                walk(i + 1, end | {b.id: new_end}, cost + add + wait, ch + [c])
        if not b.locked:
            passed = max((end[e.src] for e in preds[b.id]), default=b.start)
            walk(i + 1, end | {b.id: passed}, cost + drop_cost(b), ch + [Change(**base, action="drop")])

    walk(0, {}, 0.0, [])
    if best is None:
        return None
    cost, changes = best
    p = trip.prefs
    delay = int((it.arr - broken.end).total_seconds() // 60)
    extra = sum(c.fee for c in changes)
    gone = [trip.get(c.booking_id) for c in changes if c.action in ("drop", "swap")]
    score = cost + it.fare_diff * trip.party + max(delay, 0) / 60 * DELAY_PER_HOUR + CONNECTION * (len(it.legs) - 1)
    warn = []
    if it.arr.hour >= p.latest_arrival_hour or it.arr.hour < 5:
        score += LATE_ARRIVAL
        warn.append("比你希望的時間晚到")
    if extra > p.max_extra_cost:
        score += extra - p.max_extra_cost
        warn.append("超過加價上限")
    if p.needs_checked_bag and not it.own:
        if it.bag_kg is None:
            score += BAG_UNKNOWN
            warn.append("託運行李額度未知，訂位前請確認")
        elif it.bag_kg == 0:
            score += BAG_NONE
            warn.append("不含託運行李，要另外加購")
    if any(is_stale(x, now) for x in it.legs):
        score += STALE
        warn.append("航班資料較舊，改搭前會重新確認")
    for c in changes:
        b = trip.get(c.booking_id)
        if c.action == "shift" and b.hours is None and b.kind in ("meal", "activity", "transfer"):
            warn.append(f"{b.title} 的營業時間未知，請先詢問")
        if c.action in ("shift", "swap") and b.kind == "transfer" and c.new_start.date() > it.arr.date() \
                and b.id in after:
            warn.append("抵達時已沒有接駁車，要等到隔天早上")
    plan = Plan(itinerary=it, changes=changes, extra_cost=extra, lost_value=sum(b.cost for b in gone),
                dropped=sum(c.action == "drop" for c in changes), delay_min=delay, warnings=warn, score=round(score, 1))
    return None if validate(trip, plan, broken_id) else plan


def top_plans(plans: list[Plan], k: int = 3) -> list[Plan]:
    """挑出彼此真的有差別的方案：綜合最佳、最早到、最省錢，不足再依分數補。"""
    if not plans:
        return []
    picks = [min(plans, key=lambda p: p.score),
             min(plans, key=lambda p: (p.itinerary.arr, p.score)),
             min(plans, key=lambda p: (p.extra_cost + p.lost_value, p.score))]
    picks += sorted(plans, key=lambda p: p.score)
    out, seen = [], set()
    for p in picks:
        if p.itinerary.id not in seen:
            seen.add(p.itinerary.id)
            out.append(p)
    return out[:k]


def labels(plans: list[Plan]) -> list[str]:
    """標籤由程式依實際數字判定，避免 LLM 說錯「最便宜」。"""
    out = []
    for p in plans:
        tag = []
        if p.score == min(x.score for x in plans):
            tag.append("綜合最佳")
        if p.itinerary.arr == min(x.itinerary.arr for x in plans):
            tag.append("最早抵達")
        if p.extra_cost + p.lost_value == min(x.extra_cost + x.lost_value for x in plans):
            tag.append("花費最少")
        out.append("・".join(tag) or "備選")
    return out
