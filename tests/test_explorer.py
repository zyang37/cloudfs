"""Resource Explorer coverage, discovery, fallbacks and cache behavior."""

from __future__ import annotations

import collections
import time

import pytest
from fakes import client_error, explorer_fixture, make_shell
from test_hidden import cc_types_listed, cloud, shown

from cloudfs.explorer import (
    CHUNKS,
    GLOBAL,
    MAPPINGS,
    NOT_INDEXED,
    RETRY_AFTER,
    TYPES,
    Explorer,
    Snapshot,
)
from cloudfs.nodes import ResourceDef
from cloudfs.services import all_services


def category_types() -> set[str]:
    return {c.type_name for s in all_services() for c in s.categories if isinstance(c, ResourceDef)}


def test_every_cloudfs_type_has_a_decision():
    types = category_types()
    missing = types - set(TYPES) - set(NOT_INDEXED)
    assert not missing, f"map these in explorer.TYPES, or list them in NOT_INDEXED with why: {sorted(missing)}"
    assert not set(TYPES) & set(NOT_INDEXED)
    stale = (set(TYPES) | set(NOT_INDEXED)) - types
    assert not stale, f"not CloudFS types any more: {sorted(stale)}"


def test_shared_and_global_types():
    by_rex = collections.defaultdict(list)
    for cfn, m in MAPPINGS.items():
        for t in m.types:
            by_rex[t].append(cfn)
    for t, cfns in by_rex.items():
        if len(cfns) > 1:
            assert all(MAPPINGS[c].shared for c in cfns), f"{t} is listed by {cfns}: mark them shared"
    assert MAPPINGS["AWS::IAM::Role"].is_global and not MAPPINGS["AWS::SQS::Queue"].is_global


def rex_calls(f) -> list[tuple[str, str, str]]:
    """(region called, operation, the region filter) of every Resource Explorer call."""
    out = []
    for s, r, op, p in f.calls:
        if s == "resource-explorer-2":
            words = (p.get("Filters") or {}).get("FilterString", "").split()
            out.append((r, op, next((w for w in words if w.startswith("region:")), "")))
    return out


def reads(region: str, of: str) -> list[tuple[str, str, str]]:
    """The calls one region's reading takes: a query per chunk of mapped types."""
    return [(region, "ListResources", f"region:{of}")] * len(CHUNKS)


def session(indexes, resources, listings=None, **kw):
    def setup(f):
        cloud(f, listings)
        explorer_fixture(f, indexes, resources)

    return make_shell(setup, catalog=True, explorer=True, **kw)


def test_region_listing_comes_from_the_index_not_cloud_control():
    sh, f, _ = session(
        {"us-east-1": "LOCAL"}, {"us-east-1": {"lambda:function": 2, "sqs:queue": 1}}, start="/us-east-1", budget=400
    )
    sh.startup()
    res = sh.run("ls")
    assert res.ok, res.error
    assert "lambda" in shown(res) and "sqs" in shown(res)
    assert "dynamodb" not in shown(res) and "ec2" not in shown(res)
    # This fixture fits on one page per filter, so each chunk needs one ListResources call.
    assert rex_calls(f) == [("us-east-1", "ListIndexes", ""), *reads("us-east-1", "us-east-1")]
    assert len(CHUNKS) in (2, 3)  # the mapped types, comma-joined, within the 2048-character filter
    for t in cc_types_listed(f):
        m = MAPPINGS.get(t)
        assert m is None or m.is_global or m.partial, f"{t} was listed although the index answers it"
    assert "AWS::Lambda::Function" not in cc_types_listed(f)
    assert not any(op == "ListQueues" for _, _, op, _ in f.calls)
    assert "AWS::IAM::Role" not in cc_types_listed(f)  # global types live under /global, not in a region
    res = sh.run("ls /global")
    assert res.ok and "AWS::IAM::Role" in cc_types_listed(f)  # no aggregator: Cloud Control, once


