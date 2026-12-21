"""Traversal: the bounded, breadth-first walk behind find, ls -R, grep -r and tree.

`walk` yields what it finds as it goes and stops, saying how far it got, when
the command's request budget runs out; `find` and `ls_recursive` are its two
direct consumers here (grep's is commands/grep.py, tree's commands/tree.py).
It uses the display (render) only to print ls -R blocks from detached
filesystem views.
"""

from __future__ import annotations

import fnmatch
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from . import globbing, paths
from .guard import BudgetExceeded, GuardError
from .model import Entry, Kind, Listing, NodeError
from .nodes import Node, name_tag
from .render import ls_text


def _walk_entries(vfs, n, max_pages: int, prune: bool = True, links: bool = False, enough: int | None = None):
    """A directory's entries for walking. A generic resource directory's
    children are fixed by its definition, so they come without a read (link
    collections are skipped: find does not follow links). With `links`
    (grep -R, tree), it is listed like any directory, links and all."""
    fixed = None if links else n.structural_entries(vfs.ctx)
    if fixed is not None:
        return Listing(n.path, fixed, scanned=True, complete=True, static=True)
    return _listed(vfs, n, max_pages, prune, enough)


def _listed(vfs, n, max_pages: int, prune: bool = True, enough: int | None = None):
    """A directory listed for walking: up to `max_pages` pages, or with
    `enough` (tree's --limit) only as many pages as hold more entries than
    that, one request each. Ten log groups a page and twenty to show is three
    requests, not ten; a directory listed further already is as it is."""
    if enough is None:
        return vfs.listing(n, "visit", pages=max_pages, prune=prune, settle=True)
    lst = vfs.listing(n, "visit", pages=1, prune=prune, settle=True)
    pages = max(lst.pages, 1)
    while lst.short and lst.count < enough and pages < max_pages:  # short with `enough` loaded: there is more
        pages += 1
        try:
            lst = vfs.listing(n, "visit", pages=pages, prune=prune, settle=True)
        except GuardError:  # the budget: as far as it got (the walk's watch saw the refusal)
            break
        if lst.pages < pages:  # no further page was loaded (an error, the budget): as far as it got
            break
    return lst


def capped(vfs, n, lst: Listing, logical: str) -> bool:
    """Whether a walk's `fanout` cuts this listing: one that can be any length
    (a type's resources, a link collection, a bucket's keys). The regions
    under / and what a definition fixes (a region's services, a service's
    types, a resource's files and link collections) are few and all walked."""
    return not lst.static and logical != "/" and n.structural_entries(vfs.ctx) is None


@dataclass
class _Pending:
    """An absent-when-empty directory on the way down (a service, a type)
    whose entry is held back until something is found in or below it."""

    path: str
    entry: Entry
    yielded: bool = False


@dataclass
class _Item:
    """One directory queued for listing: where it is, how deep, and the
    held-back ancestors that its contents would make exist."""

    node: Node
    path: str                 # logical path
    depth: int
    pending: list[_Pending] = field(default_factory=list)


@dataclass
class _Listed:
    """What listing one queued directory gave: the listing, or the error to
    raise when its turn comes; `cut`: the budget refused something on the way."""

    listing: Listing | None
    error: Exception | None
    cut: bool


@dataclass
class _Step:
    """One entry of a listed directory, as the walk handles it: the child
    node (None for a file, a link, or an unresolvable entry), whether the
    walk enters it, and whether the budget cut its resolution short (so what
    it is is not known)."""

    entry: Entry
    path: str
    child: Node | None
    descend: bool
    unknown: bool


def _flush(chain: list[_Pending]) -> Iterator[tuple]:
    """Yield the held-back entries of a chain that are not yielded yet."""
    for p in chain:
        if not p.yielded:
            p.yielded = True
            yield ("entry", p.path, p.entry)


