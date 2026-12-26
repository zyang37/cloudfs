"""Pure formatting of detached filesystem views and metadata documents.

Directory and file facts come from projection.py. Text and JSON consume the
same prepared view: no renderer resolves nodes, reads SQLite or calls AWS.
Directory ages use the view's captured clock, not state that may change while
look-ahead runs. format_doc is also the text grep searches.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from copy import deepcopy
from typing import Any

from . import style
from .model import Entry, Kind, Status
from .views import DirectoryView, EntryView, FileView, RelView


def entry_label(e: Entry) -> str:
    if e.kind == Kind.LINK:
        return f"{e.name} -> {e.target}"
    if e.kind in (Kind.DIR, Kind.RESOURCE):
        return e.name + "/"
    return e.name


def colored_label(e: Entry) -> str:
    """entry_label in ls --color's colors: a directory bold blue, a link's
    name cyan (its target plain), a file as it is."""
    if e.kind == Kind.LINK:
        return f"{style.paint(style.CYAN, e.name)} -> {e.target}"
    if e.kind in (Kind.DIR, Kind.RESOURCE):
        return style.paint(style.BOLD + style.BLUE, e.name + "/")
    return e.name


def name_lines(entries: list[Entry], width: int | None = None, color: bool = False) -> list[str]:
    """The names plain `ls` prints: one a line, or, given a terminal's
    `width`, in columns across it (style.columns); `color`: as ls --color."""
    cells = [colored_label(e) if color else entry_label(e) for e in entries]
    return style.columns(cells, width) if width else cells


def _age(ts: float | None, *, now: float | None = None) -> str:
    """How long ago ts was; a prepared view supplies its captured clock."""
    if ts is None:
        return "?"
    s = max(0, int((time.time() if now is None else now) - ts))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h"


def listing_json(view: DirectoryView, show_all: bool = False) -> tuple[list[str], list[dict[str, Any]]]:
    """Footer notes and entries of one prepared listing: every loaded entry,
    hidden ones flagged."""
    lst = view.listing
    notes: list[str] = []
    entries: list[dict[str, Any]] = []
    hidden: list[str] = []
    for row in view.entries:
        e = row.entry
        j = deepcopy(e.to_json())
        j["status"] = row.status
        j["hidden"] = e.hidden
        entries.append(j)
        if e.hidden and not show_all:
            hidden.append(entry_label(e))
    if hidden:
        notes.append(f"{len(hidden)} hidden ({', '.join(hidden)}); ls -a")
    if not lst.static and lst.scanned and lst.status == Status.OK:
        if lst.note:
            notes.append(lst.note)
        if lst.error:
            notes.append(f"refresh failed, showing cached results: {lst.error}")
        if lst.stale:
            notes.append(f"scanned {_age(lst.scanned_at, now=view.at)} ago; stale (refresh to rescan)")
    return notes, entries


def display_json(view: DirectoryView, show_all: bool = False) -> dict[str, Any]:
    """A prepared directory as ls --json prints it."""
    lst = view.listing
    notes, entries = listing_json(view, show_all)
    return {
        "path": view.logical,
        "canonical": lst.path,
        "kind": view.kind.value,
        "status": lst.status.value if lst.scanned or lst.static else "not_scanned",
        "scanned": lst.scanned,
        "static": lst.static,
        "complete": lst.complete,
        "count": lst.count,
        "count_exact": lst.complete,
        "stale": lst.stale,
        "scanned_at": lst.scanned_at,
        "pages": lst.pages,
        "more": lst.scanned and lst.status == Status.OK and not lst.complete,
        "error": lst.error,
        "notes": notes,
        "entries": entries,
    }


def format_doc(doc: Any) -> str:
    """A file's text as cat prints it and grep searches it, one JSON field per line."""
    if isinstance(doc, str):
        return doc
    return json.dumps(doc, indent=2, default=str)


INDEX = "(index)"
DETAIL_WIDTH = 60  # ls -l: the widest details column, so one long Name tag does not push every name


def _visible(view: DirectoryView, show_all: bool) -> list[EntryView]:
    return [row for row in view.entries if show_all or not row.entry.hidden]


def ls_text(view: DirectoryView, long: bool = False, show_all: bool = False,
            columns: int | None = None, color: bool = False, discovering: bool = False) -> str:
    """Names, or a details column under -l, from a prepared directory.
    Without -l, `columns` (a terminal's width) and `color` are for a
    terminal (name_lines); the notes after the names keep a line each.
    `discovering`: background reads are running (shell, serve), so plain `ls`
    says how many hidden entries no one has looked in yet (pending_line)."""
    lst = view.listing
    rows = _visible(view, show_all)
    names = [entry_label(row.entry) for row in rows]
    details: list[str] = []
    if long:
        details = [style.inline(row.detail) for row in rows]
        # The column is as wide as the longest detail that fits DETAIL_WIDTH; a longer one
        # pushes only its own name along, not every other row's.
        width = max([len(d) for d in details if len(d) <= DETAIL_WIDTH] + [0])
        more = lst.scanned and lst.status == Status.OK and not lst.complete
        lines = [f"total {len(rows)}{'+' if more else ''}"]
        if color:  # a terminal: the names in ls --color's colors, the details plain
            names = [colored_label(row.entry) for row in rows]
        lines += [f"{d.ljust(width)}  {n}" if width else n for d, n in zip(details, names)]
    else:
        lines = name_lines([row.entry for row in rows], columns, color) if columns or color else names
    if lst.scanned and lst.status == Status.OK and not lst.complete:
        lines.append(f"… more entries not loaded (showing the first {len(lst.entries)}; ls --next for more)")
    note = freshness_line(view)
    if note:
        lines.append(note)
    if long:
        lines += footer(view, rows, details)
    elif discovering and not show_all:
        pending = pending_line(view)
        if pending:
            lines.append(pending)
    return "\n".join(lines)