def test_a_named_type_lists_live_and_its_listing_then_beats_the_index():
    # The index says lambda has nothing (a function created a minute ago is
    # not in it yet); Cloud Control has one. The service and its type stay
    # hidden until the type itself is listed: naming it lists it live, and
    # from then on that listing, not the index, decides what shows.
    sh, f, _ = session(
        {"us-east-1": "LOCAL"},
        {"us-east-1": {}},
        {("us-east-1", "AWS::Lambda::Function"): ["fn"]},
        start="/us-east-1",
        budget=400,
    )
    sh.startup()
    assert "lambda" not in shown(sh.run("ls"))
    res = sh.run("cd lambda")
    assert res.ok, res.error
    assert sh.cwd == "/us-east-1/lambda"
    assert shown(sh.run("ls")) == [] and shown(sh.run("ls -a")) == ["functions", "event-source-mappings"]
    assert "AWS::Lambda::Function" not in cc_types_listed(f)  # nothing was listed to show that
    res = sh.run("cd functions")
    assert res.ok and shown(sh.run("ls")) == ["fn"]  # named: listed live
    assert "AWS::Lambda::Function" in cc_types_listed(f)
    assert "functions" in shown(sh.run("ls ..")) and "lambda" in shown(sh.run("ls /us-east-1"))


def test_fresh_listing_beats_the_index():
    sh, f, _ = session({"us-east-1": "LOCAL"}, {"us-east-1": {}}, start="/us-east-1", budget=400)
    f.on("sqs", "ListQueues", lambda r, p: {"QueueUrls": [f"https://sqs.{r}.amazonaws.com/123456789012/q1"]})
    sh.startup()
    assert "sqs" not in shown(sh.run("ls"))
    res = sh.run("ls sqs")  # named: live, finds the queue
    assert res.ok and "q1" in res.text
    assert "sqs" in shown(sh.run("ls"))  # the fresh listing stands over the index


def test_region_without_an_index_is_not_read():
    sh, f, _ = session({"us-east-1": "LOCAL"}, {"us-east-1": {}}, start="/us-east-1", budget=400)
    sh.startup()
    res = sh.run("ls /us-west-2")
    assert res.ok, res.error
    # No ListResources in us-west-2 (a first search there could create an
    # index); its types are checked through Cloud Control, as before.
    assert not any(r == "us-west-2" for r, op, _ in rex_calls(f) if op == "ListResources")
    assert sum(1 for _, op, _ in rex_calls(f) if op == "ListIndexes") == 1
    assert "AWS::Lambda::Function" in cc_types_listed(f)


def test_global_resources_need_the_aggregator():
    sh, f, _ = session(
        {"us-east-1": "AGGREGATOR", "us-west-2": "LOCAL"},
        {GLOBAL: {"iam:role": 3}, "us-west-2": {}},
        start="/us-west-2",
        budget=400,
    )
    sh.startup()
    assert "iam" not in shown(sh.run("ls"))  # a region has no iam/: it is under /global
    res = sh.run("ls /global")
    assert shown(res) == ["iam"]
    assert "AWS::IAM::Role" not in cc_types_listed(f)
    # The global resources were read from the aggregator region, us-west-2 from its own index.
    assert collections.Counter(rex_calls(f)) == collections.Counter(
        [("us-east-1", "ListIndexes", ""), *reads("us-east-1", "global"), *reads("us-west-2", "us-west-2")]
    )
    res = sh.run("ls -l /global")
    assert "1 item" in next(line for line in res.text.splitlines() if line.endswith(" iam/"))  # the types it shows
    assert sh.ctx.explorer.count("/global/iam/roles") == (3, True)
    assert "3 items (index)" in sh.run("ls -l /global/iam").text


def test_a_failure_falls_back_and_is_remembered():
    def setup(f):
        cloud(f)
        f.on(
            "resource-explorer-2",
            "ListIndexes",
            lambda r, p: (_ for _ in ()).throw(client_error("AccessDeniedException", "no", "ListIndexes", 403)),
        )

    sh, f, _ = make_shell(setup, catalog=True, explorer=True, start="/us-east-1", budget=400, ttl=0.0)
    sh.startup()
    res = sh.run("ls")
    assert res.ok, res.error
    assert "AWS::Lambda::Function" in cc_types_listed(f)  # Cloud Control, as before
    n = len(cc_types_listed(f))
    sh.run("ls")  # ttl 0: nothing cached; the index failure is remembered, Cloud Control is asked again
    assert sum(1 for _, op, _ in rex_calls(f) if op == "ListIndexes") == 1
    assert len(cc_types_listed(f)) == 2 * n


