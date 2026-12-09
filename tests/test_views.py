"""Filesystem projection is store-only; rendering needs only detached views."""

from __future__ import annotations

import threading

import pytest

from cloudfs import render
from cloudfs.index import Index, ResourceRecord
from cloudfs.model import Entry, Kind, Listing, Page, Status
from cloudfs.views import DirectoryView, EntryView, FileView
from fakes import make_shell


PATH = "/us-east-1/sqs"


def test_renderers_work_with_plain_values_and_the_same_visibility():
    entries = [Entry("orders", Kind.RESOURCE),
               Entry("empty", Kind.DIR, count=0, hidden=True, note="empty"),
               Entry("unknown", Kind.DIR, hidden=True, note="empty"),
               Entry("target", Kind.LINK, target="/global/iam")]
    lst = Listing(PATH, entries, scanned=True, complete=True)
    view = DirectoryView(PATH, Kind.DIR, lst,
                         tuple(EntryView(e, e.note or "resource", e.note or "") for e in entries), 100)
    text = render.ls_text(view, long=True)
    assert "orders/" in text and "target -> /global/iam" in text
    assert "empty/" not in text and "unknown/" not in text
    assert "(2 hidden: 2 empty; ls -a)" in text
    out = render.display_json(view)
    assert [e["name"] for e in out["entries"] if not e["hidden"]] == ["orders", "target"]
    assert "empty/" in render.ls_text(view, show_all=True)
    assert render.display_json(view, show_all=True)["notes"] == []


def test_rendered_ages_are_captured_with_the_view(monkeypatch):
    lst = Listing(PATH, [], scanned=True, complete=True, scanned_at=10, stale=True)
    view = DirectoryView(PATH, Kind.DIR, lst, (), 70)
    before = render.display_json(view), render.ls_text(view, long=True)
    monkeypatch.setattr(render.time, "time", lambda: 10000)
    assert (render.display_json(view), render.ls_text(view, long=True)) == before
    assert "scanned 1m ago" in before[0]["notes"][0]


@pytest.mark.parametrize("view,long,expected", [
    (FileView("a"), False, "a"),
    (FileView("a"), True, "  a"),
    (FileView("a", "state", "/target", True), False, "a -> /target"),
    (FileView("a", "state", "/target", True), True, "state  a -> /target"),
])
def test_file_rendering_is_value_only(view, long, expected):
    assert render.ls_file_line(view, long) == expected


def test_projected_view_survives_clear_close_and_mutation_of_input():
    sh, f, _ = make_shell()
    entry = Entry("orders", Kind.RESOURCE, summary={"Tags": {"Name": "original"}})
    lst = Listing(PATH, [entry], scanned=True, complete=True)
    child = PATH + "/orders"
    sh.ctx.index.put_resource(ResourceRecord(child, "AWS::SQS::Queue", "orders", "us-east-1", None,
                                              {"Tags": {"Name": "cached name"}}, sh.ctx.now(), Status.OK, None))
    node = sh.vfs.resolve(PATH, "dir")
    view = sh.vfs.directory_view(node, lst)
    before = render.display_json(view), render.ls_text(view, long=True)
    assert "cached name" in before[1]
    entry.summary["Tags"]["Name"] = "changed"
    lst.entries.clear()
    sh.ctx.forget()
    sh.ctx.close()
    sh.ctx.index.close()
    assert (render.display_json(view), render.ls_text(view, long=True)) == before
    assert view.entries[0].entry.summary["Tags"]["Name"] == "original"
    assert f.calls == []


def test_projection_selects_resource_hook_without_resolving_nodes(monkeypatch):
    sh, f, _ = make_shell(catalog=True)
    path = "/us-east-1/kms/keys"
    child = path + "/key-1"
    sh.ctx.index.put_resource(ResourceRecord(child, "AWS::KMS::Key", "key-1", "us-east-1", None,
                                              {"KeyState": "PendingDeletion", "KeyManager": "CUSTOMER"},
                                              sh.ctx.now(), Status.OK, None))

    def forbidden(*args, **kwargs):
        pytest.fail("projection must not resolve nodes or request AWS")

    monkeypatch.setattr(sh.vfs, "resolve", forbidden)
    monkeypatch.setattr(sh.ctx, "call", forbidden)
    lst = Listing(path, [Entry("key-1", Kind.RESOURCE)], scanned=True, complete=True)
    view = sh.vfs.projection.directory(path, Kind.DIR, lst)
    assert "PendingDeletion" in render.ls_text(view, long=True)
    assert f.calls == []


