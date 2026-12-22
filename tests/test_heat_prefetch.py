"""The background scheduler in shell and serve. What it reads first, that a later command is
answered from the cache, that nothing is sent for what is fresh, what is
re-read and when, what stops it and starts it again, and its limits.

The sessions here send as fast as the fake account answers (the rate is
tested on its own) and, where something has to expire, use a TTL of 0.6 s."""

from __future__ import annotations

import io
import json
import time
from types import SimpleNamespace

import pytest
from fakes import make_shell
from test_commands import empty_setup
from test_core import queues_setup
from test_prefetch import queues_world

from cloudfs.cli import build
from cloudfs.debug import DebugLog
from cloudfs.guard import Budget
from cloudfs.model import Status
from cloudfs.scheduler import HEAT, Scheduler, Snapshot, bucket_of

TTL = 0.6
SQS = "/us-east-1/sqs"
OPEN: list = []  # sessions a test opened: their threads are stopped after it


@pytest.fixture(autouse=True)
def close_sessions():
    yield
    while OPEN:
        sh = OPEN.pop()
        sh.lookahead.close()
        sh.ctx.close()


def session(setup=queues_world, *, start: str = SQS, ttl: float = 300.0, go: bool = True, **config):
    """A session at `start` with the prefetch scheduler. `go`: run startup and
    wait until it has nothing left to do right now."""
    sh, f, _ = make_shell(setup, start=start, ttl=ttl, budget=30)
    config = {"rate": 1000.0, "burst": 1000.0, **config}
    sh.lookahead = Scheduler(sh.vfs, **config)
    OPEN.append(sh)
    if go:
        assert sh.startup().ok
        settle(sh)
    return sh, f


def settle(sh, timeout: float = 5.0) -> None:
    assert sh.lookahead.wait(timeout), sh.lookahead.snapshot().line()


def background(sh, since: int = 0) -> list[tuple[str, str, str]]:
    """(phase, service, operation) of the requests the scheduler sent."""
    return [(r.phase, r.service, r.operation) for r in sh.ctx.aws.factory.requests[since:]
            if r.sent and r.phase in ("lookahead", "refresh")]


def own(sh, line: str) -> list[tuple[str, str]]:
    """Run `line`; the requests the command sent itself (none: answered from the cache)."""
    n = len(sh.ctx.aws.factory.requests)
    res = sh.run(line)
    assert res.ok, res.error
    return [(r.service, r.operation) for r in sh.ctx.aws.factory.requests[n:] if r.sent and r.phase == "command"]


def unit(sh, kind: str, path: str):
    return sh.lookahead.table.get(kind, path)


