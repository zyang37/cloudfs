"""The heat scheduler's core (cloudfs/scheduler.py): heat, need, priority, what
is due and in which order, the three classes, a service's request rate. Plain
data with the clock passed in: no session, no thread, nothing sleeps."""

from __future__ import annotations

import math

import pytest

from cloudfs.scheduler import Activity, Bucket, Config, Picker, Plan, Table, Unit, distance, segments

CFG = Config()  # T = 60 s, epsilon = 0.05, rho = 0.5, tau = 120 s
CWD = "/us-east-2/lambda/functions"


def activity(cwd: str | None = CWD, cfg: Config = CFG) -> Activity:
    a = Activity(cfg)
    a.move(cwd)
    return a


def table(*units: tuple, cfg: Config = CFG) -> Table:
    """A table of (kind, path, hint) rows, registered in that order."""
    t = Table(cfg)
    for kind, path, hint in units:
        t.add(kind, path, hint=hint)
    return t


def order(units) -> list[str]:
    return [u.path for u in units]


# --- distance, need, priority -------------------------------------------------------
def test_distance_is_steps_up_to_the_common_directory_and_down():
    d = lambda a, b: distance(segments(a), segments(b))  # noqa: E731
    assert d(CWD, CWD) == 0
    assert d(CWD, CWD + "/f1") == 1                      # a function in it
    assert d(CWD, "/us-east-2/lambda") == 1              # the directory above
    assert d(CWD, "/us-east-2/lambda/layers") == 2       # beside it
    assert d(CWD, "/us-west-2") == 4
    assert d("/", "/us-east-2") == 1


def test_planner_orders_due_reads_by_heat_and_age():
    nearby = CWD + "/first"
    older = CWD + "/second"
    distant = "/us-west-2/sqs"
    t = table(("scan", distant, None), ("scan", older, 80.0),
              ("scan", nearby, None), ("scan", CWD, 140.0))
    assert order(t.plan(activity(), now=200).scored) == [nearby, CWD, older, distant]


def heat_at(a: Activity, path: str, now: float) -> float:
    return a.heat(Unit("scan", path, segs=segments(path)), a.weights(now))


# --- heat -------------------------------------------------------------------------------
def test_heat_is_one_where_the_agent_is_and_halves_with_each_step():
    a = activity()
    assert heat_at(a, CWD, 0) == 1.0
    assert heat_at(a, CWD + "/f1", 0) == 0.5
    assert heat_at(a, "/us-east-2/lambda/layers", 0) == 0.25
    assert heat_at(a, "/us-west-2", 0) == 0.5 ** 4


def test_the_working_directory_stays_hot_and_a_named_directory_fades():
    a = activity()
    a.touch("/us-east-2/sqs", now=0)
    assert heat_at(a, "/us-east-2/sqs", 0) == 1.0
    assert heat_at(a, "/us-east-2/sqs", 120) == pytest.approx(math.exp(-1))  # 1/e after tau
    assert heat_at(a, "/us-east-2/sqs", 10_000) == 0.125  # only what the working directory gives it (three steps)
    assert heat_at(a, CWD, 10_000) == 1.0


def test_heat_is_the_strongest_signal_not_their_sum():
    a = activity()
    for name in ("a", "b", "c", "d"):
        a.touch(f"/us-east-2/sqs/{name}", now=0)
    # /us-east-2/sqs is one step from four named directories: 0.5, not 2.0
    assert heat_at(a, "/us-east-2/sqs", 0) == 0.5


def test_naming_again_renews_and_only_the_latest_few_are_kept():
    a = activity()
    for i in range(CFG.touches + 3):
        a.touch(f"/r/s/{i}", now=i)
    assert len(a.touched) == CFG.touches and "/r/s/0" not in a.touched
    a.touch("/r/s/5", now=100)
    assert list(a.touched)[-1] == "/r/s/5" and a.touched["/r/s/5"] == 100


