"""A paginated listing expires with its oldest page, not its latest append.

A fake clock checks the TTL boundary without sleeps or live AWS. Fresh page
observations retain their own timestamps. Explicit next continues the saved
cursor without discarding progress; older accumulated pages remain stale.
Normal visits and explicit refreshes still replace expired listings.
"""

from __future__ import annotations

import pytest

from cloudfs import render
from cloudfs.index import Index
from cloudfs.model import Entry, Kind, Page, ResourceRecord, Status
from cloudfs.nodes import Node
from fakes import cached_view, client_error, make_shell


PATH = "/us-east-1/sqs"


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("cloudfs.index.time.time", lambda: now[0])
    return now


class PagedQueues(Node):
    def __init__(self):
        super().__init__(PATH)

    def scan(self, ctx, token):
        params = {"NextToken": token} if token else {}
        response = ctx.call("sqs", "us-east-1", "list_queues", **params)
        return Page([Entry(url.rsplit("/", 1)[-1], Kind.RESOURCE) for url in response.get("QueueUrls", [])],
                    response.get("NextToken"))


@pytest.fixture
def paginated_session(clock):
    sh, f, _ = make_shell(ttl=60)
    responses = {
        None: {"QueueUrls": ["https://sqs.us-east-1.amazonaws.com/123456789012/old"], "NextToken": "second"},
        "second": {"QueueUrls": ["https://sqs.us-east-1.amazonaws.com/123456789012/newer"], "NextToken": "third"},
        "third": {"QueueUrls": ["https://sqs.us-east-1.amazonaws.com/123456789012/last"]},
    }
    f.on("sqs", "ListQueues", lambda region, params: responses[params.get("NextToken")])
    node = PagedQueues()
    first = sh.vfs.listing(node)
    assert first.scanned_at == 1000
    clock[0] = 1059
    second = sh.vfs.listing(node, "next")
    assert second.pages == 2 and not second.complete
    yield sh, f, node, responses
    sh.ctx.close()
    sh.ctx.index.close()


def test_append_keeps_oldest_page_time_but_new_observations_keep_their_time():
    idx = Index()
    idx.put_page(PATH, Page([Entry("old", Kind.RESOURCE)], "next"), first=True, now=1000)
    resource = ResourceRecord(PATH + "/new", "AWS::SQS::Queue", "new", "us-east-1", None,
                              {"Name": "new"}, 1059, Status.OK, None)
    rec = idx.put_page(PATH, Page([Entry("new", Kind.RESOURCE)], resources=[resource],
                                 documents={PATH + "/new.json": {"Name": "new"}}), first=False, after="next",
                       now=1059)
    assert rec.scanned_at == 1000
    assert rec.complete and rec.pages == 2 and rec.count == 2
    assert idx.get_resource(resource.path).fetched_at == 1059
    assert idx.get_doc(PATH + "/new.json")[1] == 1059
    idx.close()


def test_first_page_replacement_starts_a_new_freshness_window():
    idx = Index()
    idx.put_page(PATH, Page([Entry("old", Kind.FILE)], "next"), first=True, now=1000)
    idx.put_page(PATH, Page([Entry("old-next", Kind.FILE)]), first=False, after="next", now=1059)
    rec = idx.put_page(PATH, Page([Entry("replacement", Kind.FILE)]), first=True, now=1061)
    assert rec.scanned_at == 1061 and rec.pages == 1
    assert [e.name for e in idx.get_entries(PATH)] == ["replacement"]
    idx.close()


def test_append_without_a_previous_scan_is_dropped():
    idx = Index()
    assert idx.put_page(PATH, Page([Entry("orphan", Kind.FILE)]), first=False, after="next", now=1059) is None
    assert idx.get_scan(PATH) is None and idx.get_entries(PATH) == []
    idx.close()


@pytest.mark.parametrize("age,stale", [(59, False), (60, True), (61, True)])
def test_cached_view_uses_oldest_page_for_ttl_boundary(clock, paginated_session, age, stale):
    sh, f, node, _ = paginated_session
    clock[0] = 1000 + age
    lst = sh.vfs.listing(node, "cached", pages=10)
    out = render.display_json(sh.vfs.directory_view(node, lst))
    assert out["scanned_at"] == 1000
    assert out["stale"] is stale
    assert len(f.calls) == 2  # cached rendering never refreshes by itself
    if stale:
        assert any("stale" in note for note in out["notes"])


