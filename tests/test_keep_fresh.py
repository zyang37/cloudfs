"""Which directories the background scheduler can refresh, and its public rate option."""

import threading

import pytest
from typer.testing import CliRunner

from cloudfs.cli import app
from cloudfs.guard import Budget, BudgetExceeded, Cancelled
from cloudfs.prefetch import refreshable
from fakes import client_error, make_shell
from test_core import queues_setup
from test_parallel import world


def test_what_may_be_kept_fresh():
    sh, f, _ = make_shell(world(), start="/us-east-1", budget=60)
    sh.startup()

    def at(path: str) -> bool:
        return refreshable(sh.vfs.resolve(path, "dir"))

    assert at("/us-east-1/ec2/instances")                  # a type's directory: its listing
    assert at("/us-east-1/ec2/instances/i-0aaa")           # a resource: its record and listing
    assert at("/us-east-1/ec2/instances/i-0aaa/volumes")   # links read off the record
    assert not at("/") and not at("/us-east-1") and not at("/us-east-1/ec2")  # no listing of their own
    assert not at("/us-east-1/ec2/security-groups/sg-0web/used-by")           # lookups of its own: a command's to make
    assert not at("/us-east-1/cloudwatch/metrics")                            # a whole-region page: not background work


def test_the_cli_offers_prefetch_rate_in_shell_and_serve():
    for command, offered in (("shell", True), ("serve", True), ("exec", False)):
        r = CliRunner().invoke(app, [command, "--help"], color=False, terminal_width=200, env={"COLUMNS": "200"})
        assert r.exit_code == 0 and ("--prefetch-rate" in r.stdout) == offered, command

@pytest.mark.parametrize("interrupt", ["budget", "cancel", "error", None])
def test_refresh_replaces_all_cached_pages_together(interrupt):
    sh, factory, _ = make_shell(queues_setup(3), start="/us-east-1/sqs", budget=30)
    assert sh.startup().ok
    assert sh.run("ls").ok
    directory = sh.cwd_node
    original = sh.ctx.index.get_listing(directory.path)
    assert original[0].complete and original[0].pages == 3

    list_queues = factory.handlers[("sqs", "ListQueues")]
    cancel = threading.Event()

    def page(region, params):
        if interrupt == "error" and params.get("NextToken") == "1":
            raise client_error("InternalFailure", "try later", "ListQueues", 500)
        if interrupt == "cancel":
            cancel.set()
        return list_queues(region, params)

    factory.on("sqs", "ListQueues", page)
    budget = Budget(1 if interrupt == "budget" else 3, cancel=cancel)
    with sh.ctx.scope(budget, "refresh"):
        if interrupt in ("cancel", "budget"):
            with pytest.raises(Cancelled if interrupt == "cancel" else BudgetExceeded):
                sh.vfs.reader.refresh(directory)
        elif interrupt == "error":
            assert sh.vfs.reader.refresh(directory) is None
        else:
            assert sh.vfs.reader.refresh(directory) > original[0].scanned_at
    listing, entries = sh.ctx.index.get_listing(directory.path)
    assert listing.pages == 3 and listing.complete and entries == original[1]
    if interrupt:
        assert listing == original[0]
