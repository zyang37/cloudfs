"""Shared read/update policy, atomic observations, and provider boundaries."""

from __future__ import annotations

import ast
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from cloudfs.guard import Budget, BudgetExceeded, Cancelled
from cloudfs.index import Index
from cloudfs.model import Denied, Entry, Kind, NodeError, NotFound, Page, ResourceRead, ResourceRecord, Status
from cloudfs.nodes import FileNode, Node, ResourceDef, ResourceNode
from cloudfs.services import ec2, kms, sns
from fakes import make_shell


PATH = "/us-east-1/sqs"


def record(path=PATH + "/orders", properties=None):
    return ResourceRecord(path, "AWS::SQS::Queue", "orders", "us-east-1", None,
                          properties if properties is not None else {"Name": "orders"}, 1, Status.OK, None)


class Scanner(Node):
    def __init__(self, scan):
        super().__init__(PATH)
        self.fn = scan
        self.tokens = []

    def scan(self, ctx, token):
        self.tokens.append(token)
        return self.fn(ctx, token)


@pytest.mark.parametrize("speculative", [False, True])
def test_foreground_and_prefetch_commit_the_same_observations(speculative):
    sh, _, _ = make_shell()
    doc_path = PATH + "/attributes.json"
    page = Page([Entry("orders", Kind.RESOURCE)], resources=[record()], documents={doc_path: {"Count": 3}},
                facts={"namespaces:test": ["AWS/SQS"]})
    node = Scanner(lambda ctx, token: page)
    if speculative:
        assert sh.vfs.reader.prefetch(node, "scan") is not None
    else:
        assert sh.vfs.listing(node).complete
    assert sh.ctx.index.get_resource(record().path).properties == {"Name": "orders"}
    assert sh.ctx.index.get_doc(doc_path)[0] == {"Count": 3}
    assert sh.ctx.index.kv_get("namespaces:test") == ["AWS/SQS"]
    assert [e.name for e in sh.ctx.index.get_entries(PATH)] == ["orders"]
    assert sh.ctx.reader is sh.vfs.reader


@pytest.mark.parametrize("speculative", [False, True])
def test_nontransient_scan_errors_are_state_not_empty_success(speculative):
    sh, _, _ = make_shell()

    def denied(ctx, token):
        raise Denied("access denied")

    node = Scanner(denied)
    if speculative:
        assert sh.vfs.reader.prefetch(node, "scan") is None
    else:
        assert sh.vfs.listing(node).status == Status.DENIED
    rec = sh.ctx.index.get_scan(PATH)
    assert rec.status == Status.DENIED and not rec.complete


def test_refresh_failure_retains_last_successful_listing():
    sh, _, _ = make_shell()
    node = Scanner(lambda ctx, token: Page([Entry("before", Kind.RESOURCE)]))
    assert sh.vfs.listing(node).complete

    def failed(ctx, token):
        raise NodeError("temporary network failure")

    node.fn = failed
    lst = sh.vfs.listing(node, "refresh")
    assert lst.status == Status.OK and lst.stale
    assert lst.error == "temporary network failure"
    assert [e.name for e in lst.entries] == ["before"]
    assert sh.ctx.index.get_entries(PATH)[0].name == "before"
    node.fn = lambda ctx, token: Page([Entry("after", Kind.RESOURCE)])
    assert sh.vfs.listing(node, "refresh").entries[0].name == "after"


def test_cached_mode_never_loads_more_pages():
    sh, _, _ = make_shell()
    node = Scanner(lambda ctx, token: Page([Entry("one", Kind.FILE)], next_token="next"))
    assert not sh.vfs.listing(node).complete
    lst = sh.vfs.listing(node, "cached", pages=10)
    assert not lst.complete and node.tokens == [None]


def test_next_appends_pages_through_the_reader():
    sh, _, _ = make_shell()
    pages = {None: Page([Entry("one", Kind.FILE)], "two"),
             "two": Page([Entry("two", Kind.FILE)], "three"),
             "three": Page([Entry("three", Kind.FILE)])}
    node = Scanner(lambda ctx, token: pages[token])
    sh.vfs.listing(node)
    lst = sh.vfs.listing(node, "next", pages=2)
    assert lst.complete and lst.pages == 3
    assert [e.name for e in lst.entries] == ["one", "two", "three"]
    assert node.tokens == [None, "two", "three"]