@pytest.mark.parametrize("age,refresh", [(59, False), (60, True), (61, True)])
def test_visit_refreshes_expired_pages_despite_recent_append(clock, paginated_session, age, refresh):
    sh, f, node, responses = paginated_session
    responses[None] = {"QueueUrls": ["https://sqs.us-east-1.amazonaws.com/123456789012/refreshed"]}
    clock[0] = 1000 + age
    lst = sh.vfs.listing(node)
    assert not lst.stale
    assert len(f.calls) == (3 if refresh else 2)
    assert [e.name for e in lst.entries] == (["refreshed"] if refresh else ["old", "newer"])
    assert lst.scanned_at == (1000 + age if refresh else 1000)
    if refresh:
        assert "NextToken" not in f.calls[-1][3]


@pytest.mark.parametrize("age", [60, 61, 120])
def test_next_continues_an_expired_listing_without_renewing_old_pages(clock, paginated_session, age):
    sh, f, node, responses = paginated_session
    responses[None] = {"QueueUrls": ["https://sqs.us-east-1.amazonaws.com/123456789012/refreshed"]}
    clock[0] = 1000 + age
    lst = sh.vfs.listing(node, "next")
    assert lst.complete and lst.stale and lst.pages == 3
    assert lst.scanned_at == 1000
    assert [e.name for e in lst.entries] == ["old", "newer", "last"]
    assert len(f.calls) == 3 and f.calls[-1][3]["NextToken"] == "third"


def test_failed_refresh_does_not_renew_old_page_freshness(clock, paginated_session):
    sh, f, node, _ = paginated_session
    def failed(region, params):
        raise client_error("InternalError", "temporary failure", "ListQueues")

    f.on("sqs", "ListQueues", failed)
    clock[0] = 1060
    lst = sh.vfs.listing(node)
    assert lst.stale and lst.status == Status.OK and lst.error
    assert lst.scanned_at == 1000
    assert sh.ctx.index.get_scan(PATH).scanned_at == 1000
    assert [e.name for e in lst.entries] == ["old", "newer"]


def test_shell_view_and_next_use_oldest_page_freshness(clock, paginated_session):
    sh, f, _, responses = paginated_session
    sh.restore(PATH)  # use the real SQS node and command path over the cached pages
    sh.max_pages = 1
    fresh = sh.run("ls --json")
    assert fresh.ok, fresh.error
    assert fresh.output["scanned_at"] == 1000 and not fresh.output["stale"]
    clock[0] = 1060
    view = cached_view(sh)
    assert view["stale"] and view["scanned_at"] == 1000
    assert sum(call[2] == "ListQueues" for call in f.calls) == 2
    responses[None] = {"QueueUrls": ["https://sqs.us-east-1.amazonaws.com/123456789012/refreshed"]}
    continued = sh.run("ls --next --json")
    assert continued.ok, continued.error
    assert continued.output["stale"] and continued.output["scanned_at"] == 1000
    assert continued.output["complete"] and continued.output["pages"] == 3
    assert [e["name"] for e in continued.output["entries"]] == ["old", "newer", "last"]
    assert any("stale" in note for note in continued.output["notes"])
    calls = [call for call in f.calls if call[2] == "ListQueues"]
    assert len(calls) == 3 and calls[-1][3]["NextToken"] == "third"


def test_next_keeps_the_explicit_cursor_when_listing_dependency_is_newer(clock, paginated_session, monkeypatch):
    sh, f, node, responses = paginated_session
    responses[None] = {"QueueUrls": ["https://sqs.us-east-1.amazonaws.com/123456789012/refreshed"]}
    monkeypatch.setattr(node, "valid_since", lambda ctx: 1059)
    lst = sh.vfs.listing(node, "next")
    assert lst.pages == 3 and lst.scanned_at == 1000
    assert [e.name for e in lst.entries] == ["old", "newer", "last"]
    assert len(f.calls) == 3 and f.calls[-1][3]["NextToken"] == "third"