def walk(vfs, node, logical: str, maxdepth: int | None, max_pages: int, include_hidden: bool = False,
         home: str | None = None, wanted=None, prune: bool = True, hidden_files: bool = False,
         info: dict | None = None, links: bool = False, fanout: int | None = None):
    """Breadth-first and bounded by the command's request budget, so shallow
    matches come first. From /, your home region is searched completely
    before the other regions. Links are listed but not followed (like
    find -P); hidden directories and metrics trees are not entered unless the
    walk starts inside them.

    Service and resource-type directories that turn out empty are left out,
    as in `ls`: their entry is yielded only once something is found in or
    below them, which the walk learns from listings it makes anyway. With
    `prune=False` (find) a region or service listing does not first check
    every type for emptiness (about 13 requests a region); a directory that
    is not entered (-maxdepth) is checked only if `wanted(path, kind)` says
    it would be printed.

    Directories are listed in waves on the session pool: from the front of
    the queue, as many as the pool width and as the budget left covers by their
    estimated cost (at least one), then handled one by one in queue order,
    so the output is the same as listing them one at a time. A wave's
    emptiness checks at the -maxdepth limit run side by side too.

    The walk never says it finished when the budget refused anything on the
    way (a listing, a page, an emptiness check): it ends with "stopped" and
    how far it got. A directory whose listing failed for any other reason (a
    denied or broken API) is skipped, with ("skipped", path, error), and the
    walk goes on past it, as `find` and `grep -r` do on a directory they
    cannot read: the caller prints the error and exits 2, and everything else
    is searched.

    `hidden_files` (grep): hidden files (a bucket's .metadata.json) are
    yielded even when hidden directories are not entered. `info`, if given,
    gets how far a stopped walk got, for callers that word it themselves:
    {"home": "/us-east-1" (from / only), "home_complete": bool, "depth": D}.
    `links` (grep -R): resource directories are listed, so their link
    collections and links are yielded too (still not followed here).
    `fanout` (tree): of a directory that can be any length (`capped`), only
    the first that many entries are walked, and only the pages that hold
    them are read: the rest is neither yielded nor entered. Walk.capped
    names those directories, for the caller to say how many it left out.

    Yields ("dir", path, listing), ("entry", path, entry), ("skipped", path,
    error), ("wave",) after each wave's entries (before the next wave is
    listed: a caller that reads what a wave found can do it there, so its
    reads take the budget before the next listings, as one at a time), and a
    final ("stopped", reason) if the budget cut it short."""
    yield from Walk(vfs, node, logical, maxdepth, max_pages, include_hidden=include_hidden, home=home,
                    wanted=wanted, prune=prune, hidden_files=hidden_files, info=info, links=links,
                    fanout=fanout).run()