def test_speculative_cut_drops_page_and_all_accompanying_observations():
    sh, _, _ = make_shell()

    def cut(ctx, token):
        try:
            ctx.guard.check("sqs", "us-east-1", "ListQueues", {})
        except BudgetExceeded:
            pass  # adapters can keep a partial result; the engine must notice
        return Page([Entry("partial", Kind.RESOURCE)], resources=[record()],
                    documents={PATH + "/partial.json": {"partial": True}}, facts={"partial": ["AWS/SQS"]})

    with sh.ctx.scope(Budget(0), "lookahead", sh.ctx.index.epoch):
        with pytest.raises(BudgetExceeded):
            sh.vfs.reader.prefetch(Scanner(cut), "scan")
    assert sh.ctx.index.get_scan(PATH) is None
    assert sh.ctx.index.get_resource(record().path) is None
    assert sh.ctx.index.get_doc(PATH + "/partial.json") is None
    assert sh.ctx.index.kv_get("partial") is None


def test_old_epoch_drops_page_and_all_accompanying_observations():
    sh, _, _ = make_shell()

    def scan(ctx, token):
        ctx.forget()  # models clear while a request from this epoch is in flight
        return Page([Entry("old", Kind.RESOURCE)], resources=[record()], documents={PATH + "/old.json": {}},
                    facts={"old": ["AWS/SQS"]})

    with sh.ctx.scope(Budget(10), "lookahead", sh.ctx.index.epoch):
        sh.vfs.reader.prefetch(Scanner(scan), "scan")
    assert sh.ctx.index.get_scan(PATH) is None
    assert sh.ctx.index.get_resource(record().path) is None
    assert sh.ctx.index.get_doc(PATH + "/old.json") is None
    assert sh.ctx.index.kv_get("old") is None


@pytest.mark.parametrize("bad_document", [False, True])
def test_page_commit_rolls_back_listing_resources_documents_and_facts_on_failure(bad_document):
    idx = Index()
    idx.put_page(PATH, Page([Entry("before", Kind.FILE)]), first=True)
    invalid = {object(): "invalid JSON key"}
    broken = Page([Entry("after", Kind.FILE)], resources=[record()],
                  documents={"valid": {"ok": True}, "broken": invalid if bad_document else {}},
                  facts={"valid-fact": ["AWS/SQS"], "broken-fact": {} if bad_document else invalid})
    with pytest.raises(TypeError):
        idx.put_page(PATH, broken, first=True)
    assert idx.get_entries(PATH)[0].name == "before"
    assert idx.get_resource(record().path) is None
    assert idx.get_doc("valid") is None
    assert idx.kv_get("valid-fact") is None
    idx.close()


def test_resource_read_commits_related_records_without_copying_metadata_document():
    sh, _, _ = make_shell(ttl=100)
    props = {"QueueArn": "arn:aws:sqs:us-east-1:123456789012:orders"}
    related = record(PATH + "/related")
    rdef = ResourceDef("sqs", "queues", "AWS::SQS::Queue", type_check=False,
                       get=lambda ctx, region, identifier: ResourceRead(props, [related]))
    node = ResourceNode(PATH + "/orders", "us-east-1", rdef, "orders")
    f = FileNode(node.path + "/metadata.json", lambda ctx, opts: node.props(ctx))
    f.depends = [node.path]
    assert sh.vfs.reader.read(f) == props
    assert sh.ctx.index.get_resource(related.path) == related
    assert sh.ctx.index.get_doc(f.path) is None
    assert sh.vfs.reader.read_cost(f) == 0


