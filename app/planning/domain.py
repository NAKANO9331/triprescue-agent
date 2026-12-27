"""行程的領域模型、影響分析，以及與規劃器互相獨立的驗證器。"""
from __future__ import annotations

import heapq
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field, model_validator

Kind = Literal["flight", "train", "bus", "transfer", "hotel", "activity", "meal"]
Hours = list[tuple[str, str]]      # 每天可「開始」的時段，例如 [("06:00", "23:00")]；跨夜請拆成兩段
MIN_CONNECT = 90                   # 轉機最少分鐘數
OWN_CONNECT = 60                   # 原本就買好的聯程，放寬到 60


class Booking(BaseModel):
    id: str
    kind: Kind
    title: str
    start: datetime
    end: datetime
    cost: int = Field(0, ge=0)            # 全體已付、取消就損失的金額
    latest_start: datetime | None = None  # 可延後到幾點；None 代表時間固定
    hours: Hours | None = None            # None 代表「不知道」，不是「全天」
    change_fee: int = Field(0, ge=0)
    priority: int = Field(3, ge=1, le=5)
    locked: bool = False                  # 不可放棄（例如回程班機）
    flight_ids: list[str] = []            # 航班的每一段
    airport: str | None = None            # 接送：連接哪個機場
    area: str | None = None               # 接送：連接哪個地區
    loose: bool = False                   # 和別的項目重疊，不佔時段（例如整天有效的票券）
    # 以下是訂單資料，重排時不會用到
    ref: str | None = None
    vendor: str | None = None
    seat: str | None = None
    place: str | None = None
    origin: str | None = None
    dest: str | None = None
    zone: str | None = None
    price: float | None = None
    currency: str | None = None
    cancel_by: datetime | None = None

    @property
    def spans(self) -> bool:              # 飯店是一段期間，不參與重疊檢查
        return self.kind == "hotel" or self.loose

    @model_validator(mode="after")
    def _order(self):
        if self.end <= self.start:
            raise ValueError(f"{self.title} 的結束時間必須晚於開始時間")
        return self


class Edge(BaseModel):
    """dst 必須在 src 結束後至少 buffer_min 分鐘才能開始。"""
    src: str
    dst: str
    buffer_min: int = 0


class Prefs(BaseModel):
    max_extra_cost: int = Field(20000, ge=0, le=10_000_000)
    latest_arrival_hour: int = Field(23, ge=0, le=24)
    needs_checked_bag: bool = False
    note: str = Field("", max_length=500)   # 使用者的自由文字，只給 LLM 參考


class Trip(BaseModel):
    title: str
    party: int = Field(1, ge=1, le=9)
    bookings: list[Booking]
    edges: list[Edge]
    prefs: Prefs = Prefs()

    def get(self, bid: str) -> Booking:
        return next(b for b in self.bookings if b.id == bid)

    def by_flight(self, fid: str) -> Booking | None:
        return next((b for b in self.bookings if fid in b.flight_ids), None)

    def preds(self) -> dict[str, list[Edge]]:
        out: dict[str, list[Edge]] = {b.id: [] for b in self.bookings}
        for e in self.edges:
            out[e.dst].append(e)
        return out

    def topo(self) -> list[Booking]:
        by_id = {b.id: b for b in self.bookings}
        indeg = {b.id: 0 for b in self.bookings}
        succ: dict[str, list[str]] = {b.id: [] for b in self.bookings}
        for e in self.edges:
            indeg[e.dst] += 1
            succ[e.src].append(e.dst)
        heap = [(by_id[i].start, i) for i, d in indeg.items() if d == 0]
        heapq.heapify(heap)
        order = []
        while heap:
            _, i = heapq.heappop(heap)
            order.append(by_id[i])
            for j in succ[i]:
                indeg[j] -= 1
                if indeg[j] == 0:
                    heapq.heappush(heap, (by_id[j].start, j))
        if len(order) != len(self.bookings):
            raise ValueError("行程依賴關係有循環")
        return order


class Leg(BaseModel):
    """一段航班的最新已知狀態。None 一律表示「不知道」。"""
    id: str
    code: str
    origin: str
    dest: str
    dep: datetime
    arr: datetime
    fare_diff: int | None = None          # 每人差價
    seats_left: int | None = None
    bag_kg: int | None = None
    status: Literal["scheduled", "delayed", "cancelled"] = "scheduled"
    conflict: bool = False                # 不同來源說法不一
    source: str = "sim"
    checked_at: datetime | None = None
    rev: int = 0


class Itinerary(BaseModel):
    legs: list[Leg] = Field(min_length=1)
    own: bool = False                     # 使用者原本就有位子

    @property
    def id(self) -> str:
        return "own" if self.own else "+".join(x.id for x in self.legs)

    @property
    def code(self) -> str:
        return " ＋ ".join(x.code for x in self.legs)

    @property
    def dep(self) -> datetime:
        return self.legs[0].dep

    @property
    def arr(self) -> datetime:
        return self.legs[-1].arr

    @property
    def origin(self) -> str:
        return self.legs[0].origin

    @property
    def dest(self) -> str:
        return self.legs[-1].dest

    @property
    def fare_diff(self) -> int | None:
        if self.own:
            return 0
        f = [x.fare_diff for x in self.legs]
        return None if None in f else sum(f)

    @property
    def bag_kg(self) -> int | None:
        b = [x.bag_kg for x in self.legs]
        return None if None in b else min(b)

    def problems(self, party: int) -> list[str]:
        """不能拿來訂的理由；空清單才可列入候選。"""
        out = []
        if any(x.status == "cancelled" for x in self.legs):
            out.append("航班已取消")
        if any(x.conflict for x in self.legs):
            out.append("來源說法不一")
        if not self.own:
            if self.fare_diff is None:
                out.append("票價未知")
            if any(x.seats_left is None for x in self.legs):
                out.append("座位未知")
            elif any(x.seats_left < party for x in self.legs):
                out.append("座位不足")
        need = OWN_CONNECT if self.own else MIN_CONNECT
        for a, b in zip(self.legs, self.legs[1:]):
            if a.dest != b.origin or b.dep < a.arr + timedelta(minutes=need):
                out.append("轉機銜接不上")
        return out