class Walk:
    """One traversal (see `walk`): two queues, the home region's subtree and
    then the rest, listed in waves and handled in queue order."""

    def __init__(self, vfs, node, logical: str, maxdepth: int | None, max_pages: int, *,
                 include_hidden: bool = False, home: str | None = None,
                 wanted: Callable[[str, Kind], bool] | None = None, prune: bool = True,
                 hidden_files: bool = False, info: dict | None = None, links: bool = False,
                 fanout: int | None = None):
        self.vfs = vfs
        self.node = node
        self.maxdepth = maxdepth
        self.max_pages = max_pages
        self.include_hidden = include_hidden
        self.wanted = wanted
        self.prune = prune
        self.hidden_files = hidden_files
        self.info = info
        self.links = links
        self.fanout = fanout
        # For a caller that draws what a stopped walk left out (tree): every directory queued to be
        # listed, and those whose turn came and was not cut short. Queued and not done: never reached.
        self.entered: set[str] = set()
        self.done: set[str] = set()
        self.capped: set[str] = set()  # the listed directories `fanout` applies to
        self.guard = vfs.ctx.guard
        # From /, the home region's subtree is searched completely first.
        self.home_seg = paths.split(home)[0] if logical == "/" and home and home != "/" else None
        self.queues: tuple[deque[_Item], deque[_Item]] = (deque([_Item(node, logical, 0)]), deque())
        self.qi = 0  # the queue the current wave came from

    # --- the walk ------------------------------------------------------------
    def run(self) -> Iterator[tuple]:
        guard, queues = self.guard, self.queues
        whole = guard.watch()
        while queues[0] or queues[1]:
            self.qi = 0 if queues[0] else 1
            wave = self.take_wave(queues[self.qi])
            listed = self.list_wave(wave)
            planned: list[list[_Step]] = []
            for item, done in zip(wave, listed):
                if done.error is not None or (self.unusable(done.listing) and done.cut):
                    break  # the walk stops there
                planned.append(self.steps(item, done.listing) if not self.unusable(done.listing) else [])
            checked = self.limit_checks(planned)
            for k, (item, done) in enumerate(zip(wave, listed)):
                if (yield from self.handle(item, done, planned[k] if k < len(planned) else [], checked)):
                    return
                self.done.add(item.path)
            yield ("wave",)
            # The wave was listed already; past it, a used-up budget ends the walk.
            budget = guard.budget
            if budget is not None and budget.remaining == 0 and (queues[0] or queues[1]):
                yield ("stopped", self.stop_reason(budget))
                return
        if whole.cut:  # not expected: every refusal above stops the walk
            budget = guard.budget
            yield ("stopped", f"request budget{f' of {budget.limit}' if budget else ''} used up; "
                              "not every directory could be checked; searched to -maxdepth 0")

    def handle(self, item: _Item, done: _Listed, steps: list[_Step], checked: dict[str, bool | None]
               ) -> Iterator[tuple]:
        """Yield what one listed directory contributes, in order; returns
        True when the walk ends there (after a "stopped")."""
        vfs, guard = self.vfs, self.guard
        n, lp, depth, pending = item.node, item.path, item.depth, item.pending
        lst = done.listing
        if done.error is not None:
            raise done.error
        if self.unusable(lst):
            if done.cut:  # the budget cut it short: the walk ends here, as one at a time
                yield ("stopped", self.stop_reason(guard.budget, current=depth))
                return True
            yield from _flush(pending)  # the directory exists; what is in it could not be listed
            yield ("skipped", lp, lst.error)
            return False
        # A listing the budget cut short is shown as far as it got (as one
        # at a time would) and ends the walk: nothing after it is printed,
        # so the output stays a prefix of the whole. Whatever the budget
        # left unknown (a cut listing that reads empty, an entry whose
        # check or resolution was refused) is not printed: the walk stops
        # before it.
        if n is not self.node and n.absent_when_empty and not n.static and vfs.discovery.says_empty(lst):
            if done.cut:
                yield ("stopped", self.stop_reason(guard.budget, current=depth))
                return True
            return False  # an empty type directory: absent, as in ls
        if not (n.absent_when_empty and n.static):
            yield from _flush(pending)  # a listing with something in it: its directory exists
        yield ("dir", lp, lst)
        for s in steps:
            if s.unknown:
                yield ("stopped", self.stop_reason(guard.budget, current=depth))
                return True
            q = self.queue_for(lp, s.entry)
            if s.child is not None and s.child.absent_when_empty:
                chain = [p for p in pending if not p.yielded] + [_Pending(s.path, s.entry)]
                if s.descend:
                    self.entered.add(s.path)
                    q.append(_Item(s.child, s.path, depth + 1, chain))   # yielded once it shows something
                elif self.at_limit(s):
                    state = checked[s.path] if s.path in checked else vfs.discovery.empty_state(s.child)
                    if state is None:  # the budget cut its check short: stop before it
                        yield ("stopped", self.stop_reason(guard.budget, current=depth))
                        return True
                    if not state:
                        yield from _flush(chain)
                continue
            if s.child is None and n.static and n.absent_when_empty and any(not p.yielded for p in pending) \
                    and s.entry.name not in {x.name for x in n.presence_entries(vfs.ctx)}:
                # A service's settings file (ServiceDef.files): there while the
                # directory is, which only its categories decide.
                state = vfs.discovery.empty_state(n)
                if state is None:  # the budget cut the check short: stop before it
                    yield ("stopped", self.stop_reason(guard.budget, current=depth))
                    return True
                if state:
                    continue
            yield from _flush(pending)
            yield ("entry", s.path, s.entry)
            if s.descend:
                self.entered.add(s.path)
                q.append(_Item(s.child, s.path, depth + 1))
        if done.cut:
            yield ("stopped", self.stop_reason(guard.budget, current=depth))
            return True
        return False

    def queue_for(self, parent_path: str, e: Entry) -> deque[_Item]:
        """Where a child goes: from /, the home region's subtree has a queue
        of its own; otherwise the queue the current wave came from."""
        if parent_path == "/" and self.home_seg:
            return self.queues[0] if e.name == self.home_seg else self.queues[1]
        return self.queues[self.qi]

    # --- listing a wave --------------------------------------------------------
    def cost(self, item: _Item) -> int:
        n = item.node
        if n is not self.node and not self.links and n.structural_entries(self.vfs.ctx) is not None:
            return 0  # children from the definition (_walk_entries)
        return self.vfs.listing_cost(n, self.prune, pages=self.max_pages if self.fanout is None else 1)

    def take_wave(self, q: deque[_Item]) -> list[_Item]:
        """From the front of the queue, as many as the pool width and as the
        budget left covers by their estimated cost (at least one)."""
        if self.vfs.ctx.parallel == 1:
            return [q.popleft()]
        budget = self.guard.budget
        room = budget.remaining if budget is not None else None
        wave: list[_Item] = []
        spent = 0
        while q and len(wave) < self.vfs.ctx.parallel:
            c = self.cost(q[0])
            if wave and room is not None and spent + c > room:
                break  # one at a time, the directories before it would get the budget first
            wave.append(q.popleft())
            spent += c
        return wave

    def list_one(self, item: _Item) -> _Listed:
        n = item.node
        w = self.guard.watch()
        try:
            lst = (_walk_entries(self.vfs, n, self.max_pages, self.prune, self.links, self.fanout)
                   if n is not self.node else _listed(self.vfs, n, self.max_pages, self.prune, self.fanout))
            return _Listed(lst, None, w.cut)
        except Exception as exc:  # noqa: BLE001 - re-raised in order by handle()
            return _Listed(None, exc, w.cut)

    def list_wave(self, wave: list[_Item]) -> list[_Listed]:
        """list_one for every item. Static directories (regions, services)
        are listed here, their emptiness checks decided together (inside a
        pool worker they would go one at a time); the rest on the pool. A
        static listing counts as cut when a child's check was cut short
        (that child is shown, and noted in ctx.unchecked)."""
        vfs = self.vfs
        out: list[_Listed | None] = [None] * len(wave)
        static = [i for i, item in enumerate(wave) if item.node.static]
        if static:
            w, noted = self.guard.watch(), len(vfs.ctx.unchecked)
            try:
                lsts = vfs.discovery.static_listings([wave[i].node for i in static], "visit", self.prune, settle=True)
                cut = [path for path, _ in vfs.ctx.unchecked[noted:]]
                for i, lst in zip(static, lsts):
                    under = wave[i].node.path.rstrip("/") + "/"
                    out[i] = _Listed(lst, None, any(path.startswith(under) for path in cut))
            except Exception as exc:  # noqa: BLE001 - re-raised in order by handle()
                for i in static:
                    out[i] = _Listed(None, exc, w.cut)
        rest = [i for i in range(len(wave)) if out[i] is None]
        for i, r in zip(rest, vfs.ctx.map(self.list_one, [wave[i] for i in rest])):
            out[i] = r
        return out  # type: ignore[return-value]

    @staticmethod
    def unusable(lst: Listing | None) -> bool:
        """A listing that says nothing: never scanned, not static, and failed."""
        return not lst.scanned and not lst.static and bool(lst.error)

    # --- what a listing leads to ---------------------------------------------------
    def steps(self, item: _Item, lst: Listing) -> list[_Step]:
        """The entries the walk looks at, in the order it handles them (from
        /, the home region first), each resolved to its child node."""
        vfs = self.vfs
        n, lp, depth = item.node, item.path, item.depth
        entries = list(lst.entries)
        if lp == "/" and self.home_seg:
            entries.sort(key=lambda e: e.name != self.home_seg)
        out: list[_Step] = []
        most = self.fanout if self.fanout is not None and capped(vfs, n, lst, lp) else None
        if most is not None:
            self.capped.add(lp)
        for e in entries:
            if e.hidden and not self.include_hidden and not (self.hidden_files and e.kind == Kind.FILE):
                continue
            if most is not None and len(out) >= most:
                break  # the rest of a long directory: not walked (the caller says how many)
            cp = paths.child(lp, e.name)
            child = None
            w = self.guard.watch()
            if e.kind in (Kind.DIR, Kind.RESOURCE):
                try:
                    child = n.child(vfs.ctx, paths.unescape(e.name), "dir")
                except (NodeError, GuardError):
                    child = None
            descend = (child is not None and child.kind in (Kind.DIR, Kind.RESOURCE)
                       and not child.walk_skip and (self.maxdepth is None or depth + 1 < self.maxdepth))
            out.append(_Step(e, cp, child, descend, w.cut))
        return out

    def at_limit(self, s: _Step) -> bool:
        """An absent-when-empty directory that is not entered but would be printed."""
        return (s.child is not None and s.child.absent_when_empty and not s.descend
                and (self.wanted is None or self.wanted(s.path, s.entry.kind)))

    def limit_checks(self, planned: list[list[_Step]]) -> dict[str, bool | None]:
        """Emptiness of a wave's not-entered directories that would be
        printed, decided side by side before the wave is handled: as many,
        in handling order, as the budget left covers by their estimated
        cost. The rest are checked where the walk gets to them."""
        vfs = self.vfs
        if vfs.ctx.parallel == 1:
            return {}
        budget = self.guard.budget
        room = budget.remaining if budget is not None else None
        todo: dict[str, Node] = {}
        spent = 0
        for s in (s for steps in planned for s in steps):
            if self.at_limit(s):
                c = vfs.listing_cost(s.child)
                if todo and room is not None and spent + c > room:
                    break
                todo[s.path] = s.child
                spent += c
        if not todo:
            return {}
        try:
            return dict(zip(todo, vfs.discovery.empty_many(list(todo.values()))))
        except GuardError:
            return {}  # checked again, one by one, where the walk gets to them

    # --- how far it got ------------------------------------------------------------
    def stop_reason(self, budget, error: str | None = None, current: int | None = None) -> str:
        """A real error as it is; else how far the walk got, as a -maxdepth
        the user can rerun with: every directory above the next unsearched
        one has been listed. `current`: the depth of the directory being
        handled when the walk stopped."""
        if error:
            return error
        if budget is None:
            return "request budget used up"
        queues, qi, home_seg = self.queues, self.qi, self.home_seg

        def reached(q: deque[_Item]) -> int | None:
            depths = [q[0].depth] if q else []
            if current is not None and q is queues[qi]:
                depths.append(current)
            return min(depths) if depths else None

        why = f"request budget of {budget.limit} used up"
        facts: dict[str, Any]
        if home_seg:
            if queues[0] or (current is not None and qi == 0):
                d = reached(queues[0])
                why += f"; /{home_seg} searched to -maxdepth {d}, other regions not yet"
                facts = {"home": f"/{home_seg}", "home_complete": False, "depth": d}
            else:
                d = reached(queues[1])
                why += f"; /{home_seg} searched completely" + (f", other regions to -maxdepth {d}" if d else "")
                facts = {"home": f"/{home_seg}", "home_complete": True, "depth": d}
        else:
            d = reached(queues[qi])
            if d is not None:
                why += f"; searched to -maxdepth {d}"
            facts = {"home": None, "home_complete": False, "depth": d}
        if self.info is not None:
            self.info.update(facts)
        return why


