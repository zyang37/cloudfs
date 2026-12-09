"""Regression tests for concurrent reads, cancellation and cache invalidation."""

from __future__ import annotations

import json
import threading
import time

import pytest

from cloudfs.prefetch import Lookahead
from fakes import ACCOUNT, cc_schema, make_shell
from test_parallel import world

OPEN: list = []


@pytest.fixture(autouse=True)
def close_sessions():
    yield
    while OPEN:
        OPEN.pop().close()


def shell(setup, parallel, *, start="/us-east-1", lookahead=0, budget=30, walk_budget=200, delay=0.0):
    sh, f, _ = make_shell(setup, start=start, lookahead=lookahead, budget=budget, parallel=parallel)
    sh.walk_budget = walk_budget
    f.delay = delay
    OPEN.append(sh.ctx)
    return sh, f


def one_instance_per_region(regions):
    """Each region has one EC2 instance and nothing else: every region lists
    only ec2/, and ec2/ only instances/."""
    def setup(f):
        f.on("ec2", "DescribeRegions", lambda r, p: {"Regions": [
            {"RegionName": x, "OptInStatus": "opt-in-not-required"} for x in regions]})
        f.on("cloudformation", "DescribeType", lambda r, p: cc_schema("InstanceId"))
        f.on("cloudcontrol", "ListResources", lambda r, p: {"ResourceDescriptions": [
            {"Identifier": f"i-{r}", "Properties": json.dumps({"InstanceId": f"i-{r}"})}]
            if p["TypeName"] == "AWS::EC2::Instance" else []})
        f.on("ec2", "DescribeInstances", lambda r, p: {"Reservations": []})
    return setup


REGIONS = ["us-east-1", "us-west-2", "eu-west-1", "ap-south-1"]


def test_parallel_ls_of_three_regions_matches_serial_ls_with_the_same_budget():
    line = "ls /us-east-1 /us-west-2 /eu-west-1"
    one, _ = shell(one_instance_per_region(REGIONS), 1)
    one.startup()
    r1 = one.run(line)
    assert r1.ok and r1.text == "/us-east-1:\nec2/\n\n/us-west-2:\nec2/\n\n/eu-west-1:\nec2/"
    many, _ = shell(one_instance_per_region(REGIONS), 8, delay=0.002)
    many.startup()
    r8 = many.run(line)
    assert r8.text == r1.text


def test_a_find_that_says_complete_prints_only_what_exists():
    setup = one_instance_per_region(REGIONS)
    full, _ = shell(setup, 1, walk_budget=10_000)
    full.startup()
    everything = full.run("find / -maxdepth 2").output["matches"]
    one, _ = shell(setup, 1, walk_budget=40)
    one.startup()
    r1 = one.run("find / -maxdepth 2")
    assert r1.output["complete"] and r1.output["matches"] == everything  # one at a time: 29 requests, complete
    many, _ = shell(setup, 8, walk_budget=40, delay=0.002)
    many.startup()
    r8 = many.run("find / -maxdepth 2")
    out = r8.output
    assert not out["complete"] or out["matches"] == everything, (out["stopped"],
                                                                  sorted(set(out["matches"]) - set(everything)))


def test_clear_is_not_undone_by_look_ahead_that_was_in_flight():
    gate = threading.Event()

    def setup(f):
        world()(f)
        inner = {k: f.handlers[k] for k in [("sqs", "ListQueues")]}

        def held(fn):
            def call(r, p):
                gate.wait(5)
                return fn(r, p)
            return call

        f.on("s3", "ListBuckets", held(lambda r, p: {"Buckets": []}))
        f.on("sqs", "ListQueues", held(inner[("sqs", "ListQueues")]))
        f.on("sns", "ListTopics", held(lambda r, p: {"Topics": []}))

    sh, f = shell(setup, 8, start="/")
    sh.lookahead = Lookahead(sh.vfs, 5)
    sh.startup()
    t = threading.Thread(target=sh.run, args=("cd /us-east-1",))
    t.start()
    deadline = time.monotonic() + 5
    while len([c for c in f.calls if c[0] in ("s3", "sqs", "sns")]) < 3 and time.monotonic() < deadline:
        time.sleep(0.005)
    sh.run("clear")                             # "the next command reads the cloud afresh"
    gate.set()
    t.join(5)
    assert sh.ctx.index.get_scan("/us-east-1/sqs") is None
    n = len(f.calls)
    sh.run("ls /us-east-1/sqs")
    assert len(f.calls) > n


def test_a_small_look_ahead_budget_leaves_the_same_pages_as_one_at_a_time():
    def setup(f):
        world()(f)
        f.on("s3", "ListBuckets", lambda r, p: {"Buckets": []})
        f.on("s3", "ListDirectoryBuckets", lambda r, p: {"Buckets": []})
        f.on("s3tables", "ListTableBuckets", lambda r, p: {"tableBuckets": []})
        f.on("sns", "ListTopics", lambda r, p: {"Topics": []})

    notes = {}
    for parallel in (1, 8):
        sh, _ = shell(setup, parallel, start="/", lookahead=3, delay=0.02)
        sh.startup()
        sh.run("cd /us-east-1")                 # exec semantics: look-ahead runs to completion here
        rec = sh.ctx.index.get_scan("/us-east-1/s3")
        notes[parallel] = rec.note if rec else "not scanned"
    assert notes[8] == notes[1], notes


