"""Child-directory read-ahead uses the cache and obeys the command boundary and budget."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest
from fakes import RequestLog, make_shell
from test_commands import empty_setup
from test_core import queues_setup
from test_parallel import world

from cloudfs.prefetch import Lookahead, Signal, child_directories

ROOT = Path(__file__).resolve().parents[1]

def queues_world(f):
    """Every service answers (empty), and sqs has two queues per region."""
    empty_setup(f)
    queues_setup()(f)


def signal(sh, logical: str) -> Signal:
    node = sh.vfs.resolve(logical, "dir")
    return Signal(node, sh.vfs.listing(node, "visit", prune=False))


def test_children_proposes_each_unscanned_child_directory_in_listing_order():
    sh, f, _ = make_shell(queues_world, start="/us-east-1")
    sh.startup()
    sig = signal(sh, "/us-east-1")
    children = list(child_directories(sh.ctx, sig.node, sig.listing))
    # ec2/ and cloudwatch/ are static (their children are fixed): not look-ahead work
    assert [child.path for child in children] == ["/us-east-1/s3", "/us-east-1/sqs", "/us-east-1/sns"]
    assert children[0].scan_cost(sh.ctx) == 3 and children[1].scan_cost(sh.ctx) == 1  # an s3 first page is three listings
    sh.run("ls sqs")
    assert [child.path for child in child_directories(sh.ctx, sig.node, sig.listing)] == ["/us-east-1/s3", "/us-east-1/sns"]


SCRIPT = ["ls", "cd sqs", "ls", "cat q0-0/metadata.json", "cd /us-west-2", "ls", "ls sqs", "cd /us-east-1/ec2", "ls"]


def play(lookahead: int = 5, parallel: int = 1):
    sh, f, out = make_shell(queues_world, start="/us-east-1", lookahead=lookahead,
                            parallel=parallel, budget=30)
    sh.startup()
    for line in SCRIPT:
        sh.emit(sh.run(line))
    return out.getvalue(), sh


def test_commands_print_the_same_with_or_without_lookahead():
    baseline, _ = play(0)
    text, sh = play(5)
    assert text == baseline
    assert any(r.phase == "lookahead" and r.sent for r in sh.ctx.aws.factory.requests)


@pytest.mark.parametrize("parallel", [1, 8])
def test_look_ahead_spends_at_most_its_budget_per_command(parallel):
    sh, f, _ = make_shell(world(), start="/us-east-1", lookahead=3, parallel=parallel, budget=30)
    sh.startup()
    for line in ["ls", "cd ec2", "ls instances", "cd /us-east-1/sqs", "ls", "cd /us-west-2", "ls"]:
        sh.run(line)
    per_command = Counter(r.command for r in sh.ctx.aws.factory.requests if r.phase == "lookahead" and r.sent)
    assert all(n <= 3 for n in per_command.values()), per_command
    sh.ctx.close()


def test_a_listing_a_node_filled_in_part_after_a_cancel_is_not_stored():
    """A volume listing is a list and a describe. When the user moves on
    between the two, the describe is refused and the node carries on with a
    note ("details not loaded ... look-ahead cancelled"): a cancel cuts the
    read short as the budget does, so that page is not stored for the next
    `ls` to show."""
    sh, f, _ = make_shell(world(), start="/us-east-1", budget=30)
    sh.lookahead = Lookahead(sh.vfs, 5)
    sh.startup()
    listed = f.handlers[("cloudcontrol", "ListResources")]
    look = sh.lookahead

    def moved_on(r, p):
        if sh.guard.phase == "lookahead" and p["TypeName"] == "AWS::EC2::Volume":
            look.cancel()                  # the next command arrives between the list and the describe
        return listed(r, p)

    f.on("cloudcontrol", "ListResources", moved_on)
    sh.run("cd ec2")                            # look-ahead: the first page of each type directory
    asked = [(r.operation, r.sent) for r in sh.ctx.aws.factory.requests if r.phase == "lookahead"
             and (r.operation == "DescribeVolumes" or (r.params or {}).get("TypeName") == "AWS::EC2::Volume")]
    assert asked[-2:] == [("ListResources", True), ("DescribeVolumes", False)]  # listed; the describe refused
    assert sh.ctx.index.get_scan("/us-east-1/ec2/volumes") is None  # and not stored half-read
    assert sh.ctx.index.get_scan("/us-east-1/ec2/instances") is not None  # what was read whole before it is
    sh.ctx.close()


@pytest.mark.parametrize("commands, expected", [(["cd ec2"], set()), (["cd ec2", "cd /us-east-1"], {2})])
def test_exec_only_sends_speculative_requests_between_commands(monkeypatch, commands, expected):
    from support.fixture_client import FixtureClientFactory
    from typer.testing import CliRunner

    from cloudfs import cli

    calls = []

    def recorded(guard, **kwargs):
        nonlocal calls
        calls = RequestLog(guard)

        return FixtureClientFactory(ROOT / "tests/fixtures/browsing.json", on_call=guard.check)

    monkeypatch.setattr(cli, "Boto3Factory", recorded)
    result = CliRunner().invoke(cli.app, ["exec", "--region", "us-east-1", "--service-apis", "off", *commands])
    assert result.exit_code == 0, result.output
    assert {call.command for call in calls if call.phase == "lookahead"} == expected
