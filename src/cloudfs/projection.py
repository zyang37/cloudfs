"""Project known cloud observations into detached filesystem views.

Projection reads the existing SQLite Index and already-fetched Explorer
snapshots; it never resolves a node or makes an AWS request. A resource's
display hook (ResourceDef.record_note) is chosen by the type stored on its
record, wherever the resource sits in the tree. Counts, visibility,
status and provenance are prepared together under one Index.snapshot(), so
renderers need neither the VFS nor access to mutable session state.
"""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING, Any

from . import paths
from .model import Entry, Kind, Listing, Status
from .nodes import ResourceDef, name_tag
from .views import DirectoryView, EntryView, FileView, count_text

if TYPE_CHECKING:
    from .vfs import Ctx


def record_notes(services) -> dict[str, ResourceDef]:
    """The definitions with a record_note, by CloudFormation type name."""
    out: dict[str, ResourceDef] = {}
    for service in services:
        for rdef in service.categories:
            if isinstance(rdef, ResourceDef) and rdef.record_note is not None:
                if out.setdefault(rdef.type_name, rdef) is not rdef:
                    raise ValueError(f"two record_note definitions for {rdef.type_name}")
    return out


class Projection:
    def __init__(self, ctx: "Ctx"):
        self.ctx = ctx
        self.notes = record_notes(ctx.services)

    def directory(self, logical: str, kind: Kind, listing: Listing) -> DirectoryView:
        with self.ctx.index.snapshot():
            lst = deepcopy(listing)
            entries = tuple(EntryView(e, self.entry_status(lst.path, e), self.detail(lst.path, e))
                            for e in lst.entries)
            ex = self.ctx.explorer
            return DirectoryView(logical, kind, lst, entries, self.ctx.now(),
                                 ex.count(lst.path) if ex is not None else None,
                                 ex.age(lst.path) if ex is not None else None)

    def file(self, logical: str, canonical: str, shown: str | None = None) -> FileView:
        with self.ctx.index.snapshot():
            e = self.ctx.index.entry_at(canonical)
            if e is None:
                return FileView(shown or logical)
            return FileView(shown or logical, self.detail(paths.parent(canonical), e),
                            e.target if e.kind == Kind.LINK else None, known=True)

    def resource_note(self, resource_type: str | None, props: dict[str, Any]) -> str | None:
        """A definition's display hook for a cached record of `resource_type`."""
        rdef = self.notes.get(resource_type) if resource_type else None
        return rdef.record_note(props) if rdef is not None else None

    def note(self, dir_path: str, e: Entry) -> str:
        """What is known of the entry itself (a resource's state, its Name
        tag), "" when nothing: the part of `detail` that is not a count of
        what is in it (tree draws the contents, and says only this)."""
        rec = None
        if e.kind == Kind.RESOURCE:
            rec = self.ctx.index.get_resource(paths.child(dir_path, e.name))
            if rec is not None and isinstance(rec.properties, dict):
                text = self.resource_note(rec.resource_type, rec.properties)
                if text:
                    return text
        if e.note:
            return e.note
        if e.kind in (Kind.DIR, Kind.RESOURCE) and rec is not None and isinstance(rec.properties, dict):
            return name_tag(rec.properties) or ""
        return ""

    def detail(self, dir_path: str, e: Entry) -> str:
        """Facts for ls -l, with a listing taking precedence over Explorer."""
        child = paths.child(dir_path, e.name)
        text = self.note(dir_path, e)
        if text or e.kind not in (Kind.DIR, Kind.RESOURCE):
            return text
        if e.count is not None:
            return "empty" if e.count == 0 and e.count_exact else count_text(e.count, e.count_exact)
        scan = self.ctx.index.get_scan(child)
        if scan is None:
            if e.summary.get("lazy"):
                return "not looked up yet"
            ex = self.ctx.explorer
            known = ex.count(child) if ex is not None else None
            if known is None:
                return ""
            n, exact = known
            return f"{'empty' if n == 0 else count_text(n, exact)} (index)"
        if scan.status != Status.OK:
            return scan.status.text
        n = self.ctx.index.count_visible(child)
        return "empty" if scan.complete and n == 0 else count_text(n, scan.complete)

    def entry_status(self, dir_path: str, e: Entry) -> str:
        """An entry's filesystem/cache status, based only on known state."""
        idx = self.ctx.index
        child = paths.child(dir_path, e.name)
        if e.kind == Kind.FILE:
            if e.note:
                return e.note
            if e.summary.get("source") == "resource":
                rec = idx.get_resource(dir_path)
                cached = rec is not None and rec.status == Status.OK
            else:
                hit = idx.get_doc(child)
                cached = hit is not None and self.ctx.fresh(hit[1], self.ctx.doc_ttl)
            return "file; cached" if cached else "file; not read"
        if e.kind == Kind.LINK:
            base = e.note or "link"
            t = e.target or ""
            if not t.startswith("/"):
                return base
            rec = idx.get_scan(t)
            res = idx.get_resource(t)
            if (rec and rec.status == Status.NOT_FOUND) or (res and res.status == Status.NOT_FOUND):
                return f"{base}; target not found"
            if rec or (res and res.status == Status.OK):
                return f"{base}; target cached"
            return f"{base}; target not scanned"
        if e.note in ("not indexed", "not checked"):
            return e.note
        note = None if e.note == "not counted" else e.note
        if e.count == 0 and e.count_exact:
            return note or "empty"
        if e.count is not None:
            return count_text(e.count, e.count_exact, e.count_unit_singular or "entry")
        rec = idx.get_scan(child)
        if e.kind == Kind.RESOURCE:
            base = note or "resource"
            if rec is None:
                return base
            if rec.status != Status.OK:
                return f"{base}; {rec.status.text}"
            return f"{base}; cached" + ("" if self.ctx.reader.is_fresh(rec) else "; stale")
        if rec is None:
            known = self.ctx.explorer.count(child) if self.ctx.explorer is not None else None
            if known is None:
                s = "not scanned"
            elif known[0] == 0:
                s = "empty (index)"
            else:
                s = count_text(known[0], known[1], e.count_unit_singular or "entry") + " (index)"
        elif rec.status != Status.OK:
            s = rec.status.text
        elif rec.count == 0 and rec.complete:
            s = "empty"
        else:
            s = count_text(rec.count, rec.complete, e.count_unit_singular or "entry")
        if rec is not None and not self.ctx.reader.is_fresh(rec):
            s += "; stale"
        return f"{note}; {s}" if note else s
