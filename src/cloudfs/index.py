"""SQLite metadata index: scan records, listing pages, resources, small documents.

This is not a content cache. It holds references and small metadata only, so
deleting the file loses nothing except cached scans. Documents produced by `cat`
live in their own size-capped table with a short TTL and are evicted first.
A page and its accompanying resource/document observations are committed
atomically; a resource read and its related records are also one update.
A listing's scanned_at is the oldest loaded page's observation time: appending
pages cannot renew older data's TTL. Replacing the first page starts a new scan.
An append is stored only while the listing still ends at the continuation
token it was read with, so writers sharing the file (threads, or several
`cloudfs exec` processes) cannot store one page twice or splice two scans.

Opening the file is serialised across processes by an OS lock on a sidecar
`<file>.lock`: the first process switches a new file to WAL and creates the
tables while the others wait. Several processes starting together on a file
that did not exist yet used to crash with "database is locked": SQLite refuses
a concurrent switch to WAL at once, without its busy wait (a local race of 16
processes, 20 rounds: 23 of 320 opens failed, all in 0.0 s).

Several threads share one connection (look-ahead, the session's thread pool);
every statement runs under one lock. `snapshot()` groups projection reads in
one SQLite read transaction, also consistent with other exec processes.
`forget()` starts a new epoch: a thread
pinned to an older one (look-ahead that was in flight during `clear`) has its
writes dropped, so what `clear` dropped stays dropped.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import paths
from .model import Entry, Kind, Page, ResourceRecord, Status

try:
    import fcntl
except ImportError:  # not POSIX: opening is not serialised, as before
    fcntl = None  # type: ignore[assignment]

# Bump when a table changes. The index is a cache: a file written by another
# version is rebuilt, not migrated.
SCHEMA_VERSION = 2
TABLES = ("scans", "entries", "resources", "documents", "schemas", "kv")

SCHEMA = """
CREATE TABLE IF NOT EXISTS scans (
    path TEXT PRIMARY KEY,
    scanned_at REAL NOT NULL,
    complete INTEGER NOT NULL,
    next_token TEXT,
    status TEXT NOT NULL,
    error TEXT,
    pages INTEGER NOT NULL,
    count INTEGER NOT NULL,
    note TEXT
);
CREATE TABLE IF NOT EXISTS entries (
    dir TEXT NOT NULL,
    pos INTEGER NOT NULL,
    name TEXT NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (dir, pos)
);
CREATE INDEX IF NOT EXISTS entries_by_name ON entries (dir, name);
CREATE TABLE IF NOT EXISTS resources (
    path TEXT PRIMARY KEY,
    resource_type TEXT,
    identifier TEXT,
    region TEXT,
    arn TEXT,
    properties TEXT,
    fetched_at REAL NOT NULL,
    status TEXT NOT NULL,
    error TEXT
);
CREATE TABLE IF NOT EXISTS documents (
    key TEXT PRIMARY KEY,
    content TEXT NOT NULL,
    size INTEGER NOT NULL,
    fetched_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS schemas (
    region TEXT NOT NULL,
    type_name TEXT NOT NULL,
    info TEXT NOT NULL,
    fetched_at REAL NOT NULL,
    PRIMARY KEY (region, type_name)
);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def cache_root() -> Path:
    """Where CloudFS keeps what it may lose: $XDG_CACHE_HOME/cloudfs, else
    ~/.cache/cloudfs (the default index, and the type schemas write mode caches)."""
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "cloudfs"


def make_cache_dir(directory: Path) -> None:
    """Create a directory for cached data. The cache names an account's resources,
    so its root is its owner's alone, which covers everything below it. An
    existing root is tightened too: earlier versions left it readable by others.
    A directory outside the root only gets created."""
    root = cache_root()
    if directory == root or root in directory.parents:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with suppress(OSError):  # not ours to change: the cache still works
            root.chmod(0o700)
    directory.mkdir(parents=True, exist_ok=True)


@dataclass
class ScanRecord:
    path: str
    scanned_at: float  # oldest observation time among the loaded pages
    complete: bool
    next_token: str | None
    status: Status
    error: str | None
    pages: int
    count: int
    note: str | None = None


class _Rows:
    def __init__(self, rows: list[tuple]):
        self._rows = rows

    def fetchone(self) -> tuple | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple]:
        return self._rows


