"""資料來源、狀態合併與匯入。外部服務一律用假伺服器。"""
import itertools
import json
import random
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app import auth, config
from app.agent.importer import check
from app.flights.airline import ProviderTimeout
from app.flights.duffel import Duffel, DuffelError, LiveModeRefused
from app.flights.sources import TDX, TPE, Taoyuan, poll_interval, reconcile
from app.flights.status import Obs, ingest, resolve
from app.infra import store
from app.orders.rules import rule_parse
from app.planning.planner import max_age
from app.planning.scenario import base_day, network

T0 = datetime(2026, 1, 1, tzinfo=UTC)
S = ("2026-01-02T09:00:00+08:00", "2026-01-02T13:10:00+09:00")


def ob(src, st, m, dep=None):
    return Obs(src, st, T0 + timedelta(minutes=m), dep)


def test_resolve_rules():
    r = lambda *o: (lambda s: (s.status, s.conflict))(resolve(list(o), *S))
    assert r() == ("scheduled", False)
    assert r(ob("airline", "cancelled", 5), ob("tdx", "scheduled", 1)) == ("cancelled", False)      # 對方只是還沒更新
    assert r(ob("airline", "cancelled", 5), ob("tdx", "scheduled", 9)) == ("cancelled", True)       # 較新但較不可信
    assert r(ob("tdx", "cancelled", 5), ob("airline", "scheduled", 9)) == ("scheduled", False)      # 較新且較可信


async def test_any_arrival_order_gives_same_state(clean):
    """把同一批事件用各種順序送入，最後狀態必須相同。"""
    rng, now = random.Random(3), datetime.now(UTC)
    for _trial in range(12):
        ev = [dict(event_id=f"{i}", source=rng.choice(["airline", "airport", "tdx"]), status=rng.choice(["scheduled", "delayed", "cancelled"]),
                   delay_min=rng.choice([0, 30, 90]), observed_at=now - timedelta(minutes=10 * i + 1)) for i in range(4)]
        for e in ev:
            if e["status"] != "delayed":
                e["delay_min"] = 0
        seen = set()
        for order in itertools.permutations(ev):
            await clean.execute("TRUNCATE flights, flight_obs, flight_events, jobs CASCADE")
            async with clean.acquire() as con, con.transaction():
                await store.insert_flights(con, network(base_day(), "P")["out"][:1], "P")
                for e in order:
                    await ingest(con, flight_id="P-801", **e)
                seen.add(tuple(await con.fetchrow("SELECT status, est_dep, conflict FROM flights")))
        assert len(seen) == 1, ev


def fids(now, **kw):
    d = (now.astimezone(TPE) + timedelta(days=1)).strftime("%Y-%m-%d")
    return {"FlightDate": d, "AirlineID": "BR", "FlightNumber": "198", "ScheduleDepartureTime": f"{d}T09:00",
            "UpdateTime": now.astimezone(TPE).isoformat(timespec="seconds"), "DepartureRemark": "", **kw}


async def test_tdx_adapter_token_cache_and_bad_rows():
    now, calls = datetime.now(UTC), []
    d = fids(now)["FlightDate"]
    rows = [fids(now, DepartureRemark="取消CANCELLED"), fids(now, FlightNumber="0196", EstimatedDepartureTime=f"{d}T10:30"),
            {"AirlineID": "XX"}, fids(now, ScheduleDepartureTime="亂碼")]

    def h(req):
        calls.append(req.url.path)
        if "token" in req.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 86400})
        return httpx.Response(200, json=rows)
    s = TDX(httpx.AsyncClient(transport=httpx.MockTransport(h), base_url="http://x"))
    got = await s.fetch("TPE")
    await s.fetch("TPE")
    assert [(x.code, x.status) for x in got] == [("BR198", "cancelled"), ("BR196", "delayed")]
    assert sum("token" in c for c in calls) == 1


def test_taoyuan_csv_big5():
    row = lambda kind, no, est, st: f"1 ,{kind},BR ,長榮航空,{no} ,A1,2026/01/02,09:00:00,2026/01/02,{est},NRT,NARITA,成田,{st},77W,,,,,"
    raw = "\r\n".join([row("D", "198", "09:00:00", "取消CANCELLED"), row("D", "196", "10:15:00", "時間更改"), row("A", "1", "09:00:00", ""), "壞掉的一列"]).encode("cp950")
    got = Taoyuan.parse(raw, T0)
    assert [(x.code, x.status) for x in got] == [("BR198", "cancelled"), ("BR196", "delayed")]


