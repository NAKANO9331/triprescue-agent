"""展示行程與隨機行程（評測、壓測用）。航空公司、店家、班次皆為虛構。"""
from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta

from .domain import Booking, Edge, Leg, Prefs, Trip
from .ground import tz

TPE, JST = tz("TPE"), tz("NRT")
FLY = timedelta(hours=3, minutes=10)


def base_day() -> datetime:
    d = datetime.now(TPE) + timedelta(days=2)
    return d.replace(hour=0, minute=0, second=0, microsecond=0)


def mk(prefix, n, o, d, dep, mins, fare, seats, bag=23) -> Leg:
    """dep 是出發地當地時間；checked_at 設為現在。"""
    return Leg(id=f"{prefix}-{n}", code=f"SKY {n}", origin=o, dest=d, dep=dep,
               arr=(dep + timedelta(minutes=mins)).astimezone(tz(d)), fare_diff=fare, seats_left=seats, bag_kg=bag,
               checked_at=datetime.now(UTC))


def network(day: datetime, prefix: str, rng: random.Random | None = None, seats: int = 9) -> dict[str, list[Leg]]:
    """去程與回程的主航班（第一個）及替代航班，包含鄰近機場、轉機與欄位不全的班次。"""
    t = lambda h, m=0: day + timedelta(hours=h, minutes=m)
    j = lambda h, m=0: day.replace(tzinfo=JST) + timedelta(hours=h, minutes=m)
    k = lambda x: x if rng is None else max(0, x + rng.randrange(-300, 900, 50))
    out = [mk(prefix, 801, "TPE", "NRT", t(9), 190, 0, 0),
           mk(prefix, 803, "TPE", "NRT", t(11, 40), 190, k(1100), seats),
           mk(prefix, 805, "TPE", "NRT", t(13, 20), 190, k(450), seats, None),       # 行李額度未知
           mk(prefix, 807, "TPE", "NRT", t(15, 50), 190, k(220), seats, 0),
           mk(prefix, 809, "TPE", "NRT", t(18, 30), 190, 0, seats),
           mk(prefix, 813, "TPE", "NRT", t(14, 10), 190, None, seats),               # 票價未知：不可列入
           mk(prefix, 815, "TSA", "HND", t(12, 30), 180, k(1600), seats),            # 鄰近機場
           mk(prefix, 851, "TPE", "KIX", t(10, 30), 150, k(100), seats),             # 轉機
           mk(prefix, 852, "KIX", "HND", j(16), 75, k(200), seats)]
    back = [mk(prefix, 822, "NRT", "TPE", j(63), 240, 0, 0),
            mk(prefix, 824, "NRT", "TPE", j(66, 30), 240, k(300), seats),
            mk(prefix, 826, "HND", "TSA", j(67, 20), 220, k(700), seats),
            mk(prefix, 828, "NRT", "TPE", j(81), 240, 0, seats)]
    return {"out": out, "back": back}


def demo_trip(net: dict, note: str = "") -> Trip:
    main, back = net["out"][0], net["back"][0]
    d = main.dep.astimezone(JST).replace(hour=0, minute=0)
    t = lambda h, m=0: d + timedelta(hours=h, minutes=m)
    B = Booking
    return Trip(title="東京三天兩夜", party=4, prefs=Prefs(max_extra_cost=8000, latest_arrival_hour=22, needs_checked_bag=True, note=note), bookings=[
        B(id="f1", kind="flight", title="SKY 801 桃園 → 成田", start=main.dep, end=main.arr, cost=32800, locked=True, flight_ids=[main.id],
          origin="TPE", dest="NRT", ref="QK7M2P", seat="32A、32B、32C、32D", vendor="天際航空"),
        B(id="bus", kind="transfer", title="機場巴士到淺草", start=t(14, 30), end=t(16), cost=700, latest_start=t(36), locked=True,
          hours=[("06:00", "23:00")], airport="NRT", area="淺草"),
        B(id="hotel", kind="hotel", title="淺草 小町旅館", start=t(16, 30), end=t(59), cost=15200, latest_start=t(46), locked=True,
          ref="KM-204817", place="東京都台東區（虛構地址）", vendor="小町旅館官網", cancel_by=t(-24)),
        B(id="river", kind="activity", title="隅田川 夕陽遊船", start=t(17), end=t(18), cost=3600, priority=2),
        B(id="dinner", kind="meal", title="壽喜燒 預約 4 位", start=t(18, 45), end=t(20, 15), cost=2000, latest_start=t(21), priority=4,
          hours=[("11:30", "14:00"), ("17:00", "20:45")]),
        B(id="show", kind="activity", title="深夜爵士演出", start=t(21, 30), end=t(23), cost=6400, priority=3, ref="JZ-55120", seat="B 區 12 至 15 號"),
        B(id="park", kind="activity", title="樂園一日票（限當日）", start=t(33), end=t(44), cost=9200, priority=5, ref="PK-7730419"),
        B(id="bus2", kind="transfer", title="淺草到成田機場巴士", start=t(58), end=t(59, 30), cost=700, locked=True,
          hours=[("05:00", "21:00")], airport="NRT", area="淺草"),
        B(id="f2", kind="flight", title="SKY 822 成田 → 桃園", start=back.dep, end=back.arr, cost=32800, locked=True, flight_ids=[back.id],
          origin="NRT", dest="TPE", ref="QK7M2P", seat="28A、28B、28C、28D", vendor="天際航空"),
    ], edges=[
        Edge(src="f1", dst="bus", buffer_min=60), Edge(src="bus", dst="hotel", buffer_min=15),
        Edge(src="bus", dst="river", buffer_min=45), Edge(src="river", dst="dinner", buffer_min=30),
        Edge(src="dinner", dst="show", buffer_min=30), Edge(src="show", dst="park", buffer_min=360),
        Edge(src="park", dst="bus2", buffer_min=360), Edge(src="bus2", dst="f2", buffer_min=120),
    ])


