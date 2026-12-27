"""讀取訂位檔案：電子郵件、行事曆、PDF、網頁、純文字。

很多訂位信內嵌 schema.org 的結構化資料（電子信箱顯示訂位卡片用的就是它），直接讀取比猜測文字準確，也不需要模型。
"""
from __future__ import annotations

import email
import email.policy
import io
import json
import re
from datetime import datetime, timedelta
from html.parser import HTMLParser

from ..planning import airports
from .model import DEFAULT_MIN

MAX_BYTES, MAX_PAGES = 5 * 1024 * 1024, 30


class Unreadable(ValueError):
    """訊息會直接顯示給使用者。"""


class _Html(HTMLParser):
    BLOCK = {"p", "div", "tr", "li", "h1", "h2", "h3", "h4", "table", "section", "br"}

    def __init__(self):
        super().__init__()
        self.text, self.ld, self._skip, self._ld = [], [], 0, False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self._skip += tag != "head"
            self._ld = tag == "script" and dict(attrs).get("type", "").lower() == "application/ld+json"
            if self._ld:
                self.ld.append("")
        elif tag in self.BLOCK:
            self.text.append("\n")
        elif tag in ("td", "th"):
            self.text.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip, self._ld = max(0, self._skip - 1), False
        elif tag in ("p", "table", "h1", "h2", "h3"):
            self.text.append("\n")

    def handle_data(self, data):
        if self._ld:
            self.ld[-1] += data
        elif not self._skip:
            self.text.append(re.sub(r"\s+", " ", data))


def from_html(html: str) -> tuple[str, list[dict]]:
    p = _Html()
    p.feed(html)
    found = []
    for raw in p.ld:
        try:
            found += reservations(json.loads(raw))
        except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
            continue
    text = re.sub(r"[ \t]+", " ", "".join(p.text))
    return re.sub(r"\n[ \t]*(?:\n[ \t]*)+", "\n\n", text).strip(), found


def _first(x):
    return x[0] if isinstance(x, list) and x else x


def _name(x) -> str | None:
    x = _first(x)
    return (x.get("name") if isinstance(x, dict) else x if isinstance(x, str) else None) or None


def _addr(x) -> str | None:
    x = _first(x)
    a = x.get("address") if isinstance(x, dict) else None
    if isinstance(a, dict):
        a = " ".join(str(a[k]) for k in ("postalCode", "addressCountry", "addressRegion", "addressLocality", "streetAddress") if isinstance(a.get(k), str))
    return a[:200] if isinstance(a, str) and a.strip() else None


def _when(s, d: dict, key: str) -> None:
    """保留當地時間；帶時差的時間同時記下時差，以便換算。"""
    if isinstance(s, str) and s:
        t = datetime.fromisoformat(s.replace("Z", "+00:00"))
        d[key] = t.replace(tzinfo=None).isoformat(timespec="minutes")
        if len(s) <= 10:
            d.setdefault("issues", []).append("信中只有日期，請確認時間")


KIND = {"FlightReservation": "flight", "TrainReservation": "train", "BusReservation": "bus", "LodgingReservation": "hotel", "EventReservation": "activity",
        "FoodEstablishmentReservation": "meal", "TaxiReservation": "transfer"}