def test_a_faded_directory_is_forgotten():
    a = activity()
    a.touch("/us-east-2/sqs", now=0)
    a.forget(now=300)            # exp(-2.5) = 0.08: still above epsilon
    assert "/us-east-2/sqs" in a.touched
    v = a.version
    a.forget(now=400)            # exp(-3.3) = 0.036: below
    assert a.touched == {} and a.version > v


def test_the_directories_to_keep_fresh_are_the_working_one_and_those_just_named():
    a = activity()
    a.touch("/r/s/old", now=0)
    a.touch("/r/s/new", now=90)
    # at 100 s: old has weight exp(-100/120) = 0.43 (under 0.5), new 0.92
    assert [p for p, _ in a.hottest(100)] == [CWD, "/r/s/new"]
    for i in range(10):
        a.touch(f"/r/s/{i}", now=100)
    assert len(a.hottest(100)) == CFG.pinned and a.hottest(100)[0] == (CWD, 1.0)
    assert Activity(CFG).hottest(0) == []


def test_activity_survives_a_session_file():
    a = activity()
    a.touch("/us-east-2/sqs", now=7)
    b = Activity(CFG)
    b.load(a.dump())
    assert (b.cwd, b.touched) == (a.cwd, a.touched)
    b.load("nonsense")           # left as it is
    assert b.touched == a.touched


# --- the table ----------------------------------------------------------------------------
def test_a_unit_found_again_keeps_its_place_and_what_is_known_of_it():
    t = Table(CFG)
    u, new = t.add("scan", "/r/sqs", hint=5.0)
    again, new2 = t.add("scan", "/r/sqs", hint=None)
    assert new and not new2 and again is u and u.hint == 5.0 and u.seq == 0
    props, _ = t.add("props", "/r/sqs")      # another kind at the same path is another unit
    assert props is not u and props.seq == 1 and len(t) == 2


def test_when_a_unit_is_due():
    t = table(("scan", "/a", None), ("scan", "/b", 100.0), ("static", "/c", 100.0))
    a, b, c = t.units.values()
    assert t.due(a) == 0.0                                    # never read: now
    assert t.due(b) == 160.0                                  # when it expires
    assert t.due(b, pinned=True) == pytest.approx(148.0)      # kept fresh: at 0.8 of the TTL
    assert t.due(c) == 400.0                                  # a static directory's children: every five minutes
    b.ready_at = 500.0
    a.ready_at = 30.0
    assert t.due(b) == 500.0 and t.due(a) == 30.0             # a back-off holds either


def test_what_is_fresh_is_deferred_and_says_when_to_wake():
    t = table(("scan", CWD, 100.0), ("props", CWD + "/f1", None))
    plan = t.plan(activity(), now=105.0)
    assert order(plan.scored) == [CWD + "/f1"]     # the working directory was read 5 s ago: not a candidate
    assert plan.next_due == 160.0
    plan = t.plan(activity(), now=160.0)
    assert order(plan.scored) == [CWD + "/f1", CWD]  # expired: back, behind what was never read
    assert plan.next_due is None


def test_a_static_directory_already_named_is_never_due_again():
    t = table(("static", "/us-east-2", 100.0), ("static", "/us-west-2", 100.0))
    t.get("static", "/us-east-2").done = True
    plan = t.plan(activity(), now=100_000.0)
    assert order(plan.scored) == ["/us-west-2"]           # the one that could not be named is tried again
    assert t.plan(activity(), now=200.0).next_due == 400.0  # and only that one sets the next wake-up


def test_a_read_in_flight_is_not_offered_again():
    t = table(("props", CWD + "/f1", None), ("props", CWD + "/f2", None))
    t.get("props", CWD + "/f1").in_flight = True
    plan = t.plan(activity(), now=0)
    assert order(plan.scored) == [CWD + "/f2"] and order(plan.coverage) == [CWD + "/f2"]