@contextmanager
def _opening(path: str) -> Iterator[None]:
    """Hold `<path>.lock` exclusively while the file is opened and set up
    (see the module docstring). The lock file stays: removing it would let a
    waiting process lock an unlinked file while a newcomer locks a new one."""
    if path == ":memory:" or fcntl is None:
        yield
        return
    with open(path + ".lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


class Index:
    def __init__(self, path: str | Path = ":memory:", doc_cap_bytes: int = 1 << 20,
                 doc_max_bytes: int = 256 << 10):
        if path != ":memory:":
            make_cache_dir(Path(path).parent)
        self.path = str(path)
        with _opening(self.path):
            self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
            self._db.execute("PRAGMA journal_mode=WAL" if self.path != ":memory:" else "PRAGMA journal_mode=MEMORY")
            if self._db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                for table in TABLES:
                    self._db.execute(f"DROP TABLE IF EXISTS {table}")
                self._db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            self._db.executescript(SCHEMA)
        self._lock = threading.RLock()
        self.doc_cap_bytes = doc_cap_bytes
        self.doc_max_bytes = doc_max_bytes
        self.epoch = 0                    # bumped by forget()
        self._writer = threading.local()  # .epoch: the epoch this thread's writes belong to

    # --- epochs ---------------------------------------------------------
    def pin(self, epoch: int | None) -> int | None:
        """Tie the calling thread's writes to `epoch` (None: always write).
        Returns the previous pin."""
        prev = getattr(self._writer, "epoch", None)
        self._writer.epoch = epoch
        return prev

    def pinned(self) -> int | None:
        return getattr(self._writer, "epoch", None)

    def _stale(self) -> bool:
        """Under the lock: this thread's writes belong to an epoch before the
        last forget()."""
        e = getattr(self._writer, "epoch", None)
        return e is not None and e != self.epoch

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _x(self, sql: str, args: tuple = ()) -> _Rows:
        """Run one statement and read its rows while holding the lock: a
        look-ahead thread shares this connection, and rows read after the lock
        is released could come from its statement instead (seen as a NULL
        status in a background look-ahead test)."""
        with self._lock:
            return _Rows(self._db.execute(sql, args).fetchall())

    @contextmanager
    def snapshot(self) -> Iterator[None]:
        """Read several observations consistently, without permitting a
        background writer to change their meaning between queries. Nested
        snapshots share the outer transaction; no cloud reads belong here."""
        with self._lock:
            nested = self._db.in_transaction
            if not nested:
                self._db.execute("BEGIN")
            try:
                yield
            finally:
                if not nested:
                    self._db.execute("ROLLBACK")

    # --- scans and listing pages ----------------------------------------
    def get_scan(self, path: str) -> ScanRecord | None:
        row = self._x("SELECT path, scanned_at, complete, next_token, status, error, pages, count, note "
                      "FROM scans WHERE path = ?", (path,)).fetchone()
        if not row:
            return None
        return ScanRecord(row[0], row[1], bool(row[2]), row[3], Status(row[4]), row[5], row[6], row[7], row[8])

    def put_page(self, path: str, page: Page, *, first: bool, after: str | None = None,
                 now: float | None = None) -> ScanRecord | None:
        """Store a scanned page and its observations atomically. `first`
        replaces the listing and resets its observation time; an append keeps
        the oldest page time. New resource/document observations retain their
        own freshness timestamps.

        An append names the continuation token it was read with (`after`) and
        is stored only while the listing still ends at that token. Otherwise
        another writer (a thread, or another process sharing this file)
        already stored that page or restarted the scan, and the page is
        dropped: None. The write lock is taken before the token is checked,
        so two writers cannot both pass the check."""
        now = time.time() if now is None else now
        if first:
            return self.put_listing(path, [page], now=now)
        with self._lock:
            if self._stale():  # from before a clear: dropped
                return ScanRecord(path, now, page.status == Status.OK and page.next_token is None, page.next_token,
                                  page.status, page.error, 1, len(page.entries), page.note)
            self._db.execute("BEGIN IMMEDIATE")
            try:
                prev = self.get_scan(path)
                if prev is None or prev.status != Status.OK or after is None or prev.next_token != after:
                    self._db.execute("ROLLBACK")
                    return None
                row = self._db.execute("SELECT COALESCE(MAX(pos) + 1, 0) FROM entries WHERE dir = ?",
                                       (path,)).fetchone()
                self._add_page(path, page, row[0], prev.pages, min(prev.scanned_at, now), now)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            return self.get_scan(path)  # type: ignore[return-value]

    def _add_page(self, path: str, page: Page, start: int, pages: int, scanned_at: float, now: float) -> None:
        """Inside a transaction: `page` as the listing's page number `pages`
        + 1, its entries from position `start`, and its observations."""
        self._db.executemany(
            "INSERT INTO entries (dir, pos, name, data) VALUES (?, ?, ?, ?)",
            [(path, start + i, e.name, json.dumps(e.to_json(), default=str)) for i, e in enumerate(page.entries)],
        )
        ok = page.status == Status.OK
        self._db.execute(
            "INSERT OR REPLACE INTO scans (path, scanned_at, complete, next_token, status, error, pages, "
            "count, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (path, scanned_at, int(ok and page.next_token is None), page.next_token, page.status.value,
             page.error, pages + 1, start + len(page.entries), page.note),
        )
        for resource in page.resources:
            self.put_resource(resource)
        for key, content in page.documents.items():
            self.put_doc(key, content, now=now)
        for key, value in page.facts.items():
            self.kv_set(key, value)

    def put_listing(self, path: str, pages: list[Page], *, now: float | None = None) -> ScanRecord:
        """Replace a listing with `pages`, read in this order, at once: a
        reader sees the old listing or the whole new one, never the first
        page of the new one alone. `put_page(first=True)` is this with one
        page; a re-read (ReadEngine.refresh) passes all it read, and `now`
        as the time it began: a listing is as old as its oldest page."""
        now = time.time() if now is None else now
        with self._lock:
            if self._stale():  # from before a clear: dropped
                last = pages[-1]
                return ScanRecord(path, now, last.status == Status.OK and last.next_token is None, last.next_token,
                                  last.status, last.error, len(pages), sum(len(p.entries) for p in pages), last.note)
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute("DELETE FROM entries WHERE dir = ?", (path,))
                start = 0
                for n, page in enumerate(pages):
                    self._add_page(path, page, start, n, now, now)
                    start += len(page.entries)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            return self.get_scan(path)  # type: ignore[return-value]

    def get_entries(self, path: str) -> list[Entry]:
        rows = self._x("SELECT data FROM entries WHERE dir = ? ORDER BY pos", (path,)).fetchall()
        return [Entry.from_json(json.loads(r[0])) for r in rows]

    def get_listing(self, path: str) -> tuple[ScanRecord | None, list[Entry]]:
        """A scan record and its entries as one read: a page stored by another
        thread in between cannot pair one scan's count with another's entries."""
        with self._lock:
            return self.get_scan(path), self.get_entries(path)

    def count_visible(self, path: str) -> int:
        """Entries of a listing that plain `ls` shows (not hidden)."""
        return self._x("SELECT COUNT(*) FROM entries WHERE dir = ? AND json_extract(data, '$.hidden') IS NOT 1",
                       (path,)).fetchone()[0]

    def find_entry(self, path: str, name: str) -> Entry | None:
        row = self._x("SELECT data FROM entries WHERE dir = ? AND name = ? ORDER BY pos LIMIT 1",
                      (path, name)).fetchone()
        return Entry.from_json(json.loads(row[0])) if row else None

    def entry_at(self, path: str) -> Entry | None:
        """The entry that names `path` in its parent's cached listing; None at
        / or when the parent's listing is not cached."""
        segs = paths.split(path)
        return self.find_entry(paths.parent(path), segs[-1]) if segs else None

    def invalidate(self, path: str, *, keep_listing: bool = False) -> None:
        """Forget cached observations. A refresh may retain its previous
        listing until a replacement succeeds, without reusing its resource
        or document records."""
        with self._lock:
            if not keep_listing:
                self._db.execute("DELETE FROM scans WHERE path = ?", (path,))
                self._db.execute("DELETE FROM entries WHERE dir = ?", (path,))
            self._db.execute("DELETE FROM resources WHERE path = ?", (path,))
            self._db.execute("DELETE FROM documents WHERE key = ? OR key LIKE ?", (path, path + "/%"))

    def invalidate_tree(self, path: str) -> None:
        """Forget `path` and everything cached below it (a changed resource's
        files, link collections and record), for Ctx.changed."""
        like = path.rstrip("/").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"
        with self._lock:
            for table, col in (("scans", "path"), ("entries", "dir"), ("resources", "path"), ("documents", "key")):
                self._db.execute(f"DELETE FROM {table} WHERE {col} = ? OR {col} LIKE ? ESCAPE '\\'", (path, like))

    def forget(self) -> int:
        """Drop everything learned from the cloud (scans, entries, resources,
        documents, session facts), for `clear`. Type schemas stay: they
        describe AWS itself, not this account. Returns the rows dropped."""
        dropped = 0
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for table in ("scans", "entries", "resources", "documents", "kv"):
                    dropped += self._db.execute(f"DELETE FROM {table}").rowcount
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self.epoch += 1
        return dropped

    # --- resources ------------------------------------------------------
    def put_resources(self, records: list[ResourceRecord]) -> None:
        """Commit a resource read and all related observations together."""
        with self._lock:
            if self._stale():
                return
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for rec in records:
                    self.put_resource(rec)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def put_resource(self, rec: ResourceRecord) -> None:
        with self._lock:
            if self._stale():
                return
            self._x(
                "INSERT OR REPLACE INTO resources (path, resource_type, identifier, region, arn, properties, "
                "fetched_at, status, error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (rec.path, rec.resource_type, rec.identifier, rec.region, rec.arn,
                 None if rec.properties is None else json.dumps(rec.properties, default=str),
                 rec.fetched_at, rec.status.value, rec.error),
            )

    def get_resource(self, path: str) -> ResourceRecord | None:
        row = self._x("SELECT path, resource_type, identifier, region, arn, properties, fetched_at, status, error "
                      "FROM resources WHERE path = ?", (path,)).fetchone()
        if not row:
            return None
        return ResourceRecord(row[0], row[1], row[2], row[3], row[4],
                              None if row[5] is None else json.loads(row[5]), row[6], Status(row[7]), row[8])

    def records(self) -> list[ResourceRecord]:
        """Every resource record read successfully, whatever its age: what
        `rel` scans (relations.py). Read-only."""
        rows = self._x("SELECT path, resource_type, identifier, region, arn, properties, fetched_at, status, error "
                       "FROM resources WHERE status = ? AND properties IS NOT NULL", (Status.OK.value,)).fetchall()
        return [ResourceRecord(r[0], r[1], r[2], r[3], r[4], json.loads(r[5]), r[6], Status(r[7]), r[8])
                for r in rows]

    def listed_resources(self) -> list[tuple[str, str | None, str | None]]:
        """(path, identifier, ARN) of every resource a cached listing names."""
        rows = self._x("SELECT dir, name, json_extract(data, '$.identifier'), json_extract(data, '$.arn') "
                       "FROM entries WHERE json_extract(data, '$.kind') = ?", (Kind.RESOURCE.value,)).fetchall()
        return [(paths.child(d, name), ident, arn) for d, name, ident, arn in rows]

    def entry_names(self, path: str) -> set[str]:
        """The names a cached listing holds (escaped, as stored)."""
        return {r[0] for r in self._x("SELECT name FROM entries WHERE dir = ?", (path,)).fetchall()}

    # --- documents (size-capped, short TTL, evicted first) ---------------
    def put_doc(self, key: str, content: Any, now: float | None = None) -> None:
        text = json.dumps(content, default=str)
        if len(text) > self.doc_max_bytes:
            return
        now = time.time() if now is None else now
        with self._lock:
            if self._stale():
                return
            self._db.execute("INSERT OR REPLACE INTO documents (key, content, size, fetched_at) VALUES (?, ?, ?, ?)",
                             (key, text, len(text), now))
            total = self._db.execute("SELECT COALESCE(SUM(size), 0) FROM documents").fetchone()[0]
            while total > self.doc_cap_bytes:
                row = self._db.execute("SELECT key, size FROM documents ORDER BY fetched_at LIMIT 1").fetchone()
                if not row:
                    break
                self._db.execute("DELETE FROM documents WHERE key = ?", (row[0],))
                total -= row[1]

    def get_doc(self, key: str) -> tuple[Any, float] | None:
        row = self._x("SELECT content, fetched_at FROM documents WHERE key = ?", (key,)).fetchone()
        return (json.loads(row[0]), row[1]) if row else None

    # --- schemas and key/value session state ------------------------------
    def put_schema(self, region: str, type_name: str, info: dict[str, Any], now: float | None = None) -> None:
        self._x("INSERT OR REPLACE INTO schemas (region, type_name, info, fetched_at) VALUES (?, ?, ?, ?)",
                (region, type_name, json.dumps(info, default=str), time.time() if now is None else now))

    def get_schema(self, region: str, type_name: str) -> tuple[dict[str, Any], float] | None:
        row = self._x("SELECT info, fetched_at FROM schemas WHERE region = ? AND type_name = ?",
                      (region, type_name)).fetchone()
        return (json.loads(row[0]), row[1]) if row else None

    def kv_get(self, key: str) -> Any:
        row = self._x("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def kv_items(self, prefix: str) -> dict[str, Any]:
        """Every key starting with `prefix`, with its value."""
        rows = self._x("SELECT key, value FROM kv WHERE key LIKE ?", (prefix.replace("%", "%%") + "%",)).fetchall()
        return {k: json.loads(v) for k, v in rows}

    def kv_set(self, key: str, value: Any) -> None:
        with self._lock:
            if self._stale():
                return
            self._x("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (key, json.dumps(value, default=str)))

    def kv_expired(self, prefix: str, field: str, before: float) -> list[str]:
        """The keys under `prefix` whose JSON value's numeric `field` is older
        than `before` (the values are not loaded: SQLite reads the field)."""
        rows = self._x(f"SELECT key FROM kv WHERE key LIKE ? AND json_extract(value, '$.{field}') < ?",
                       (prefix.replace("%", "%%") + "%", before)).fetchall()
        return [k for (k,) in rows]

    def kv_delete(self, keys: Iterable[str]) -> int:
        with self._lock:
            n = 0
            for key in keys:
                n += self._db.execute("DELETE FROM kv WHERE key = ?", (key,)).rowcount  # autocommit connection
            return n