async def test_reconcile_polling(clean):
    """輪詢：沒變動只更新確認時間；有變動才產生事件；查不到的航班會自然過舊。"""
    now = datetime.now(UTC)
    net = network(base_day(), "L")["out"][:2]
    for f, code in zip(net, ("BR 198", "BR 777")):
        f.code, f.checked_at = code, None
    async with clean.acquire() as con:
        await store.insert_flights(con, net, "live")
    from app.flights.sources import Snapshot
    snap = lambda st, at, m=0: [Snapshot("BR198", "TPE", net[0].dep, net[0].dep + timedelta(minutes=m), st, at)]
    assert await reconcile(clean, "tdx", "TPE", snap("scheduled", now)) == {"no_change": 1, "missing": 1}
    await reconcile(clean, "tdx", "TPE", snap("scheduled", now + timedelta(seconds=1)))
    n = await clean.fetchval("SELECT count(*) FROM flight_events")
    await reconcile(clean, "tdx", "TPE", snap("scheduled", now + timedelta(seconds=2)))
    assert await clean.fetchval("SELECT count(*) FROM flight_events") == n             # 重複輪詢不會一直長資料
    assert (await reconcile(clean, "tdx", "TPE", snap("delayed", now + timedelta(seconds=3), 90)))["applied"] == 1
    r = {x["code"]: x for x in await clean.fetch("SELECT * FROM flights")}
    assert r["BR 198"]["status"] == "delayed" and r["BR 198"]["checked_at"] and r["BR 777"]["checked_at"] is None
    assert await clean.fetchval("SELECT count(*) FROM jobs WHERE kind='fanout'") == 1


def test_polls_faster_than_staleness():
    now = datetime.now(UTC)
    for h in (1, 5, 8, 30, 100):
        dep = now + timedelta(hours=h)
        assert poll_interval(dep, now) < max_age(dep, now).total_seconds()


OFFER = {"id": "off_1", "live_mode": False, "total_amount": "100.00", "total_currency": "GBP", "passengers": [{"id": "pas_1"}],
         "expires_at": (datetime.now(UTC) + timedelta(minutes=20)).isoformat().replace("+00:00", "Z")}


def duffel(offer, order=None):
    posts = []

    def h(req):
        if req.method == "GET":
            return httpx.Response(200, json={"data": offer})
        posts.append((req.url.path, json.loads(req.content or b"{}")))
        if req.url.path == "/air/orders" and callable(order):
            return order(req)
        return httpx.Response(200, json={"data": {"id": "x_1"}})
    return Duffel(httpx.AsyncClient(transport=httpx.MockTransport(h), base_url="http://x")), posts


async def test_duffel_guards():
    d, posts = duffel(OFFER | {"live_mode": True})
    with pytest.raises(LiveModeRefused):
        await d.book("off_1", "100", [{}])
    d2, p2 = duffel(OFFER | {"total_amount": "120.00"})
    with pytest.raises(DuffelError, match="price_changed"):
        await d2.book("off_1", "100", [{}])
    d3, p3 = duffel(OFFER | {"expires_at": "2020-01-01T00:00:00Z"})
    with pytest.raises(DuffelError, match="offer_expired"):
        await d3.book("off_1", "100", [{}])
    assert not posts and not p2 and not p3               # 三種情況都不可以送出訂單


async def test_duffel_book_payload_timeout_and_cancel():
    d, posts = duffel(OFFER)
    await d.book("off_1", "100", [{"given_name": "Test"}])
    body = posts[0][1]["data"]
    assert body["selected_offers"] == ["off_1"] and body["passengers"][0]["id"] == "pas_1" and body["payments"][0]["amount"] == "100.00"
    await d.cancel("ord_1")
    assert [p for p, _ in posts[1:]] == ["/air/order_cancellations", "/air/order_cancellations/x_1/actions/confirm"]

    def slow(req):
        raise httpx.ReadTimeout("slow")
    for bad in (slow, lambda r: httpx.Response(202, json={}), lambda r: httpx.Response(504)):
        d, posts = duffel(OFFER, bad)
        with pytest.raises(ProviderTimeout):
            await d.book("off_1", "100", [{}])
        assert len(posts) == 1                           # 只送一次，絕不重試


MAIL = """長榮航空 電子機票
航班 BR 198
2027-03-05 08:50 台北 TPE 出發
2027-03-05 13:15 東京 NRT 抵達
票價 NT$12,400

上野 櫻花旅館
入住 2027-03-05 16:00
退房 2027-03-07 11:00
NT$9,000

鳥心 串燒餐廳 訂位確認
2027-03-05 19:00

航班 BR 197
2027-03-07 14:15 東京 NRT 出發
2027-03-07 17:05 台北 TPE 抵達
"""