def until(cond, timeout: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return bool(cond())


def three_pages(f):
    """sqs lists its six queues two a page."""
    empty_setup(f)
    queues_setup(3)(f)


# --- what it reads, and in which order --------------------------------------------------
def test_it_reads_what_is_near_the_agent_first_and_then_the_rest_of_the_account():
    sh, f = session(go=False)
    f.delay = 0.002  # so the order requests are logged in is the order they were started in
    assert sh.startup().ok
    settle(sh)
    sent = [(r.operation, r.params.get("Identifier", ""), r.region) for r in sh.ctx.aws.factory.requests
            if r.sent and r.phase == "lookahead"]
    queues = [i for i, (op, _, region) in enumerate(sent) if op == "GetResource" and region == "us-east-1"]
    west = [i for i, (_, _, region) in enumerate(sent) if region == "us-west-2"]
    assert len(queues) == 2 and west, sent
    assert max(queues) < min(west)      # the queues in the working directory before another region
    # and it got everywhere: every unit it knows has been read (or named, for a static directory)
    st = sh.lookahead.snapshot()
    assert st.paths == st.fetched and st.paths > 20
    assert unit(sh, "scan", "/us-west-2/sqs").hint is not None


def test_the_next_command_is_answered_from_the_cache():
    sh, _ = session()
    assert own(sh, "cat q0-0/metadata.json") == []
    assert own(sh, "ls -l /us-east-1/sns") == []
    assert own(sh, "cd /us-west-2/sqs") == []


def test_nothing_is_sent_for_what_is_fresh():
    sh, _ = session()
    n = len(sh.ctx.aws.factory.requests)
    time.sleep(0.3)
    sh.run("pwd")
    settle(sh)
    assert background(sh, n) == []                  # everything is fresh: the scheduler waits for an expiry


def test_a_listing_names_what_is_registered_next():
    sh, _ = session()
    assert unit(sh, "props", f"{SQS}/q0-0") is not None       # from the working directory's listing
    assert unit(sh, "scan", "/us-east-1/ec2/volumes") is not None  # from a static directory's fixed children
    assert unit(sh, "static", "/us-west-2") is not None       # from the root's listing
    assert unit(sh, "scan", "/") is not None
    # a resource is its record, whatever of it is asked for: no unit for its listing
    assert unit(sh, "scan", f"{SQS}/q0-0") is None


def test_empty_type_directory_is_scheduled():
    sh, f, _ = make_shell(queues_world, start="/us-east-1", ttl=300.0, budget=60)
    sh.lookahead = Scheduler(sh.vfs, rate=1000.0, burst=1000.0)
    OPEN.append(sh)
    assert sh.startup().ok
    settle(sh)
    assert unit(sh, "scan", "/us-east-1/ec2/volumes").hint is not None  # in the table, and fetched


def test_a_static_directory_is_named_once():
    sh, _ = session(start="/us-east-1", static_ttl=0.05)
    ec2 = unit(sh, "static", "/us-east-1/ec2")
    assert ec2.done and ec2.hint is not None
    named, known = ec2.hint, len(sh.lookahead.table)
    time.sleep(0.3)                                          # long past static_ttl
    sh.run("pwd")
    settle(sh)
    assert ec2.hint == named and len(sh.lookahead.table) == known   # its children are fixed: not named again


def test_a_type_marked_not_for_look_ahead_is_never_fetched_in_the_background():
    """serverlessrepo's ListApplications has a small quota: its type says
    `lookahead=False`, so the scheduler does not register its directory."""
    from cloudfs.services import all_services
    from cloudfs.services.serverlessrepo import APPLICATIONS

    assert APPLICATIONS.lookahead is False
    sh, f, _ = make_shell(queues_world, start="/us-east-1", ttl=300.0, budget=60, catalog=True)
    sh.lookahead = Scheduler(sh.vfs, rate=1000.0, burst=1000.0)
    OPEN.append(sh)
    assert any(s.name == "serverlessrepo" for s in all_services())
    assert sh.startup().ok
    assert until(lambda: unit(sh, "static", "/us-east-1/serverlessrepo") is not None
                 and unit(sh, "static", "/us-east-1/serverlessrepo").done, timeout=20)
    sh.lookahead.cancel()                                    # enough: the service directory was named
    assert unit(sh, "scan", "/us-east-1/serverlessrepo/applications") is None
    assert not [r for r in sh.ctx.aws.factory.requests if r.sent and r.service == "serverlessrepo" and r.phase != "command"]
    assert sh.run("ls /us-east-1/serverlessrepo/applications").ok   # a command still lists it


def test_only_the_agent_makes_heat():
    sh, _ = session()
    a = sh.lookahead.activity
    assert a.cwd == SQS and list(a.touched) == [SQS]   # startup's `cd`; nothing the scheduler read itself
    sh.run("cat /us-east-1/sqs/q0-1/metadata.json")
    sh.run("ls /us-west-2/sns")
    settle(sh)
    assert list(a.touched) == [SQS, f"{SQS}/q0-1", "/us-west-2/sns"]  # a file counts as its directory
    assert a.cwd == SQS
    sh.run("cd /us-west-2")
    settle(sh)
    assert a.cwd == "/us-west-2"
    sh.run("ls /nowhere")                                # a command that failed names nothing
    settle(sh)
    assert "/nowhere" not in a.touched and len(a.touched) == 4


# --- re-reading ----------------------------------------------------------------------------
def test_the_working_directory_is_re_read_before_it_expires():
    sh, _ = session(ttl=TTL, refresh_at=0.5, coverage_every=0)
    first = sh.ctx.index.get_scan(SQS).scanned_at
    assert until(lambda: sh.ctx.index.get_scan(SQS).scanned_at > first)
    time.sleep(TTL)                                       # well past the first read's expiry
    assert own(sh, "ls") == []                            # still answered from the cache
    assert ("refresh", "cloudcontrol", "ListResources") in background(sh)


def test_what_expired_is_read_again_in_its_turn():
    sh, _ = session(ttl=TTL, pin_weight=2.0)  # nothing named is pinned: only the working directory
    q = f"{SQS}/q0-0"
    first = sh.ctx.index.get_resource(q).fetched_at
    assert until(lambda: sh.ctx.index.get_resource(q).fetched_at > first, timeout=3 * TTL + 2)
    assert sh.ctx.index.get_resource(q).fetched_at - first >= TTL   # at expiry, not before


def test_an_answer_from_the_cache_does_not_renew_it():
    sh, _ = session()
    q = f"{SQS}/q0-0"
    before = sh.ctx.index.get_resource(q).fetched_at, sh.ctx.index.get_scan(SQS).scanned_at
    assert own(sh, "cat q0-0/metadata.json") == [] and own(sh, "ls") == []
    settle(sh)
    assert (sh.ctx.index.get_resource(q).fetched_at, sh.ctx.index.get_scan(SQS).scanned_at) == before


def test_a_long_listing_is_left_to_commands_unless_it_is_where_the_agent_is():
    sh, f = session(three_pages, start="/us-east-1", ttl=TTL, pin_weight=2.0, refresh_pages=2, coverage_every=0)
    assert own(sh, "ls --refresh sqs")
    assert sh.ctx.index.get_scan(SQS).pages == 3            # three pages cached; /us-east-1 is static: no pin
    n = len(sh.ctx.aws.factory.requests)
    time.sleep(2 * TTL)
    settle(sh)
    lists = [r for r in sh.ctx.aws.factory.requests[n:] if r.sent and r.phase != "command" and r.region == "us-east-1"
             and r.operation == "ListQueues"]
    assert lists == [] and sh.ctx.index.get_scan(SQS).pages == 3
    assert unit(sh, "scan", SQS).ready_at > time.time() + 60   # looked at again much later
    assert own(sh, "ls --refresh sqs")                      # a command read it again: three pages, fresh
    sh.run("cd sqs")                                        # and now it is the working directory: kept, whole
    scanned = sh.ctx.index.get_scan(SQS).scanned_at
    assert until(lambda: sh.ctx.index.get_scan(SQS).scanned_at > scanned)
    assert sh.ctx.index.get_scan(SQS).pages == 3


# --- failures ------------------------------------------------------------------------------
def test_a_failed_read_keeps_what_was_cached_and_backs_off():
    sh, f = session(ttl=TTL, pin_weight=2.0, coverage_every=0, backoff=30.0)
    q = f"{SQS}/q0-0"
    had = sh.ctx.index.get_resource(q)
    working = f.handlers[("cloudcontrol", "GetResource")]

    def broken(r, p):
        if sh.guard.phase != "command" and p["Identifier"].endswith("/q0-0"):
            raise RuntimeError("the network is down")
        return working(r, p)

    f.on("cloudcontrol", "GetResource", broken)
    u = unit(sh, "props", q)
    assert until(lambda: u.failures == 1, timeout=3 * TTL + 2)
    assert sh.ctx.index.get_resource(q) == had              # the old record, with its old time
    assert u.ready_at >= time.time() + 20                   # not tried again for half a minute
    n = len(sh.ctx.aws.factory.requests)
    time.sleep(TTL)
    assert not [r for r in sh.ctx.aws.factory.requests[n:] if r.sent and r.region == "us-east-1"
                and r.params.get("Identifier", "").endswith("/q0-0")]


def test_a_refusal_is_an_answer_looked_at_again_only_much_later():
    def denied(f):
        queues_world(f)
        f.on("sns", "ListTopics", lambda r, p: (_ for _ in ()).throw(
            __import__("fakes").client_error("AccessDenied", "no", "ListTopics", 403)))

    sh, _ = session(denied, ttl=TTL, coverage_every=0)
    assert sh.ctx.index.get_scan("/us-east-1/sns").status == Status.DENIED
    n = len(sh.ctx.aws.factory.requests)
    time.sleep(2 * TTL)
    sh.run("pwd")
    time.sleep(0.2)
    assert not [x for x in background(sh, n) if x[1] == "sns"]   # stored as denied; not asked again each TTL


# --- commands and the background -----------------------------------------------------------
def test_a_command_stops_the_background_and_its_end_starts_it_again():
    sh, f = session(go=False)
    seen = []
    working = f.handlers[("sqs", "ListQueues")]

    def during(r, p):
        seen.append((sh.guard.phase, sh.lookahead._run is None))
        return working(r, p)

    f.on("sqs", "ListQueues", during)
    assert sh.startup().ok
    settle(sh)
    assert sh.lookahead.snapshot().state == "running"
    sh.run("ls --refresh /us-east-1/sqs")
    assert ("command", True) in seen                       # paused while the command read
    assert sh.lookahead._run is not None                   # and running again after it
    sh.run("nonsense")                                     # a command that failed: it carries on
    assert sh.lookahead._run is not None


def test_nothing_is_read_behind_a_command_that_wrote_until_the_next_command():
    sh, _ = session()
    look = sh.lookahead
    look.cancel()
    look.begin_command()
    look.finish_command(True, cwd=SQS, wrote=True)          # as the shell ends `push`, without `resume`
    settle(sh)
    assert look._run is None and look.snapshot().state == "paused"
    sh.run("pwd")
    assert look._run is not None


def test_clear_forgets_the_table_and_the_next_command_starts_it_again():
    sh, _ = session()
    assert len(sh.lookahead.table) > 20
    sh.run("clear")
    settle(sh)
    assert len(sh.lookahead.table) == 0 and sh.lookahead._run is None
    assert sh.ctx.index.get_resource(f"{SQS}/q0-0") is None   # nothing put back behind `clear`
    sh.run("ls")
    settle(sh)
    assert unit(sh, "props", f"{SQS}/q0-0").hint is not None  # read again, in the new epoch
    assert sh.ctx.index.get_resource(f"{SQS}/q0-0") is not None


def test_what_a_command_read_is_not_read_again():
    sh, _, _ = make_shell(queues_world, start=SQS, ttl=300.0, budget=30)   # no background at first
    sh.startup()
    assert own(sh, "cat q0-0/metadata.json")
    sh.lookahead = Scheduler(sh.vfs, rate=1000.0, burst=1000.0)            # the scheduler joins a session under way
    OPEN.append(sh)
    sh.run("ls")
    settle(sh)
    gets = [r.params["Identifier"] for r in sh.ctx.aws.factory.requests
            if r.sent and r.phase == "lookahead" and r.operation == "GetResource" and r.region == "us-east-1"]
    assert len(gets) == 1 and gets[0].endswith("/q0-1")     # q0-0 is in the index, fresh: no request
    assert unit(sh, "props", f"{SQS}/q0-0").hint == sh.ctx.index.get_resource(f"{SQS}/q0-0").fetched_at


# --- limits --------------------------------------------------------------------------------------
def test_its_requests_do_not_use_up_the_sessions_cap():
    sh, _ = session()
    sent = len(background(sh))
    assert sent > 20
    commands = sum(1 for r in sh.ctx.aws.factory.requests if r.sent and r.phase == "command")
    assert sh.guard.session_budget.used == commands
    assert Budget(1).session and sh.guard.session_budget.limit == 2000


def test_it_stops_when_no_command_comes_and_goes_on_with_the_next():
    sh, _ = session(ttl=0.3, idle_stop=0.4)
    assert until(lambda: sh.lookahead.snapshot().state == "idle")
    n = len(sh.ctx.aws.factory.requests)
    time.sleep(0.6)                                          # two TTLs: everything expired, nothing re-read
    assert background(sh, n) == []
    sh.run("pwd")
    assert until(lambda: len(background(sh, n)) > 0)


def test_a_services_requests_are_paced():
    def many(f):
        empty_setup(f)
        queues_setup(1, per_page=12)(f)

    sh, _ = session(many, go=False, rate=5.0, burst=1.0, coverage_every=0)
    began = time.monotonic()
    assert sh.startup().ok
    time.sleep(0.6)
    took = time.monotonic() - began
    gets = [r for r in sh.ctx.aws.factory.requests if r.sent and r.phase == "lookahead" and r.operation == "GetResource"]
    assert 1 <= len(gets) <= 1 + 5 * took + 2                # twelve are waiting; about five a second are sent
    assert len(gets) < 12


def test_the_scheduler_stays_cheap_on_a_large_table():
    """A rate-limited scheduler reuses the ranking without rescanning thousands of paths."""
    def large(f):
        empty_setup(f)
        queues_setup(1, per_page=1500)(f)

    sh, f = session(large, start="/us-east-1", go=False, ttl=60.0, rate=2.0, burst=2.0)
    f.delay = 0.1
    assert sh.startup().ok
    assert until(lambda: sh.lookahead.snapshot().paths > 3000, timeout=10)
    time.sleep(1.0)                                          # registering 3,000 paths is paid once
    look = sh.lookahead
    counts = {"plan": 0, "fresh": 0}
    plan, fresh = look.table.plan, look._fresh

    def counted_plan(*a, **kw):
        counts["plan"] += 1
        return plan(*a, **kw)

    def counted_fresh(*a, **kw):
        counts["fresh"] += 1
        return fresh(*a, **kw)

    look.table.plan, look._fresh = counted_plan, counted_fresh
    sent, began = look._sent, time.monotonic()
    time.sleep(4.0)
    took, started = time.monotonic() - began, look._sent - sent
    assert started >= 4                                      # it was working, not asleep
    assert look.snapshot().due > 2500                        # with thousands of paths waiting
    assert counts["plan"] <= took / look.cfg.plan_every + 3, counts   # not a ranking per wake-up
    assert counts["fresh"] <= 3 * started + 10, counts       # the index is asked about what it starts, no more


def test_newly_found_paths_are_ranked_within_the_plan_interval():
    sh, _ = session(go=False, plan_every=0.3, rate=20.0, burst=1.0)   # paced, so a ranking is in use for a while
    assert sh.startup().ok
    settle(sh, 15)
    st = sh.lookahead.snapshot()
    assert st.paths == st.fetched and st.paths > 20          # what each listing named was reached all the same
    assert unit(sh, "scan", "/us-west-2/sqs").hint is not None


def test_a_command_makes_it_rank_again_at_once():
    sh, _ = session(plan_every=3600.0)                       # no ranking by the clock
    assert unit(sh, "props", "/us-west-2/sqs/q0-0").hint is not None
    ranked = sh.lookahead._planned_at
    sh.run("cd /us-west-2/sqs")
    settle(sh)
    assert sh.lookahead._planned_at > ranked                 # the agent moved: the old order no longer holds
    assert ("props", "/us-west-2/sqs") not in sh.lookahead._pins and ("scan", "/us-west-2/sqs") in sh.lookahead._pins


def test_a_throttle_slows_that_service_down_only():
    sh, _ = session()
    look = sh.lookahead
    here = bucket_of("sqs", "us-west-2")                     # sqs in the other region: the scheduler read it there
    look._local.unit = unit(sh, "props", f"{SQS}/q0-0")      # as on a pool worker reading it
    try:
        look.finished(SimpleNamespace(service="cloudcontrol", region="us-east-1", outcome="ThrottlingException"))
    finally:
        look._local.unit = None
    assert look.buckets["cloudcontrol"].rate == 500.0 and look.buckets[here].rate == 1000.0
    look.finished(SimpleNamespace(service="sqs", region="us-west-2", outcome="ThrottlingException"))  # a command's request: not its
    assert look.buckets[here].rate == 1000.0


def test_a_rate_is_one_services_in_one_region_and_cloud_controls_is_the_accounts():
    """The services count their limits per region, so seventeen regions of one
    service are seventeen buckets; Cloud Control's limit is the account's."""
    assert bucket_of("ec2", "us-east-2") == "ec2@us-east-2" != bucket_of("ec2", "eu-north-1")
    assert bucket_of("cloudcontrol", "us-east-2") == bucket_of("cloudcontrol", "eu-north-1") == "cloudcontrol"
    assert bucket_of("iam", None) == "iam"
    sh, _ = session()
    look = sh.lookahead
    look._local.unit = unit(sh, "props", f"{SQS}/q0-0")
    try:
        for region in ("us-west-2", "us-west-2", "us-east-1"):
            look.finished(SimpleNamespace(service="ec2", region=region, outcome="ThrottlingException" if region == "us-west-2" else "ok"))
    finally:
        look._local.unit = None
    assert look.buckets["ec2@us-west-2"].rate == 250.0 and look.buckets["ec2@us-east-1"].rate == 1000.0


def test_cloud_control_has_a_rate_and_a_share_of_the_slots_of_its_own():
    """However fast the services' own APIs are read, Cloud Control is asked at
    its own pace, and never holds more than its share of the reads in flight."""
    sh, _ = session(go=False, rate=1000.0, cc_rate=2.0, width=8, cc_width=2)
    look = sh.lookahead
    assert look._bucket("cloudcontrol").rate == 2.0 and look._bucket("sqs@us-west-2").rate == 1000.0
    assert Scheduler(sh.vfs, rate=1.0, cc_rate=2.0)._bucket("cloudcontrol").rate == 1.0   # never above `rate`
    assert Scheduler(sh.vfs, rate=5.0)._bucket("cloudcontrol").rate == 5.0                # none of its own: `rate`
    peak = []
    began = look._dispatch

    def dispatch(u, via, run):
        ok = began(u, via, run)
        peak.append(look._flying_cc)
        return ok

    look._dispatch = dispatch
    assert sh.startup().ok
    settle(sh, 30.0)
    assert peak and max(peak) <= 2 and look._flying_cc == 0


@pytest.mark.parametrize("off", [{"enabled": False}, {"policy": "off"}], ids=["rate 0", "--prefetch off"])
def test_off_reads_nothing(off):
    sh, _ = session(go=False, **off)
    assert sh.startup().ok
    sh.run("ls")
    time.sleep(0.2)
    assert background(sh) == [] and sh.lookahead._thread is None
    assert not sh.discovering and sh.lookahead.debug_line() is None


# --- the session around it -----------------------------------------------------------------------
def test_debug_shows_the_table_after_each_command():
    sh, _ = session(go=False)
    err = io.StringIO()
    sh.guard.listeners.append(DebugLog(err))
    assert sh.startup().ok
    settle(sh)
    snap = sh.lookahead.snapshot()
    assert snap.paths + snap.static == len(sh.lookahead.table)
    assert snap.fetched == snap.paths == snap.fresh > 20     # everything was fetched, moments ago
    assert snap.average_age < 5 and snap.in_flight == 0 and snap.due == 0
    sh.run("pwd")
    last = [line for line in err.getvalue().splitlines() if line.startswith("prefetch nearby: ")][-1]
    assert last == snap.line() and last.endswith("; running")  # what it was doing when the command arrived
    assert f"prefetch nearby: {snap.paths} paths (+{snap.static} static dirs): 100% fetched, 100% fresh, avg age " in last
    # nothing read yet: no shares to give, and no line at all when it is off
    assert Snapshot(0, 0, 0, 0, None, 0, 0, "paused").line() == \
        "prefetch nearby: 0 paths (+0 static dirs): - fetched, - fresh, avg age -; 0 in flight, 0 due; paused"
    off, _ = session(go=False, enabled=False)
    assert off.lookahead.debug_line() is None


def test_a_snapshot_counts_what_expired_as_read_and_not_fresh():
    sh, _ = session(ttl=TTL, idle_stop=0.2)                 # it stops soon, so nothing is re-read
    assert until(lambda: sh.lookahead.snapshot().state == "idle")
    time.sleep(TTL + 0.1)
    snap = sh.lookahead.snapshot()
    assert snap.fetched == snap.paths and snap.fresh == 0
    assert 20 < snap.due <= snap.paths                   # all but the ones a failed read holds back
    assert snap.average_age > TTL and snap.state == "idle"


def test_a_commands_own_read_ends_a_units_back_off():
    sh, _ = session()
    u = unit(sh, "props", f"{SQS}/q0-0")
    u.ready_at, u.failures = time.time() + 600, 3            # given up on for ten minutes
    assert own(sh, "cat q0-0/metadata.json") == []           # the command asked for it (and the cache answered)
    settle(sh)
    assert (u.ready_at, u.failures) == (0.0, 0)
    assert u.hint == sh.ctx.index.get_resource(u.path).fetched_at


def test_the_heat_sources_survive_a_session_file():
    sh, _ = session()
    sh.run("ls /us-west-2/sns")
    settle(sh)
    state = sh.lookahead.state()
    other, _ = session(go=False)
    other.lookahead.restore_state(state)                     # as a served session started over its session file
    settle(other)
    assert other.lookahead.activity.cwd == SQS and "/us-west-2/sns" in other.lookahead.activity.touched
    # it goes on reading at once, before any command: the working directory's queues, then the rest
    assert unit(other, "props", f"{SQS}/q0-0").hint is not None and len(background(other)) > 20
    assert unit(other, "scan", "/us-west-2/sqs").hint is not None
    other.lookahead.restore_state({"unknown": []})
    assert other.lookahead.state() == {HEAT: other.lookahead.activity.dump()}


def test_background_session_prefetch_defaults_and_limits(monkeypatch):
    from fakes import FakeFactory

    monkeypatch.setattr("cloudfs.cli.Boto3Factory", lambda guard, **kwargs: FakeFactory(guard))
    kwargs = dict(index_path=":memory:", ttl=60,
                  budget=20, json_mode=False)
    sh = build(None, "us-east-1", background=True, **kwargs)
    OPEN.append(sh)
    assert isinstance(sh.lookahead, Scheduler)
    cfg = sh.lookahead.cfg
    assert cfg.idle_stop == 600.0
    assert (cfg.rate, cfg.cc_rate, cfg.width, cfg.cc_width) == (2.0, 2.0, 16, 2)
    # With --service-apis most reads go to the services' own APIs: faster and wider, Cloud Control's share as it was.
    local = build(None, "us-east-1", background=True, service_apis="all", **kwargs)
    OPEN.append(local)
    cfg = local.lookahead.cfg
    assert (cfg.rate, cfg.cc_rate, cfg.width, cfg.cc_width) == (50.0, 2.0, 64, 2) and local.ctx.parallel >= 64
    tuned = build(None, "us-east-1", background=True, service_apis="all",
                        prefetch_rate=5.0, **kwargs)
    OPEN.append(tuned)
    assert (tuned.lookahead.cfg.rate, tuned.lookahead.cfg.width) == (5.0, 64)
    served = build(None, "us-east-1", background=True, session_limit=None, prefetch_rate=4.0, **kwargs)
    OPEN.append(served)
    assert (served.lookahead.cfg.rate, served.lookahead.cfg.idle_stop) == \
        (4.0, 600.0)
    disabled = build(None, "us-east-1", background=True, prefetch_rate=0, **kwargs)
    OPEN.append(disabled)
    assert not disabled.lookahead.enabled

    one_shot = build(None, "us-east-1", **kwargs)
    try:
        assert not isinstance(one_shot.lookahead, Scheduler)
    finally:
        one_shot.ctx.close()
        one_shot.ctx.index.close()


@pytest.mark.parametrize("policy,first", [("nearby", "q0-0"), ("learned", "q0-1")])
def test_saved_browsing_patterns_choose_the_next_background_read(policy, first, monkeypatch):
    # Equal heat for the two queues makes their learned ordering observable.
    sh, _ = session(go=False, policy="learned", touches=0)
    # Hold background work until the second session so the only evidence is user demand.
    monkeypatch.setattr(sh.lookahead, "_ensure_thread", lambda: None)
    assert sh.startup().ok
    for line in ("ls", "cat q0-1/metadata.json", "ls", "cat q0-1/metadata.json"):
        assert sh.run(line).ok
    sh.lookahead._drain()
    state = json.loads(json.dumps(sh.state()))
    transitions = state["prefetch"]["learned"]["transitions"]
    assert transitions.count([["ls", SQS], ["props", SQS + "/q0-1"]]) == 2

    other, factory = session(go=False, policy=policy, touches=0, width=1, cc_width=1)
    other.restore_state(state)
    settle(other)
    ids = [r.params["Identifier"].split("/")[-1] for r in factory.requests
           if r.sent and r.phase == "lookahead" and r.operation == "GetResource" and r.region == "us-east-1"]
    assert ids == [first, "q0-0" if first == "q0-1" else "q0-1"]
    assert other.lookahead.debug_line().startswith(f"prefetch {policy}:")
    if policy == "learned":
        assert other.lookahead.state()["learned"]["timings"]
        assert other.run("clear").ok
        assert other.lookahead.state()["learned"] == {"context": None, "transitions": [], "timings": []}
    else:
        assert "learned" not in other.lookahead.state()


def test_learned_scores_use_command_context_and_seconds_saved_per_request():
    from cloudfs.learned import Learned

    model = Learned()
    ls = ("ls", SQS)
    cd = ("cd", SQS)
    first = ("props", SQS + "/q0-0")
    second = ("props", SQS + "/q0-1")
    model.observe(None, ls)
    model.observe(first, ls)
    model.observe(first, cd)
    model.observe(second, cd)
    scores = model.scores()
    assert scores[second] > scores.get(first, 1)
    model.observe(None, ls)
    assert model.scores()[first] > model.scores().get(second, 1)
    model.timings.extend([(first, 0.1), (second, 1.0)])
    assert model.scores()[first] < model.scores()[second]


def test_learned_timing_counts_each_aws_request_in_a_group(monkeypatch):
    from cloudfs.scheduler import Unit

    sh, _ = session(go=False, policy="learned")
    scheduler = sh.lookahead
    now = 10.0

    def read(unit, via):
        nonlocal now
        with sh.guard.unit():
            for _ in range(2):
                sh.guard.check("cloudcontrol", "us-east-1", "ListResources", {})
                now += 3.0
        return now

    monkeypatch.setattr("cloudfs.scheduler.time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(scheduler, "_read", read)
    budget = Budget(1)
    target = Unit("scan", SQS)
    scheduler._job(target, None, budget, "lookahead", sh.ctx.index.epoch)
    assert budget.used == 1
    assert list(scheduler.learned.timings) == [(target.key, 3.0)]
