"""grep over what cat prints. The options, the POSIX pattern and the
formatting of matches are cloudfs.grep's; this module finds and reads the
files: operands, and with -r the files below a directory, found by find's
walk and read side by side in batches the request budget left covers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, NamedTuple

from .. import paths, render, walk
from ..globbing import in_part
from ..grep import HELP as GREP_HELP
from ..grep import USAGE, Options, Search
from ..grep import parse as parse_grep
from ..guard import BudgetExceeded, GuardError
from ..model import IsADirectory, Kind, NodeError, UsageError
from ..nodes import FileNode, Node, plural
from .base import Args, Command, Result

if TYPE_CHECKING:
    from ..shell import Shell


class _File(NamedTuple):
    """A file to read: the name grep prints for it, its logical path, and
    whether that name goes before each of its lines."""

    shown: str
    path: str
    named: bool


def run(sh: "Shell", a: Args, res: Result) -> None:
    """Files are read in order, side by side in batches the request budget
    left covers (as the walk lists directories), so what it prints is the
    same as one at a time; when the budget runs out it stops, and what it
    printed is a prefix of the whole, as with find."""
    o = parse_grep(a.positional)
    if o.help:
        res.text = res.output = GREP_HELP
        return
    operands: list[str | None] = list(sh.expand(o.operands)) or ([None] if o.recursive else [])
    if not operands:
        raise UsageError(USAGE)
    GrepRun(sh, o, operands).run(res)


class GrepRun:
    """One grep: its operands, the files found and not read yet, what went
    wrong on the way, and why it stopped early."""

    def __init__(self, sh: "Shell", o: Options, operands: list[str | None]):
        self.sh = sh
        self.o = o
        self.operands = operands
        self.search = Search(o)
        self.pending: list[_File] = []                # found, not read yet
        self.skipped: list[tuple[str, str, str]] = []  # (as printed, path, error): could not be listed
        self.errors: list[str] = []
        self.failed = False
        self.stopped: str | None = None
        self.info: dict[str, Any] = {}                # how far a stopped walk got (walk.walk fills it)
        self.from_root = False
        self.found = 0            # files found (operands and below directories), read or not
        self.walk_done = True     # every directory searched was listed to the end

    def named(self, found: bool) -> bool:
        """Whether a file's name goes before its lines: with -H, or more than
        one operand, or for a file found below a directory (grep -r DIR); not
        with -h."""
        if self.o.with_name is not None:
            return self.o.with_name
        return len(self.operands) > 1 or found

    def fail(self, exc: Exception, path: str) -> None:
        self.failed = True
        if not self.o.no_messages:
            msg = self.sh.plain(exc, path)
            self.errors.append(msg if msg.startswith(path) else f"{path}: {msg}")

    # --- the operands ------------------------------------------------------------
    def run(self, res: Result) -> None:
        sh, o, search = self.sh, self.o, self.search
        for t in self.operands:
            logical = sh.abs_path(t)
            res.path = logical
            try:
                node = sh.node(logical, "any" if o.recursive else "file")
                if node.kind in (Kind.DIR, Kind.RESOURCE):
                    sh.exists(node, logical)  # a missing resource is not "a directory"
                    if not o.recursive:
                        raise IsADirectory("grep -r searches it")
                elif node.kind == Kind.LINK:
                    raise NodeError(f"{logical}: not a file (it points to {node.target})")
            except NodeError as exc:
                self.fail(exc, logical)
                continue
            if node.kind not in (Kind.DIR, Kind.RESOURCE):
                self.pending.append(_File(t if t is not None else logical, logical, self.named(False)))
                self.found += 1
                continue
            self.stopped = self.read_pending()
            if self.stopped or search.done:
                break
            self.from_root = self.from_root or logical == "/"
            seen = {"files": 0, "links": 0}
            self.stopped = self.search_below(node, logical, lambda p, t=t, lg=logical: paths.as_typed(t, lg, p),
                                             seen, set())
            if self.stopped or search.done:
                break
            if not seen["files"] and seen["links"] and not o.no_messages:
                self.failed = True  # grep -r on a directory of links: say why it found nothing
                self.errors.append(f"{logical}: no files below it, only links, which grep -r does not follow "
                                   f"(grep -R follows them)")
        if not self.stopped and not search.done:
            self.stopped = self.read_pending()
        self.finish(res)

    def finish(self, res: Result) -> None:
        """What grep prints and reports: the matches, the directories it could
        not list (one line each, exit 2, everything else searched), and why it
        stopped early."""
        search, stopped = self.search, self.stopped
        if self.skipped:
            self.failed = True
            self.errors += [f"{shown}: {walk.brief(err)}" for shown, _, err in self.skipped]
        res.output = search.output(stopped is None and not self.skipped, stopped)
        res.output["skipped"] = [{"path": p, "error": err} for _, p, err in self.skipped]
        res.text = "\n".join(search.lines) or None
        res.ok = search.selected and not self.failed and stopped is None  # grep: no line selected is not success
        errors = self.errors
        if self.o.quiet and search.selected:
            res.ok, errors = True, []
        if errors:
            res.error = res.detail = "\n".join(errors)
        if stopped:
            note = _stopped_note(stopped, self.info, search.searched, self.from_root, self.found, self.walk_done)
            res.error = f"{res.error}\n{note}" if res.error else note
            res.detail = res.error

    # --- grep -r: the files below a directory -----------------------------------------
    def search_below(self, node: Node, logical: str, show: Callable[[str], str], seen: dict[str, int],
                     walked: set[str]) -> str | None:
        """The files below a directory, found by find's walk (breadth-first,
        bounded, hidden files included), read after each wave of listings.
        Links are counted in `seen`, not followed; with -R, once the walk is
        done, each link's target is searched as if it were below the link (a
        directory walked, a file read), every directory once (`walked`:
        canonical paths), so link cycles end. Returns why it stopped early."""
        sh, o = self.sh, self.o
        links: list[tuple[str, str]] = []
        items = walk.walk(sh.vfs, node, logical, None, sh.max_pages, home=sh.start,
                          wanted=lambda p, k: False, prune=False, hidden_files=True, info=self.info,
                          links=o.follow)
        try:
            for item in items:
                if item[0] == "dir":
                    walked.add(item[2].path)
                    if item[2].short:  # thousands of entries: not all were listed
                        self.skipped.append((show(item[1]), item[1], in_part(len(item[2].entries))))
                elif item[0] == "entry":
                    path, e = item[1], item[2]
                    if e.kind == Kind.LINK and (e.target or "").startswith("/"):
                        seen["links"] += 1
                        links.append((path, e.target))
                    elif e.kind == Kind.FILE and o.wants(paths.unescape(paths.split(path)[-1])):
                        seen["files"] += 1
                        self.found += 1
                        self.pending.append(_File(show(path), path, self.named(True)))
                elif item[0] == "skipped":  # could not list it: said at the end, the search goes on
                    self.skipped.append((show(item[1]), item[1], item[2]))
                elif item[0] == "wave":
                    why = self.read_pending()
                    if why:
                        return why
                elif item[0] == "stopped":
                    self.walk_done = False
                    return self.read_pending() or item[1]
        finally:
            items.close()
        why = self.read_pending()
        if why or not o.follow:
            return why
        for path, target in links:
            if target in walked:
                continue
            try:
                t = sh.vfs.resolve(target, "any")
            except NodeError:
                continue  # a link to something gone: nothing to search, as grep -R skips a dangling link
            if t.kind in (Kind.DIR, Kind.RESOURCE):
                walked.add(t.path)
                why = self.search_below(t, path, show, seen, walked)
            elif t.kind == Kind.FILE and t.path not in walked and o.wants(paths.unescape(paths.split(path)[-1])):
                walked.add(t.path)
                seen["files"] += 1
                self.found += 1
                self.pending.append(_File(show(path), path, self.named(True)))
                why = self.read_pending()
            if why:
                return why
        return None

    # --- reading ---------------------------------------------------------------------
    def read_pending(self) -> str | None:
        """Read the pending files in order and feed them to the search.

        The files of one resource directory are read one after another by
        one worker (they may share one read of the resource); different
        resources and objects can be read concurrently. Each batch fits the
        pool width and the estimated remaining budget, and is handled in order. So the requests are those of one at a time.
        A read the budget refused stops it there (nothing after it is fed):
        returns why. -q reads one group at a time: it stops at the first
        match, as one at a time does."""
        files, self.pending = self.pending, []
        sh, guard, search = self.sh, self.sh.guard, self.search
        jobs: list[tuple[str | None, list]] = []  # (resource directory, its files) in order
        for f in files:
            node, err, key = None, None, None
            try:
                node = sh.vfs.resolve(f.path, "file")
                key = paths.parent(node.path) if isinstance(node, FileNode) else None
            except (NodeError, GuardError) as exc:
                err = exc
            if key is not None and jobs and jobs[-1][0] == key:
                jobs[-1][1].append((f, node, err))
            else:
                jobs.append((key, [(f, node, err)]))
        width = 1 if self.o.quiet else sh.ctx.parallel
        i = 0
        while i < len(jobs) and not search.done:
            budget = guard.budget
            room = budget.remaining if budget is not None else None
            batch, spent = [], 0
            for _, group in jobs[i:]:
                if len(batch) == width:
                    break
                cost = sum(sh.vfs.reader.read_cost(n) for _, n, e in group if e is None)
                if batch and room is not None and spent + cost > room:
                    break  # one at a time, the files before it would get the budget first
                batch.append(group)
                spent += cost
            for group, results in zip(batch, sh.ctx.map(self._read_group, batch)):
                for (f, _, _), (doc, exc, refused) in zip(group, results):
                    if refused or isinstance(exc, BudgetExceeded):
                        b = guard.budget
                        return f"request budget of {b.limit} used up" if b is not None else "request budget used up"
                    if isinstance(exc, GuardError):
                        raise exc
                    if exc is not None:
                        self.fail(exc, f.path)
                        continue
                    search.feed(f.shown, f.named, render.format_doc(doc))
                    if search.done:
                        return None
            i += len(batch)
        return None

    def _read_group(self, group: list) -> list[tuple[Any, Exception | None, bool]]:
        """One resource directory's files, read one after another on one
        worker: (document, error, whether the budget cut the read short)."""
        guard = self.sh.guard
        out: list[tuple[Any, Exception | None, bool]] = []
        for _, node, err in group:
            if err is not None:
                out.append((None, err, False))
                continue
            w = guard.watch()
            try:
                r = (self.sh.vfs.reader.read(node, {}), None, w.cut)
            except Exception as exc:  # noqa: BLE001 - handled in order by the caller
                r = (None, exc, w.cut)
            out.append(r)
            if r[2] or isinstance(r[1], GuardError):
                break  # one at a time, nothing after it would be read
        return out


def _stopped_note(why: str, info: dict[str, Any], files: int, from_root: bool, found: int = 0,
                  walk_done: bool = True) -> str:
    """What a stopped grep says: how many files it read, what remains, and how to narrow the search."""
    if not why.startswith("request budget"):
        return f"stopped early: {why}"
    total = f"{found}" if walk_done else f"at least {found}"
    what = (f"{why.split(';')[0]}; read {files} of the {total} {plural(found, 'file')} found"
            + ("" if walk_done else " so far (not every directory was listed)"))
    if info.get("home"):
        what += (f": {info['home']} searched completely, the other regions only partly" if info["home_complete"]
                 else f": {info['home']} only partly, the other regions not at all")
    if from_root:
        return (f"stopped early: {what}. To search every region, name what to search, "
                f"e.g. grep -r PATTERN '/*/cloudwatch/alarms' or '/*/sqs'")
    return f"stopped early: {what}. Narrow PATH or use --include GLOB"


GREP = Command(
    "grep", "grep [-r] [-i] [-n] [-l] PATTERN PATH...",
    "print the lines of files that match (grep --help for more);\na file's text is what cat prints",
    run,
    parse=lambda tokens: Args(positional=list(tokens)),  # GNU grep's options: cloudfs.grep.parse reads them
    globs=True, walks=True,
)