def random_trip(rng: random.Random, net: dict, party: int | None = None) -> Trip:
    """一條隨機長度的行程鏈，時間、彈性、重要度、人數都隨機。"""
    B, main = Booking, net["out"][0]
    party = party or rng.choice([1, 1, 2, 2, 3, 4])
    bs = [B(id="f1", kind="flight", title=main.code, start=main.dep, end=main.arr, cost=8000 * party, locked=True, flight_ids=[main.id])]
    s = main.arr + timedelta(minutes=rng.choice([60, 75, 90]))
    s = s.replace(minute=s.minute // 15 * 15) + timedelta(minutes=15)
    mid = s.replace(hour=0, minute=0)
    bs.append(B(id="bus", kind="transfer", title="機場交通", start=s, end=s + timedelta(minutes=90), cost=175 * party, locked=True,
                latest_start=mid + timedelta(hours=rng.choice([22, 24, 36])), hours=[("06:00", "23:00")], airport="NRT", area="淺草"))
    es = [Edge(src="f1", dst="bus", buffer_min=60)]
    h = bs[-1].end + timedelta(minutes=20)
    bs.append(B(id="hotel", kind="hotel", title="旅館", start=h, end=h + timedelta(days=2), cost=6000, locked=True, latest_start=mid + timedelta(hours=46)))
    es.append(Edge(src="bus", dst="hotel", buffer_min=15))
    prev, cur = "bus", bs[1].end
    for i in range(rng.randint(2, 7)):
        cur += timedelta(minutes=rng.choice([45, 60, 90, 150]))
        if cur.hour >= 23:
            cur = (cur + timedelta(hours=10)).replace(hour=9, minute=0)
        elif cur.hour < 8:
            cur = cur.replace(hour=9, minute=0)
        dur, flex = timedelta(minutes=rng.choice([60, 90, 120])), rng.random() < .6
        bs.append(B(id=f"a{i}", kind=rng.choice(["activity", "meal"]), title=f"活動 {i + 1}", start=cur, end=cur + dur,
                    cost=rng.randrange(300, 4000, 100), priority=rng.randint(1, 5),
                    latest_start=cur + timedelta(minutes=rng.choice([60, 120, 240])) if flex else None,
                    hours=rng.choice([None, [("08:00", "21:30")], [("08:00", "14:00"), ("17:00", "21:00")]]) if flex else None,
                    change_fee=rng.choice([0, 0, 200, 500]) if flex else 0))
        es.append(Edge(src=prev, dst=f"a{i}", buffer_min=rng.choice([15, 30, 45])))
        prev, cur = f"a{i}", cur + dur
    r = (cur + timedelta(days=1)).replace(hour=15, minute=0)
    bs.append(B(id="f2", kind="flight", title="回程班機", start=r, end=r + FLY, cost=8000 * party, locked=True))
    es.append(Edge(src=prev, dst="f2", buffer_min=180))
    return Trip(title="隨機行程", party=party, bookings=bs, edges=es,
                prefs=Prefs(max_extra_cost=rng.choice([1000, 3000, 8000]), latest_arrival_hour=rng.choice([20, 22, 24]),
                            needs_checked_bag=rng.random() < .5))