def test_order_is_priority_then_registration_then_path():
    t = table(("scan", "/us-west-2/sqs", None),               # cold, registered first
              ("props", CWD + "/f2", None), ("props", CWD + "/f1", None),   # equally hot: f2 was found first
              ("scan", "/us-east-2/lambda/layers", None),     # beside
              ("scan", CWD, 0.0))                             # read a minute ago
    plan = t.plan(activity(), now=60.0)
    assert order(plan.scored) == [CWD + "/f2", CWD + "/f1",           # 0.55, 0.55
                                  CWD,                                 # 1.05 * 0.5 = 0.525
                                  "/us-east-2/lambda/layers",          # 0.30
                                  "/us-west-2/sqs"]                    # 0.05 + 0.5 ** 5
    # coverage: what was never read, oldest first, whatever its heat
    assert order(plan.coverage) == ["/us-west-2/sqs", CWD + "/f2", CWD + "/f1", "/us-east-2/lambda/layers"]


def test_refreshing_what_is_near_starves_what_is_far_without_coverage():
    """An expired record one step away
    (0.275 and rising) always beats an unread unit three steps away (0.175)."""
    rows = [("props", f"{CWD}/f{i}", 0.0) for i in range(200)] + [("scan", "/us-east-2/sqs/q/sub", None)]
    plan = table(*rows).plan(activity(), now=60.0)
    assert plan.scored[-1].path == "/us-east-2/sqs/q/sub"
    picker = Picker(plan, every=10)
    first_ten = []
    for unit, _ in picker:
        first_ten.append(unit.path)
        picker.sent()
        if len(first_ten) == 10:
            break
    assert first_ten.index("/us-east-2/sqs/q/sub") == 9   # the tenth read is coverage's


def test_pinned_units_are_due_early_and_come_first():
    t = table(("props", CWD + "/f1", None), ("scan", CWD, 100.0))
    key = ("scan", CWD)
    assert order(t.plan(activity(), 147.0, [key]).scored) == [CWD + "/f1"]   # not yet
    plan = t.plan(activity(), 148.5, [key])
    assert order(plan.pinned) == [CWD]
    assert [(u.path, turn) for u, turn in Picker(plan, 10)] == [(CWD, "pinned"), (CWD + "/f1", "scored")]
    assert order(t.plan(activity(), 148.5).scored) == [CWD + "/f1"]         # unpinned: at expiry only


# --- the picker ---------------------------------------------------------------------------------
def plan_of(n_scored: int, n_cold: int) -> Plan:
    t = Table(CFG)
    for i in range(n_cold):
        t.add("scan", f"/us-west-2/c{i}")       # registered first: the oldest
    for i in range(n_scored):
        t.add("props", f"{CWD}/f{i}")
    return t.plan(activity(), now=0)


def test_every_tenth_read_goes_to_the_oldest_unit_never_read():
    picker = Picker(plan_of(30, 3), every=10)
    turns = []
    for unit, turn in picker:
        turns.append((unit.path, turn))
        picker.sent()
    assert [i for i, (_, turn) in enumerate(turns) if turn == "coverage"] == [9, 19, 29]
    assert [p for p, turn in turns if turn == "coverage"] == ["/us-west-2/c0", "/us-west-2/c1", "/us-west-2/c2"]
    assert len(turns) == 33 and len({p for p, _ in turns}) == 33  # each unit once


def test_a_turn_that_sent_nothing_is_not_coverages_turn_spent():
    picker = Picker(plan_of(30, 3), every=10, sent=9)   # the next read is the tenth
    first, turn = picker.next()
    assert (first.path, turn) == ("/us-west-2/c0", "coverage")
    second, turn = picker.next()                        # c0 was a cache hit: nothing sent, still coverage's turn
    assert (second.path, turn) == ("/us-west-2/c1", "coverage")
    picker.sent()
    assert picker.next()[1] == "scored"


