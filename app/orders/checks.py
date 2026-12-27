"""行程檢查：找出衝突、銜接太趕、缺住宿、快到期的免費取消。純規則，結果可以重現。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from ..planning import airports
from ..planning.domain import Trip


def check_trip(trip: Trip, now: datetime | None = None) -> list[dict]:
    now, out = now or datetime.now(UTC), []
    add = lambda level, title, detail, *b: out.append({"level": level, "title": title, "detail": detail, "bookings": [x.id for x in b]})
    line = sorted((b for b in trip.bookings if b.kind != "hotel"), key=lambda b: b.start)
    hm = lambda t: f"{t.month}/{t.day} {t:%H:%M}"

    for i, a in enumerate(line):
        for b in line[i + 1:]:
            if b.start < a.end:
                add("bad", "時間重疊", f"「{a.title}」{hm(a.end)} 才結束，「{b.title}」{hm(b.start)} 就開始", a, b)
    for a, b in zip(line, line[1:]):
        gap = int((b.start - a.end).total_seconds() // 60)
        if gap < 0:
            continue
        if b.kind == "flight" and gap < 120:
            add("warn", "趕飛機的時間偏短", f"「{a.title}」結束到起飛只有 {gap} 分鐘，國際線建議至少 120 分鐘", a, b)
        elif a.kind == "flight" and b.kind != "flight" and gap < 60:
            add("warn", "下飛機後的時間偏短", f"降落後 {gap} 分鐘就要開始「{b.title}」，入境和領行李通常要一小時", a, b)
    fl = [b for b in line if b.kind == "flight"]
    for a, b in zip(fl, fl[1:]):
        if a.dest and b.origin and airports.known(a.dest) and airports.known(b.origin) and airports.DB[a.dest]["city"] != airports.DB[b.origin]["city"]:
            between = [x for x in line if a.end <= x.start and x.end <= b.start and x.kind in ("train", "bus", "transfer")]
            if not between:
                add("info", "兩班飛機的城市不同", f"抵達{airports.name(a.dest)}，但下一班從{airports.name(b.origin)}出發，中間沒有交通訂單", a, b)

    # 每個當地午夜都要有住宿，或正在搭車、搭飛機
    hotels = [b for b in trip.bookings if b.kind == "hotel"]
    if line and len(trip.bookings) > 1:
        first = fl[0].end if fl else min(b.start for b in trip.bookings)
        last = fl[-1].start if len(fl) > 1 else max(b.end for b in trip.bookings)
        night, empty, twice = first.replace(hour=23, minute=59, second=0, microsecond=0), [], []
        while night < last and len(empty) < 60:
            on = [h for h in hotels if h.start.date() <= night.date() and night < h.end]
            moving = [b for b in line if b.start <= night + timedelta(hours=2) and night + timedelta(hours=2) < b.end]
            if not on and not moving:
                empty.append(night.date())
            if len(on) > 1:
                twice.append((night.date(), on))
            night += timedelta(days=1)
        if empty:
            add("warn", "有幾晚沒有住宿", f"{'、'.join(f'{d.month}/{d.day}' for d in empty[:6])}{' 等' if len(empty) > 6 else ''} 沒有找到住宿訂單")
        for d, hs in twice[:1]:
            add("warn", "同一晚訂了兩間住宿", f"{d.month}/{d.day} 有「{hs[0].title}」和「{hs[1].title}」", *hs[:2])

    for b in trip.bookings:
        if b.cancel_by and now < b.cancel_by < now + timedelta(days=7):
            add("warn", "免費取消快到期", f"「{b.title}」可免費取消到 {hm(b.cancel_by)}", b)
    bare = [b for b in trip.bookings if not b.ref and b.kind in ("flight", "train", "bus", "hotel", "activity")]
    if bare:
        add("info", "缺少訂單編號", f"{len(bare)} 筆訂單沒有編號，出狀況時較難查詢", *bare)
    return sorted(out, key=lambda x: ("bad", "warn", "info").index(x["level"]))