def test_projection_preserves_unknown_denied_partial_and_stale_statuses():
    sh, f, _ = make_shell(ttl=10)
    idx = sh.ctx.index
    idx.put_page(PATH + "/denied", Page([], status=Status.DENIED), first=True)
    idx.put_page(PATH + "/partial", Page([Entry("one", Kind.FILE)], next_token="next"), first=True, now=0)
    lst = Listing(PATH, [Entry("unknown", Kind.DIR, note="not checked"),
                         Entry("denied", Kind.DIR), Entry("partial", Kind.DIR), Entry("unread", Kind.FILE)],
                  scanned=True, complete=True)
    view = sh.vfs.projection.directory(PATH, Kind.DIR, lst)
    statuses = {row.entry.name: row.status for row in view.entries}
    assert statuses == {"unknown": "not checked", "denied": "denied",
                        "partial": "at least 1 entry; stale", "unread": "file; not read"}
    assert f.calls == []


def test_index_snapshot_blocks_background_updates_and_supports_nesting():
    idx = Index()
    idx.put_page(PATH, Page([Entry("before", Kind.FILE)]), first=True)
    started, finished = threading.Event(), threading.Event()

    def update():
        started.set()
        idx.put_page(PATH, Page([Entry("after", Kind.FILE)]), first=True)
        finished.set()

    with idx.snapshot():
        assert idx.get_entries(PATH)[0].name == "before"
        worker = threading.Thread(target=update)
        worker.start()
        assert started.wait(1)
        assert not finished.wait(0.05)
        with idx.snapshot():
            assert idx.get_entries(PATH)[0].name == "before"
    worker.join(1)
    assert finished.is_set()
    assert idx.get_entries(PATH)[0].name == "after"
    idx.close()


def test_index_snapshot_is_consistent_with_other_sqlite_connections(tmp_path):
    path = tmp_path / "shared.sqlite"
    reader, writer = Index(path), Index(path)
    reader.put_page(PATH, Page([Entry("before", Kind.FILE)]), first=True)
    with reader.snapshot():
        assert reader.get_entries(PATH)[0].name == "before"
        writer.put_page(PATH, Page([Entry("after", Kind.FILE)]), first=True)
        assert reader.get_entries(PATH)[0].name == "before"
    assert reader.get_entries(PATH)[0].name == "after"
    reader.close()
    writer.close()


def test_json_output_does_not_alias_the_prepared_view():
    e = Entry("orders", Kind.RESOURCE, summary={"Tags": {"Name": "original"}})
    lst = Listing(PATH, [e], scanned=True, complete=True)
    view = DirectoryView(PATH, Kind.DIR, lst, (EntryView(e, "resource", "original"),), 100)
    out = render.display_json(view)
    out["entries"][0]["summary"]["Tags"]["Name"] = "changed"
    assert render.display_json(view)["entries"][0]["summary"]["Tags"]["Name"] == "original"


def test_index_snapshot_is_released_on_projection_failure():
    idx = Index()
    with pytest.raises(RuntimeError):
        with idx.snapshot():
            raise RuntimeError("bad display hook")
    idx.put_page(PATH, Page([]), first=True)
    assert idx.get_scan(PATH).complete
    idx.close()


def test_record_note_is_chosen_by_the_record_type_wherever_the_resource_sits():
    """ls -l shows a definition's record note (a KMS key's state) for a cached
    record of that type, also below another resource, with no node resolved."""
    from cloudfs.services import kms

    sh, f, _ = make_shell(catalog=True)
    props = {"KeyState": "PendingDeletion", "DeletionDate": "2026-11-21T00:00:00", "KeyManager": "CUSTOMER"}
    note = "PendingDeletion on 2026-11-21; customer managed"
    for parent in ("/us-east-1/kms/keys", "/us-east-1/ec2/vpcs/vpc-1/keys"):
        sh.ctx.index.put_resource(ResourceRecord(parent + "/k1", kms.TYPE, "k1", "us-east-1", None, props, 1,
                                                 Status.OK, None))
        assert sh.vfs.projection.detail(parent, Entry("k1", Kind.RESOURCE)) == note
    sh.ctx.index.put_resource(ResourceRecord("/us-east-1/sqs/q1", "AWS::SQS::Queue", "q1", "us-east-1", None,
                                             {**props, "Tags": [{"Key": "Name", "Value": "orders"}]}, 1,
                                             Status.OK, None))
    assert sh.vfs.projection.detail("/us-east-1/sqs", Entry("q1", Kind.RESOURCE)) == "orders"
    assert f.calls == []


def test_two_record_note_definitions_for_one_type_are_refused():
    from dataclasses import replace

    from cloudfs.projection import record_notes
    from cloudfs.services import all_services, kms

    services = all_services()
    assert record_notes(services)[kms.TYPE] is kms.KEYS
    twin = replace(services[0], categories=[replace(kms.KEYS, category="more-keys")])
    with pytest.raises(ValueError, match=kms.TYPE):
        record_notes([*services, twin])
