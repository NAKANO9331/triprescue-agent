"""訂單：各種格式的匯入、時區、合併到行程、檢查與匯出。範例皆為虛構。"""
import json
from datetime import UTC, date, datetime, timedelta

import pytest

from app import auth
from app.agent.importer import check
from app.orders.build import attach, build_trip, detach, to_booking
from app.orders.calendar import fold, to_ics
from app.orders.checks import check_trip
from app.orders.files import Unreadable, from_html, from_ics, read, tidy
from app.orders.model import Confirmed, dates, money, times
from app.orders.rules import rule_parse
from app.planning.domain import Trip
from tests.conftest import drain
from tests.test_flow import event, me, start

DAY = date(2027, 1, 10)


def parse(text):
    good, bad = check(rule_parse(text, DAY), text)
    return good, bad


def test_reads_common_date_time_and_money_formats():
    d = date(2027, 3, 5)
    for s in ("2027-03-05", "2027/3/5", "2027年3月5日", "2027.03.05", "5 Mar 2027", "5th March, 2027", "Mar 5, 2027", "March 05 2027"):
        assert dates(s)[0][1] == d, s
    assert dates("3月5日", DAY)[0][1:] == (d, False) and dates("1月2日", date(2026, 12, 27))[0][1] == date(2027, 1, 2)
    for s, want in {"14:05": (14, 5), "2:05 PM": (14, 5), "下午2:05": (14, 5), "14時05分": (14, 5), "12:00 AM": (0, 0), "早上9點": (9, 0), "晚上 7:30": (19, 30), "09:00:00": (9, 0)}.items():
        assert times(s)[0][1:] == want, s
    assert money("房價 ¥9,000\n總計 ¥18,500") == (18500, "JPY") and money("NT$1,280") == (1280, "TWD") and money("12,000円") == (12000, "JPY") and money("Total: EUR 88.50") == (88.5, "EUR")


CASES = {
    "hotel": ("""Hotel: Sakura Garden Kyoto
Your booking is confirmed
Booking number: 4401.882.190
Confirmation code: KYT88213
Check-in: Friday, 5 March 2027 (from 15:00)
Check-out: Sunday, 7 March 2027 (until 10:00)
Address: 12 Example St, Kyoto
Total price: JPY 38,000
Free cancellation until 3 March 2027 23:59""",
              dict(title="Sakura Garden Kyoto", start="2027-03-05T15:00", end="2027-03-07T10:00", ref="4401.882.190", place="12 Example St, Kyoto", price=38000, currency="JPY", cancel_by="2027-03-03T23:59")),
    "train": ("""高鐵訂位成功
訂位代號：08123456
2027年3月5日 車次 0117
台北 → 左營
08:31 出發 10:05 抵達
座位：5車 12A
票價 NT$1,490""", dict(start="2027-03-05T08:31", end="2027-03-05T10:05", ref="08123456", seat="5車 12A", origin="台北", dest="左營", price=1490, currency="TWD")),
    "bus": ("""高速巴士 乘車券
予約番号: BX-77120
出發站：京都車站八条口
抵達站：關西機場第一航廈
2027/03/07 10:30 - 12:00
總金額 2,800円""", dict(start="2027-03-07T10:30", end="2027-03-07T12:00", ref="BX-77120", origin="京都車站八条口", dest="關西機場第一航廈", price=2800, currency="JPY")),
    "activity": ("""水族館 電子門票
訂單編號：TK2027030699
使用日期：2027年3月6日
張數 2
NT$1,360""", dict(start="2027-03-06T09:00", end="2027-03-06T18:00", ref="TK2027030699", price=1360)),
    "meal": ("""鳥心 餐廳訂位確認
2027/3/6 下午6:30，2 位
地點：京都市左京區範例町 1""", dict(start="2027-03-06T18:30", end="2027-03-06T20:00", place="京都市左京區範例町 1")),
}


@pytest.mark.parametrize("kind", CASES)
def test_rules_read_each_kind_of_order(kind):
    text, want = CASES[kind]
    (d,), bad = parse(text)
    assert not bad and d.kind == kind
    assert {k: getattr(d, k) for k in want} == want