def test_a_throttle_is_remembered_briefly_then_the_index_is_asked_again(monkeypatch):
    """A throttle says "not now", not "no": the region's reading is retried
    after RETRY_AFTER, not left to Cloud Control for the whole TTL. A denial is
    still remembered for the TTL."""
    throttled = {"n": 0}

    def setup(f):
        cloud(f)
        explorer_fixture(f, {"us-east-1": "LOCAL"}, {"us-east-1": {"lambda:function": 2}})
        inner = f.handlers[("resource-explorer-2", "ListResources")]

        def once(r, p):
            throttled["n"] += 1
            if throttled["n"] == 1:
                raise client_error("ThrottlingException", "Rate exceeded", "ListResources", 400)
            return inner(r, p)

        f.on("resource-explorer-2", "ListResources", once)

    now = [time.time()]  # the index stamps listings with the real clock
    sh, f, _ = make_shell(setup, catalog=True, explorer=True, start="/us-east-1", budget=400, ttl=0.0)
    monkeypatch.setattr(sh.ctx, "now", lambda: now[0])
    sh.startup()

    def lambda_listed():
        return cc_types_listed(f).count("AWS::Lambda::Function")

    assert sh.run("ls").ok and lambda_listed() == 1  # throttled: Cloud Control answers, as before
    now[0] += RETRY_AFTER / 2
    assert sh.run("ls").ok and lambda_listed() == 2  # remembered for a while: not asked again at once
    assert throttled["n"] == 1
    now[0] += RETRY_AFTER
    res = sh.run("ls")
    assert res.ok and "lambda" in shown(res)
    assert lambda_listed() == 2 and throttled["n"] > 1  # asked again, and the index answers

    def denied(f):
        cloud(f)
        f.on(
            "resource-explorer-2",
            "ListIndexes",
            lambda r, p: (_ for _ in ()).throw(client_error("AccessDeniedException", "no", "ListIndexes", 403)),
        )

    sh, f, _ = make_shell(denied, catalog=True, explorer=True, start="/us-east-1", budget=400, ttl=0.0)
    monkeypatch.setattr(sh.ctx, "now", lambda: now[0])
    sh.startup()
    assert sh.run("ls").ok
    now[0] += RETRY_AFTER + 1
    assert sh.run("ls").ok
    assert sum(1 for _, op, _ in rex_calls(f) if op == "ListIndexes") == 1  # a denial is not retried within the TTL


@pytest.mark.parametrize("parallel", [1, 16])
def test_a_region_without_an_index_does_not_starve_the_indexed_ones(parallel):
    """`ls -l '/*'` lists region after region; one without an index
    (every type listed to find what is empty) spent the budget before the
    indexed regions after it got their reading of two or three requests, and
    all their services printed "not checked". Readings come first now, and
    the region without an index is listed last (printed in order)."""
    sh, f, _ = session(
        {"us-west-2": "LOCAL"}, {"us-west-2": {"lambda:function": 2}}, start="/", budget=60, parallel=parallel
    )
    sh.startup()
    n = len(f.calls)
    res = sh.run("ls -l /us-east-1 /us-west-2")
    assert res.text.index("/us-east-1:\n") < res.text.index("/us-west-2:\n")  # printed in the order asked
    west = res.text.split("/us-west-2:\n", 1)[1]
    assert "lambda/" in west and "not checked" not in west  # read first, listed first: all checked
    assert "/us-east-1: not every directory could be checked" in res.error  # the region that spent it
    assert "/us-west-2: not every" not in res.error
    calls = [(s, r, op) for s, r, op, _ in f.calls[n:]]
    first_listing = calls.index(next(c for c in calls if c[0] == "cloudcontrol" and c[2] == "ListResources"))
    assert ("resource-explorer-2", "us-west-2", "ListResources") in calls[:first_listing]  # readings first