def test_explicit_refresh_replaces_an_ongoing_stale_scan(clock, paginated_session):
    sh, f, node, responses = paginated_session
    responses[None] = {"QueueUrls": ["https://sqs.us-east-1.amazonaws.com/123456789012/refreshed"]}
    clock[0] = 1061
    lst = sh.vfs.listing(node, "refresh")
    assert lst.complete and not lst.stale and lst.pages == 1
    assert lst.scanned_at == 1061
    assert [e.name for e in lst.entries] == ["refreshed"]
    assert len(f.calls) == 3 and "NextToken" not in f.calls[-1][3]


def test_large_inventory_can_finish_across_multiple_ttl_windows(clock):
    sh, f, _ = make_shell(ttl=60)
    total = 5000

    def list_queues(region, params):
        clock[0] += 0.6  # simulate time spent reading a page
        start = int(params.get("NextToken", 0))
        end = min(start + 50, total)
        response = {"QueueUrls": [f"https://sqs.us-east-1.amazonaws.com/123456789012/q-{i}"
                                  for i in range(start, end)]}
        if end < total:
            response["NextToken"] = str(end)
        return response

    f.on("sqs", "ListQueues", list_queues)
    node = PagedQueues()
    lst = sh.vfs.listing(node, pages=10)
    assert lst.count == 500 and not lst.complete
    started = lst.scanned_at
    clock[0] += 61  # reproduce expiry before the next command
    for _ in range(9):
        before = lst.count
        lst = sh.vfs.listing(node, "next", pages=10)
        assert lst.count == before + 500
        assert lst.scanned_at == started and lst.stale
        clock[0] += 10  # user thinking time; cross more than one TTL window
    assert lst.complete and lst.pages == 100 and lst.count == total
    assert len({e.name for e in lst.entries}) == total
    assert len(f.calls) == 100
    assert sum("NextToken" not in call[3] for call in f.calls) == 1
    sh.ctx.close()
    sh.ctx.index.close()


# --- what text and JSON say about a listing that is not current ---------

def test_text_says_when_next_carried_on_from_expired_pages(clock, paginated_session):
    sh, _, _, _ = paginated_session
    sh.restore(PATH)
    sh.max_pages = 1
    clock[0] = 1120
    res = sh.run("ls --next")
    assert res.ok, res.error
    assert res.text.splitlines() == ["old/", "newer/", "last/",
                                     "… listed up to 2m ago, so it may be out of date; ls --refresh lists it again"]
    long = sh.run("ls -l")  # a plain visit re-reads it: current again, nothing to add
    assert long.ok and "may be out of date" not in long.text


def test_text_says_when_a_refresh_failed_and_old_entries_are_shown(clock, paginated_session):
    sh, f, _, _ = paginated_session
    sh.restore(PATH)

    def failed(region, params):
        raise client_error("InternalError", "temporary failure", "ListQueues")

    f.on("sqs", "ListQueues", failed)
    clock[0] = 1090
    for cmd in ("ls", "ls -l"):
        res = sh.run(cmd)
        assert res.ok, res.error
        note = [line for line in res.text.splitlines() if line.startswith("… could not list it again")]
        assert len(note) == 1 and "temporary failure" in note[0] and note[0].endswith("showing what was listed 1m ago")
        assert "old" in res.text and "newer" in res.text


def test_a_fresh_listing_adds_no_freshness_line(clock, paginated_session):
    sh, _, _, _ = paginated_session
    sh.restore(PATH)
    res = sh.run("ls")
    assert res.ok and not any(line.startswith("… listed") or line.startswith("… could not")
                              for line in res.text.splitlines())


def test_json_lists_every_loaded_entry_without_a_truncation_note():
    sh, f, _ = make_shell()
    urls = [f"https://sqs.us-east-1.amazonaws.com/123456789012/q-{i:03}" for i in range(250)]
    f.on("sqs", "ListQueues", lambda region, params: {"QueueUrls": urls})
    sh.restore(PATH)
    res = sh.run("ls --json")
    assert res.ok, res.error
    assert len(res.output["entries"]) == 250 == res.output["count"]
    assert not any("not shown" in note for note in res.output["notes"])
    sh.ctx.close()
    sh.ctx.index.close()