class Change(BaseModel):
    booking_id: str
    title: str
    kind: Kind
    action: Literal["replace", "swap", "shift", "drop"]
    old_start: datetime
    old_end: datetime
    new_start: datetime | None = None
    new_end: datetime | None = None
    new_title: str | None = None
    airport: str | None = None
    hours: Hours | None = None
    fee: int = 0


class Plan(BaseModel):
    itinerary: Itinerary
    changes: list[Change]
    extra_cost: int       # 全體要多付的錢：票價差＋改期費＋重買的接送
    lost_value: int       # 放棄或作廢項目的已付金額
    dropped: int
    delay_min: int
    warnings: list[str] = []
    score: float          # 越低越好


def in_hours(hours: Hours | None, t: datetime) -> bool:
    if hours is None:
        return True
    m = t.hour * 60 + t.minute
    mins = lambda s: int(s[:2]) * 60 + int(s[3:])
    return any(mins(a) <= m <= mins(b) for a, b in hours)


def impact(trip: Trip, broken_id: str) -> dict:
    """沿依賴圖找出所有會被牽動的預訂（尚未決定替代航班之前）。"""
    succ: dict[str, list[str]] = {}
    for e in trip.edges:
        succ.setdefault(e.src, []).append(e.dst)
    seen, stack = {broken_id}, [broken_id]
    while stack:
        for j in succ.get(stack.pop(), []):
            if j not in seen:
                seen.add(j)
                stack.append(j)
    order = [b for b in trip.topo() if b.id in seen]
    return {"broken": broken_id, "at_risk": [b.id for b in order if b.id != broken_id],
            "value_at_risk": sum(b.cost for b in order if b.id != broken_id)}


def apply_plan(trip: Trip, plan: Plan) -> Trip:
    ch = {c.booking_id: c for c in plan.changes}
    kept = []
    for b in trip.bookings:
        c = ch.get(b.id)
        if c is None:
            kept.append(b)
            continue
        if c.action == "drop":
            continue
        upd: dict = {"start": c.new_start, "end": c.new_end}
        if c.new_title:
            upd["title"] = c.new_title
        if c.action == "replace":
            upd |= {"flight_ids": [x.id for x in plan.itinerary.legs], "origin": plan.itinerary.origin, "dest": plan.itinerary.dest}
            if not plan.itinerary.own:                       # 換了航班，舊的訂位代號和座位不再有效
                upd |= {"ref": None, "seat": None, "price": None, "currency": None, "cancel_by": None}
        if c.action == "swap":
            upd |= {"airport": c.airport, "hours": c.hours, "cost": c.fee}
        kept.append(b.model_copy(update=upd))
    ids = {b.id for b in kept}
    # 被放棄的項目要「短路」，前後項目的依賴才不會消失
    edges = list(trip.edges)
    for g in [b.id for b in trip.topo() if b.id not in ids]:
        ins, outs = [e for e in edges if e.dst == g], [e for e in edges if e.src == g]
        edges = [e for e in edges if g not in (e.src, e.dst)]
        have = {(e.src, e.dst) for e in edges}
        edges += [Edge(src=i.src, dst=o.dst, buffer_min=o.buffer_min)
                  for i in ins for o in outs if (i.src, o.dst) not in have]
    return trip.model_copy(update={"bookings": kept, "edges": edges})


def validate(trip: Trip, plan: Plan, broken_id: str) -> list[str]:
    """獨立驗證：不信任規劃器，也不信任 LLM。回傳違規清單，空清單才可發布。"""
    bad: list[str] = plan.itinerary.problems(trip.party)
    orig = {b.id: b for b in trip.bookings}
    for c in plan.changes:
        b = orig.get(c.booking_id)
        if b is None:
            bad.append(f"改了不存在的預訂 {c.booking_id}")
        elif c.action == "drop" and b.locked:
            bad.append(f"放棄了不可放棄的 {b.title}")
        elif c.action in ("shift", "swap"):
            if c.new_start != b.start and (b.latest_start is None or c.new_start > b.latest_start):
                bad.append(f"{b.title} 超過可改期時段")
            if c.new_start < b.start:
                bad.append(f"{b.title} 被提前")
            if not in_hours(c.hours if c.action == "swap" else b.hours, c.new_start):
                bad.append(f"{b.title} 改到沒有營運的時間")
    if bad:
        return bad
    if broken_id not in {c.booking_id for c in plan.changes}:
        return ["沒有處理受影響的航班"]
    new = apply_plan(trip, plan)
    at = {b.id: b for b in new.bookings}
    for e in new.edges:
        if at[e.dst].start < at[e.src].end + timedelta(minutes=e.buffer_min):
            bad.append(f"{at[e.src].title} → {at[e.dst].title} 來不及銜接")
        for t, f, port in ((e.dst, e.src, plan.itinerary.dest), (e.src, e.dst, plan.itinerary.origin)):
            if f == broken_id and at[t].kind == "transfer" and at[t].airport and at[t].airport != port:
                bad.append(f"{at[t].title} 的機場不對")
    seq = sorted((b for b in new.bookings if not b.spans), key=lambda b: b.start)
    for a, b in zip(seq, seq[1:]):
        if b.start < a.end:
            bad.append(f"{a.title} 與 {b.title} 重疊")
    return bad
