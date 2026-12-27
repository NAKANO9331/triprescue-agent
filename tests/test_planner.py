import random
from datetime import UTC, datetime, timedelta
from itertools import combinations

import pytest

from app.planning.domain import Change, Edge, impact, validate
from app.planning.ground import LINKS
from app.planning.planner import OVERNIGHT, drop_cost, find_itineraries, next_slot, repair, top_plans
from app.planning.scenario import base_day, demo_trip, network, random_trip


def options(net, party=1):
    return find_itineraries(net["out"][1:], "TPE", "NRT", party)[0]


def world():
    net = network(base_day(), "T")
    return demo_trip(net), net


def brute(trip, broken, it):
    """另一種寫法的窮舉解，用來對答案：先決定放棄誰，再往後推時間。"""
    order, preds = trip.topo(), trip.preds()
    can = [b.id for b in order if not b.locked]
    best = None
    for r in range(len(can) + 1):
        for gone in combinations(can, r):
            end, cost, ok = {}, 0, True
            for b in order:
                ready = max((end[e.src] + timedelta(minutes=e.buffer_min) for e in preds[b.id]), default=None)
                link = LINKS[(it.dest, b.area)] if b.airport and b.airport != it.dest else None
                if b.id == broken:
                    ok, end[b.id] = ready is None or it.dep >= ready, it.arr
                elif b.id in gone:
                    end[b.id] = max((end[e.src] for e in preds[b.id]), default=None)
                    cost += drop_cost(b)
                elif not link and (ready is None or b.start >= ready):
                    end[b.id] = b.end
                else:
                    want = max(ready, b.start)
                    n = next_slot(link.hours if link else b.hours, want)
                    ok = n == b.start or (b.latest_start is not None and n <= b.latest_start)
                    if b.kind == "transfer" and n - want > timedelta(hours=3):
                        cost += OVERNIGHT
                    if link:
                        end[b.id] = n + timedelta(minutes=link.minutes)
                        cost += link.cost * trip.party + b.cost
                    else:
                        end[b.id] = b.end if b.spans else n + (b.end - b.start)
                        cost += b.change_fee
                        ok = ok and end[b.id] > n
                if not ok:
                    break
            if ok and (best is None or cost < best):
                best = cost
    return best


def test_matches_brute_force():
    rng, checked, swaps, stops = random.Random(7), 0, 0, 0
    for _ in range(60):
        net = network(base_day(), "T", rng)
        trip = random_trip(rng, net)
        for it in options(net, trip.party):
            p, want = repair(trip, "f1", it), brute(trip, "f1", it)
            assert (p is None) == (want is None), it.code
            if p:
                got = 0
                for c in p.changes:
                    b = trip.get(c.booking_id)
                    got += {"replace": 0, "shift": c.fee, "swap": c.fee + b.cost, "drop": drop_cost(b)}[c.action]
                got += OVERNIGHT * any("隔天早上" in w for w in p.warnings)
                assert got == want
                checked, swaps, stops = checked + 1, swaps + (it.dest == "HND"), stops + (len(it.legs) > 1)
    assert checked > 250 and swaps > 50 and stops > 30


def test_drops_minor_item_to_save_important_one():
    """貪婪解會延後晚餐而錯過演出；正確解應視重要度取捨。"""
    trip, net = world()
    trip.get("show").priority, trip.get("show").cost = 5, 9000
    trip.get("dinner").priority = 1
    it = next(i for i in options(net, 4) if i.code == "SKY 805")
    acts = {c.booking_id: c.action for c in repair(trip, "f1", it).changes}
    assert acts["dinner"] == "drop" and "show" not in acts


def test_nearby_airport_swaps_ground_transfer():
    trip, net = world()
    it = next(i for i in options(net, 4) if i.dest == "HND" and len(i.legs) == 1)
    p = repair(trip, "f1", it)
    c = next(c for c in p.changes if c.booking_id == "bus")
    assert c.action == "swap" and "羽田" in c.new_title and c.fee == 130 * 4 and p.lost_value >= 700
    keep = p.model_copy(update={"changes": [c for c in p.changes if c.booking_id != "bus"]})
    assert validate(trip, keep, "f1")


def test_last_bus_missed_waits_until_morning():
    trip, net = world()
    p = repair(trip, "f1", next(i for i in options(net, 4) if i.code == "SKY 809"))
    bus = next(c for c in p.changes if c.booking_id == "bus")
    assert bus.new_start.hour == 6 and bus.new_start.date() > p.itinerary.arr.date()
    assert any("隔天早上" in w for w in p.warnings)


def test_opening_hours_skip_afternoon_break():
    d = base_day()
    h = [("11:30", "14:00"), ("17:00", "21:00")]
    assert next_slot(h, d + timedelta(hours=15)).hour == 17
    assert next_slot(h, d + timedelta(hours=22)) == d + timedelta(hours=35, minutes=30)


def test_unknown_or_unsafe_data_is_excluded_not_guessed():
    net = network(base_day(), "T")
    ok, why = find_itineraries(net["out"][1:], "TPE", "NRT", 4)
    assert "SKY 813" not in [i.code for i in ok] and why["票價未知"] == 1
    net["out"][1].conflict = True
    net["out"][2].seats_left = 3
    ok, why = find_itineraries(net["out"][1:], "TPE", "NRT", 4)
    assert why["來源說法不一"] == 1 and why["座位不足"] == 1


def test_unknown_baggage_and_stale_data_warn():
    trip, net = world()
    it = next(i for i in options(net, 4) if i.code == "SKY 805")
    assert any("行李額度未知" in w for w in repair(trip, "f1", it).warnings)
    it.legs[0].checked_at = datetime.now(UTC) - timedelta(days=1)
    assert any("較舊" in w for w in repair(trip, "f1", it).warnings)


def test_fare_is_multiplied_by_party():
    trip, net = world()
    it = next(i for i in options(net, 4) if i.code == "SKY 803")
    assert repair(trip, "f1", it).extra_cost == 1100 * 4


def test_return_flight_disruption():
    trip, net = world()
    its, _ = find_itineraries(net["back"][1:], "NRT", "TPE", 4)
    ps = {i.code: repair(trip, "f2", i) for i in its}
    assert all(ps.values())
    hnd = next(c for c in ps["SKY 826"].changes if c.booking_id == "bus2")
    assert hnd.action == "swap" and hnd.airport == "HND"


def test_impact_follows_graph():
    trip, _ = world()
    assert set(impact(trip, "f1")["at_risk"]) == {b.id for b in trip.bookings} - {"f1"}
    assert impact(trip, "bus2")["at_risk"] == ["f2"]


def test_validator_rejects_tampered_plans():
    trip, net = world()
    good = repair(trip, "f1", options(net, 4)[0])
    assert validate(trip, good, "f1") == []
    assert validate(trip, good.model_copy(update={"changes": good.changes[:1]}), "f1")
    b = trip.get("f2")
    drop = Change(booking_id="f2", title=b.title, kind=b.kind, action="drop", old_start=b.start, old_end=b.end)
    assert validate(trip, good.model_copy(update={"changes": good.changes + [drop]}), "f1")


def test_cycle_detected():
    trip, _ = world()
    trip.edges.append(Edge(src="f2", dst="f1"))
    with pytest.raises(ValueError):
        trip.topo()


def test_top_plans_unique():
    trip, net = world()
    ps = top_plans([p for i in options(net, 4) if (p := repair(trip, "f1", i))])
    assert len({p.itinerary.id for p in ps}) == 3
