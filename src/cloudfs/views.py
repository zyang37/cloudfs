"""Detached filesystem views shared by the text and JSON renderers.

These values contain no nodes, clients or store handles. Projection copies the
listing and prepares all entry facts from one SQLite read snapshot; rendering
can therefore outlive a refresh or clear without consulting changing state.
"""

from __future__ import annotations

from dataclasses import dataclass

from .model import Entry, Kind, Listing


def count_text(n: int, exact: bool, unit: str = "item") -> str:
    """An exact count or a lower bound, in the filesystem's count vocabulary."""
    word = unit if n == 1 else unit[:-1] + "ies" if unit.endswith("y") else unit + "s"
    return f"{n} {word}" if exact else f"at least {n} {word}"


@dataclass(frozen=True)
class EntryView:
    entry: Entry
    status: str
    detail: str


@dataclass(frozen=True)
class DirectoryView:
    logical: str
    kind: Kind
    listing: Listing
    entries: tuple[EntryView, ...]
    at: float
    index_count: tuple[int, bool] | None = None
    index_at: float | None = None


@dataclass(frozen=True)
class FileView:
    shown: str
    detail: str = ""
    target: str | None = None
    known: bool = False


@dataclass(frozen=True)
class RelRow:
    """One known relationship (relations.py). `to` ends with "/" when it is a
    type directory: every resource of the type. `source`: where the reference
    can be seen (a metadata.json holding the value, a link, a used-by/
    directory). `via`: how it was found (id, type, link, used-by); `matched`:
    the id, ARN or type name that matched."""

    frm: str
    to: str
    source: str
    via: str
    matched: str | None
    read_at: float


@dataclass(frozen=True)
class RelView:
    logical: str
    path: str
    kind: str                      # "resource" | "type"
    rows: tuple[RelRow, ...]
    at: float
    oldest: float | None = None    # when the oldest source was read, if that is longer ago than the TTL
