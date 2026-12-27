"""規則解析：不需要模型，處理寫得清楚的訂位確認信。讀不懂的交給模型或由使用者手動填寫。"""
from __future__ import annotations

import re
from datetime import date

from ..planning import airports
from .model import dates, money, times

# 常見英文字剛好也是機場代碼，沒有其他佐證時不採用
WORDS = set("THE AND FOR YOU ARE NOT ALL ANY CAN HAS HER WAS ONE OUR OUT DAY GET HIS HOW MAN NEW NOW OLD SEE TWO WAY WHO BOY DID ITS LET PUT SAY SHE TOO USE VIA PAX FEE "
            "TAX BUS CAR MAP TEL FAX WEB NET COM INC LTD ETA ETD PNR REF SEA MON TUE WED THU FRI SAT SUN JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC PDF VIP ADT CHD INF USD "
            "JPY EUR GBP TWD KRW HKD CNY THB SGD ROW TER KIX".split()) - {"KIX"}
FLIGHT = re.compile(r"(?<![A-Z0-9-])((?:[A-Z]{2}|[A-Z]\d|\d[A-Z])|SKY|SIM)\s?-?(\d{2,4})(?![A-Z0-9:/-])")
KINDS = [("hotel", r"入住|退房|check.?in date|check.?out|旅館|飯店|酒店|民宿|訂房|hotel|hostel|宿泊"),
         ("train", r"高鐵|台鐵|臺鐵|新幹線|新干線|列車|車次|火車|特急|鐵路|\bJR\b|\btrain\b|\brail|shinkansen|KTX|eurostar"),
         ("bus", r"巴士|客運|バス|公車|\bbus\b|\bcoach\b"),
         ("transfer", r"接送|包車|shuttle|pick.?up|transfer"),
         ("meal", r"餐|訂位|壽司|燒肉|restaurant|table for|dining"),
         ("activity", r"門票|票券|入場|樂園|展|演唱會|體驗|導覽|音樂劇|ticket|admission|museum|tour|event|concert")]
REF = re.compile(r"(?:訂單編號|訂單號碼|訂位代號|訂位代碼|訂位編號|預訂編號|預訂號碼|訂房編號|確認碼|確認號碼|取票號碼|取票代碼|票號|予約番号|"
                 r"(?:confirmation|booking|reservation|order)\s*(?:number|code|no\.?|id|reference|ref|#)?|PNR)\s*(?:is)?\s*[:：#]?\s*([A-Z0-9][A-Z0-9.-]{2,22}[A-Z0-9])(?![a-z])", re.I)
SEAT = re.compile(r"(?:座位|座席|席位|車廂座位|seat(?:s|\s*(?:number|no\.?))?)\s*[:：#]?\s*([^\n，,。;；]{1,40})", re.I)
PLACE = re.compile(r"(?:地址|住所|地點|會場|場地|address|venue|location)\s*[:：]\s*([^\n]{3,200})", re.I)
CANCEL = re.compile(r"免費取消|free cancell?ation|取消期限|cancel (?:free|by|before)", re.I)
SKIP = re.compile(r"訂購日期|訂購時間|下單|付款日期|付款時間|開票日|booked on|order date|payment date|issued", re.I)
ROUTE = re.compile(r"([^\s:：,，、|]{2,24}?)\s*(?:→|➔|⇒|->|—>|至|到)\s*([^\s:：,，、|]{2,24})|from\s+([A-Z][\w .'-]{1,40}?)\s+to\s+([A-Z][\w .'-]{1,40}?)(?=[\n,.;]|$)")
STATION = re.compile(r"(?:出發站|起站|上車站|乘車站|出発駅|departure station)\s*[:：]\s*([^\n，,]{1,40})[\s\S]*?(?:抵達站|到達站|訖站|下車站|到着駅|arrival station)\s*[:：]\s*([^\n，,]{1,40})", re.I)


def ports(text: str) -> list[str]:
    """依出現順序找出機場。三碼優先；沒有三碼才看中文名稱。"""
    hits = [m[1] for m in re.finditer(r"(?<![A-Za-z])([A-Z]{3})(?![A-Za-z])", text) if airports.known(m[1]) and m[1] not in WORDS]
    if len(set(hits)) < 2:
        found = sorted((text.index(n), c) for c, n in airports.CHINESE.items() if n in text)
        hits = [c for _, c in found]
    out = []
    for h in hits:
        if h not in out:
            out.append(h)
    return out