def test_no_reservation_when_coverage_is_off_and_scored_when_nothing_is_unread():
    assert all(turn == "scored" for _, turn in Picker(plan_of(5, 2), every=0))
    t = table(("props", CWD + "/f1", 0.0))
    picker = Picker(t.plan(activity(), now=60.0), every=1)   # every read is coverage's, and nothing is unread
    assert picker.next()[1] == "scored" and picker.next() is None


# --- a service's rate ---------------------------------------------------------------------------
def test_a_bucket_lets_a_burst_through_then_paces():
    b = Bucket(rate=2.0, burst=2.0)
    assert b.ready(0) and b.wait(0) == 0
    b.take(0)
    assert b.ready(0)
    b.take(0)
    assert not b.ready(0) and b.wait(0) == pytest.approx(0.5)   # one token back in half a second
    assert b.ready(0.5)
    assert Bucket(2.0, 2.0).level == 2.0 and b.ready(100) and b.level == 2.0   # never more than the burst


def test_a_read_of_several_requests_leaves_a_debt():
    b = Bucket(rate=2.0, burst=1.0)
    for _ in range(3):
        b.take(0)                 # one read, three pages
    assert b.level == -2.0 and b.wait(0) == pytest.approx(1.5)
    assert not b.ready(1.4) and b.ready(1.5)


def test_a_throttle_halves_the_rate_and_successes_bring_it_back():
    b = Bucket(rate=2.0)
    b.throttled()
    assert b.rate == 1.0
    for _ in range(5):
        b.throttled()
    assert b.rate == 0.25         # not below an eighth
    for _ in range(100):
        b.ok()
    assert b.rate == 2.0          # and not above the base


# --- queues by what a unit waits for (the scheduler's rate limits) ---------------------------------
def by_service(unit) -> str:
    return "sqs" if "/sqs/" in unit.path else "ec2"


def mixed_plan() -> Plan:
    """Hot sqs paths, then colder ec2 ones, in that order of priority."""
    t = Table(CFG)
    for i in range(3):
        t.add("props", f"{CWD}/sqs/q{i}")         # one step: 0.55 each
    for i in range(3):
        t.add("props", f"/us-east-2/ec2/i{i}")    # three steps: 0.175 each
    return t.plan(activity(), now=0)


def test_a_unit_that_has_to_wait_is_passed_over_and_keeps_its_place():
    picker = Picker(mixed_plan(), every=0, key=by_service)
    assert picker.waiting() == {"sqs", "ec2"}
    # sqs has no request to spare: the best ec2 unit is given, and no sqs unit is used up
    unit, turn = picker.next(lambda key: key != "sqs")
    assert (unit.path, turn) == ("/us-east-2/ec2/i0", "scored")
    # sqs may go again: its best unit is still first
    assert picker.next(lambda key: True)[0].path == f"{CWD}/sqs/q0"
    assert picker.next(lambda key: False) is None and picker.waiting() == {"sqs", "ec2"}
    assert [u.path for u, _ in picker] == [f"{CWD}/sqs/q1", f"{CWD}/sqs/q2", "/us-east-2/ec2/i1", "/us-east-2/ec2/i2"]
    assert picker.waiting() == set() and picker.next() is None


def test_queues_keep_the_order_of_one_queue():
    plain = [u.path for u, _ in Picker(mixed_plan(), every=0)]
    assert [u.path for u, _ in Picker(mixed_plan(), every=0, key=by_service)] == plain
    grouped = Picker(mixed_plan(), every=3, key=by_service)   # with coverage's turns too
    single = Picker(mixed_plan(), every=3)
    seen = []
    for picker in (grouped, single):
        order = []
        for unit, turn in picker:
            order.append((unit.path, turn))
            picker.sent()
        seen.append(order)
    assert seen[0] == seen[1] and len(seen[0]) == 6


