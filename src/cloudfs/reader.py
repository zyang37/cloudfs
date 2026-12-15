"""The shared read/update engine behind VFS commands, traversal and prefetch.

Reads remain lazy and path-driven. This engine owns listing pagination,
freshness, resource/document caching, invalidation and scan error policy.
A listing expires with its oldest loaded page. Explicit next follows an
available continuation token even after expiry, preserving progress while
older pages remain marked stale; normal visits and refresh revalidate. An
appended page is stored only if the listing still ends at the token it was
read with; when another writer moved the listing on, the page is dropped and
loading continues from the listing's current token (bounded). Nodes
and service adapters perform guarded AWS reads and return observations; Index
commits pages and their accompanying records atomically. Specialized
schema and S3-resolution caches stay with their existing readers.

`is_fresh` is the one freshness rule for cached listings (the TTL, and a
derived listing's valid_since); providers, link collections and look-ahead ask
`fresh_scan`/`fresh_resource` rather than comparing timestamps themselves, and
a read another read depends on goes through `ensure`. S3's
bucket-resolution facts keep their own TTLs.

Foreground refresh failures retain the last successful listing. Speculative
reads use the same scan/update mechanism but propagate budget/cancellation
refusals and never commit a page whose read was cut short. `refresh` is the
speculative re-read of a listing that is still fresh, for the keep-fresh
loop: the listing is replaced whole or not at all, since what it replaces is
good. Every write inherits the caller's index epoch, so clear cannot be
undone by work still in flight.
A foreground property read waits for a matching resource prefetch to publish
its observation, then applies the usual freshness and error rules.
An optional demand observer sees listing, resource and file requests before
cache lookup; the background scheduler uses foreground reads to update activity.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar

from .errors import as_node_error
from .guard import Budget, BudgetExceeded, Cancelled, GuardError, OperationNotAllowed, Watch
from .index import ScanRecord
from .model import IsADirectory, Kind, Listing, NodeError, NotFound, Page, ResourceRead, ResourceRecord, Status
from .nodes import FileNode, Node, ResourceNode

if TYPE_CHECKING:
    from .vfs import Ctx

T = TypeVar("T")


@dataclass(frozen=True)
class ScanResult:
    error: tuple[Status, str] | None = None
    stored_at: float | None = None  # successful scan only; used by the prefetch scheduler
    moved: bool = False  # an append was dropped: another writer had moved the listing on


class ReadEngine:
    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        self._flight_lock = threading.Lock()
        self._flights: dict[tuple[int, str], threading.Event] = {}
        self.on_demand: Callable[[str, str], None] | None = None

        self.on_observation: Callable[[str, str, float], None] | None = None

    def _observed(self, kind: str, path: str, timestamp: float) -> None:

        if self.on_observation is not None and self.ctx.guard.phase == "command":
            self.on_observation(kind, path, timestamp)

    def demand(self, kind: str, path: str) -> None:

        if self.on_demand is not None:
            self.on_demand(kind, path)

    def listing(self, node: Node, mode: str = "visit", pages: int = 1) -> Listing:
        """Ensure the requested dynamic listing is available, then read state.

        cached never scans, including when more than one page was requested.
        next appends up to pages more pages using an available saved token,
        even if older pages are stale. visit loads up to pages in total and
        revalidates expired observations.
        Static directories are listed by discovery.py, not here.
        """
        if mode != "cached":
            self.demand("scan", node.path)

        rec = self.ctx.index.get_scan(node.path)
        fresh = self.is_fresh(rec, node)
        error: tuple[Status, str] | None = None
        if fresh and mode == "visit":
            self.ctx.used_cache(rec.scanned_at)
        loaded = attempts = 0  # pages this call stored; requests it made
        if mode == "next" and rec is not None and rec.status == Status.OK and rec.next_token:
            r = self.scan(node, rec.next_token, first=False)
            error, attempts, loaded = r.error, 1, 0 if r.moved else 1
        elif mode == "refresh" or (mode in ("visit", "next") and not fresh):
            if mode == "refresh":
                self.invalidate(node, keep_listing=True)
            error = self.scan(node, None, first=True).error
            loaded = attempts = 1
        # A dropped append (another writer moved the listing on) is retried
        # from the listing's current token; the bound stops two writers that
        # keep restarting the same scan from looping.
        while mode != "cached" and error is None and pages > 1 and attempts < 2 * pages:
            rec = self.ctx.index.get_scan(node.path)
            if rec is None or rec.status != Status.OK or not rec.next_token:
                break
            if (loaded >= pages) if mode == "next" else (rec.pages >= pages):
                break
            r = self.scan(node, rec.next_token, first=False)
            error, attempts, loaded = r.error, attempts + 1, loaded + (0 if r.moved else 1)
        listing = self.cached_listing(node.path, error)

        if listing.scanned_at is not None and listing.status == Status.OK:
            self._observed("scan", node.path, listing.scanned_at)

        return listing

    # --- the one freshness rule ------------------------------------------------
    def is_fresh(self, rec: ScanRecord | None, node: Node | None = None) -> bool:
        """Whether a cached scan still answers: within the TTL and, given its
        node, no older than the record a derived listing comes from."""
        if rec is None or not self.ctx.fresh(rec.scanned_at):
            return False
        since = node.valid_since(self.ctx) if node is not None else None
        return since is None or rec.scanned_at >= since

    def fresh_scan(self, path: str, node: Node | None = None) -> ScanRecord | None:
        """The cached scan of `path` while it is fresh (is_fresh), else None."""
        rec = self.ctx.index.get_scan(path)
        return rec if self.is_fresh(rec, node) else None

    def fresh_resource(self, path: str) -> ResourceRecord | None:
        """The cached resource record at `path` while within the TTL, else None
        (whatever its status: a fresh not-found is an answer too)."""
        rec = self.ctx.index.get_resource(path)
        return rec if rec is not None and self.ctx.fresh(rec.fetched_at) else None

    def ensure(self, node: Node) -> ScanRecord:
        """A listing another read depends on (a metric namespace needs the
        region's metrics/ page): the cached scan while fresh, else its first
        page read now. Unlike listing(), errors propagate to the dependent read."""
        rec = self.fresh_scan(node.path, node) or self.load(node, None, first=True)
        assert rec is not None  # a first page is never dropped
        return rec

    def load(self, node: Node, token: str | None, *, first: bool, speculative: bool = False) -> ScanRecord | None:
        """Read and commit a page, propagating errors for dependent reads
        such as metric namespace resolution. scan adds command error policy.
        An append (first=False) continues from `token`; None when another
        writer moved the listing on and the page was dropped."""
        w = self.ctx.guard.watch()
        page = node.scan(self.ctx, token)
        if speculative and w.cut:
            raise self._cut()
        return self.ctx.index.put_page(node.path, page, first=first, after=None if first else token)

    def scan(self, node: Node, token: str | None, *, first: bool, speculative: bool = False) -> ScanResult:
        """Read and commit one page; foreground and prefetch share this path."""
        w = self.ctx.guard.watch()
        try:
            rec = self.load(node, token, first=first, speculative=speculative)
        except (Cancelled, OperationNotAllowed):
            raise
        except Exception as exc:  # noqa: BLE001 - adapters can let botocore errors through
            if speculative:
                if isinstance(exc, GuardError):
                    raise
                if w.cut:
                    raise self._cut() from exc
            exc = as_node_error(exc)
            status = exc.status if isinstance(exc, NodeError) else Status.ERROR
            if status == Status.ERROR:
                return ScanResult(error=(status, str(exc)))
            self.ctx.index.put_page(node.path, Page([], status=status, error=str(exc)), first=True)
            return ScanResult()
        if rec is None:
            return ScanResult(moved=True)
        return ScanResult(stored_at=rec.scanned_at)

    def cached_listing(self, path: str, error: tuple[Status, str] | None = None) -> Listing:
        rec, entries = self.ctx.index.get_listing(path)
        if rec is None:
            lst = Listing(path, [], scanned=False, complete=False)
        else:
            lst = Listing(path, entries, scanned=True, complete=rec.complete, status=rec.status,
                          error=rec.error, scanned_at=rec.scanned_at, stale=not self.ctx.fresh(rec.scanned_at),
                          pages=rec.pages, note=rec.note)
        if error is not None:
            if lst.scanned and lst.status == Status.OK:
                lst.error = error[1]
                lst.stale = True
            else:
                lst.status, lst.error = error
        return lst

    def _flight_key(self, path: str) -> tuple[int, str]:
        index = self.ctx.index
        pinned = index.pinned()
        return (index.epoch if pinned is None else pinned, path)

    def _detach(self, path: str, tree: bool = False) -> None:
        # Under _flight_lock: an older fetch must neither satisfy a refresh nor
        # overwrite the refreshed value when its AWS request eventually returns.
        for key in list(self._flights):
            if key[1] == path or (tree and key[1].startswith(path + "/")):
                self._flights.pop(key).set()

    def invalidate_tree(self, path: str) -> None:
        with self._flight_lock:
            self.ctx.index.invalidate_tree(path)
            self._detach(path, tree=True)

    def invalidate(self, node: Node, *, keep_listing: bool = False) -> None:
        with self._flight_lock:
            for path in (node.path, *node.depends):
                self.ctx.index.invalidate(path, keep_listing=keep_listing and path == node.path)
                self._detach(path)

    def resource_props(self, node: ResourceNode) -> dict[str, Any]:
        """Current properties, from the cached record while fresh, else one read
        (a fresh not-found record answers NotFound without a request)."""
        self.demand("props", node.path)
        if self.ctx.guard.phase == "command" and self.ctx.ttl > 0:
            self.wait_for_prefetch(node.path)

        return self._resource_props(node)

    def wait_for_prefetch(self, path: str) -> None:
        """Let a pending property fetch publish its observation before the foreground cache lookup."""
        with self._flight_lock:
            flight = self._flights.get(self._flight_key(path))
        if flight is not None:
            flight.wait()

    def _resource_props(self, node: ResourceNode, flight: threading.Event | None = None) -> dict[str, Any]:
        rec = self.fresh_resource(node.path)
        if rec is not None:
            if rec.status == Status.OK and rec.properties is not None:
                self.ctx.used_cache(rec.fetched_at)
                self._observed("props", node.path, rec.fetched_at)
                return rec.properties
            if rec.status == Status.NOT_FOUND:
                raise NotFound(rec.error or f"not found: {node.path}")
        watch = self.ctx.guard.watch() if flight is not None else None
        identifier = node.identifier(self.ctx)
        try:
            props, records = self._read_resource(node, identifier)
        except NotFound as exc:
            if watch is not None and watch.cut:
                raise self._cut() from exc
            missing = ResourceRecord(node.path, node.rdef.type_name, identifier, node.region, None,
                                     None, self.ctx.now(), Status.NOT_FOUND, str(exc))
            self._store_resources([missing], flight)
            raise
        if watch is not None and watch.cut:
            raise self._cut()
        self._store_resources(records, flight)
        self._observed("props", node.path, records[-1].fetched_at)
        return props

    def _read_resource(self, node: ResourceNode, identifier: str) -> tuple[dict[str, Any], list[ResourceRecord]]:
        """One read of a resource, not stored yet: its properties, and the
        records to store (what the read observed along the way, then its own)."""
        result = node.fetch(self.ctx, identifier)
        props = result.properties if isinstance(result, ResourceRead) else result
        related = result.resources if isinstance(result, ResourceRead) else []
        arn = props.get("Arn") if isinstance(props.get("Arn"), str) else None
        if arn is None and node.rdef.arn_of is not None:
            arn = node.rdef.arn_of(self.ctx, node.region, node.display_name, props)
        rec = ResourceRecord(node.path, node.rdef.type_name, identifier, node.region, arn, props,
                             self.ctx.now(), Status.OK, None)
        return props, [*related, rec]

    def _store_resources(self, records: list[ResourceRecord], flight: threading.Event | None) -> None:
        if flight is None:
            self.ctx.index.put_resources(records)
        else:
            with self._flight_lock:
                if not flight.is_set():
                    self.ctx.index.put_resources(records)

    def read(self, node: Node, opts: dict[str, Any] | None = None, refresh: bool = False) -> Any:
        # Resource-backed files consume the same properties that prefetch stores.
        self.demand("props" if node.depends else "doc", node.depends[0] if node.depends else node.path)
        opts = dict(opts or {})
        if node.kind in (Kind.DIR, Kind.RESOURCE):
            raise IsADirectory(f"is a directory: {node.path}")
        cacheable = isinstance(node, FileNode) and node.cacheable and not opts
        if refresh:
            self.invalidate(node)
        if cacheable:
            hit = self.ctx.index.get_doc(node.path)
            if hit is not None and self.ctx.fresh(hit[1], self.ctx.doc_ttl):
                self.ctx.used_cache(hit[1])
                self._observed("doc", node.path, hit[1])
                return hit[0]
        try:
            doc = node.read(self.ctx, opts)
        except GuardError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise as_node_error(exc) from exc
        if cacheable and not node.depends:
            fetched_at = self.ctx.now()
            self.ctx.index.put_doc(node.path, doc, now=fetched_at)
            self._observed("doc", node.path, fetched_at)
        return doc

    def listing_cost(self, node: Node, pages: int = 1) -> int:
        rec = self.fresh_scan(node.path, node)  # the same rule as listing(): a derived listing's valid_since too
        if rec is not None:
            more = rec.status == Status.OK and rec.next_token and rec.pages < pages
            return (pages - rec.pages) * node.scan_cost(self.ctx) if more else 0
        return pages * node.scan_cost(self.ctx)

    def read_cost(self, node: Node) -> int:
        if not isinstance(node, FileNode):
            return 1
        if node.depends:
            rec = self.fresh_resource(node.depends[0])
            return 0 if rec is not None and rec.status == Status.OK else 1
        if node.cacheable:
            hit = self.ctx.index.get_doc(node.path)
            return 0 if hit is not None and self.ctx.fresh(hit[1], self.ctx.doc_ttl) else 1
        return 1

    def prefetch(self, node: Node, kind: str) -> float | None:
        """Store a successful observation before waking a waiting command."""
        key = self._flight_key(node.path)
        flight = None
        if kind == "props":
            with self._flight_lock:
                if key in self._flights:
                    return None
                flight = self._flights[key] = threading.Event()
        try:
            return self._prefetch_observation(node, kind, flight)
        finally:
            if flight is not None:
                with self._flight_lock:
                    if self._flights.get(key) is flight:
                        del self._flights[key]
                    flight.set()

    def _prefetch_observation(self, node: Node, kind: str, flight: threading.Event | None) -> float | None:
        if kind == "scan":
            return self.scan(node, None, first=True, speculative=True).stored_at
        if kind == "props":
            assert isinstance(node, ResourceNode) and flight is not None
            self.demand("props", node.path)
            if not self._attempt(lambda: self._resource_props(node, flight)):
                return None
            rec = self.ctx.index.get_resource(node.path)
            return rec.fetched_at if rec is not None and rec.status == Status.OK and not flight.is_set() else None
        if kind == "doc":
            if not self._attempt(lambda: self.read(node)):
                return None
            hit = self.ctx.index.get_doc(node.path)
            return hit[1] if hit is not None else None
        raise ValueError(f"unknown task kind {kind!r}")

    def refresh(self, node: Node) -> float | None:
        """Re-read what the directory `node` shows while it is still fresh
        (the keep-fresh loop, prefetch.Lookahead): the record its listing is
        made from (Node.listed_from), then the listing, as many pages as
        were cached.

        What is cached is good, so the re-read never leaves it worse off. The
        record is stored first, since the listing is made from it. The pages
        are all read before any is stored, and replace the listing at once
        (Index.put_listing) or not at all: an error, a page missing, a
        directory now gone, refused or unreachable stores nothing, and what
        is cached runs out as it would have (the next command finds out and
        says so). Nor is anything stored once a command has arrived
        (`_wanted`). The new listing's time, or None."""
        w = self.ctx.guard.watch()
        owner = node.listed_from()
        had = self.ctx.index.get_scan(node.path)
        want = had.pages if had is not None and had.status == Status.OK else 1
        pages: list[Page] = []
        try:
            if owner is not None:
                _, records = self._read_resource(owner, owner.identifier(self.ctx))
                self._wanted(w)
                self.ctx.index.put_resources(records)
            began = self.ctx.now()  # the listing is as old as its first page, and no older than its record
            token = None
            while len(pages) < want:
                page = node.scan(self.ctx, token)
                if page.status != Status.OK:
                    return None
                pages.append(page)
                token = page.next_token
                if not token:
                    break
        except GuardError:
            raise
        except Exception:  # noqa: BLE001 - an unsuccessful re-read is not fatal: nothing changes
            if w.cut:
                raise self._cut() from None
            return None
        self._wanted(w)
        return self.ctx.index.put_listing(node.path, pages, now=began).scanned_at

    def _wanted(self, w: Watch) -> None:
        """Before a re-read is stored: none of it was refused (a node may
        have carried on without the refused part), and no command has
        arrived since it began (it would replace what that command read or
        changed with something older)."""
        if w.cut:
            raise self._cut()
        if self.ctx.guard.budget is not None:
            self.ctx.guard.budget.check_cancelled()

    def _attempt(self, fn: Callable[[], T]) -> bool:
        w = self.ctx.guard.watch()
        try:
            fn()
        except GuardError:
            raise
        except Exception as exc:  # noqa: BLE001 - an unsuccessful speculative read is not fatal
            if w.cut:
                raise self._cut() from exc
            return False
        if w.cut:
            raise self._cut()
        return True

    def _cut(self) -> BudgetExceeded:
        return BudgetExceeded(self.ctx.guard.budget or Budget(0, label="look-ahead"))