def pending_line(view: DirectoryView) -> str | None:
    """Plain `ls` while background reads run: the hidden entries that are hidden
    only because nothing has looked in them yet (the Resource Explorer index
    does not cover their type). A background read that finds something makes
    one appear, so a listing that grows between two `ls` says why."""
    n = sum(1 for row in view.entries if row.entry.hidden and row.entry.note == "not indexed")
    if not n:
        return None
    return f"({n} more not looked in yet; they appear as background reads find them; ls -a lists them)"


def freshness_line(view: DirectoryView) -> str | None:
    """What text output adds about a listing that is not current, with or
    without -l: a re-read that failed (the entries are the last successful
    listing), or pages older than the TTL that `ls --next` carried on from.
    A fresh listing adds nothing."""
    lst = view.listing
    if lst.static or not lst.scanned or lst.status != Status.OK:
        return None
    age = _age(lst.scanned_at, now=view.at)
    if lst.error:
        return f"… could not list it again ({lst.error}); showing what was listed {age} ago"
    if lst.stale:
        return f"… listed up to {age} ago, so it may be out of date; ls --refresh lists it again"
    return None


def footer(view: DirectoryView, shown: list[EntryView], details: list[str]) -> list[str]:
    """Caveats, hidden reasons and Explorer count provenance under ls -l."""
    lst = view.listing
    out: list[str] = []
    if lst.note:
        out.append(f"({lst.note})")
    known = view.index_count
    if (lst.scanned and not lst.static and lst.status == Status.OK and lst.complete
            and known is not None and known[1] and known[0] != len(lst.entries)):
        age = _age(view.index_at, now=view.at)
        out.append(f"(listed {len(lst.entries)}; the Resource Explorer index counted {known[0]}, {age} ago)")
    hidden = [row.entry for row in view.entries if row.entry.hidden] if len(shown) < len(view.entries) else []
    if hidden:
        kinds = Counter("empty" if (e.note or "").startswith("empty") else "not indexed"
                        if e.note == "not indexed" else "other" for e in hidden)
        if kinds.get("empty") or kinds.get("not indexed"):
            parts = [f"{kinds[k]} {k}" for k in ("empty", "not indexed") if kinds.get(k)]
            if kinds.get("other"):
                parts.append(f"{kinds['other']} more")
            out.append(f"({len(hidden)} hidden: {', '.join(parts)}; ls -a)")
        else:
            out.append(f"({len(hidden)} hidden; ls -a)")
    if view.index_at is not None and any(d.endswith(INDEX) for d in details):
        age = _age(view.index_at, now=view.at)
        out.append(f"((index): counted by Resource Explorer {age} ago; ls DIR lists it directly)")
    return out


def ls_file_line(view: FileView, long: bool = False) -> str:
    """ls FILE prints the operand spelling, a link target and optional detail."""
    if not view.known:
        return view.shown if not long else f"{'':2}{view.shown}"
    label = f"{view.shown} -> {view.target}" if view.target is not None else view.shown
    return f"{style.inline(view.detail)}  {label}" if long else label


# --- rel: known relationships -------------------------------------------------
REL_HEAD = ("FROM", "REFERENCE TO", "SOURCE")
REL_ROWS = 100  # rows printed without -a
REL_NOTE = "known relationships only"


def rel_note(view: RelView) -> str:
    """The line after every table: what is shown is what was read so far,
    and how long ago when that is longer than a listing stays fresh. In
    parentheses, as `ls -l` words its notes: a leading "…" read as "more
    rows not shown", which is the line above it when rows were cut."""
    if view.oldest is None:
        return f"({REL_NOTE})"
    return f"({REL_NOTE}, read up to {_age(view.oldest, now=view.at)} ago)"


def rel_text(view: RelView, show_all: bool = False) -> str:
    """Three columns, one relationship a row, then the note."""
    if not view.rows:
        return f"no known relationships\n{rel_note(view)}"
    rows = view.rows if show_all else view.rows[:REL_ROWS]
    cells = [REL_HEAD] + [tuple(map(style.inline, (r.frm, r.to, r.source))) for r in rows]
    w0, w1 = (max(len(c[i]) for c in cells) + 3 for i in (0, 1))
    lines = [f"{a.ljust(w0)}{b.ljust(w1)}{c}" for a, b, c in cells]
    more = len(view.rows) - len(rows)
    if more:
        lines.append(f"… {more} more {'row' if more == 1 else 'rows'}; rel -a shows all")
    lines.append(rel_note(view))
    return "\n".join(lines)


def rel_json(view: RelView) -> dict[str, Any]:
    """Every relationship (no row limit), with how each was found."""
    return {
        "path": view.logical,
        "canonical": view.path,
        "kind": view.kind,
        "relationships": [{"from": r.frm, "to": r.to, "source": r.source, "via": r.via, "matched": r.matched,
                           "age_seconds": round(max(0.0, view.at - r.read_at), 1)} for r in view.rows],
        "note": REL_NOTE,
        "oldest_age_seconds": None if view.oldest is None else round(max(0.0, view.at - view.oldest), 1),
    }
