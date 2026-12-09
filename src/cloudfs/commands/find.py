"""find: search by name below PATH, breadth-first and bounded by the walk budget.

A resource matches `-name` by its directory name, and also by the resource
part of an ARN identifier (`arn:…:image/sample-lab` answers to `sample-lab`),
each part of an `a|b` compound identifier, and its Name tag (walk.aliases).
PATH may be a glob, so `find '/*/sqs' -name 'orders-*'` searches one service
in every region without listing anything else.

A directory too large to list to its end is searched as far as it was
listed, and find says so and exits 2: what it printed is not all there is.
Where the service can search by name prefix (log groups), `-name 'app-*'`
asks it, and the match is found wherever in the directory it is.

Several PATHs are searched in turn: one that cannot be searched (not there,
not a directory) gets its own line, named as typed, with the reason
(`find: PATH: No such file or directory`), the others are still searched and
their matches printed, the PATH is in JSON `skipped` (as an absolute path,
like the directories a walk skips) with the raw error, and find exits 2. With one PATH that cannot be searched, find fails as any
command does on a bad path.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .. import paths, walk
from ..globbing import searched_in_part
from ..guard import BudgetExceeded
from ..model import NodeError, UsageError
from .base import Args, ArgSpec, Command, Result

if TYPE_CHECKING:
    from ..shell import Shell

USAGE = "usage: find [PATH...] [-name GLOB] [-iname GLOB] [-type d|f|l] [-maxdepth N]"


def run(sh: "Shell", a: Args, res: Result) -> None:
    starts = sh.expand(a.positional) if a.positional else ["."]
    maxdepth = None
    if "maxdepth" in a.values:
        try:
            maxdepth = int(a.values["maxdepth"])
        except ValueError:
            raise UsageError("-maxdepth needs a number") from None
    kind = a.values.get("type")
    if kind not in (None, "d", "f", "l"):
        raise UsageError("-type must be d, f or l")
    matches: list[str] = []
    skipped: list[tuple[str, str]] = []
    partial: list[tuple[str, int]] = []   # directories listed only in part: (path, entries searched)
    errors: list[str] = []
    stopped = None
    from_root = False
    for start in starts:
        logical = sh.abs_path(start)
        if res.path is None:
            res.path = logical
        from_root = from_root or logical == "/"
        try:  # like find: a start path that cannot be searched is said, by its name as typed, and the others still run
            node = sh.dir_node(logical)
            sh.exists(node, logical)
        except NodeError as exc:
            if len(starts) == 1:   # one PATH: the command's error, as it always was
                raise
            errors.append(sh.plain(exc, start))
            skipped.append((logical, str(exc)))
            continue
        except BudgetExceeded as exc:  # what was found so far is kept, as a walk the budget stops
            if len(starts) == 1:
                raise
            stopped = str(exc).split(" (")[0]
            break
        part: list[tuple[str, int]] = []
        found, stopped, missed = walk.find(sh.vfs, node, logical, a.values.get("name"), a.values.get("iname"),
                                           kind, maxdepth, sh.max_pages, home=sh.start, partial=part)
        matches += [paths.as_typed(start, logical, m) for m in found]  # as asked for, like find does
        skipped += missed
        partial += part
        errors += [searched_in_part(paths.as_typed(start, logical, p), n) for p, n in part]
        errors += [f"{paths.as_typed(start, logical, p)}: {walk.brief(e)}" for p, e in missed]  # like find: say it, go on
        if stopped:  # what it printed is a prefix of the whole: not ok, like an ls that could not check all
            break
    res.output = {"matches": matches,
                  "complete": stopped is None and not skipped and not partial,
                  "stopped": stopped, "skipped": [{"path": p, "error": e} for p, e in skipped],
                  "partial": [{"path": p, "searched": n} for p, n in partial]}
    res.text = "\n".join(matches) or None
    if stopped:
        how = ("name a service to search it in every region, e.g. find '/*/sqs' -name GLOB, or use -maxdepth"
               if from_root else "narrow PATH or use -maxdepth")
        errors.append(f"stopped early: {stopped}; {how}")
    if errors:
        res.ok = False
        res.error = res.detail = "\n".join(errors)


FIND = Command(
    "find", USAGE[len("usage: "):], "search by name below PATH", run,
    spec=ArgSpec(values={"-name": "name", "-iname": "iname", "-type": "type", "-maxdepth": "maxdepth"}),
    walks=True, globs=True,
)