def test_refresh_ignores_the_index():
    sh, f, _ = session({"us-east-1": "LOCAL"}, {"us-east-1": {"lambda:function": 2}}, start="/us-east-1", budget=400)
    sh.startup()
    assert "lambda" in shown(sh.run("ls"))
    assert "AWS::Lambda::Function" not in cc_types_listed(f)
    res = sh.run("ls --refresh")
    assert res.ok, res.error
    assert "AWS::Lambda::Function" in cc_types_listed(f)


def test_budget_cut_reads_as_unchecked():
    sh, _, _ = session({"us-east-1": "LOCAL"}, {"us-east-1": {}}, start="/us-east-1", budget=1)
    sh.startup()  # GetCallerIdentity takes the one request; the warmup is skipped
    res = sh.run("ls")
    assert not res.ok and "not every directory could be checked" in (res.error or "")
    assert "lambda" in shown(res)  # shown: a failure never reads as "none"


def test_count_hint_in_long_listing():
    sh, _, _ = session({"us-east-1": "LOCAL"}, {"us-east-1": {"sqs:queue": 2}}, start="/us-east-1", budget=400)
    sh.startup()
    res = sh.run("ls -l")
    line = next(line for line in res.text.splitlines() if line.endswith("sqs/"))
    assert line.startswith("2 items (index)")
    assert res.text.splitlines()[-1].startswith("((index): counted by the account's Resource Explorer index ")
    assert sh.ctx.explorer.count("/us-east-1/sqs") == (2, True)
    assert sh.ctx.explorer.count("/us-east-1/lambda") is None  # a service directory, not one type
    assert sh.ctx.explorer.count("/us-east-1/lambda/functions") == (0, True)
    assert sh.ctx.explorer.count("/us-east-1/cloudwatch/alarms") is None  # shared type: no count of its own


def test_lookahead_skips_what_the_index_says_is_empty():
    sh, f, _ = session(
        {"us-east-1": "LOCAL"},
        {"us-east-1": {"lambda:function": 1}},
        {("us-east-1", "AWS::Lambda::Function"): ["fn"]},
        start="/us-east-1",
        budget=400,
        lookahead=5,
    )
    sh.startup()
    res = sh.run("cd lambda")
    assert res.ok, res.error
    listed = cc_types_listed(f)
    assert "AWS::Lambda::Function" in listed  # look-ahead lists it: cd itself no longer checks what it enters
    assert "AWS::Lambda::EventSourceMapping" not in listed  # known empty: not worth a look-ahead request


def test_warm_reads_every_indexed_region_once():
    sh, f, _ = session(
        {"us-east-1": "AGGREGATOR", "us-west-2": "LOCAL"},
        {GLOBAL: {"iam:role": 1}, "us-east-1": {"lambda:function": 1}, "us-west-2": {}},
        start="/",
        budget=400,
    )
    sh.startup()
    before = len(f.calls)
    sh.ctx.explorer.warm(["us-east-1", "us-west-2"])
    expected = [
        ("us-east-1", "ListIndexes", ""),
        *reads("us-east-1", "global"),
        *reads("us-east-1", "us-east-1"),
        *reads("us-west-2", "us-west-2"),
    ]
    assert rex_calls(f) == expected
    sh.ctx.explorer.warm(["us-east-1", "us-west-2"])  # fresh: nothing more
    assert len(f.calls) == before + len(expected)
    res = sh.run("ls /us-west-2")
    assert res.ok and rex_calls(f) == expected  # answered from the warm readings
    assert "lambda" not in shown(res)
    assert shown(sh.run("ls /global")) == ["iam"] and rex_calls(f) == expected


def test_warm_in_background_has_its_own_phase():
    sh, f, _ = session({"us-east-1": "LOCAL"}, {"us-east-1": {}}, start="/", budget=400)
    sh.startup()
    sh.ctx.explorer.warm_in_background()
    sh.ctx.explorer.wait(5)
    phases = {r.phase for r in f.requests if r.service == "resource-explorer-2"}
    assert phases == {"warmup"}


