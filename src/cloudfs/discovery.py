"""Hide empty directories using cached or live listings within the command budget."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from . import paths
from .guard import GuardError
from .model import Entry, Kind, Listing, NodeError, Status
from .nodes import Node

if TYPE_CHECKING:
    from .vfs import VFS


PRESENT = "present|"  # index kv key prefix + a directory's path: a create put a resource there (Ctx.changed)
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

    def empty_state(self, node: Node, mode: str = "visit"):
        """True: known empty. False: it has something (or its listing failed).
        None: the request budget cut the check short."""
        if node.static and self._rounds(mode):
            return self._decide([self._plan(node)], mode)[0]
        return self._state(node, mode)

    def empty_many(self, nodes: list[Node], mode: str = "visit") -> list:
        """`[empty_state(n) for n in nodes]`, deciding them side by side."""
        if not self._rounds(mode):
            return [self._state(n, mode) for n in nodes]
        return self._decide([self._plan(n) for n in nodes], mode)

    def static_listings(self, nodes: list[Node], mode: str = "visit", prune: bool = True) -> list[Listing]:
        """List static directories, hiding children confirmed empty."""
        entries = [n.static_entries(self.ctx) for n in nodes]
        if prune:
            pairs = [(n, e) for n, es in zip(nodes, entries) for e in es]
            if self._rounds(mode):
                states = iter(self._decide([self._absent_plan(n, e) for n, e in pairs], mode))
            else:  # one at a time, in order, as consumed
                states = (self._absent_state(n, e, mode) for n, e in pairs)
            for n, e in pairs:
                state = next(states)
                if state is None:
                    self.ctx.note_unchecked(paths.child(n.path, e.name))
                    e.note = "not checked"  # shown, with why there is no count
                elif state is True:
                    e.hidden, e.count = True, 0
                    e.note = "empty"
                elif e.kind == Kind.DIR and e.count is None:
                    e.count = self._visible_children(n, e)  # for ls -l: how many types a service shows
                    if e.count is None and e.note is None and self._static_child(n, e):
                        e.note = "not counted"  # a service whose types only a request could count
        return [Listing(n.path, es, scanned=True, complete=True, static=True) for n, es in zip(nodes, entries)]

    def _static_child(self, parent: Node, e: Entry) -> bool:
        """Whether `e` is a static directory of `parent` (a service, not a
        flat service's or a type's listing)."""
        try:
            return parent.child(self.ctx, paths.unescape(e.name), "dir").static
        except (NodeError, GuardError):
            return False

    def _visible_children(self, parent: Node, e: Entry) -> int | None:
        """How many entries `ls` would show in a static child directory (a
        service: its types with something in them), when cached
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
                return None
        return n

    def _rounds(self, mode: str) -> bool:
        """Whether emptiness is decided in parallel rounds (below) rather than
        child by child: not with one worker or inside a pool worker, and not
        in "cached" mode (index only, no requests)."""
        return mode != "cached" and self.ctx.concurrent()

    # One at a time: a static directory's children in order, stopping at the
    # first one that is not known to be absent.
    def _state(self, node: Node, mode: str):
        if not node.static:
            return self._leaf_state(node, mode)
        for e in node.presence_entries(self.ctx):
            state = self._absent_state(node, e, mode)
            if state is not True:
                return state
        return True

    def _absent_state(self, parent: Node, e: Entry, mode: str):
        if e.kind not in (Kind.DIR, Kind.RESOURCE):
            return False
        try:
            child = parent.child(self.ctx, paths.unescape(e.name), "dir")
        except (NodeError, GuardError):
            return False
        if not child.absent_when_empty:
            return False
        return self._state(child, mode)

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

    def _decide(self, plans: list[list], mode: str) -> list:
        """Walk every plan in rounds: each round lists, side by side, the next
        undecided leaf of every plan; a plan stops at its first leaf that is
        not empty (or could not be checked), as checking one child at a time
        does. So the leaves listed are exactly the ones one-at-a-time checking
        lists (in another order), and a command fits its budget whenever it
        would one at a time."""
        pos = [0] * len(plans)
        verdict: list = [None] * len(plans)
        done = [False] * len(plans)
        known: dict[str, Any] = {}
        while True:
            todo: dict[str, Node] = {}
            for i, plan in enumerate(plans):
                while not done[i]:
                    if pos[i] == len(plan):  # every leaf empty (or unanswered): absent
                        verdict[i], done[i] = True, True
                    elif plan[pos[i]] is False:
                        verdict[i], done[i] = False, True
                    elif plan[pos[i]].path in known:
                        state = known[plan[pos[i]].path]
                        if state is True:
                            pos[i] += 1
                        else:
                            verdict[i], done[i] = state, True
                    else:
                        todo.setdefault(plan[pos[i]].path, plan[pos[i]])
                        break
            if not todo:
                return verdict
            found = self.ctx.map(lambda n: self._leaf_state(n, mode), list(todo.values()))
            known.update(zip(todo, found))

    def _leaf_state(self, node: Node, mode: str):
        """One leaf's emptiness. A check the request budget cut short (even
        where the node carried on with what it had, like s3's directory
        buckets) is None, and its partial page is dropped so the next command
        checks it again."""
        w = self.ctx.guard.watch()
        child_mode = mode if mode in ("cached", "refresh") else "visit"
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

    def _created(self, node: Node, within: float) -> bool:
        note = self.ctx.index.kv_get(PRESENT + node.path)
        return isinstance(note, dict) and self.ctx.now() - float(note.get("at") or 0) < within

    def cost(self, node: Node, prune: bool = True) -> int:
        """At most how many requests listing the static directory `node` would
        take now: with `prune`, every leaf of its emptiness checks that is not
        cached (the checks stop at the first child with something in it)."""
        if not prune:
            return 0
        leaves = [leaf for e in node.static_entries(self.ctx) for leaf in self._absent_plan(node, e)
                  if leaf is not False]
        return sum(self.vfs.listing_cost(leaf) for leaf in leaves)