def test_round_trip_ticket_shares_booking_code():
    text = """長榮航空 電子機票
訂位代號 QX7RT2
BR 132 2027-03-05 13:35 桃園 TPE → 2027-03-05 17:05 大阪 KIX
BR 131 2027-03-08 18:30 大阪 KIX → 2027-03-08 20:40 桃園 TPE
合計 NT$22,400"""
    good, bad = parse(text)
    assert not bad and [(d.flight_code, d.origin, d.dest, d.ref) for d in good] == [("BR 132", "TPE", "KIX", "QX7RT2"), ("BR 131", "KIX", "TPE", "QX7RT2")]


LD = [{"@context": "http://schema.org", "@type": "LodgingReservation", "reservationNumber": "HT-1", "reservationFor": {"@type": "LodgingBusiness", "name": "海景旅館", "address": {"streetAddress": "1 Beach Rd", "addressLocality": "Osaka"}},
       "checkinDate": "2027-03-05T15:00:00+09:00", "checkoutDate": "2027-03-08T11:00:00+09:00", "totalPrice": "36,000", "priceCurrency": "JPY"},
      {"@type": "FlightReservation", "reservationNumber": "AB3XY2", "reservationFor": {"@type": "Flight", "flightNumber": "132", "airline": {"name": "長榮航空", "iataCode": "BR"},
       "departureAirport": {"iataCode": "TPE"}, "departureTime": "2027-03-05T08:35:00+08:00", "arrivalAirport": {"iataCode": "KIX"}, "arrivalTime": "2027-03-05T12:05:00+09:00"}},
      *[{"@type": "TrainReservation", "reservationNumber": "JR9", "reservationFor": {"@type": "TrainTrip", "departureStation": {"name": "新大阪"}, "arrivalStation": {"name": "京都"}, "trainNumber": "光 500 號",
         "departureTime": "2027-03-06T09:00+09:00", "arrivalTime": "2027-03-06T09:15+09:00"}, "reservedTicket": {"ticketedSeat": {"seatNumber": s}}} for s in ("7A", "7B")],
      {"@type": "EventReservation", "reservationNumber": "E5", "reservationFor": {"name": "夜間燈會", "startDate": "2027-03-06T18:00:00+09:00", "location": {"name": "中央公園"}}},
      {"@type": "BusReservation", "reservationStatus": "http://schema.org/ReservationCancelled", "reservationFor": {"departureTime": "2027-03-06T09:00"}}]


def test_reads_structured_data_inside_html():
    html = f"<html><body><script type='application/ld+json'>{json.dumps(LD)}</script><style>x{{}}</style><p>Hi</p><script>壞 JSON</script></body></html>"
    text, raw = from_html(html)
    got = tidy(raw)
    assert text == "Hi" and [(d["kind"], d["ref"]) for d in got] == [("hotel", "HT-1"), ("flight", "AB3XY2"), ("train", "JR9"), ("activity", "E5")]        # 已取消的不收，每位旅客一筆的合併
    assert got[2]["seat"] == "7A、7B" and got[1]["flight_code"] == "BR 132" and got[0]["place"] == "Osaka 1 Beach Rd" and got[0]["price"] == 36000


def eml(html):
    from email.message import EmailMessage
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Date"] = "a@example.com", "b@example.com", "訂房確認", "Sat, 26 Dec 2026 10:00:00 +0800"
    m.set_content("純文字版本")
    m.add_alternative(html, subtype="html")
    return m.as_bytes()


ICS = "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nDTSTART;TZID=Asia/Tokyo:20270306T100000\r\nDTEND;TZID=Asia/Tokyo:20270306T113000\r\nSUMMARY:茶道體驗\\, 兩位\r\nLOCATION:京都\r\nEND:VEVENT\r\nBEGIN:VEVENT\r\nDTSTART:20270306T040000Z\r\nDTEND:20270306T050000Z\r\nSUMMARY:午餐 餐\r\n 廳\r\nEND:VEVENT\r\nEND:VCALENDAR"