def test_a_query_is_paged_a_few_times_then_the_seen_types_become_lower_bounds():
    # Pages of two: the queues' query is still truncated after three pages,
    # so queues are a lower bound (6 of 7) and the next query asks for the
    # other types, which then count exactly.
    def setup(f):
        cloud(f)
        explorer_fixture(f, {"us-east-1": "LOCAL"}, {"us-east-1": {"sqs:queue": 7, "lambda:function": 1}}, page=2)

    sh, f, _ = make_shell(setup, catalog=True, explorer=True, start="/us-east-1", budget=400)
    sh.startup()
    snap = sh.ctx.explorer.snapshot("us-east-1")
    assert snap.counts == {"sqs:queue": 6, "lambda:function": 1} and snap.atleast == ["sqs:queue"]
    assert snap.complete and not snap.exact(("sqs:queue",)) and snap.exact(("lambda:function",))
    assert len(rex_calls(f)) <= 1 + len(CHUNKS) + 3  # three pages, then one more round
    assert sh.ctx.explorer.count("/us-east-1/sqs") == (6, False)
    assert "at least 6 items (index)" in sh.run("ls -l").text


def test_a_query_that_ends_within_a_few_pages_counts_exactly():
    def setup(f):
        cloud(f)
        explorer_fixture(f, {"us-east-1": "LOCAL"}, {"us-east-1": {"sqs:queue": 5, "lambda:function": 1}}, page=2)

    sh, _, _ = make_shell(setup, catalog=True, explorer=True, start="/us-east-1", budget=400)
    sh.startup()
    snap = sh.ctx.explorer.snapshot("us-east-1")
    assert snap.counts == {"sqs:queue": 5, "lambda:function": 1} and snap.atleast == []
    assert "5 items (index)" in sh.run("ls -l").text
    cut = Snapshot(0.0, {"lambda:function": 1}, uncounted=["dynamodb:table"])
    assert cut.count(("lambda:function",)) == 1 and not cut.complete
    ex: Explorer = sh.ctx.explorer
    sh.ctx.index.kv_set("explorer:us-east-1", cut.to_json() | {"at": sh.ctx.now()})
    node = sh.vfs.resolve("/us-east-1/lambda/functions", "dir")
    assert ex.state(node) is False
    node = sh.vfs.resolve("/us-east-1/dynamodb/tables", "dir")
    assert ex.state(node) is None  # none of them in a cut reading says nothing


def test_warm_without_an_aggregator_reads_each_region():
    sh, f, _ = session(
        {"us-east-1": "LOCAL", "us-west-2": "LOCAL"},
        {"us-east-1": {"lambda:function": 1}, "us-west-2": {}},
        start="/",
        budget=400,
    )
    sh.startup()
    sh.ctx.explorer.warm(["us-east-1", "us-west-2", "eu-west-1"])
    assert rex_calls(f) == [
        ("us-east-1", "ListIndexes", ""),
        *reads("us-east-1", "us-east-1"),
        *reads("us-west-2", "us-west-2"),
    ]  # eu-west-1 has no index: not read
    assert sh.ctx.explorer.snapshot(GLOBAL).error  # global resources: only an aggregator holds them
    assert sh.ctx.explorer.snapshot("eu-west-1").error


def test_recycle_bin_directories_are_not_judged_by_the_types_count():
    # rbin/snapshots lists the snapshots a rule kept, under the EC2 type name;
    # the index counts every snapshot. It must say nothing about them.
    sh, _, _ = session({"us-east-1": "LOCAL"}, {"us-east-1": {"ec2:snapshot": 3}}, start="/us-east-1", budget=400)
    sh.startup()
    ex = sh.ctx.explorer
    assert ex.state(sh.vfs.resolve("/us-east-1/ec2/snapshots", "dir")) is False
    assert ex.state(sh.vfs.resolve("/us-east-1/rbin/snapshots", "dir")) is None
    assert ex.state(sh.vfs.resolve("/us-east-1/rbin/volumes", "dir")) is None  # none indexed, still unknown
    assert ex.count("/us-east-1/rbin/snapshots") is None