def brief(error: str | None) -> str:
    """An API error without AWS's request boilerplate, for one error line."""
    text = error or "could not list"
    cut = text.find(" (Service: ")
    return text[:cut] if cut > 0 else text


def ls_recursive(vfs, node, logical: str, long: bool, show_all: bool, max_pages: int, home: str | None = None,
                 width: int | None = None, color: bool = False):
    """(text, JSON, why it stopped early or None, [(path, error)] it could not list).
    `home`: from /, that region's subtree is listed completely first, as find
    searches it, so a budget that runs out has shown the user's own region.
    `width`, `color`: for a terminal, as render.ls_text takes them."""
    blocks, out, stopped, skipped = [], [], None, []
    for item in walk(vfs, node, logical, None, max_pages, include_hidden=show_all, home=home):
        if item[0] == "dir":
            _, lp, lst = item
            n = node if lp == logical else None
            body = ls_text(vfs.directory_view(n, lst, lp), long, show_all, width, color)
            blocks.append(f"{lp}:" + (f"\n{body}" if body else ""))
            out.append({"path": lp, "entries": [e.to_json() for e in lst.entries]})
        elif item[0] == "skipped":
            skipped.append((item[1], item[2]))  # the command reports it (as an error) and goes on
        elif item[0] == "stopped":
            stopped = item[1]  # the command reports it (as an error)
    return "\n\n".join(blocks), out, stopped, skipped