def test_a_walk_skips_a_directory_whose_listing_fails_and_names_the_error():
    """Was: the walk stopped at the first failed listing (and at 8 the stop
    read as a budget stop). Now the directory is reported and skipped, the
    rest is searched, the same at any pool width."""
    from fakes import client_error

    def setup(f):
        world()(f)

        def throttled(r, p):
            raise client_error("RequestLimitExceeded", "slow down", "DescribeSubnets", status=503)

        f.on("ec2", "DescribeSubnets", throttled)

    said = {}
    for parallel in (1, 8):
        sh, _ = shell(setup, parallel, walk_budget=200, delay=0.002 if parallel > 1 else 0)
        sh.startup()
        res = sh.run("find /us-east-1 -type d")
        assert res.output["stopped"] is None and not res.output["complete"]
        assert res.output["skipped"] == [{"path": "/us-east-1/ec2/subnets",
                                          "error": "DescribeSubnets: RequestLimitExceeded: slow down"}]
        assert not res.ok and res.error == "/us-east-1/ec2/subnets: DescribeSubnets: RequestLimitExceeded: slow down"
        said[parallel] = res.text
    assert said[8] == said[1]
    lines = said[1].splitlines()  # the directory itself, and everything past it
    assert "/us-east-1/ec2/subnets" in lines and "/us-east-1/sqs/app-orders/metrics" in lines


def test_the_account_is_read_once_when_workers_need_it_at_once():
    def setup(f):
        world()(f)

        def slow_identity(r, p):
            time.sleep(0.05)
            return {"Account": ACCOUNT}

        f.on("sts", "GetCallerIdentity", slow_identity)

    sh, f = shell(setup, 8, delay=0.002)
    sh.restore("/us-east-1")                    # what exec --session does instead of startup()
    sh.run("ls /us-east-1")
    assert sum(1 for c in f.calls if c[2] == "GetCallerIdentity") == 1


def paged_queues_and_topics(f):
    """world(), with five queues and four topics in us-east-1, one per page."""
    world()(f)

    def queues(r, p):
        names = [f"q{i}" for i in range(5)] if r == "us-east-1" else []
        i = int(p.get("NextToken") or 0)
        out = {"QueueUrls": [f"https://sqs.{r}.amazonaws.com/{ACCOUNT}/{n}" for n in names[i:i + 1]]}
        if i + 1 < len(names):
            out["NextToken"] = str(i + 1)
        return out

    def topics(r, p):
        names = [f"t{i}" for i in range(4)] if r == "us-east-1" else []
        i = int(p.get("NextToken") or 0)
        out = {"Topics": [{"TopicArn": f"arn:aws:sns:{r}:{ACCOUNT}:{n}"} for n in names[i:i + 1]]}
        if i + 1 < len(names):
            out["NextToken"] = str(i + 1)
        return out

    f.on("sqs", "ListQueues", queues)
    f.on("sns", "ListTopics", topics)


def test_a_stopped_find_over_paged_listings_is_a_prefix_and_its_depth_is_true():
    full, _ = shell(paged_queues_and_topics, 1, walk_budget=10_000)
    full.startup()
    everything = full.run("find /us-east-1").output["matches"]
    one, _ = shell(paged_queues_and_topics, 1, walk_budget=10)
    one.startup()
    r1 = one.run("find /us-east-1").output
    assert r1["matches"] == everything[:len(r1["matches"])]
    assert r1["stopped"] == "request budget of 10 used up; searched to -maxdepth 1"
    many, _ = shell(paged_queues_and_topics, 8, walk_budget=10, delay=0.002)
    many.startup()
    r8 = many.run("find /us-east-1").output
    holes = [m for m in everything[:len(r8["matches"])] if m not in r8["matches"]]
    assert not holes and r8["matches"] == everything[:len(r8["matches"])], (r8["stopped"], holes)


def test_clear_after_an_interrupted_command_reads_the_cloud_afresh():
    import os
    import signal

    sh, f = shell(world(), 8)
    sh.startup()
    f.delay = 0.3
    # A process started in the background by a non-interactive shell (`cmd &`,
    # some CI runners) inherits SIGINT ignored: make ^C raise here regardless.
    prev = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        threading.Timer(0.1, lambda: os.kill(os.getpid(), signal.SIGINT)).start()
        with pytest.raises(KeyboardInterrupt):    # the REPL prints "interrupted" and reads the next line
            sh.run("ls /us-west-2")
    finally:
        signal.signal(signal.SIGINT, prev)
    sh.run("clear")
    time.sleep(0.8)                               # the interrupted command's calls in flight finish
    f.delay = 0
    n = len(f.calls)
    sh.run("ls /us-west-2/sqs")
    assert len(f.calls) > n