def test_unindexed_is_distinct_from_empty_and_named_services_check_directly():
    sh, f, _ = session(
        {"us-east-1": "LOCAL"},
        {"us-east-1": {}},
        {("us-east-1", "AWS::MediaConvert::Queue"): ["q"]},
        start="/us-east-1",
        budget=400,
    )
    sh.startup()
    res = sh.run("ls")
    entries = {e["name"]: e for e in res.output["entries"]}
    assert entries["sqs"]["hidden"] and entries["sqs"]["status"] == "empty (index)"
    assert entries["mediaconvert"]["hidden"] and entries["mediaconvert"]["status"] == "not indexed"
    assert "mediaconvert" in shown(sh.run("ls -a"))
    assert "AWS::MediaConvert::Queue" not in cc_types_listed(f)
    assert shown(sh.run("ls mediaconvert")) == ["queues"]
    assert "mediaconvert" in shown(sh.run("ls"))


@pytest.mark.parametrize("command", ["find . -maxdepth 2 -name queues", "ls -d 'media*/queues'"])
def test_unindexed_types_are_searchable(command):
    sh, _, _ = session(
        {"us-east-1": "LOCAL"},
        {"us-east-1": {}},
        {("us-east-1", "AWS::MediaConvert::Queue"): ["q"]},
        start="/us-east-1",
        budget=400,
    )
    sh.startup()
    assert "mediaconvert" not in shown(sh.run("ls"))
    res = sh.run(command)
    assert res.ok and "mediaconvert/queues" in res.text


def test_cache_expiry_and_clear(monkeypatch):
    sh, f, _ = session(
        {"us-east-1": "LOCAL"}, {"us-east-1": {"lambda:function": 1}}, start="/us-east-1", parallel=16, budget=400
    )
    now = [time.time()]
    monkeypatch.setattr(sh.ctx, "now", lambda: now[0])
    sh.startup()
    first = rex_calls(f)
    assert first and sh.run("ls").ok and rex_calls(f) == first
    now[0] += 301
    assert sh.run("ls").ok and rex_calls(f) == first * 2
    assert sh.run("clear").ok
    assert sh.run("ls").ok and rex_calls(f) == first * 3


def test_only_existing_local_or_aggregator_indexes_are_queried():
    sh, f, _ = session({"us-east-1": "OTHER"}, {}, start="/us-east-1", budget=400)
    sh.startup()
    assert sh.run("ls").ok
    assert rex_calls(f) == [("us-east-1", "ListIndexes", "")]
    assert "AWS::Lambda::Function" in cc_types_listed(f)


def test_cli_enables_only_the_two_discovery_reads_on_live_aws(monkeypatch):
    from fakes import FakeFactory

    from cloudfs import cli

    monkeypatch.setattr(cli, "Boto3Factory", lambda guard, **kwargs: FakeFactory(guard))
    for emulator in (None, object()):
        sh = cli.build(
            None,
            "us-east-1",
            index_path=":memory:",
            ttl=60,
            budget=200,
            json_mode=False,
            emulator=emulator,
            background=True,
            heat_rate=0,
        )
        try:
            ops = {op for service, op in sh.guard.allowlist if service == "resource-explorer-2"}
            assert ops == ({"ListIndexes", "ListResources"} if emulator is None else set())
            assert sh.startup().ok
            sh.warm_explorer()
            if emulator is None:
                assert sh.ctx.explorer._warm is None
            else:
                assert sh.ctx.explorer is None
        finally:
            cli._close(sh)