def reservations(node) -> list[dict]:
    if isinstance(node, list):
        return [x for n in node for x in reservations(n)]
    if not isinstance(node, dict):
        return []
    if "@graph" in node:
        return reservations(node["@graph"])
    kind = KIND.get(str(_first(node.get("@type"))).split("/")[-1])
    if not kind or "cancel" in str(node.get("reservationStatus", "")).lower():
        return []
    f = _first(node.get("reservationFor")) or {}
    d: dict = {"kind": kind, "ref": node.get("reservationNumber") or node.get("reservationId"), "issues": []}
    vendor = _name(node.get("provider")) or _name(node.get("bookingAgent"))
    if kind == "flight":
        line = _first(f.get("airline") or f.get("provider")) or {}
        num = re.sub(r"^[A-Z0-9]{2}(?=\d{2})\s*", "", str(f.get("flightNumber", ""))) if line.get("iataCode") else str(f.get("flightNumber", ""))
        d |= {"flight_code": f"{line.get('iataCode', '')} {num}".strip(), "origin": (f.get("departureAirport") or {}).get("iataCode"), "dest": (f.get("arrivalAirport") or {}).get("iataCode")}
        d["title"], vendor = d["flight_code"], line.get("name") or vendor
        _when(f.get("departureTime"), d, "start")
        _when(f.get("arrivalTime"), d, "end")
    elif kind in ("train", "bus"):
        a, b = ("departureStation", "arrivalStation") if kind == "train" else ("departureBusStop", "arrivalBusStop")
        d |= {"origin": _name(f.get(a) or f.get("departureStation")), "dest": _name(f.get(b) or f.get("arrivalStation"))}
        d["title"] = " ".join(x for x in (f.get(f"{kind}Company") and _name(f.get(f"{kind}Company")), f.get(f"{kind}Name"), str(f.get(f"{kind}Number") or "")) if x) or f"{d['origin']} → {d['dest']}"
        _when(f.get("departureTime"), d, "start")
        _when(f.get("arrivalTime"), d, "end")
    elif kind == "hotel":
        d |= {"title": _name(f) or "住宿", "place": _addr(f)}
        _when(node.get("checkinDate") or node.get("checkinTime"), d, "start")
        _when(node.get("checkoutDate") or node.get("checkoutTime"), d, "end")
    elif kind == "transfer":
        d |= {"title": "接送", "origin": _name(node.get("pickupLocation")), "place": _addr(node.get("pickupLocation"))}
        _when(node.get("pickupTime"), d, "start")
    else:
        at = f.get("location") if kind == "activity" else f
        d |= {"title": _name(f) or "預約", "place": _addr(at) or (_name(at) if kind == "activity" else None)}
        _when(f.get("startDate") or node.get("startTime"), d, "start")
        _when(f.get("endDate") or node.get("endTime"), d, "end")
    t = _first(node.get("reservedTicket")) or {}
    seat = t.get("ticketedSeat") or {}
    d["seat"] = " ".join(str(x) for x in (seat.get("seatSection"), seat.get("seatRow"), seat.get("seatNumber"), node.get("airplaneSeat")) if x) or None
    price, cur = node.get("totalPrice") or node.get("price"), node.get("priceCurrency")
    if price and cur:
        d |= {"price": float(re.sub(r"[^\d.]", "", str(price)) or 0), "currency": cur}
    d["vendor"] = vendor
    return [{k: v for k, v in d.items() if v not in (None, "")}] if "start" in d else []


def from_ics(raw: str) -> list[dict]:
    """行事曆檔：每個 VEVENT 一筆。"""
    from .rules import KINDS
    out = []
    unesc = lambda s: re.sub(r"\\([\\;,nN])", lambda m: "\n" if m[1] in "nN" else m[1], s)
    for ev in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", re.sub(r"\r?\n[ \t]", "", raw), re.S):
        f = {m[1].upper(): (m[2] or "", unesc(m[3].strip())) for m in re.finditer(r"^([A-Za-z-]+)((?:;[^:\n]*)?):(.*)$", ev, re.M)}
        if "DTSTART" not in f or f.get("STATUS", ("", ""))[1] == "CANCELLED":
            continue
        d: dict = {"issues": []}
        for key, name in (("DTSTART", "start"), ("DTEND", "end")):
            if key not in f:
                continue
            attr, v = f[key]
            t = datetime.strptime(v.rstrip("Z")[:15], "%Y%m%dT%H%M%S" if "T" in v else "%Y%m%d")
            tz = re.search(r"TZID=\"?([^\";]+)", attr)
            if v.endswith("Z"):
                d["utc"] = True
            elif tz and airports.valid_zone(tz[1]):
                d["zone"] = tz[1]
            if "T" not in v and name == "start":
                t, _ = t.replace(hour=9), d["issues"].append("行事曆只有日期，請確認時間")
            d[name] = t.isoformat(timespec="minutes")
        title, body = f.get("SUMMARY", ("", "未命名"))[1], f.get("DESCRIPTION", ("", ""))[1]
        kind = next((k for k, p in KINDS if re.search(p, f"{title}\n{body}", re.I)), "activity")
        d |= {"kind": kind, "title": title[:100], "place": f.get("LOCATION", ("", ""))[1][:200] or None, "note": body}
        out.append({k: v for k, v in d.items() if v is not None})
    return out


