"""助理與 MCP 共用的查詢。只讀資料，回傳給模型看的精簡格式；模型不能自己補資料。"""
from __future__ import annotations

import re
from datetime import UTC, date, datetime

from ..live.info import Live, LiveError
from ..orders.checks import check_trip
from ..orders.model import LABEL
from ..planning import airports
from ..planning.domain import Booking, Trip

local = lambda t: t.isoformat(timespec="minutes")[:16].replace("T", " ")


def order(b: Booking) -> dict:
    d = {"id": b.id, "kind": b.kind, "type": LABEL[b.kind], "title": b.title, "start": local(b.start), "end": local(b.end), "ref": b.ref, "seat": b.seat,
         "place": b.place, "from": b.origin, "to": b.dest, "vendor": b.vendor, "cost_twd": b.cost or None, "free_cancel_until": b.cancel_by and local(b.cancel_by)}
    return {k: v for k, v in d.items() if v}


def on_day(b: Booking, day: date) -> bool:
    return b.start.date() <= day <= b.end.date() if b.kind == "hotel" else b.start.date() == day


RIDES = {"bus", "train", "transfer"}          # 「巴士」可能是長途巴士，也可能是機場接送


def direction(trip: Trip, b: Booking) -> str | None:
    """機票是去程還是回程：以第一張機票的出發地為準。"""
    legs = sorted((x for x in trip.bookings if x.kind == "flight"), key=lambda x: x.start)
    if b.kind != "flight" or not legs or not b.origin:
        return None
    return "回程" if b.dest == legs[0].origin else "去程" if b.origin == legs[0].origin else None


def mentions(b: Booking, way: str | None, text: str) -> bool:
    """使用者的說法很少和訂單標題一字不差（「隅田川遊船」對「隅田川 夕陽遊船」）：中文只要每個字都出現就算，編號與班次要連續相符。"""
    hay = " ".join(str(x) for x in (b.title, b.ref, b.vendor, b.place, b.airport and airports.name(b.airport), b.area, way, LABEL[b.kind]) if x).lower()
    if text.lower() in hay:
        return True
    parts = re.findall(r"[a-z0-9-]+|[^\sa-z0-9-]+", text.lower())
    return bool(parts) and all(p in hay if p[0].isascii() else set(p) <= set(hay) for p in parts)


def orders(trip: Trip, kind: str | None = None, day: date | None = None, text: str | None = None) -> dict:
    kinds = RIDES if kind in RIDES else {kind}
    ways = {b.id: direction(trip, b) for b in trip.bookings}
    hit = [b for b in trip.bookings if (not kind or b.kind in kinds) and (not day or on_day(b, day)) and (not text or mentions(b, ways[b.id], text))]
    show = lambda bs: [order(b) | ({"direction": ways[b.id]} if ways[b.id] else {}) for b in bs]
    out = {"orders": show(hit), "count": len(hit)}
    rest = [b for b in trip.bookings if b not in hit]
    if not hit and rest:                             # 條件下得太窄時，把全部訂單交給模型判斷，不要直接說沒有
        out |= {"note": "沒有完全符合條件的訂單。以下是全部訂單，請確認其中有沒有使用者問的那一筆；真的沒有才說查不到，不可拿別筆代替。", "all_orders": show(rest)}
    elif rest and (day or text):                     # 日期或關鍵字可能猜錯：只找到一部分時，也讓模型知道還有哪些
        out |= {"other_orders": [{"title": b.title, "start": local(b.start), "end": local(b.end)} for b in rest[:20]],
                "note": "other_orders 不符合這次的條件。使用者問的若是其中一筆，以那一筆回答，需要細節再查一次；不要因為條件沒對到就說沒有。"}
    return out


def duration(minutes: int) -> str:
    """2353 → 「1 天 15 小時」；一小時內才講到分鐘。"""
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    parts = [f"{days} 天"] * bool(days) + [f"{hours} 小時"] * bool(hours) + [f"{mins} 分鐘"] * bool(not days and (mins or not hours))
    return " ".join(parts)


