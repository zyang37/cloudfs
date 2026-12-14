"""Decide which directories to show from listings and Resource Explorer.

A regional ls can hide unindexed types. Direct service listings, walks
and globs check them. Fresh listings take precedence over the index.
A request budget cut leaves a directory visible as "not checked".
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from . import paths
from .guard import BudgetExceeded, GuardError
from .model import Entry, Kind, Listing, NodeError, Status
from .nodes import GLOBAL, Node

if TYPE_CHECKING:
    from .vfs import VFS


class _Unknown:
    """A fourth answer to "is this directory empty?": the Resource Explorer
    index has a reading for the region but does not index this type, and
    nothing was listed to find out. `ls` hides such a directory like an empty
    one (`ls -a` shows it as "not indexed"); walks and globs list it instead."""

    def __repr__(self) -> str:
        return "UNKNOWN"


UNKNOWN = _Unknown()
PRESENT = "present|"  # index kv key prefix + a directory's path: a create put a resource there (Ctx.changed)
SEEN = 3600.0     # seconds a directory seen with something in it is not hidden on the index's word
CREATED = 120.0   # seconds after a create during which a listing that does not show it yet is not believed


class Discovery:
    def __init__(self, vfs: "VFS"):
        self.vfs = vfs
        self.ctx = vfs.ctx

    @staticmethod
    def says_empty(lst: Listing) -> bool:
        """Whether a listing shows a directory with nothing in it: a complete,
        successful empty listing, or a type the region does not offer."""
        if not lst.scanned:
            return False
        if lst.status in (Status.NOT_FOUND, Status.UNAVAILABLE):
            return True
        return lst.status == Status.OK and lst.complete and not lst.entries

    EMPTY_PAGES = 5  # Cloud Control can answer with empty pages and a next token

    def empty_state(self, node: Node, mode: str = "visit", settle: bool = True):
        """True: known empty. False: it has something (or its listing failed).
        None: the request budget cut the check short, so nobody knows. With
        `settle` off, UNKNOWN: the index covers the region but not this type,
        and nothing was listed to find out."""
        if node.static and self._rounds(mode):
            return self._decide([self._plan(node)], mode, settle)[0]
        return self._state(node, mode, settle)

    def empty_many(self, nodes: list[Node], mode: str = "visit", settle: bool = True) -> list:
        """`[empty_state(n) for n in nodes]`, deciding them side by side."""
        if not self._rounds(mode):
            return [self._state(n, mode, settle) for n in nodes]
        return self._decide([self._plan(n) for n in nodes], mode, settle)

    def static_listings(self, nodes: list[Node], mode: str = "visit", prune: bool = True,
                        settle: bool = False) -> list[Listing]:
        """Listings of static directories (regions, services). With `prune`,
        a child that is empty becomes a hidden entry (`ls` leaves it out,
        `ls -a` shows it as "empty"), decided for all `nodes` together from
        the Resource Explorer index where it answers and from cached
        listings; a child the index does not cover is hidden too, as "not
        indexed", unless `settle` lists it to find out. A child whose check
        the budget cut short stays visible and is noted in
        ctx.unchecked. Children that are always there (files, directories not
        absent when empty) are never touched."""
        entries = [n.static_entries(self.ctx) for n in nodes]
        if prune and len(nodes) > 1:
            self.prime([n.path for n in nodes], mode)
        if prune:
            pairs = [(n, e) for n, es in zip(nodes, entries) for e in es]
            if self._rounds(mode):
                states = iter(self._decide([self._absent_plan(n, e) for n, e in pairs], mode, settle))
            else:  # one at a time, in order, as consumed
                states = (self._absent_state(n, e, mode, settle) for n, e in pairs)
            for n, e in pairs:
                state = next(states)
                if state is None:
                    self.ctx.note_unchecked(paths.child(n.path, e.name))
                    e.note = "not checked"  # shown, with why there is no count
                elif state is True:
                    e.hidden, e.count = True, 0
                    e.note = "empty (index)" if mode != "refresh" and self._decided_by_index(n, e) else "empty"
                elif state is UNKNOWN:
                    e.hidden, e.note = True, "not indexed"
                elif e.kind == Kind.DIR and e.count is None:
                    e.count = self._visible_children(n, e)  # for ls -l: how many types a service shows
                    if e.count is None and e.note is None and self._static_child(n, e):
                        e.note = "not counted"  # a service whose types only a request could count
        return [Listing(n.path, es, scanned=True, complete=True, static=True) for n, es in zip(nodes, entries)]

    def prime(self, logicals: list[str], mode: str = "visit") -> None:
        """Before several regions' or services' directories are checked one
        after another, fetch the Resource Explorer readings of the regions
        they are in (Explorer.prime: one region without an index must not
        spend the budget the others' readings need). Only for two or more
        regions, and only real ones: a type directory or a single region
        gains nothing, and a mistyped region is not read."""
        ex = self.ctx.explorer
        if ex is None or mode in ("cached", "refresh"):
            return
        wanted: list[str] = []
        for logical in logicals:
            segs = paths.split(logical)
            if not segs or len(segs) > 2:
                continue
            if len(segs) == 2:
                service = self.ctx.services_by_name.get(segs[1])
                if service is None or service.flat:  # a flat service's directory is its type's listing
                    continue
            if segs[0] not in wanted:
                wanted.append(segs[0])
        if len(wanted) < 2:
            return
        try:
            real = set(self.ctx.regions()) | {GLOBAL}
        except (NodeError, GuardError):
            return
        regions = [r for r in wanted if r in real]
        if len(regions) > 1:
            ex.prime(regions)

    def _static_child(self, parent: Node, e: Entry) -> bool:
        """Whether `e` is a static directory of `parent` (a service, not a
        flat service's or a type's listing)."""
        try:
            return parent.child(self.ctx, paths.unescape(e.name), "dir").static
        except (NodeError, GuardError):
            return False

    def _decided_by_index(self, parent: Node, e: Entry) -> bool:
        """Whether an entry just found empty owes that to the Resource
        Explorer index: some leaf of its emptiness plan has no fresh listing,
        so only the index can have answered for it (`ls -l -a` then says
        `empty (index)`, so nobody takes a minutes-old reading for a listing)."""
        if self.ctx.explorer is None:
            return False
        return any(self._indexed_state(leaf, "cached") is True
                   for leaf in self._absent_plan(parent, e) if leaf is not False)

    def _visible_children(self, parent: Node, e: Entry) -> int | None:
        """How many entries `ls` would show in a static child directory (a
        service: its types with something in them), when the index and cached
        listings answer for every one of them without a request; None when
        they do not (then `ls -l` says nothing rather than guess)."""
        try:
            child = parent.child(self.ctx, paths.unescape(e.name), "dir")
        except (NodeError, GuardError):
            return None
        if not child.static:
            return None
        n = 0
        for sub in child.static_entries(self.ctx):
            if sub.kind not in (Kind.DIR, Kind.RESOURCE):
                n += 1  # a file: always there
                continue
            try:
                leaf = child.child(self.ctx, paths.unescape(sub.name), "dir")
            except (NodeError, GuardError):
                return None
            if not leaf.absent_when_empty:
                n += 1
            elif self.ctx.index.get_scan(leaf.path) is not None:
                n += 0 if self.says_empty(self.vfs.listing(leaf, "cached")) else 1
            else:
                state = self._indexed_state(leaf, "cached")
                if state is None and not self._unindexed(leaf, "cached"):
                    return None  # only a request could say
                n += 1 if state is False else 0  # empty, or hidden as not indexed: not shown
        return n

    def _rounds(self, mode: str) -> bool:
        """Whether emptiness is decided in parallel rounds (below) rather than
        child by child: not with one worker or inside a pool worker, and not
        in "cached" mode (index only, no requests)."""
        return mode != "cached" and self.ctx.concurrent()

    # One at a time: a static directory's children in order, stopping at the
    # first one that is not known to be absent.
    def _state(self, node: Node, mode: str, settle: bool = True):
        if not node.static:
            return self._leaf_state(node, mode, settle)
        unknown = False
        for e in node.presence_entries(self.ctx):
            state = self._absent_state(node, e, mode, settle)
            if state is UNKNOWN:
                unknown = True
            elif state is not True:
                return state
        return UNKNOWN if unknown else True

    def _absent_state(self, parent: Node, e: Entry, mode: str, settle: bool = True):
        if e.kind not in (Kind.DIR, Kind.RESOURCE):
            return False
        try:
            child = parent.child(self.ctx, paths.unescape(e.name), "dir")
        except (NodeError, GuardError):
            return False
        if not child.absent_when_empty:
            return False
        return self._state(child, mode, settle)

    # A plan lists, in the order one-at-a-time checking would take them, the
    # leaf directories (a resource type, metrics/) that must all come out
    # empty for a directory to be absent; False stands for a child that is
    # always there. It is built structurally, without requests.
    def _plan(self, node: Node) -> list:
        if not node.static:
            return [node]
        out: list = []
        for e in node.presence_entries(self.ctx):
            out += self._absent_plan(node, e)
            if out and out[-1] is False:
                break  # nothing after it is looked at
        return out

    def _absent_plan(self, parent: Node, e: Entry) -> list:
        if e.kind not in (Kind.DIR, Kind.RESOURCE):
            return [False]
        try:
            child = parent.child(self.ctx, paths.unescape(e.name), "dir")
        except (NodeError, GuardError):
            return [False]
        if not child.absent_when_empty:
            return [False]
        return self._plan(child)

    def _decide(self, plans: list[list], mode: str, settle: bool = True) -> list:
        """Walk every plan in rounds: each round lists, side by side, the next
        undecided leaf of every plan; a plan stops at its first leaf that is
        not empty (or could not be checked), as checking one child at a time
        does. So the leaves listed are exactly the ones one-at-a-time checking
        lists (in another order), and a command fits its budget whenever it
        would one at a time. A leaf the index does not cover (UNKNOWN, with
        `settle` off) is passed over like an empty one, and a plan with only
        empty and unknown leaves comes out UNKNOWN."""
        pos = [0] * len(plans)
        verdict: list = [None] * len(plans)
        done = [False] * len(plans)
        unknown = [False] * len(plans)
        known: dict[str, Any] = {}
        while True:
            todo: dict[str, Node] = {}
            for i, plan in enumerate(plans):
                while not done[i]:
                    if pos[i] == len(plan):  # every leaf empty (or unanswered): absent
                        verdict[i], done[i] = (UNKNOWN if unknown[i] else True), True
                    elif plan[pos[i]] is False:
                        verdict[i], done[i] = False, True
                    elif plan[pos[i]].path in known:
                        state = known[plan[pos[i]].path]
                        if state is True or state is UNKNOWN:
                            unknown[i] = unknown[i] or state is UNKNOWN
                            pos[i] += 1
                        else:
                            verdict[i], done[i] = state, True
                    else:
                        todo.setdefault(plan[pos[i]].path, plan[pos[i]])
                        break
            if not todo:
                return verdict
            found = self.ctx.map(lambda n: self._leaf_state(n, mode, settle), list(todo.values()))
            known.update(zip(todo, found))

    def _leaf_state(self, node: Node, mode: str, settle: bool = True):
        """One leaf's emptiness. A check the request budget cut short (even
        where the node carried on with what it had, like s3's directory
        buckets) is None, and its partial page is dropped so the next command
        checks it again. The Resource Explorer index answers first where it
        can (`_indexed_state`): then no listing is made. Where the index has a
        reading for the region but does not index the type, the answer is
        UNKNOWN unless `settle`: then (and where there is no index) the type
        is listed to find out."""
        w = self.ctx.guard.watch()
        child_mode = mode if mode in ("cached", "refresh") else "visit"
        known = self._indexed_state(node, mode)
        if known is not None:
            return known
        if w.cut:
            return None  # the budget cut the index read short: nobody knows
        if (not settle and self.ctx.explorer is not None and not self._fresh_scan(node)
                and not self.seen_present(node) and self._unindexed(node, mode)):
            return UNKNOWN
        lst = self.vfs.listing(node, child_mode)
        n = 1
        while (child_mode != "cached" and lst.status == Status.OK and not lst.entries and not lst.complete
               and n < self.EMPTY_PAGES):
            lst = self.vfs.listing(node, "next")
            n += 1
        if w.cut:
            self.ctx.index.invalidate(node.path)
            return None
        if self._created(node, CREATED):
            return False  # just created here: a listing can trail the create by half a minute
        return self.says_empty(lst)

    def _fresh_scan(self, node: Node) -> bool:
        return self.ctx.reader.fresh_scan(node.path) is not None

    def seen_present(self, node: Node) -> bool:
        """Whether this directory was seen to hold something within the hour
        (SEEN): a listing of it showed entries, or a create put a resource
        there (Ctx.changed). The Resource Explorer index lags the cloud by
        minutes and sometimes much longer (`listed 3; the index counted 0`),
        so its "none" does not hide such a directory: its own listing decides."""
        rec = self.ctx.index.get_scan(node.path)
        if rec is not None and rec.status == Status.OK and rec.count > 0 and self.ctx.now() - rec.scanned_at < SEEN:
            return True
        return self._created(node, SEEN)

    def _created(self, node: Node, within: float) -> bool:
        note = self.ctx.index.kv_get(PRESENT + node.path)
        return isinstance(note, dict) and self.ctx.now() - float(note.get("at") or 0) < within

    def _indexed_state(self, node: Node, mode: str) -> bool | None:
        """What the Resource Explorer index says about `node` being empty,
        when the session has one and this check may use it: not for
        `refresh`, and never over a fresh listing of the directory itself,
        which answers without a request anyway. In "cached" mode (the view)
        it reads only what was already fetched. A read the budget refused is
        None, and the refusal counts (Guard.refusals), as a listing's would."""
        ex = self.ctx.explorer
        if ex is None or mode == "refresh" or self._fresh_scan(node):
            return None
        try:
            state = ex.state(node, fetch=mode != "cached")
        except BudgetExceeded:
            return None
        if state is True and self.seen_present(node):
            return None  # the index says none and this session saw otherwise: the directory's own listing decides
        return state

    def _unindexed(self, node: Node, mode: str) -> bool:
        """Whether the Resource Explorer index has a reading for `node`'s
        region but does not index its type (explorer.Explorer.unindexed)."""
        ex = self.ctx.explorer
        if ex is None or mode == "refresh":
            return False
        try:
            return ex.unindexed(node, fetch=mode != "cached")
        except BudgetExceeded:
            return False

    def cost(self, node: Node, prune: bool = True) -> int:
        """At most how many requests listing the static directory `node` would
        take now: with `prune`, every leaf of its emptiness checks that is not
        cached (the checks stop at the first child with something in it); a
        leaf the Resource Explorer index already answers costs nothing."""
        if not prune:
            return 0
        leaves = [leaf for e in node.static_entries(self.ctx) for leaf in self._absent_plan(node, e)
                  if leaf is not False]
        return sum(0 if self._indexed_state(leaf, "cached") is not None else self.vfs.listing_cost(leaf)
                   for leaf in leaves)