def aliases(entry) -> list[str]:
    """The names a resource answers to besides its directory name, for
    `find -name`: the resource part of an ARN identifier
    (`arn:aws:sagemaker:…:image/sample-lab` -> `sample-lab`,
    `…:secret:relay-key-AbCdEf` -> `relay-key-AbCdEf`), each part of an `a|b`
    compound identifier, and its Name tag."""
    if entry.kind != Kind.RESOURCE:
        return []
    shown = paths.unescape(entry.name)
    ident = entry.identifier or shown
    out: list[str] = []
    parts = [ident] + (ident.split("|") if "|" in ident else [])
    for part in parts:
        if part.startswith("arn:") and part.count(":") >= 5:
            tail = part.split(":", 5)[5]
            cut = [i for i in (tail.find("/"), tail.find(":")) if i >= 0]
            out.append(tail[min(cut) + 1:] if cut else tail)
        elif part is not ident:
            out.append(part)
    tag = name_tag(entry.summary)
    if tag:
        out.append(tag)
    return [a for a in dict.fromkeys(out) if a and a != shown]


def find(vfs, node, logical: str, name: str | None, iname: str | None, kind: str | None,
         maxdepth: int | None, max_pages: int, home: str | None = None, partial: list[tuple[str, int]] | None = None
         ) -> tuple[list[str], str | None, list[tuple[str, str]]]:
    """(matches, why it stopped early or None, [(path, error)] it could not list).

    A directory whose listing stopped short of its end (thousands of
    entries) is searched as far as it was listed, and `partial` gets
    (path, how many entries were searched) so the caller says so. Where the
    type's service can search by name prefix (ResourceDef.search) and `-name`
    has a literal start, the service is asked instead, so a name is found
    wherever in the directory it is, and nothing is left to say."""
    def ok(path: str, k: Kind, entry=None) -> bool:
        base = paths.unescape(paths.split(path)[-1]) if path != "/" else "/"
        names = [base] + (aliases(entry) if entry is not None else [])
        if name is not None and not any(fnmatch.fnmatchcase(n, name) for n in names):
            return False
        if iname is not None and not any(fnmatch.fnmatch(n.lower(), iname.lower()) for n in names):
            return False
        if kind == "d" and k not in (Kind.DIR, Kind.RESOURCE):
            return False
        if kind == "f" and k != Kind.FILE:
            return False
        if kind == "l" and k != Kind.LINK:
            return False
        return True

    matches: list[str] = []
    skipped: list[tuple[str, str]] = []
    if ok(logical, node.kind):
        matches.append(logical)
    for item in walk(vfs, node, logical, maxdepth, max_pages, home=home, wanted=ok, prune=False):
        if item[0] == "entry" and ok(item[1], item[2].kind, item[2]):
            matches.append(item[1])
        elif item[0] == "dir" and item[2].short:
            path, lst = item[1], item[2]
            try:  # ask the service for -name's literal start, where it can search by name
                more, part = globbing.beyond(vfs.ctx, vfs.resolve(path, "dir"), lst, name)
            except BudgetExceeded as exc:
                return matches, str(exc).split(" (")[0], skipped
            except NodeError:  # the search failed: go by what was listed
                more, part = [], len(lst.entries)
            listed = {e.name for e in lst.entries}
            for e in more:
                p = paths.child(path, e.name)
                if e.name not in listed and ok(p, e.kind, e):
                    matches.append(p)
            if part is not None and partial is not None:
                partial.append((path, part))
        elif item[0] == "skipped":
            skipped.append((item[1], item[2]))
        elif item[0] == "stopped":
            return matches, item[1], skipped
    return matches, None, skipped