def test_coverage_waits_for_its_service_like_any_other_turn():
    t = Table(CFG)
    cold = t.add("scan", "/us-west-2/sqs/")[0]          # the oldest unit never read
    hot = t.add("props", "/us-east-2/ec2/i0")[0]
    picker = Picker(t.plan(activity(), now=0), every=1, key=by_service)   # every read is coverage's
    unit, turn = picker.next(lambda key: key == "ec2")  # sqs is held: coverage gives the oldest it may read
    assert (unit, turn) == (hot, "coverage")
    assert picker.next(lambda key: key == "ec2") is None and picker.waiting() == {"sqs"}
    assert picker.next()[0] is cold


# --- reusing a ranking's arithmetic ------------------------------------------------------------------
def test_heat_is_reused_under_the_same_weights_and_not_under_new_ones():
    a = activity()
    a.touch("/us-east-2/sqs", now=0)
    t = table(("scan", "/us-east-2/sqs", None))
    unit = t.get("scan", "/us-east-2/sqs")
    early = a.weights(0)
    assert a.heat(unit, early) == 1.0
    early[1] = 0.0                               # the same list, changed behind its back: the cached heat stands
    assert a.heat(unit, early) == 1.0
    assert a.heat(unit, a.weights(120)) == pytest.approx(math.exp(-1))   # another list: computed
    a.move("/us-east-2/sqs")                     # the sources changed: computed, whatever the list
    assert a.heat(unit, a.weights(10_000)) == 1.0


def test_a_plan_under_given_weights_is_the_plan_at_that_time():
    a = activity()
    a.touch("/us-west-2/sqs", now=0)
    rows = [("scan", "/us-west-2/sqs", None), ("props", CWD + "/f1", None), ("scan", CWD, 0.0)]
    fresh = [u.path for u in table(*rows).plan(a, now=60.0).scored]
    assert fresh == [u.path for u in table(*rows).plan(a, now=60.0, weights=a.weights(60.0)).scored]
    # with the weights of a minute earlier, the named directory still counts as just named
    t = table(*rows)
    early = t.plan(a, now=60.0, weights=a.weights(0.0))
    unit = t.get("scan", "/us-west-2/sqs")
    assert a.heat(unit, a.weights(0.0)) == 1.0 and a.heat(unit, a.weights(60.0)) == pytest.approx(math.exp(-0.5))
    assert early.scored[0] is unit               # 1.05 beats the unread function's 0.55 ...
    assert fresh[0] == "/us-west-2/sqs"          # ... and so does 0.05 + 0.61 a minute on


def test_plan_matches_the_written_formulas():
    """The ranking's inner loop is written flat; it must agree with `due` and `priority`."""
    t = Table(CFG)
    a = activity()
    a.touch("/us-east-2/sqs", now=40)
    rows = [("scan", "/us-east-2/sqs", 30.0), ("props", CWD + "/f1", None), ("static", "/us-east-2", 10.0),
            ("scan", CWD, 100.0), ("props", "/us-west-2/sqs/q", 5.0), ("scan", "/us-east-2/lambda/layers", None)]
    for kind, path, hint in rows:
        t.add(kind, path, hint=hint)
    t.get("props", "/us-west-2/sqs/q").ready_at = 400.0
    pins = [("scan", CWD)]
    for now in (0.0, 95.0, 148.5, 170.0, 320.0, 500.0):
        plan = t.plan(a, now, pins)
        weights = a.weights(now)
        def sort_key(unit):
            age = max(0.0, now - unit.hint) if unit.hint is not None else None  # noqa: B023 - used in this iteration only
            need = 1.0 if age is None else age / (age + CFG.ttl)
            return -(CFG.epsilon + a.heat(unit, weights)) * need, unit.seq, unit.path  # noqa: B023

        expect = sorted((u for u in t.units.values() if t.due(u, u.key in pins) <= now), key=sort_key)
        assert [u.path for u in plan.scored] == [u.path for u in expect], now
        later = [t.due(u, u.key in pins) for u in t.units.values() if t.due(u, u.key in pins) > now]
        assert plan.next_due == (min(later) if later else None), now