@pytest.mark.parametrize("failure", [None, Cancelled, NodeError, NotFound])
def test_demand_joins_prefetch_and_retries_only_if_no_fresh_answer(failure, monkeypatch):
    sh, _, _ = make_shell()
    reader = sh.ctx.reader
    fetching, joined, finish = threading.Event(), threading.Event(), threading.Event()
    phases = []

    def fetch(ctx, region, identifier):
        phases.append(ctx.guard.phase)
        if ctx.guard.phase == "lookahead":
            fetching.set()
            assert finish.wait(5)
            if failure:
                raise failure("prefetch failed")
        return {"id": identifier}

    node = ResourceNode(PATH + "/orders", "us-east-1", ResourceDef(
        "sqs", "queues", "AWS::SQS::Queue", type_check=False, get=fetch), "orders")

    def prefetch():
        with sh.ctx.scope(Budget(10), "lookahead", sh.ctx.index.epoch):
            return reader.prefetch(node, "props")

    with ThreadPoolExecutor(2) as pool:
        background = pool.submit(prefetch)
        assert fetching.wait(5)
        flight = reader._flights[reader._flight_key(node.path)]
        wait = flight.wait

        def observed_wait():
            joined.set()
            return wait(5)

        monkeypatch.setattr(flight, "wait", observed_wait)
        foreground = pool.submit(reader.resource_props, node)
        try:
            assert joined.wait(5)
        finally:
            finish.set()

        if failure is Cancelled:
            with pytest.raises(Cancelled):
                background.result(timeout=5)
        else:
            background.result(timeout=5)
        if failure is NotFound:
            with pytest.raises(NotFound):
                foreground.result(timeout=5)
        else:
            assert foreground.result(timeout=5) == {"id": "orders"}

    assert phases == (["lookahead", "command"] if failure in (Cancelled, NodeError) else ["lookahead"])
    assert not reader._flights


@pytest.mark.parametrize("invalidate", ["refresh", "write", "clear"])
def test_invalidated_prefetch_cannot_satisfy_or_overwrite_new_read(invalidate):
    sh, _, _ = make_shell()
    fetching, finish = threading.Event(), threading.Event()

    def fetch(ctx, region, identifier):
        if ctx.guard.phase == "lookahead":
            fetching.set()
            assert finish.wait(5)
            return {"version": "old"}
        return {"version": "new"}

    node = ResourceNode(PATH + "/orders", "us-east-1", ResourceDef(
        "sqs", "queues", "AWS::SQS::Queue", type_check=False, get=fetch), "orders")
    reader = sh.ctx.reader

    def prefetch():
        with sh.ctx.scope(Budget(10), "lookahead", sh.ctx.index.epoch):
            reader.prefetch(node, "props")

    with ThreadPoolExecutor(1) as pool:
        background = pool.submit(prefetch)
        try:
            assert fetching.wait(5)
            if invalidate == "write":
                sh.ctx.changed(node.path)
            elif invalidate == "clear":
                sh.ctx.forget()
            else:
                reader.invalidate(node)
            assert node.props(sh.ctx) == {"version": "new"}
        finally:
            finish.set()
        background.result(timeout=5)
    assert node.props(sh.ctx) == {"version": "new"}


def test_cut_short_resource_prefetch_leaves_no_partial_answer_for_demand():
    sh, _, _ = make_shell()

    def fetch(ctx, region, identifier):
        if ctx.guard.phase == "lookahead":
            try:
                ctx.guard.check("sqs", region, "GetQueueAttributes", {})
            except BudgetExceeded:
                return {"partial": True}
        return {"complete": True}

    node = ResourceNode(PATH + "/orders", "us-east-1", ResourceDef(
        "sqs", "queues", "AWS::SQS::Queue", type_check=False, get=fetch), "orders")
    with sh.ctx.scope(Budget(0), "lookahead", sh.ctx.index.epoch), pytest.raises(BudgetExceeded):
        sh.ctx.reader.prefetch(node, "props")
    assert sh.ctx.index.get_resource(node.path) is None
    assert node.props(sh.ctx) == {"complete": True}


def test_resource_batch_rolls_back_on_invalid_related_record():
    idx = Index()
    with pytest.raises(TypeError):
        idx.put_resources([record(), record(PATH + "/bad", {object(): "invalid"})])
    assert idx.get_resource(record().path) is None
    idx.close()


def test_missing_resource_observation_is_reused_until_ttl():
    sh, _, _ = make_shell()
    calls = []

    def missing(ctx, region, identifier):
        calls.append(identifier)
        raise NotFound("missing")

    rdef = ResourceDef("sqs", "queues", "AWS::SQS::Queue", type_check=False, get=missing)
    node = ResourceNode(PATH + "/missing", "us-east-1", rdef, "missing")
    for _ in range(2):
        with pytest.raises(NotFound):
            node.props(sh.ctx)
    assert calls == ["missing"]


