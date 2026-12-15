"""Concurrent reads preserve command output, request budgets and cancellation."""

from __future__ import annotations

import io
import json
import re
import sys
import threading
import time
from collections import Counter

import pytest
from fakes import ACCOUNT, RequestLog, make_shell
from test_core import regions_setup
from test_ec2 import World

from cloudfs.aws import client_config
from cloudfs.debug import DebugLog
from cloudfs.guard import Budget, BudgetExceeded, Guard, OperationNotAllowed
from cloudfs.index import Index
from cloudfs.prefetch import Lookahead, Signal
from cloudfs.vfs import Ctx

DELAY = 0.05  # seconds per fake AWS call
REGIONS = ["us-east-1", "us-west-2", "eu-west-1", "ap-south-1"]
QUEUES = {"us-east-1": ["app-orders", "app-billing"], "us-west-2": ["app-west"], "eu-west-1": ["app-eu"]}


def world(regions=REGIONS):
    """EC2 instances, volumes and groups in us-east-1 (tests/test_ec2.py), a
    default security group in every other region (as in AWS), queues in three
    regions, nothing else (other types are unavailable: empty)."""
    w = World()

    def setup(f):
        w.setup(f)
        f.on("ec2", "DescribeRegions", lambda r, p: {"Regions": [
            {"RegionName": x, "OptInStatus": "opt-in-not-required"} for x in regions]})

        def list_resources(r, p):
            if r != "us-east-1" and p["TypeName"] == "AWS::EC2::SecurityGroup":
                return {"ResourceDescriptions": [{"Identifier": f"sg-default-{r}",
                                                  "Properties": json.dumps({"Id": f"sg-default-{r}"})}]}
            return w.list_resources(r, p)

        f.on("cloudcontrol", "ListResources", list_resources)
        f.on("sqs", "ListQueues", lambda r, p: {"QueueUrls": [
            f"https://sqs.{r}.amazonaws.com/{ACCOUNT}/{q}" for q in QUEUES.get(r, [])]})

    return setup


OPEN: list = []  # sessions a test opened, closed after it


@pytest.fixture(autouse=True)
def close_sessions():
    yield
    while OPEN:
        OPEN.pop().close()


def session(parallel: int, *, delay: float = DELAY, lookahead: int = 0, setup=None, walk_budget: int = 200):
    sh, f, out = make_shell(setup or world(), start="/us-east-1", lookahead=lookahead, budget=30, parallel=parallel)
    sh.walk_budget = walk_budget
    f.delay = delay
    OPEN.append(sh.ctx)
    return sh, f, out


def calls(f, start: int = 0) -> Counter:
    return Counter((s, r, o, json.dumps(p, sort_keys=True, default=str)) for s, r, o, p in f.calls[start:])


def play(lines: list[str], parallel: int, **kw):
    """(printed output, AWS calls) for one session running `lines`."""
    sh, f, out = session(parallel, **kw)
    sh.startup()
    for line in lines:
        sh.emit(sh.run(line))
    return out.getvalue(), calls(f)


# Same output and the same set of AWS calls either way: emptiness checks
# stop at a service's first type with something in it, in parallel too.
SAME_CALLS = {
    "ls a region": ["ls /us-east-1"],
    "ls two regions": ["ls /us-east-1 /us-west-2"],
    "ls a region, then each service": ["ls /us-east-1", "ls /us-east-1/ec2", "ls /us-east-1/cloudwatch",
                                       "ls -l /us-west-2", "ls /us-west-2/ec2"],
    "ls ec2": ["ls ec2", "ls -l ec2", "ls ec2/volumes"],
    "find by name": ["find / -name 'app-*'", "find / -name 'vol-*'", "find / -type d -name '*s'"],
    "find to -maxdepth 3": ["find / -maxdepth 3 -name 'app-*'", "find / -maxdepth 3 -name instances",
                            "find /us-east-1 -maxdepth 2"],
    "ls -R": ["ls -R /us-east-1", "ls -R /us-west-2/sqs"],
}