def next_up(trip: Trip, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    going = [b for b in trip.bookings if b.start <= now < b.end]
    after = next((b for b in trip.bookings if b.start > now), None)
    out: dict = {"in_progress": [order(b) for b in going], "next": after and order(after)}
    if after:
        out["starts_in"] = duration(int((after.start - now).total_seconds() // 60))
    return out


def spending(trip: Trip) -> dict:
    by: dict[str, int] = {}
    for b in trip.bookings:
        by[LABEL[b.kind]] = by.get(LABEL[b.kind], 0) + b.cost
    total = sum(by.values())
    return {"total_twd": total, "per_person_twd": round(total / trip.party), "party": trip.party, "by_type_twd": {k: v for k, v in by.items() if v},
            "orders_without_price": sum(b.cost == 0 for b in trip.bookings)}


def checks(trip: Trip) -> dict:
    return {"problems": [{k: c[k] for k in ("level", "title", "detail")} for c in check_trip(trip)]}


async def flights(pool, live: Live, trip: Trip, code: str | None = None) -> dict:
    """系統監控到的狀態，加上機場看板的即時資料。兩者不同時都列出來，不自行選邊。"""
    want = (code or "").replace(" ", "").upper()
    rows = await pool.fetch("SELECT * FROM flights WHERE id=ANY($1) ORDER BY dep", [i for b in trip.bookings for i in b.flight_ids])
    out = []
    for f in rows:
        if want and want not in f["code"].replace(" ", "").upper():
            continue
        x = {"flight": f["code"], "from": airports.name(f["origin"]), "to": airports.name(f["dest"]), "scheduled_departure": local(datetime.fromisoformat(f["sched_dep"])),
             "estimated_departure": local(datetime.fromisoformat(f["est_dep"])), "status": f["status"], "sources_disagree": f["conflict"] or None, "status_source": f["source"],
             "last_checked": f["checked_at"] and f["checked_at"].isoformat(timespec="minutes")}
        if f["source"] != "sim" or not f["code"].startswith(("SKY", "SIM")):         # 虛構航班不必去查真的看板
            try:
                x["airport_board"] = await live.flight(f["code"], f["origin"], datetime.fromisoformat(f["sched_dep"]))
            except LiveError as e:
                x["airport_board"] = str(e)
        out.append({k: v for k, v in x.items() if v is not None})
    return {"flights": out}


async def weather(live: Live, trip: Trip, day: date, city: str | None = None) -> dict:
    if city:
        c = await live.find_city(city)
        name, lat, lon = c["name"], c["lat"], c["lon"]
    else:
        legs = sorted((b for b in trip.bookings if b.kind == "flight" and airports.known(b.dest) and airports.known(b.origin)), key=lambda b: b.start)
        if not legs:
            raise LiveError("行程裡沒有機票，請告訴我是哪個城市")
        before = [b for b in legs if b.end.date() <= day]
        port = before[-1].dest if before else legs[0].origin
        name, (lat, lon) = airports.name(port), airports.spot(port)
    return {"city": name, "date": day.isoformat(), **await live.weather(lat, lon, day)}


async def convert(live: Live, amount: float, a: str, b: str) -> dict:
    rate = await live.rate(a.upper(), b.upper())
    return {"amount": amount, "from": a.upper(), "to": b.upper(), "result": round(amount * rate, 2), "rate": rate}


async def disruptions(pool, user: str, trip_id: int) -> dict:
    from ..routes.common import OPEN, case_view
    out = []
    for r in await pool.fetch("SELECT c.id, f.code FROM cases c JOIN flights f ON f.id=c.flight_id WHERE c.trip_id=$1 AND c.user_id=$2 AND c.status=ANY($3) ORDER BY f.dep", trip_id, user, list(OPEN)):
        c = await case_view(pool, r["id"], user)
        out.append({"flight": r["code"], "status": c["status"], "options": [
            {"flight": o["code"], "depart": o["dep"][:16].replace("T", " "), "arrive": o["arr"][:16].replace("T", " "), "why": o["reason"], "extra_cost_twd": o["plan"]["extra_cost"],
             "forfeited_twd": o["plan"]["lost_value"], "dropped": [x["title"] for x in o["plan"]["changes"] if x["action"] == "drop"], "warnings": o["plan"]["warnings"]}
            for o in c["options"] or [] if not o.get("hidden")]})
    return {"disruptions": out}


def dates_of(trip: Trip) -> tuple[date, date]:
    return min(b.start for b in trip.bookings).date(), max(b.end for b in trip.bookings).date()


