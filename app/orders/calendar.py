"""匯出成行事曆檔（.ics），可以加進手機或 Google 日曆。"""
from __future__ import annotations

from datetime import UTC, datetime

from ..planning.domain import Trip
from .model import LABEL

esc = lambda s: str(s).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r", "").replace("\n", "\\n")
stamp = lambda t: t.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def fold(line: str) -> str:
    """規格要求每行最多 75 個位元組，而且不能把一個中文字切成兩半。"""
    out, cur = [], b""
    for ch in line:
        c = ch.encode()
        if len(cur) + len(c) > 74:
            out.append(cur)
            cur = b" "
        cur += c
    return b"\r\n".join([*out, cur]).decode()


def to_ics(trip: Trip, trip_id: int, now: datetime | None = None) -> str:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//TripRescue//ZH", f"X-WR-CALNAME:{esc(trip.title)}"]
    for b in trip.bookings:
        note = [LABEL[b.kind], *(f"{k}：{v}" for k, v in (("訂單編號", b.ref), ("座位", b.seat), ("訂購平台", b.vendor)) if v)]
        lines += ["BEGIN:VEVENT", f"UID:{trip_id}-{b.id}@triprescue", f"DTSTAMP:{stamp(now or datetime.now(UTC))}", f"DTSTART:{stamp(b.start)}", f"DTEND:{stamp(b.end)}",
                  f"SUMMARY:{esc(b.title)}", f"DESCRIPTION:{esc(chr(10).join(note))}", *([f"LOCATION:{esc(b.place or b.origin)}"] if b.place or b.origin else []), "END:VEVENT"]
    return "\r\n".join(fold(x) for x in [*lines, "END:VCALENDAR"]) + "\r\n"
