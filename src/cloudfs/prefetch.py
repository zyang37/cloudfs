"""Child-directory read-ahead for exec and shared helpers for the background scheduler."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

from . import paths
from .guard import Budget, GuardError
from .model import Kind, Listing, NodeError, Status
from .nodes import Node

if TYPE_CHECKING:
    from .vfs import VFS, Ctx


@dataclass(frozen=True)
class Signal:
    node: Node
    listing: Listing


def scannable(node: Node) -> bool:
    """Whether a first-page scan of `node` is look-ahead work: not static,
    and marked `lookahead` by its node (a whole-region metrics page is not)."""
    return not node.static and node.lookahead and node.kind in (Kind.DIR, Kind.RESOURCE)


def refreshable(node: Node) -> bool:
    """Whether the keep-fresh loop may re-read `node`'s listing: a resource's
    directory, a listing made from a resource's record (a collection of its
    links), or a directory look-ahead may scan. Not a static directory (it
    has no listing of its own), nor what is left to commands: a
    whole-region metrics page, a collection that takes lookups of its own
    (`walk_skip`)."""
    if node.kind == Kind.RESOURCE or node.listed_from() is not None:
        return not node.walk_skip
    return scannable(node)


def child_directories(ctx: Ctx, node: Node, listing: Listing) -> Iterator[Node]:
    """The child directories of `listing` worth a first-page scan: not yet
    counted, not freshly scanned, not static, marked `lookahead` by their
    node (a whole-region metrics page is not look-ahead work), and not known
    empty from the Resource Explorer index (nothing to cache there)."""
    explorer = getattr(ctx, "explorer", None)
    for e in listing.entries:
        if e.kind != Kind.DIR or e.count is not None or e.hidden:  # hidden: empty or not indexed
            continue
        path = paths.child(node.path, e.name)
        if ctx.reader.fresh_scan(path) is not None:
            continue
        try:
            child = node.child(ctx, paths.unescape(e.name), "dir")
        except (NodeError, GuardError):
            continue
        if not scannable(child):
            continue
        if explorer is not None and explorer.state(child, fetch=False) is True:
            continue
        yield child


def cached_listing(ctx: Ctx, node: Node) -> Listing | None:
    """What `node` holds, without a request: a static directory's fixed
    children (unpruned), else the pages the index has when its scan
    succeeded; None when it was never scanned (or failed)."""
    if node.static:
        try:
            return Listing(node.path, node.static_entries(ctx), scanned=True, complete=True, static=True)
        except (NodeError, GuardError):
            return None
    rec, entries = ctx.index.get_listing(node.path)
    if rec is None or rec.status != Status.OK:
        return None
    return Listing(node.path, entries, scanned=True, complete=rec.complete, status=rec.status,
                   scanned_at=rec.scanned_at)


class Lookahead:
    """Read the first page of each child directory, within the per-visit budget."""

    def __init__(self, vfs: VFS, calls: int = 5):
        self.vfs = vfs
        self.calls = calls
        self._cancel: threading.Event | None = None

    def start(self, signal: Signal) -> None:
        if self.calls <= 0 or signal.listing.status != Status.OK:
            return
        cancel = threading.Event()
        self._cancel = cancel
        ctx = self.vfs.ctx
        budget = Budget(self.calls, label="look-ahead", cancel=cancel, command=ctx.guard.command_no)
        try:
            with ctx.scope(budget, "lookahead", ctx.index.epoch):
                self._run(signal)
        except Exception:  # noqa: BLE001 - speculative reads are best effort
            pass
        finally:
            self._cancel = None

    def cancel(self) -> None:
        cancel = self._cancel
        if cancel is not None:
            cancel.set()

    def _run(self, signal: Signal) -> None:
        ctx = self.vfs.ctx
        budget = ctx.guard.budget
        children = child_directories(ctx, signal.node, signal.listing)
        pending = None

        def scan(node):
            self.vfs.reader.prefetch(node, "scan")

        while budget is None or budget.remaining > 0:
            wave = []
            cost = 0
            while len(wave) < ctx.parallel:
                child = pending if pending is not None else next(children, None)
                pending = None
                if child is None:
                    break
                estimate = child.scan_cost(ctx)
                if wave and budget is not None and cost + estimate > budget.remaining:
                    pending = child
                    break
                wave.append(child)
                cost += estimate
            if not wave:
                return
            try:
                ctx.map(scan, wave)
            except GuardError:
                return