def pdf(text):
    """手寫一份最小的 PDF，避免為了測試多裝一個套件。"""
    body = "BT /F1 12 Tf 50 750 Td 14 TL " + " ".join(f"({x}) Tj T*" for x in text.split("\n")) + " ET"
    objs = ["<</Type/Catalog/Pages 2 0 R>>", "<</Type/Pages/Kids[3 0 R]/Count 1>>", "<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
            f"<</Length {len(body)}>>stream\n{body}\nendstream", "<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    out, at = "%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        at.append(len(out))
        out += f"{i} 0 obj{o}endobj\n"
    x = len(out)
    return (out + "xref\n0 6\n0000000000 65535 f \n" + "".join(f"{a:010} 00000 n \n" for a in at) + f"trailer<</Size 6/Root 1 0 R>>\nstartxref\n{x}\n%%EOF").encode()


def test_file_types_are_detected_by_content():
    text, found = read("信.eml", eml(f"<script type='application/ld+json'>{json.dumps(LD[0])}</script><p>網頁版本</p>"))
    assert "訂房確認" in text and "純文字版本" in text and "網頁版本" not in text and found[0]["ref"] == "HT-1"
    got = tidy(from_ics(ICS))
    assert [(d["title"], d["kind"], d.get("zone")) for d in got] == [("茶道體驗, 兩位", "activity", "Asia/Tokyo"), ("午餐 餐廳", "meal", "UTC")]
    assert "Booking reference" in read("假的副檔名.txt", pdf("Booking reference: ZX81QQ\nCheck-in: 5 Mar 2027 15:00"))[0]
    for raw, why in ((b"\x89PNG....", "圖片"), (b"PK\x03\x04....", "不支援"), (b"%PDF-1.4 broken", "PDF"), (b"  ", "空的"), (b"x" * (5 * 1024 * 1024 + 1), "5 MB")):
        with pytest.raises(Unreadable, match=why):
            read("a", raw)


def C(kind, start, end, **kw):
    return Confirmed(kind=kind, title=kw.pop("title", kind), start=start, end=end, **kw)


def test_time_zones_follow_the_traveller_and_daylight_saving():
    t = build_trip([C("flight", "2027-03-13T23:50", "2027-03-13T18:30", flight_code="BR 18", origin="TPE", dest="SFO"),
                    C("meal", "2027-03-13T20:30", "2027-03-13T22:00"), C("activity", "2027-03-14T12:00", "2027-03-14T13:00"),
                    C("activity", "2027-03-14T22:00", "2027-03-14T23:00", zone="UTC")], "舊金山", 2)
    off = [b.start.utcoffset().total_seconds() / 3600 for b in t.bookings]
    assert off == [8, -8, -7, -7] and t.bookings[3].start.hour == 15                 # 3/14 起是日光節約；UTC 換成當地時間
    assert build_trip([C("train", "2027-03-06T09:00", "2027-03-06T10:00", currency="JPY")], "x", 1).bookings[0].zone == "Asia/Tokyo"      # 沒有機票也能建立行程


def test_overlap_is_kept_and_reported_and_links_survive_edits():
    t = build_trip([C("activity", "2027-03-06T09:00", "2027-03-06T18:00", title="一日券"), C("train", "2027-03-06T07:00", "2027-03-06T08:00", title="車")], "x", 1)
    t = attach(t, to_booking(C("meal", "2027-03-06T12:00", "2027-03-06T13:00", title="午餐"), "m", t, []))
    assert next(b for b in t.bookings if b.id == "m").loose and any(c["title"] == "時間重疊" for c in check_trip(t))
    a, b, c = (C("activity", f"2027-03-07T{h}:00", f"2027-03-07T{h + 1}:00", title=str(h)) for h in (10, 12, 14))
    t = build_trip([a, b, c], "x", 1)
    d = detach(t, "b1")
    assert ("b0", "b2") in {(e.src, e.dst) for e in d.edges} and not any("b1" in (e.src, e.dst) for e in d.edges)
    with pytest.raises(ValueError, match="重疊"):
        build_trip([C("flight", "2027-03-05T08:00", "2027-03-05T12:00", flight_code="BR 1", origin="TPE", dest="NRT"),
                    C("flight", "2027-03-05T09:00", "2027-03-05T13:00", flight_code="CI 1", origin="TPE", dest="NRT")], "x", 1)


def test_checks_find_real_problems():
    now = datetime(2027, 3, 1, tzinfo=UTC)
    t = build_trip([C("flight", "2027-03-05T08:00", "2027-03-05T12:00", flight_code="BR 1", origin="TPE", dest="NRT", ref="A"),
                    C("bus", "2027-03-05T12:30", "2027-03-05T14:00", title="巴士", ref="B"),
                    C("hotel", "2027-03-05T15:00", "2027-03-07T11:00", title="旅館", ref="C", cancel_by="2027-03-03T18:00"),
                    C("activity", "2027-03-08T10:00", "2027-03-08T16:30", title="樂園"),
                    C("flight", "2027-03-08T18:00", "2027-03-08T21:00", flight_code="BR 2", origin="NRT", dest="TPE", ref="D")], "x", 1)
    got = {c["title"]: c["detail"] for c in check_trip(t, now)}
    assert set(got) == {"下飛機後的時間偏短", "趕飛機的時間偏短", "有幾晚沒有住宿", "免費取消快到期", "缺少訂單編號"}
    assert "3/7 沒有" in got["有幾晚沒有住宿"] and "3/3 18:00" in got["免費取消快到期"] and "1 筆" in got["缺少訂單編號"]


def test_calendar_export_is_valid_and_can_be_read_back():
    t = build_trip([C("train", "2027-03-06T09:00", "2027-03-06T10:00", title="特急列車，前往京都，這個標題很長很長很長很長很長很長", ref="JR;9", place="新大阪站", zone="Asia/Tokyo")], "x", 1)
    ics = to_ics(t, 7)
    assert all(len(x.encode()) <= 75 for x in ics.split("\r\n")) and "DTSTART:20270306T000000Z" in ics
    d = from_ics(ics)[0]
    assert d["title"] == t.bookings[0].title and d["place"] == "新大阪站" and "JR;9" in d["note"]
    assert fold("a" * 80).split("\r\n")[1].startswith(" ")


async def test_upload_converts_currency_and_adds_to_current_trip(http, clean, deps):
    h = await start(http)
    tid, n = (await me(http, h))["trip"]["id"], len((await me(http, h))["trip"]["bookings"])
    soon = (datetime.now() + timedelta(days=4)).strftime("%Y-%m-%d")
    r = await http.post("/api/import/files", headers=h, files=[("files", ("a.txt", f"新幹線 指定席\n訂單編號 JR-5512\n{soon} 13:00 - 13:40\n東京 → 上野\n總計 ¥5,000".encode())), ("files", ("b.png", b"\x89PNG...."))])
    d = r.json()
    assert r.status_code == 200 and d["bookings"][0]["cost"] == 1019 and "圖片" in d["rejected"][0]
    assert (await http.post(f"/api/trips/{tid}/bookings", json={"bookings": d["bookings"]}, headers=h)).status_code == 201
    m = await me(http, h)
    new = next(b for b in m["trip"]["bookings"] if b["ref"] == "JR-5512")
    assert len(m["trip"]["bookings"]) == n + 1 and m["trip"]["version"] == 2 and new["start"].endswith("+09:00") and m["checks"]
    # 只改訂單資料，不動依賴；改時間則重新排入
    body = {k: new[k] for k in ("kind", "title", "origin", "dest", "cost", "priority")} | {"start": new["start"][:16], "end": new["end"][:16], "seat": "3車 1A", "ref": "NEW-1"}
    assert (await http.put(f"/api/trips/{tid}/bookings/{new['id']}", json=body, headers=h)).status_code == 200
    assert (await http.put(f"/api/trips/{tid}/bookings/{new['id']}", json=body | {"end": body["start"]}, headers=h)).status_code == 422
    assert next(b for b in (await me(http, h))["trip"]["bookings"] if b["id"] == new["id"])["seat"] == "3車 1A"
    ics = await http.get(f"/api/trips/{tid}/calendar.ics", headers=h)
    assert ics.text.count("BEGIN:VEVENT") == n + 1
    assert (await http.delete(f"/api/trips/{tid}/bookings/{new['id']}", headers=h)).status_code == 200
    other = {"Authorization": "Bearer " + auth.make_token("stranger")}
    for call in (http.get(f"/api/trips/{tid}/calendar.ics", headers=other), http.delete(f"/api/trips/{tid}", headers=other), http.delete(f"/api/trips/{tid}/bookings/hotel", headers=other),
                 http.post(f"/api/trips/{tid}/bookings", json={"bookings": d["bookings"]}, headers=other), http.get(f"/api/trips/{tid}/chat", headers=other)):
        assert (await call).status_code == 404


async def test_editing_during_disruption_replans_and_is_blocked_while_booking(http, clean, deps):
    h = await start(http)
    await event(http, h)
    await drain(clean, deps)
    m = await me(http, h)
    tid, old = m["trip"]["id"], m["case"]["round"]
    assert (await http.delete(f"/api/trips/{tid}/bookings/river", headers=h)).status_code == 200
    await drain(clean, deps)
    c = (await me(http, h))["case"]
    assert c["status"] == "awaiting_choice" and c["round"] > old and not any(x["booking_id"] == "river" for o in c["options"] for x in o["plan"]["changes"])
    await http.post(f"/api/cases/{c['id']}/choose", json={"option_id": c["options"][0]["id"]}, headers=h)
    assert (await http.delete(f"/api/trips/{tid}/bookings/show", headers=h)).status_code == 409           # 正在訂位時不能改
    await drain(clean, deps)
    f = next(b for b in (await me(http, h))["trip"]["bookings"] if b["id"] == "f1")
    assert f["ref"] is None and f["origin"]                                                              # 換了航班，舊訂位代號不能留著


async def test_several_trips_and_monitoring_imported_flight(http, clean, deps):
    h = await start(http)
    first = (await me(http, h))["trip"]["id"]
    d = (datetime.now() + timedelta(days=6)).strftime("%Y-%m-%d")
    r = await http.post("/api/trips", headers=h, json={"title": "大阪", "party": 2, "bookings": [
        {"kind": "flight", "title": "x", "flight_code": "BR 132", "origin": "TPE", "dest": "KIX", "start": f"{d}T08:35", "end": f"{d}T12:05"},
        {"kind": "train", "title": "特急", "start": f"{d}T14:00", "end": f"{d}T15:15", "origin": "關西機場", "dest": "京都", "cost": 800}]})
    assert r.status_code == 201
    m = await me(http, h)
    assert [t["title"] for t in m["trips"]] == ["大阪", "東京三天兩夜"] and m["trip"]["title"] == "大阪" and m["trip"]["bookings"][0]["title"] == "BR 132 桃園 → 關西"
    assert (await http.get(f"/api/me?trip={first}", headers=h)).json()["trip"]["title"] == "東京三天兩夜"
    await event(http, h, booking_id="b0")
    await drain(clean, deps)
    c = (await me(http, h))["case"]
    assert c["status"] == "awaiting_choice" and any(x["kind"] == "train" for o in c["options"] for x in o["plan"]["changes"])          # 火車也會被納入重排
    assert (await http.delete(f"/api/trips/{m['trip']['id']}", headers=h)).status_code == 200
    assert (await me(http, h))["trip"]["id"] == first


def test_old_trips_without_new_fields_still_load():
    Trip.model_validate({"title": "舊", "bookings": [{"id": "a", "kind": "meal", "title": "x", "start": "2027-03-05T10:00:00+09:00", "end": "2027-03-05T11:00:00+09:00"}], "edges": []})