def test_import_rejects_anything_not_in_the_mail():
    good, bad = check(rule_parse(MAIL), MAIL)
    assert [g.kind for g in good] == ["flight", "hotel", "meal", "flight"] and not bad
    assert (good[0].price, good[0].currency) == (12400, "TWD") and "沒有結束時間" in good[2].issues[0]
    base = rule_parse(MAIL)[0]
    for lie in ({"quote": "航班 CI 100 2027-03-05 08:50"}, {"start": "2027-03-05T09:50"}, {"start": "2027-04-05T08:50"},
                {"start": "明天早上"}, {"end": "2027-03-05T14:15"}):
        good, bad = check([base | lie], MAIL)
        assert not good and len(bad) == 1, lie
    assert check(["亂填", None, {}], MAIL)[0] == []
    # 次要欄位對不上：拿掉那個欄位並提醒，不影響整筆；機場不明則保留給使用者補
    (d,), _ = check([base | {"ref": "FAKE99", "price": 99999}], MAIL)
    assert d.ref is None and d.price is None and len(d.issues) == 2
    (d,), _ = check([base | {"origin": "XXX"}], MAIL)
    assert any("出發機場" in x for x in d.issues)


async def test_import_to_monitored_trip(http, clean, deps):
    from tests.conftest import drain
    h = {"Authorization": "Bearer " + auth.make_token("demo-mail")}
    d = (await http.post("/api/import", json={"text": MAIL}, headers=h)).json()
    assert len(d["bookings"]) == 4 and await clean.fetchval("SELECT count(*) FROM trips") == 0      # 只是草稿
    items = [b | ({"flexible_min": 120} if b["kind"] in ("hotel", "meal") else {}) for b in d["bookings"]]
    r = await http.post("/api/trips", json={"title": "東京", "party": 2, "bookings": items}, headers=h)
    assert r.status_code == 201, r.text
    assert await clean.fetchval("SELECT count(*) FROM trip_flights") == 2
    await http.post("/api/demo/event", json={"booking_id": "b3"}, headers=h)
    await drain(clean, deps)
    c = (await http.get("/api/me", headers=h)).json()["case"]
    assert c["status"] == "awaiting_choice" and c["options"]


async def test_import_bad_requests(http, clean):
    h = {"Authorization": "Bearer " + auth.make_token("demo-bad")}
    hotel = {"kind": "hotel", "title": "x", "start": "2027-03-05T16:00", "end": "2027-03-06T11:00"}
    fl = {"kind": "flight", "title": "f", "flight_code": "BR 1", "origin": "TPE", "dest": "NRT", "start": "2027-03-05T08:00", "end": "2027-03-05T07:00"}
    for items in ([hotel | {"end": "2027-03-05T15:00"}], [fl], [fl | {"end": "2027-03-05T12:00", "origin": "ZZZ"}], [fl | {"start": "x"}]):
        assert (await http.post("/api/trips", json={"bookings": items}, headers=h)).status_code == 422, items
    codes = [(await http.post("/api/import", json={"text": "hi"}, headers=h)).status_code for _ in range(8)]
    assert codes[0] == 200 and 429 in codes


async def test_poller_backs_off_and_isolates_failures(http, clean):
    from app.flights.poller import tick
    from app.flights.sources import Snapshot
    h = {"Authorization": "Bearer " + auth.make_token("live-user")}
    fl = {"kind": "flight", "title": "f", "flight_code": "BR 198", "origin": "TPE", "dest": "NRT"}
    d = (datetime.now(TPE) + timedelta(days=1)).strftime("%Y-%m-%d")
    old, config.DEMO_MODE = config.DEMO_MODE, False
    try:
        r = await http.post("/api/trips", json={"bookings": [fl | {"start": f"{d}T09:00", "end": f"{d}T13:00"}]}, headers=h)
        assert r.status_code == 201
        assert (await http.post("/api/demo/start", json={})).status_code == 404         # 正式模式沒有展示端點
    finally:
        config.DEMO_MODE = old

    class Src:
        def __init__(self, name, broken=False):
            self.name, self.broken, self.calls = name, broken, []

        async def fetch(self, airport):
            self.calls.append(airport)
            if self.broken:
                raise httpx.ConnectError("掛了")
            t = datetime.fromisoformat(f"{d}T09:00+08:00")
            return [Snapshot("BR198", airport, t, None, "cancelled", datetime.now(UTC))]
    bad, good, due = Src("airport", True), Src("tdx"), {}
    await tick(clean, [bad, good], due, 0)
    assert good.calls == ["TPE"]                       # 沒人監控的機場不查，壞掉的來源不影響別人
    assert await clean.fetchval("SELECT status FROM flights") == "cancelled"
    await tick(clean, [bad, good], due, 30)
    assert len(good.calls) == 1                        # 還沒到時間不重查
    await tick(clean, [bad, good], due, 130)
    assert len(bad.calls) == 2                         # 失敗的來源較快重試