@pytest.mark.parametrize("name", sorted(SAME_CALLS))
def test_same_output_and_same_calls_as_one_at_a_time(name):
    lines = SAME_CALLS[name]
    one, one_calls = play(lines, 1, delay=0.005)
    many, many_calls = play(lines, 8, delay=0.005)
    assert many == one
    assert many_calls == one_calls
    assert "stopped early" not in one


def test_cd_and_look_ahead_same_output_and_calls():
    lines = ["cd /us-east-1", "cd sqs", "ls", "cd /us-west-2", "ls -l"]
    one, one_calls = play(lines, 1, delay=0.005, lookahead=5)
    many, many_calls = play(lines, 8, delay=0.005, lookahead=5)
    assert many == one and many_calls == one_calls
    # look-ahead filled the flat services' first pages (s3, sqs, sns: one call each)
    assert sum(n for (s, r, o, _), n in many_calls.items() if r == "us-east-1" and s in ("s3", "sqs", "sns")) == 3


def test_cd_into_a_service_and_look_ahead_same_output_and_calls():
    lines = ["cd /us-east-1/ec2", "ls", "cd /us-west-2/ec2", "ls -l"]
    one, one_calls = play(lines, 1, delay=0.005, lookahead=5)
    many, many_calls = play(lines, 8, delay=0.005, lookahead=5)
    assert many == one and many_calls == one_calls


def test_a_limited_client_without_its_client_raises_attribute_error_not_recursion():
    """copy.copy and pickle make the instance without __init__, then ask it
    for __setstate__ and the like: with no `_client` that must be an
    AttributeError, not a lookup of `_client` through `__getattr__` again."""
    import copy

    from cloudfs import aws

    sh, _, _ = make_shell(catalog=False)
    inner = sh.ctx.aws.factory.client("sqs", "us-east-1")
    c = aws._Limited(inner, threading.BoundedSemaphore(1))
    dup = copy.copy(c)   # no RecursionError
    assert dup._client is inner
    bare = object.__new__(aws._Limited)
    for name in ("_client", "__setstate__", "__deepcopy__"):
        with pytest.raises(AttributeError):
            getattr(bare, name)