def from_pdf(raw: bytes) -> str:
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError
    try:
        pages = PdfReader(io.BytesIO(raw)).pages
        text = "\n\n".join(p.extract_text() or "" for p in pages[:MAX_PAGES])
    except (PyPdfError, ValueError, KeyError, TypeError, IndexError, RecursionError):
        raise Unreadable("這份 PDF 打不開，可能有密碼或已損壞") from None
    if len(text.strip()) < 20:
        raise Unreadable("這份 PDF 是圖片掃描，讀不到文字。請改貼上文字，或手動加入")
    return text


def _text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "cp950", "shift_jis", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return ""


def read(name: str, raw: bytes, depth: int = 0) -> tuple[str, list[dict]]:
    """回傳 (文字, 已經是結構化的訂單)。依內容判斷格式，不相信副檔名。"""
    if len(raw) > MAX_BYTES:
        raise Unreadable("檔案超過 5 MB")
    if raw[:5] == b"%PDF-":
        return from_pdf(raw), []
    if raw[:4] in (b"\x89PNG", b"RIFF", b"GIF8") or raw[:3] == b"\xff\xd8\xff" or raw[4:12] in (b"ftypheic", b"ftypmif1"):
        raise Unreadable("目前讀不了圖片。請貼上文字，或手動加入")
    if raw[:4] == b"PK\x03\x04":
        raise Unreadable("不支援這種檔案。可以用 PDF、電子郵件（.eml）、行事曆（.ics）或文字檔")
    text = _text(raw)
    if "BEGIN:VCALENDAR" in text[:2000]:
        return "", from_ics(text)
    if name.lower().endswith(".eml") or re.match(r"(?:[A-Za-z-]+: .*\r?\n(?:[ \t].*\r?\n)*){3,}", text):
        m = email.message_from_bytes(raw, policy=email.policy.default)
        texts, found = [], []
        for part in m.walk():
            kind = part.get_content_type()
            try:
                if kind == "text/html":
                    t, s = from_html(part.get_content())
                    texts.append((1, t))
                    found += s
                elif kind == "text/plain":
                    texts.append((0, part.get_content()))
                elif depth == 0 and (kind in ("application/pdf", "text/calendar") or (part.get_filename() or "").lower().endswith((".pdf", ".ics"))):
                    t, s = read(part.get_filename() or "", part.get_payload(decode=True) or b"", 1)
                    texts.append((2, t))
                    found += s
            except (Unreadable, LookupError, ValueError):
                continue
        best = min((x for x in texts if x[1].strip()), default=(0, ""))[1]       # 同一封信通常附兩種版本，只取一種
        extra = "\n\n".join(t for n, t in texts if n == 2)
        return f"{m.get('subject', '')}\n{best}\n\n{extra}".strip(), found
    if re.search(r"<(?:html|body|div|table|script)\b", text[:5000], re.I):
        return from_html(text)
    if not text.strip():
        raise Unreadable("檔案是空的")
    return text, []


def tidy(items: list[dict]) -> list[dict]:
    """結構化資料補上預設長度，並合併「每位旅客一筆」的重複訂單。"""
    seen, out = {}, []
    for d in items:
        if d.pop("utc", False):
            d["zone"] = "UTC"
        k = (d["kind"], d["title"], d["start"], d.get("ref"))
        if k in seen:
            a = seen[k]
            if d.get("seat") and d["seat"] not in a.get("seat", ""):
                a["seat"] = f"{a.get('seat', '')}、{d['seat']}".strip("、")[:60]
            continue
        if d["kind"] != "flight" and not d.get("end"):
            d["end"] = (datetime.fromisoformat(d["start"]) + timedelta(minutes=DEFAULT_MIN[d["kind"]])).isoformat(timespec="minutes")
            d.setdefault("issues", []).append("沒有寫結束時間，先用預設長度，請確認")
        seen[k] = d
        out.append(d)
    return out