def test_listing_cost_follows_the_freshness_rule_listing_follows():
    """A link collection's listing is stale once its owner's record is newer
    (valid_since). Walk and discovery plan their budgets with listing_cost, so
    it must say a request when listing() will send one."""
    sh, _, _ = make_shell()
    node = Scanner(lambda ctx, token: Page([Entry("x", Kind.FILE)]))
    sh.vfs.listing(node)
    assert sh.vfs.reader.listing_cost(node) == 0  # fresh: nothing to read
    scanned = sh.ctx.index.get_scan(PATH).scanned_at
    node.valid_since = lambda ctx: scanned + 1    # the record it derives from is newer
    assert sh.vfs.reader.listing_cost(node) == 1
    n = len(node.tokens)
    sh.vfs.listing(node)
    assert len(node.tokens) == n + 1              # and listing() does read it again


def test_ec2_and_kms_scans_return_observations_without_writing_them():
    sh, f, _ = make_shell(catalog=True)
    f.on("ec2", "DescribeNetworkInterfaces", lambda r, p: {"NetworkInterfaces": [
        {"NetworkInterfaceId": "eni-1", "Status": "available"}]})
    page = ec2.NETWORK_INTERFACES.list_page(sh.ctx, "us-east-1", None)
    assert page.resources[0].identifier == "eni-1"
    assert sh.ctx.index.get_resource(page.resources[0].path) is None
    f.on("kms", "ListKeys", lambda r, p: {"Keys": [{"KeyId": "key-1"}]})
    f.on("kms", "DescribeKey", lambda r, p: {"KeyMetadata": {"KeyId": "key-1", "KeyState": "Enabled"}})
    page = kms.list_keys(sh.ctx, "us-east-1", None)
    assert page.resources[0].properties["KeyState"] == "Enabled"
    assert sh.ctx.index.get_resource(page.resources[0].path) is None


def test_sns_scan_returns_enriched_documents_without_writing_them():
    sh, f, _ = make_shell()
    topic = sh.vfs.resolve("/us-east-1/sns/orders", "dir")
    f.on("sns", "ListSubscriptionsByTopic", lambda r, p: {"Subscriptions": [{
        "Protocol": "sqs", "Endpoint": "arn:aws:sqs:us-east-1:123456789012:orders",
        "SubscriptionArn": "arn:aws:sns:us-east-1:123456789012:orders:sub-1"}]})
    f.on("sns", "GetSubscriptionAttributes", lambda r, p: {"Attributes": {"RawMessageDelivery": "true"}})
    node = sns.SubscriptionsNode(topic.path + "/subscriptions", topic)
    page = node.scan(sh.ctx, None)
    assert len(page.documents) == 1
    assert all(sh.ctx.index.get_doc(path) is None for path in page.documents)
    sh.vfs.listing(node)
    assert all(sh.ctx.index.get_doc(path) is not None for path in page.documents)


def test_generic_state_writes_are_owned_by_reader_and_index_only():
    root = Path(__file__).resolve().parents[1] / "src/cloudfs"
    violations = []
    writes = {"put_page", "put_resource", "put_resources", "put_doc"}
    for path in root.rglob("*.py"):
        if path.name in ("reader.py", "index.py"):
            continue
        for call in ast.walk(ast.parse(path.read_text())):
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr in writes:
                violations.append(f"{path.relative_to(root)}:{call.lineno}: {call.func.attr}")
    assert violations == []


# --- an append continues from the token it was read with --------------------------
# Writers sharing one index (look-ahead threads, or several `cloudfs exec`
# processes on the default per-profile file) used to append the same page
# twice or splice two scans together.

def test_append_from_an_outdated_token_is_dropped(tmp_path):
    path = tmp_path / "shared.sqlite"
    a, b = Index(path), Index(path)
    a.put_page(PATH, Page([Entry("one", Kind.FILE)], "t1"), first=True)
    assert a.put_page(PATH, Page([Entry("two", Kind.FILE)], "t2"), first=False, after="t1").pages == 2
    assert b.put_page(PATH, Page([Entry("two", Kind.FILE)], "t2"), first=False, after="t1") is None
    assert [e.name for e in b.get_entries(PATH)] == ["one", "two"]
    rec = b.get_scan(PATH)
    assert rec.pages == 2 and rec.count == 2 and rec.next_token == "t2"
    a.close()
    b.close()