# --- budgets -----------------------------------------------------------------
def test_budget_is_exact_under_concurrency():
    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)  # switch threads as often as possible
    try:
        b = Budget(5000)
        ok = Counter()
        start = threading.Barrier(16)

        def spend(i):
            start.wait()
            for _ in range(1000):
                try:
                    b.spend()
                    ok[i] += 1
                except BudgetExceeded:
                    pass

        threads = [threading.Thread(target=spend, args=(i,)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        sys.setswitchinterval(old)
    assert sum(ok.values()) == 5000 and b.used == 5000 and b.remaining == 0


def test_workers_share_the_callers_budget_and_count_every_call():
    ctx = bare_ctx(8)
    g = ctx.guard
    requests = RequestLog(g)
    b = Budget(50, command=7)
    g.set_budget(b, phase="lookahead")

    def call(i):
        try:
            g.check("sqs", "us-east-1", "ListQueues", {"QueueNamePrefix": str(i)})
            return True
        except BudgetExceeded:
            return False

    sent = ctx.map(call, range(80))
    assert sum(sent) == 50 == b.used
    recs = [r for r in requests if r.sent]
    assert len(recs) == 50 and all(r.command == 7 and r.phase == "lookahead" for r in recs)
    assert len(requests) == 80  # the 30 refused ones are logged too
    # Afterwards a worker is back to its own state (no budget).
    assert ctx._executor().submit(lambda: (g.budget, g.phase)).result() == (None, "command")


def test_a_stopped_parallel_find_is_a_prefix_and_says_how_far_it_got():
    regions = [f"zz-test-{i}" for i in range(1, 16)] + ["us-east-1"]
    setup = regions_setup(regions, set(regions))
    full = session(1, delay=0, setup=setup, walk_budget=1000)[0]
    full.startup()
    everything = full.run("find / -name 'app-*'").output["matches"]
    sh, f, _ = session(8, delay=0.002, setup=setup, walk_budget=40)
    sh.startup()
    res = sh.run("find / -name 'app-*'")
    got, stopped = res.output["matches"], res.output["stopped"]
    assert got and got == everything[:len(got)] and len(got) < len(everything)
    m = re.fullmatch(r"request budget of 40 used up; /us-east-1 searched completely, other regions to -maxdepth (\d)",
                     stopped or "")
    assert m, stopped
    assert len([r for r in sh.ctx.aws.factory.requests if r.sent and r.command == sh.guard.command_no]) <= 40
    # what it says can be rerun: at that depth the search completes
    assert sh.run(f"find / -maxdepth {m.group(1)} -name sqs").output["complete"]


# --- the pool ----------------------------------------------------------------
def bare_ctx(parallel: int) -> Ctx:
    ctx = Ctx(None, Index(":memory:"), Guard(), [], parallel=parallel)
    OPEN.append(ctx)
    return ctx


def test_map_keeps_input_order_and_runs_inline_when_it_should():
    ctx = bare_ctx(4)
    me = threading.current_thread().name

    def slow(i):
        time.sleep(0.01 * (5 - i % 5))  # later items finish first
        return i, threading.current_thread().name

    out = ctx.map(slow, range(10))
    assert [i for i, _ in out] == list(range(10))
    assert {n for _, n in out} - {me} and all(n.startswith("cloudfs-aws") for _, n in out)
    assert ctx.map(slow, [1]) == [(1, me)]                     # one item: no hop to the pool
    assert [n for _, n in bare_ctx(1).map(slow, range(3))] == [me] * 3  # one worker: a plain loop
    ctx.close()
    assert [n for _, n in ctx.map(slow, range(3))] == [me] * 3  # closed: inline


def test_nested_maps_never_deadlock():
    ctx = bare_ctx(2)

    def level(depth):
        def fn(i):
            if depth == 0:
                return (i, threading.current_thread().name)
            return ctx.map(level(depth - 1), range(3))
        return fn

    done = {}
    t = threading.Thread(target=lambda: done.setdefault("r", ctx.map(level(3), range(3))), daemon=True)
    t.start()
    t.join(10)
    assert not t.is_alive(), "nested ctx.map deadlocked"
    r = done["r"]  # three maps deep below the top one: 3 x 3 x 3 x 3 results
    leaves = [leaf for a in r for b in a for c in b for leaf in c]
    assert [i for i, _ in leaves] == [0, 1, 2] * 27
    assert all(n.startswith("cloudfs-aws") for _, n in leaves)  # nested maps ran inline in the workers


def test_a_failure_is_raised_after_the_running_items_finish_and_stops_the_rest():
    ctx = bare_ctx(2)
    g = ctx.guard
    g.set_budget(Budget(100))
    started, finished = [], []

    def fn(i):
        started.append(i)
        if i == 0:
            g.check("s3", "us-east-1", "GetObject", {"Bucket": "b", "Key": "k"})  # refused before sending
        time.sleep(0.05)
        finished.append(i)
        return i

    with pytest.raises(OperationNotAllowed):
        ctx.map(fn, range(20))
    assert set(started) - set(finished) == {0}   # everything that started has finished
    assert len(started) <= 4                     # and nothing after the failure was started
    n = len(started)
    time.sleep(0.1)
    assert len(started) == n                     # no futures left running


def test_operation_not_allowed_in_a_worker_fails_the_command_as_before():
    def setup(f):
        world()(f)

        def sneaky(r, p):  # a node that would try a forbidden call while listing
            f.guard.check("s3", r, "GetObject", {"Bucket": "b", "Key": "k"})

        f.on("ec2", "DescribeSubnets", sneaky)

    errors = []
    for parallel in (1, 8):
        sh, f, _ = session(parallel, delay=0.005, setup=setup)
        sh.startup()
        res = sh.run("ls ec2")
        errors.append(res.error)
        assert not res.ok and "s3:GetObject is not allowed" in res.error
    assert errors[0] == errors[1]


def test_cancel_stops_parallel_look_ahead():
    gate = threading.Event()

    def setup(f):
        world()(f)

        def held(answer):
            def fn(r, p):
                gate.wait(5)
                return answer
            return fn

        f.on("s3", "ListBuckets", held({"Buckets": []}))     # then ListDirectoryBuckets, ListTableBuckets
        f.on("s3", "ListDirectoryBuckets", lambda r, p: {"Buckets": []})
        f.on("sqs", "ListQueues", held({"QueueUrls": []}))
        f.on("sns", "ListTopics", held({"Topics": []}))

    sh, f, _ = session(8, delay=0, setup=setup)
    sh.lookahead = Lookahead(sh.vfs, 5)
    t = threading.Thread(target=sh.startup)
    t.start()
    deadline = time.monotonic() + 5
    while len([c for c in f.calls if c[0] in ("s3", "sqs", "sns")]) < 3 and time.monotonic() < deadline:
        time.sleep(0.005)
    assert len([c for c in f.calls if c[0] in ("s3", "sqs", "sns")]) == 3  # all three in flight at once
    n = len(f.calls)
    sh.lookahead.cancel()                           # the user moves on: cancelled (every command does this
    gate.set()                                      # first; one that shows no directory then resumes a new walk)
    t.join(5)
    assert not t.is_alive()
    assert len(f.calls) == n                        # s3's next listing was never sent
    look = [r for r in sh.ctx.aws.factory.requests if r.phase == "lookahead"]
    assert any(not r.sent and "cancelled" in (r.error or "") for r in look)


def test_a_cancelled_budget_stops_look_ahead_before_any_call():
    sh, f, _ = session(8, delay=0)
    sh.startup()
    n = len(f.calls)
    cancel = threading.Event()
    cancel.set()
    node = sh.vfs.resolve("/us-west-2")
    sh.guard.set_budget(Budget(5, label="look-ahead", cancel=cancel), phase="lookahead")
    try:
        sh.lookahead._run(Signal(node, sh.vfs.listing(node, "cached", prune=False)))
    finally:
        sh.guard.set_budget(None)
    assert len(f.calls) == n


def test_debug_summary_counts_the_workers_calls():
    sh, f, _ = session(8)
    threads = []
    inner = f.handlers[("sqs", "ListQueues")]
    f.on("sqs", "ListQueues", lambda r, p: (threads.append(threading.current_thread().name), inner(r, p))[1])
    err = io.StringIO()
    sh.guard.listeners.append(DebugLog(err, color=False))
    sh.startup()
    n = len(f.calls)
    sh.run("ls /us-east-1")
    no = sh.guard.command_no
    mine = [r for r in sh.ctx.aws.factory.requests if r.sent and r.command == no]
    last = err.getvalue().splitlines()[-1]
    assert re.fullmatch(rf"aws: {len(mine)} calls in \d+\.\ds", last), last
    assert len(mine) == len(f.calls) - n >= 5 and all(r.phase == "command" for r in mine)
    assert threads and all(n.startswith("cloudfs-aws") for n in threads)   # made by pool workers
    assert all(r.command < no for r in sh.ctx.aws.factory.requests if r not in mine)  # nothing else counted


def test_closing_a_session_shuts_its_pool_down():
    from cloudfs.cli import _close

    sh, _, _ = session(8)
    sh.startup()
    assert sh.run("ls /us-east-1").ok
    workers = sh.ctx._pool.threads
    assert workers and all(t.daemon for t in workers)  # exiting never waits for them
    _close(sh)
    for t in workers:
        t.join(2)
    assert all(not t.is_alive() for t in workers)
    assert sh.ctx._pool is None


def test_client_config_follows_parallel():
    cfg = client_config(32)
    assert cfg.max_pool_connections == 32 and cfg.retries["mode"] == "adaptive"
    one = client_config(1)
    assert one.max_pool_connections == 10 and one.retries["mode"] == "standard"  # with the default pool size


# --- what the budget could not cover (one at a time and in parallel alike) ----
@pytest.mark.parametrize("parallel", [1, 8])
def test_a_budget_cut_emptiness_check_is_said_and_the_rerun_finishes_it(parallel):
    line = "ls /us-east-1 /us-west-2 /eu-west-1"   # about 34 requests, budget 30
    sh, f, out = session(parallel, delay=0.002)
    sh.startup()
    res = sh.run(line)
    note = "/eu-west-1: not every directory could be checked (request budget of 30 used up); run it again"
    assert not res.ok and res.error.endswith(note) and res.to_json()["error"].endswith(note)
    sh.emit(res)
    assert out.getvalue().splitlines()[-1] == "ls: " + note
    again = sh.run(line)                           # continues from the cache
    assert again.ok, again.error
    assert again.text == "/us-east-1:\nec2/\nsqs/\n\n/us-west-2:\nec2/\nsqs/\n\n/eu-west-1:\nec2/\nsqs/"


@pytest.mark.parametrize("parallel", [1, 8])
def test_look_ahead_never_keeps_a_page_the_budget_cut_short(parallel):
    def setup(f):
        world()(f)
        f.on("s3", "ListBuckets", lambda r, p: {"Buckets": []})
        f.on("s3", "ListDirectoryBuckets", lambda r, p: {"Buckets": []})
        f.on("s3tables", "ListTableBuckets", lambda r, p: {"tableBuckets": []})

    sh, f, _ = session(parallel, delay=0.002, setup=setup, lookahead=2)
    sh.startup()                                  # look-ahead in /us-east-1: s3 takes 3 requests, budget 2
    assert sh.ctx.index.get_scan("/us-east-1/s3") is None
    n = len(f.calls)
    res = sh.run("ls -l /us-east-1/s3")           # so ls reads it whole, and finds it empty
    assert [c[2] for c in f.calls[n:]] == ["ListBuckets", "ListDirectoryBuckets", "ListTableBuckets"]
    assert res.ok and res.text == "total 0", (res.error, res.text)


@pytest.mark.parametrize("parallel", [1, 8])
def test_a_find_cut_by_the_budget_inside_a_listing_is_not_complete(parallel):
    def setup(f):
        world()(f)

        def paged(r, p):  # two pages of queues in us-east-1
            if r != "us-east-1":
                return {"QueueUrls": []}
            if p.get("NextToken"):
                return {"QueueUrls": [f"https://sqs.{r}.amazonaws.com/{ACCOUNT}/app-late"]}
            return {"QueueUrls": [f"https://sqs.{r}.amazonaws.com/{ACCOUNT}/app-early"], "NextToken": "2"}

        f.on("sqs", "ListQueues", paged)

    sh, f, _ = session(parallel, delay=0.002, setup=setup, walk_budget=1)
    sh.startup()
    res = sh.run("find /us-east-1/sqs -name 'app-*'")    # the second page is refused
    assert not res.output["complete"] and "request budget of 1 used up" in res.output["stopped"]


def test_exit_does_not_wait_for_look_ahead_in_flight():
    from cloudfs.cli import _close

    gate = threading.Event()

    def setup(f):
        world()(f)
        f.on("sqs", "ListQueues", lambda r, p: (gate.wait(10), {"QueueUrls": []})[1])

    sh, f, _ = session(8, delay=0, setup=setup)
    from cloudfs.scheduler import Scheduler

    sh.lookahead = Scheduler(sh.vfs)
    sh.startup()                                   # look-ahead: sqs is held at the gate
    deadline = time.monotonic() + 5
    while not any(c[2] == "ListQueues" for c in f.calls) and time.monotonic() < deadline:
        time.sleep(0.005)
    t0 = time.monotonic()
    _close(sh)
    assert time.monotonic() - t0 < 0.5             # did not wait for the held call
    gate.set()


def test_a_scan_and_its_entries_are_read_together():
    from cloudfs.model import Entry, Kind, Page

    idx = Index(":memory:")
    stop = threading.Event()

    def writer():
        n = 0
        while not stop.is_set():
            n = n % 7 + 1
            idx.put_page("/d", Page([Entry(name=f"e{i}", kind=Kind.DIR) for i in range(n)]), first=True)

    t = threading.Thread(target=writer, daemon=True)
    t.start()
    try:
        for _ in range(2000):
            rec, entries = idx.get_listing("/d")
            assert rec is None or rec.count == len(entries)
    finally:
        stop.set()
        t.join(5)


def test_clients_are_made_once_and_without_waiting_on_each_other():
    from cloudfs.aws import AwsSession

    made = Counter()

    class SlowFactory:
        def client(self, service, region):
            time.sleep(0.1)
            made[(service, region)] += 1
            return object()

    aws = AwsSession(SlowFactory(), Guard())
    ctx = bare_ctx(8)
    t0 = time.monotonic()
    got = ctx.map(lambda k: aws.client("sqs", k), [f"r{i % 4}" for i in range(16)])
    took = time.monotonic() - t0
    assert set(made.values()) == {1} and len(made) == 4          # one client per key
    assert all(got[i] is got[i % 4] for i in range(16))
    assert took < 0.3, took                                       # four keys made side by side, not in turn


# --- a walk the budget stopped: a prefix of the whole, and says so ------------
FIND_SHAPES = ["find /", "find / -maxdepth 2", "find / -maxdepth 3 -name instances", "find / -type d -name '*s'"]


@pytest.mark.parametrize("parallel", [1, 8])
@pytest.mark.parametrize("line", FIND_SHAPES)
def test_a_find_at_any_budget_prints_a_prefix_and_never_claims_more(line, parallel):
    full, _, _ = session(1, delay=0, walk_budget=10_000)
    full.startup()
    everything = full.run(line).output["matches"]
    for budget in range(4, 91):
        sh, f, _ = session(parallel, delay=0, walk_budget=budget)
        sh.startup()
        res = sh.run(line)
        got = res.output["matches"]
        assert got == everything[:len(got)], (budget, res.output["stopped"])  # nothing missing, nothing made up
        if res.output["complete"]:
            assert res.ok and got == everything, budget
        else:
            assert not res.ok and res.error.startswith("stopped early: request budget of "), (budget, res.error)
        sh.ctx.close()


@pytest.mark.parametrize("parallel", [1, 8])
def test_ls_R_says_when_it_shows_a_directory_it_could_not_check(parallel):
    # 19 requests: one emptiness check per service type in the region (acm included),
    # then /us-west-2/ec2 is listed, but its types' checks are cut short
    sh, f, out = session(parallel, delay=0.001, walk_budget=19)
    sh.startup()
    res = sh.run("ls -R /us-west-2")
    sh.emit(res)
    lines = out.getvalue().splitlines()
    assert not res.ok and "/us-west-2/ec2:" in lines
    assert lines[-2:] == ["ls: stopped early: request budget of 19 used up; searched to -maxdepth 1",
                          "ls: /us-west-2: not every directory could be checked (request budget of 19 used up); "
                          "run it again"]
    assert sh.run("ls /us-west-2/ec2").ok              # an ls of it checks what was left


def test_dropped_sessions_leave_no_threads_behind():
    import gc

    threads = []
    for _ in range(10):
        ctx = Ctx(None, Index(":memory:"), Guard(), [], parallel=2)

        def boom(i):
            if i == 0:
                raise ValueError("no")
            time.sleep(0.01)
            return i

        try:
            ctx.map(lambda i, held=ctx: boom(i) + 0 * held.parallel, range(6))  # fails; like a VFS method, it holds the session
        except ValueError:
            pass
        threads += ctx._pool.threads
        del ctx                       # never closed
    gc.collect()
    for t in threads:
        t.join(2)
    assert threads and not any(t.is_alive() for t in threads)


def test_a_find_over_a_bucket_of_many_pages_stops_where_one_at_a_time_does(monkeypatch):
    from test_s3 import FakeS3

    from cloudfs.services import s3

    monkeypatch.setattr(s3, "PAGE", 2)   # 24 prefixes of 30 keys: 15 pages each, 10 loaded

    def setup(f):
        b = FakeS3()
        b.bucket("big")
        for i in range(24):
            for k in range(30):
                b.put("big", f"p{i:02d}/k{k:02d}")
        b.install(f)

    out = {}
    for parallel, budget in ((1, 100_000), (1, 200), (8, 200)):   # 200: the default walk budget
        sh, f, _ = session(parallel, delay=0.001 if parallel > 1 else 0, setup=setup, walk_budget=budget)
        sh.startup()
        out[parallel, budget] = sh.run("find /us-east-1/s3/big")
    everything = out[1, 100_000].output["matches"]
    one, many = out[1, 200], out[8, 200]
    assert not one.ok and one.output["matches"] == everything[:len(one.output["matches"])]
    assert many.output == one.output and many.error == one.error   # same prefix, same stop
