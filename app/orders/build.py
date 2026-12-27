"""把確認過的訂單放進行程，並維護先後依賴。純函式，不碰資料庫。"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta

from ..planning import airports
from ..planning.domain import Booking, Edge, Trip
from .model import Confirmed

BUFFER = {"flight": 60, "transfer": 15, "train": 15, "bus": 15, "activity": 30, "meal": 30}
HOME = "Asia/Taipei"
BY_CURRENCY = {"JPY": "Asia/Tokyo", "KRW": "Asia/Seoul", "HKD": "Asia/Hong_Kong", "THB": "Asia/Bangkok", "SGD": "Asia/Singapore", "GBP": "Europe/London", "EUR": "Europe/Paris",
               "CNY": "Asia/Shanghai", "MYR": "Asia/Kuala_Lumpur", "VND": "Asia/Ho_Chi_Minh"}


def where(trip: Trip | None, naive: datetime, d: Confirmed, peers: list[Confirmed]) -> str:
    """這個時間人在哪個時區：先看前一班飛機飛到哪裡，沒有飛機就看幣別。"""
    legs = [(b.start.replace(tzinfo=None), b.end.replace(tzinfo=None), b.origin, b.dest) for b in (trip.bookings if trip else []) if b.kind == "flight" and airports.known(b.dest)]
    legs += [(datetime.fromisoformat(p.start), datetime.fromisoformat(p.end), p.origin, p.dest) for p in peers if p.kind == "flight" and p.end and airports.known(p.dest)]
    legs.sort()
    before = [x for x in legs if x[1] <= naive]
    if before:
        return airports.zone(before[-1][3])
    if legs:
        return airports.zone(legs[0][2])
    return next((BY_CURRENCY[x.currency] for x in (d, *peers) if x.currency in BY_CURRENCY), HOME)


def to_booking(d: Confirmed, bid: str, trip: Trip | None, peers: list[Confirmed], flight_id=None) -> Booking:
    s, e = datetime.fromisoformat(d.start), datetime.fromisoformat(d.end) if d.end else None
    extra = {k: getattr(d, k) for k in ("ref", "vendor", "seat", "place", "price", "currency")}
    if d.kind == "flight":
        if not (airports.known(d.origin) and airports.known(d.dest)) or not d.flight_code:
            raise ValueError(f"「{d.title}」需要航班編號和正確的機場三碼")
        if not e:
            raise ValueError(f"「{d.flight_code}」需要抵達時間")
        s, e, zone = airports.localize(s, airports.zone(d.origin)), airports.localize(e, airports.zone(d.dest)), airports.zone(d.origin)
        title = f"{d.flight_code} {airports.name(d.origin)} → {airports.name(d.dest)}"
    else:
        here = where(trip, s, d, peers)
        zone = d.zone or here
        if zone == "UTC" and here != "UTC":                   # 行事曆常用世界標準時間記錄，換成當地時間才看得懂
            z = lambda t: airports.localize(t, "UTC").astimezone(airports.localize(t, here).tzinfo)
            s, e, zone = z(s), z(e) if e else None, here
        else:
            s, e = airports.localize(s, zone), airports.localize(e, zone) if e else None
        title = d.title
        if e is None:
            raise ValueError(f"「{d.title}」需要結束時間")
    if e <= s:
        raise ValueError(f"「{title}」的結束時間必須晚於開始時間")
    flight = d.kind == "flight"
    return Booking(id=bid, kind=d.kind, title=title, start=s, end=e, cost=d.cost, priority=d.priority, locked=flight or d.kind == "hotel",
                   latest_start=s + timedelta(minutes=d.flexible_min) if d.flexible_min and not flight else None,
                   flight_ids=[flight_id(d)] if flight and flight_id else [], origin=d.origin, dest=d.dest, zone=zone,
                   cancel_by=airports.localize(datetime.fromisoformat(d.cancel_by), zone) if d.cancel_by else None, **extra)


def attach(trip: Trip, b: Booking) -> Trip:
    """插入一筆預訂，並和時間上最近的前後項目建立依賴。"""
    line = [x for x in trip.bookings if x.kind != "hotel"]
    if b.kind != "hotel":
        clash = [x for x in line if not x.loose and x.start < b.end and b.start < x.end]
        if b.kind == "flight" and any(x.kind == "flight" for x in clash):
            raise ValueError(f"「{b.title}」和「{next(x.title for x in clash if x.kind == 'flight')}」的飛行時間重疊")
        if b.kind == "flight":                                # 飛機不能讓步，重疊的那一方改成不佔時段
            trip = trip.model_copy(update={"bookings": [x.model_copy(update={"loose": True}) if x in clash else x for x in trip.bookings]})
            line = [x for x in trip.bookings if x.kind != "hotel"]
        elif clash:                                           # 例如整天有效的票券：保留，但不佔時段，由行程檢查提醒
            b = b.model_copy(update={"loose": True})
    solid = [x for x in line if not x.loose]
    prev = max((x for x in solid if x.end <= b.start), key=lambda x: x.end, default=None)
    after = min((x for x in solid if x.start >= b.end), key=lambda x: x.start, default=None) if b.kind != "hotel" else None
    edges = list(trip.edges)
    for a, z in ((prev, b), (b, after)):
        if a and z:
            gap = int((z.start - a.end).total_seconds() // 60)
            edges.append(Edge(src=a.id, dst=z.id, buffer_min=min(120 if z.kind == "flight" else BUFFER.get(a.kind, 30), gap)))      # 原行程比預設緊湊時，以原行程為準
    return trip.model_copy(update={"bookings": sorted([*trip.bookings, b], key=lambda x: x.start), "edges": edges})


def detach(trip: Trip, bid: str) -> Trip:
    """移除一筆預訂；它前後的項目改為直接相連，依賴才不會消失。"""
    ins, outs = [e for e in trip.edges if e.dst == bid], [e for e in trip.edges if e.src == bid]
    edges = [e for e in trip.edges if bid not in (e.src, e.dst)]
    have = {(e.src, e.dst) for e in edges}
    edges += [Edge(src=i.src, dst=o.dst, buffer_min=o.buffer_min) for i in ins for o in outs if (i.src, o.dst) not in have]
    return trip.model_copy(update={"bookings": [b for b in trip.bookings if b.id != bid], "edges": edges})


def new_id() -> str:
    return "b" + secrets.token_hex(4)


def build_trip(items: list[Confirmed], title: str, party: int, flight_id=None) -> Trip:
    if not items:
        raise ValueError("至少要有一筆訂單")
    trip = Trip(title=title, party=party, bookings=[], edges=[])
    bs = [to_booking(d, f"b{i}", None, items, flight_id) for i, d in enumerate(sorted(items, key=lambda d: d.start))]
    for b in sorted(bs, key=lambda b: (b.kind != "flight", b.start)):       # 先放飛機，其他項目配合它
        trip = attach(trip, b)
    return trip