def test_append_to_a_restarted_scan_is_dropped(tmp_path):
    path = tmp_path / "shared.sqlite"
    a, b = Index(path), Index(path)
    a.put_page(PATH, Page([Entry("old", Kind.FILE)], "t1"), first=True)
    b.put_page(PATH, Page([Entry("new", Kind.FILE)], "u1"), first=True)  # another writer starts over
    resource = record(PATH + "/old-two")
    assert a.put_page(PATH, Page([Entry("old-two", Kind.FILE)], resources=[resource]), first=False,
                      after="t1") is None
    assert [e.name for e in a.get_entries(PATH)] == ["new"]
    assert a.get_resource(resource.path) is None  # a dropped page's observations are dropped with it
    assert not a.get_scan(PATH).complete
    a.close()
    b.close()


def _chain(chain):
    def page(token):
        name, nxt = chain[token]
        return Page([Entry(name, Kind.FILE)], nxt)
    return page


def test_next_continues_from_where_another_writer_left_the_listing():
    sh, _, _ = make_shell()
    page = _chain({None: ("p1", "t1"), "t1": ("p2", "t2"), "t2": ("p3", "t3"), "t3": ("p4", None)})

    def scan(ctx, token):
        if token == "t1":  # another process stores this page first
            ctx.index.put_page(PATH, page("t1"), first=False, after="t1")
        return page(token)

    node = Scanner(scan)
    sh.vfs.listing(node)
    lst = sh.vfs.listing(node, "next", pages=2)
    assert [e.name for e in lst.entries] == ["p1", "p2", "p3", "p4"]
    assert lst.complete
    assert node.tokens == [None, "t1", "t2", "t3"]  # the dropped page is not counted as loaded


def test_visit_loading_several_pages_skips_a_page_another_writer_stored():
    sh, _, _ = make_shell()
    page = _chain({None: ("p1", "t1"), "t1": ("p2", "t2"), "t2": ("p3", None)})

    def scan(ctx, token):
        if token == "t2":
            ctx.index.put_page(PATH, page("t2"), first=False, after="t2")
        return page(token)

    lst = sh.vfs.listing(Scanner(scan), pages=10)
    assert [e.name for e in lst.entries] == ["p1", "p2", "p3"] and lst.complete


def test_dropped_appends_stop_after_a_bounded_number_of_requests():
    sh, _, _ = make_shell(budget=100)
    restarts = []

    def scan(ctx, token):
        if token is not None:  # someone restarts the scan under every append
            restarts.append(token)
            ctx.index.put_page(PATH, Page([Entry("restart", Kind.FILE)], f"r{len(restarts)}"), first=True)
        return Page([Entry(f"after-{token}", Kind.FILE)], "t1" if token is None else "x")

    node = Scanner(scan)
    sh.vfs.listing(node)
    lst = sh.vfs.listing(node, "next", pages=3)
    assert len(node.tokens) == 1 + 2 * 3
    assert [e.name for e in lst.entries] == ["restart"]


@pytest.mark.skipif(sys.platform == "win32", reason="the opening lock is POSIX flock")
def test_opening_a_new_file_waits_while_another_process_sets_it_up(tmp_path):
    """Processes starting together on a missing file used to race to switch it
    to WAL and crash with "database is locked"; the first now sets the file
    up under <file>.lock while the others wait."""
    import fcntl

    path = tmp_path / "new.sqlite"
    opened = threading.Event()

    def open_index():
        Index(path).close()
        opened.set()

    with open(f"{path}.lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)  # another process is setting the file up
        worker = threading.Thread(target=open_index)
        worker.start()
        assert not opened.wait(0.2)
        assert not path.exists()  # the waiting opener has not touched the file
        fcntl.flock(held, fcntl.LOCK_UN)
    worker.join(5)
    assert opened.is_set()
    idx = Index(path)
    assert idx.get_scan(PATH) is None  # set up once, usable by the next opener
    idx.close()