def test_command_does_not_wait_for_background_pacing(monkeypatch):
    import threading

    sh, f, _ = session({"us-east-1": "LOCAL"}, {"us-east-1": {"lambda:function": 1}}, start="/", budget=400)
    sh.startup()
    ex = sh.ctx.explorer
    waiting = threading.Event()
    original = ex._call

    def notify(*args, **kwargs):
        if sh.guard.phase == "warmup":
            waiting.set()
        return original(*args, **kwargs)

    monkeypatch.setattr(ex, "_call", notify)
    ex.warm_in_background(rate=0.2)
    try:
        assert waiting.wait(2)
        started = time.monotonic()
        assert "lambda" in shown(sh.run("ls /us-east-1"))
        assert time.monotonic() - started < 4
        assert rex_calls(f).count(("us-east-1", "ListIndexes", "")) == 1
    finally:
        ex.close()


def test_clear_during_warmup_drops_the_old_snapshot():
    import threading

    sh, f, _ = session({"us-east-1": "AGGREGATOR"}, {}, start="/", budget=400)
    sh.startup()
    ex = sh.ctx.explorer
    entered = threading.Event()
    release = threading.Event()
    original = f.handlers[("resource-explorer-2", "ListResources")]

    def pending(region, params):
        entered.set()
        release.wait(5)
        return original(region, params)

    f.on("resource-explorer-2", "ListResources", pending)
    ex.warm_in_background()
    try:
        assert entered.wait(3)
        assert sh.run("clear").ok
    finally:
        release.set()
        ex.wait(3)
        ex.close()
    assert sh.ctx.index.kv_items("explorer:") == {}


def test_paginated_index_discovery_checks_only_listed_regions():
    sh, f, _ = session({"us-east-1": "LOCAL"}, {"us-east-1": {"sqs:queue": 1}}, start="/us-east-1", budget=400)

    def indexes(region, params):
        if "NextToken" not in params:
            return {"Indexes": [], "NextToken": "more"}
        assert params["NextToken"] == "more"
        return {"Indexes": [{"Region": "us-east-1", "Type": "LOCAL"}]}

    f.on("resource-explorer-2", "ListIndexes", indexes)
    sh.startup()
    assert "sqs" in shown(sh.run("ls"))
    assert rex_calls(f) == [("us-east-1", "ListIndexes", "")] * 2 + reads("us-east-1", "us-east-1")


def test_plain_ls_says_how_many_are_not_looked_in_yet_while_background_reads_run(monkeypatch):
    """A type the index does not cover is hidden until something lists it, and in a
    shell the background reads do: plain `ls` says so, so a listing that grows
    between two `ls` is explained. Without background reads (exec), nothing is said."""
    from cloudfs.shell import Shell

    sh, f, _ = session({"us-east-1": "LOCAL"}, {"us-east-1": {}},
                       {("us-east-1", "AWS::MediaConvert::Queue"): ["q"]}, start="/us-east-1", budget=400)
    sh.startup()
    res = sh.run("ls")
    pending = sum(1 for e in res.output["entries"] if e["hidden"] and e["status"] == "not indexed")
    assert pending and "not looked in yet" not in (res.text or "")  # exec: no background reads, no note

    monkeypatch.setattr(Shell, "discovering", property(lambda self: True))
    note = (f"({pending} more not looked in yet; they appear as background reads find them; "
            "ls -a lists them)")
    assert sh.run("ls").text.splitlines()[-1] == note
    assert "not looked in yet" not in sh.run("ls -a").text   # shown already
    assert "not looked in yet" not in sh.run("ls -l").text   # the footer counts them: "... not indexed; ls -a"
    assert shown(sh.run("ls mediaconvert")) == ["queues"]   # what a background read would do
    lines = sh.run("ls").text.splitlines()
    assert "mediaconvert/" in lines and lines[-1] == note.replace(f"({pending} ", f"({pending - 1} ")


def test_discovering_is_true_only_with_background_reads_enabled():
    from cloudfs.scheduler import Scheduler

    sh, _, _ = session({"us-east-1": "LOCAL"}, {"us-east-1": {}}, start="/us-east-1")
    assert not sh.discovering                       # make_shell: a Lookahead, as exec has
    for enabled in (True, False):
        sh.lookahead = Scheduler(sh.vfs, enabled=enabled)
        try:
            assert sh.discovering is enabled         # --prefetch-rate 0: not enabled
        finally:
            sh.lookahead.close()
    sh.ctx.close()