def blocks(text: str) -> list[tuple[str, str]]:
    """以空行分段；沒有日期的段落併入前一段（沒有前一段就併入下一段）。同一段有多個航班時再切開。

    回傳 (解析用的文字, 原文連續片段)；切開的航班會共用開頭的訂位代號等資訊。
    """
    out: list[str] = []
    carry = ""
    for b in (x.strip() for x in re.split(r"\n\s*\n", text.replace("\r\n", "\n")) if x.strip()):
        if dates(b):
            out.append((carry + "\n" + b).strip())
            carry = ""
        elif out:
            out[-1] += "\n" + b
        else:
            carry += "\n" + b
    final = []
    for b in out:
        at = [m.start() for m in FLIGHT.finditer(b)]
        lines = sorted({b.rfind("\n", 0, i) + 1 for i in at})
        parts = [b[i:j] for i, j in zip(lines, [*lines[1:], len(b)])] if len(lines) > 1 else [b]
        if len(parts) > 1 and all(dates(p) and len(times(p)) >= 2 for p in parts):
            head = b[:lines[0]].strip()
            final += [(f"{p.strip()}\n{head}".strip(), p.strip()) for p in parts]
        else:
            final.append((b, b))
    return final


def rule_parse(text: str, today: date | None = None) -> list[dict]:
    return [r | {"quote": q} for b, q in blocks(text) if (r := one(b, today))]


def one(block: str, today: date | None = None) -> dict | None:
    lines = [x for x in block.splitlines() if x.strip()]
    cancel = "\n".join(x for x in lines if CANCEL.search(x))
    body = "\n".join(x for x in lines if not CANCEL.search(x) and not SKIP.search(x))
    ds, ts, code, air = dates(body, today), times(body), FLIGHT.search(body), ports(body)
    if not ds:
        return None
    kind = "flight" if code and len(air) >= 2 and len(ts) >= 2 else next((k for k, p in KINDS if re.search(p, body, re.I)), "activity")
    title = next((x.strip(" #*-＊・") for x in lines if len(x.strip()) > 1 and not dates(x) and not REF.search(x) and not CANCEL.search(x)), lines[0].strip())
    title = re.sub(r"^(?:飯店|酒店|旅館|hotel|event|活動|餐廳|restaurant|行程)\s*[:：]\s*", "", title, flags=re.I)[:80]
    day_of = lambda pos: next((d for p, d, _ in reversed(ds) if p <= pos), ds[0][1])
    iso = lambda d, h, m: f"{d.isoformat()}T{h:02}:{m:02}"
    r: dict = {"kind": kind, "title": title, "issues": []}
    if kind == "hotel":
        near = lambda words, d, fallback: next(((h, m) for ln in body.splitlines() if re.search(words, ln, re.I) and (d in [x[1] for x in dates(ln, today)] or not dates(ln)) for _, h, m in times(ln)), fallback)
        a, z = ds[0][1], max(x[1] for x in ds)
        (h1, m1), (h2, m2) = near("入住|check.?in|チェックイン", a, (15, 0)), near("退房|check.?out|チェックアウト", z, (11, 0))
        r["start"] = iso(a, h1, m1)
        if z > a:
            r["end"] = iso(z, h2, m2)
    elif ts:
        r["start"] = iso(day_of(ts[0][0]), ts[0][1], ts[0][2])
        if len(ts) > 1 and (e := iso(day_of(ts[1][0]), ts[1][1], ts[1][2])) > r["start"]:
            r["end"] = e
    elif kind == "activity":                              # 只寫日期的票券：當天都能用
        r |= {"start": iso(ds[0][1], 9, 0), "end": iso(ds[0][1], 18, 0)}
        r["issues"].append("信中只有日期，先當作白天都能使用，請確認時間")
    else:
        return None
    if kind == "flight":
        r |= {"flight_code": f"{code[1]} {code[2]}", "origin": air[0], "dest": air[1]}
    elif kind in ("train", "bus", "transfer"):
        m = STATION.search(body) or ROUTE.search(re.sub(TIME_NOISE, " ", body))
        if m:
            a, b = [x.strip() for x in m.groups() if x][:2]
            r |= {"origin": a, "dest": b}
    for k, p in (("ref", REF), ("seat", SEAT), ("place", PLACE)):
        for m in p.finditer(body):
            v = m[1].strip()
            if k != "ref" or re.search(r"\d", v) or v.isupper():
                r[k] = v
                break
    if m := money(body):
        r["price"], r["currency"] = m
    if cancel and (cd := dates(cancel, today)):
        ct = times(cancel)
        r["cancel_by"] = iso(cd[0][1], *(ct[0][1:] if ct else (23, 59)))
    if not all(full for _, _, full in ds):
        r["issues"].append("信中沒有寫年份，請確認日期")
    return r


TIME_NOISE = re.compile(r"\d{1,2}:\d{2}|20\d\d[-/.年]\d{1,2}[-/.月]\d{1,2}日?")
