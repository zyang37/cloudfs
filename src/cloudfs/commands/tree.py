"""tree: what is below PATH, drawn as a tree, three levels deep unless -L says otherwise.

The walk is find's and ls -R's (walk.py): breadth-first under the command's
request budget, empty service and type directories left out as in `ls`. What
is tree's own:

- **Depth.** -L N levels below PATH (default 3). From / that is regions,
  services and types; from a region, down to the resources' names; from a
  type, each resource with what is in it and where its links point.
- **Width.** A directory that can be any length (a type's resources, a link
  collection, a bucket's keys: walk.capped) shows its first --limit entries
  (default 20) and then how many more there are; only the pages that hold
  those entries are read, and the rest is not entered. --limit 0 shows every
  entry `ls` would. Regions, services, types and what a resource's
  definition gives it are always all shown.
- **Links** are printed with their target and never followed (an instance
  links to its volume, which links back). A collection whose links take
  requests of their own to find (a security group's used-by/) is shown and
  not opened, unless it is PATH.
- **Details.** Beside a name, what `ls -l` says of it: a resource's state and
  Name tag, the count of a directory that was not opened.
- **A resource that is opened costs its record** (one request of the budget,
  none when cached), as `ls` of it does: that is where its links come from.
  A tree from a service opens every resource it shows.

When the budget runs out the tree is printed as far as it was read: a
directory whose turn never came is marked "[not listed]", and tree says how
deep it is complete and exits 2, as find does. A directory that cannot be
listed (denied, unavailable, a failing API) is marked "[could not list]",
the error says why, the rest is drawn, and tree exits 2.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .. import paths, walk
from ..model import Kind, Listing, Status, UsageError
from ..render import entry_label
from ..views import DirectoryView
from .base import Args, ArgSpec, Command, Result

if TYPE_CHECKING:
    from ..shell import Shell

DEPTH = 3    # levels below PATH (-L)
LIMIT = 20   # entries shown of a directory that can be any length (--limit)
USAGE = "usage: tree [-L LEVELS] [-d] [-a] [--limit N] [PATH...]"
DIRECTORIES = (Kind.DIR, Kind.RESOURCE)


@dataclass
class Walked:
    """What one walk found: the directories it listed, the entries it yielded,
    those it could not list, and why it stopped early (None: it did not)."""

    logical: str
    limit: int | None
    listings: dict[str, Listing] = field(default_factory=dict)   # by logical path
    shown: set[str] = field(default_factory=set)
    skipped: dict[str, str] = field(default_factory=dict)        # path -> error: could not be listed
    entered: set[str] = field(default_factory=set)               # queued to be listed
    done: set[str] = field(default_factory=set)                  # listed, and not cut short
    capped: set[str] = field(default_factory=set)                # listed, and of any length: --limit applies
    stopped: str | None = None

    def unreached(self, path: str) -> bool:
        """A directory the walk meant to list and did not finish (the budget ran out first)."""
        return self.stopped is not None and path not in self.done and (path in self.entered or path == self.logical)


def number(a: Args, name: str, option: str, default: int, least: int) -> int:
    if name not in a.values:
        return default
    try:
        n = int(a.values[name])
    except ValueError:
        n = least - 1
    if n < least:
        raise UsageError(f"{option} needs a number, {least} or more")
    return n


def walked(sh: "Shell", node, logical: str, depth: int, limit: int | None, show_all: bool) -> Walked:
    """Walk `depth` levels below `node`. Resource directories are listed
    (links=True), so their link collections and links are in the tree."""
    w = walk.Walk(sh.vfs, node, logical, depth, sh.max_pages, include_hidden=show_all, home=sh.start,
                  links=True, fanout=limit)
    out = Walked(logical, limit, entered=w.entered, done=w.done, capped=w.capped)
    for item in w.run():
        if item[0] == "dir":
            out.listings[item[1]] = item[2]
        elif item[0] == "entry":
            out.shown.add(item[1])
        elif item[0] == "skipped":
            out.skipped[item[1]] = item[2]
        elif item[0] == "stopped":
            out.stopped = item[1]
    return out


def branch(sh: "Shell", w: Walked, node, lp: str, dirs_only: bool, show_all: bool) -> dict[str, Any]:
    """The listed directory at `lp` as {"children": [...], "more": ...}: its
    entries the walk yielded, each with its details and, when it was listed
    too, its own children. `more`: what a long directory has beyond those
    shown, {"count": N or None (not known), "exact": bool}. `partial`: the
    walk stopped before it knew every child (a service not yet found empty
    or not is held back, as in ls): there may be more than is drawn."""
    lst = w.listings[lp]
    if lst.scanned and not lst.static and lst.status != Status.OK:
        # Denied or unavailable: the walk passes it as a directory with nothing in it, and so would this
        # tree. It is one that could not be listed, like those the walk skips.
        w.skipped.setdefault(lp, lst.error or lst.status.text)
    # Prepared now, after the walk: a detail says what the whole walk learned (a record read since).
    view: DirectoryView = sh.vfs.directory_view(node if lp == w.logical else None, lst, lp)
    children: list[dict[str, Any]] = []
    partial = w.unreached(lp)
    for row in view.entries:
        e = row.entry
        cp = paths.child(lp, e.name)
        if cp not in w.shown:
            partial = partial or w.unreached(cp)  # held back until something is found in it, and never reached
            continue
        if dirs_only and e.kind not in DIRECTORIES:
            continue
        child: dict[str, Any] = {"name": e.name, "path": cp, "kind": e.kind.value}
        if e.kind == Kind.LINK:
            child["target"] = e.target
        listed = cp in w.listings
        # An opened directory's count is its children, drawn below: only what is known of the entry itself.
        detail = row.detail if not listed else sh.vfs.projection.note(lst.path, e) if e.kind == Kind.RESOURCE else ""
        if detail:
            child["detail"] = detail
        if listed:
            child.update(branch(sh, w, None, cp, dirs_only, show_all))
        if cp in w.skipped:
            child["error"] = walk.brief(w.skipped[cp])
        elif not listed and w.unreached(cp):  # queued, and the budget ran out before its turn
            child["not_listed"] = True
        children.append(child)
    out: dict[str, Any] = {"children": children}
    if partial:
        out["partial"] = True
    if lp in w.capped:
        visible = [row for row in view.entries if show_all or not row.entry.hidden]
        walked_n = sum(1 for row in visible if paths.child(lp, row.entry.name) in w.shown)
        rest = len(visible) - walked_n
        if lst.short:  # more pages than were read: the Resource Explorer index may know how many
            known = view.index_count
            total = known[0] if known is not None and known[0] > len(visible) else None
            out["more"] = {"count": total - walked_n if total is not None else None, "exact": False}
        elif rest > 0:
            out["more"] = {"count": rest, "exact": True}
    return out


def label(child: dict[str, Any]) -> str:
    kind = Kind(child["kind"])
    name = child["name"] + ("/" if kind in DIRECTORIES else f" -> {child['target']}" if kind == Kind.LINK else "")
    notes = [child["detail"]] if child.get("detail") else []
    if child.get("not_listed"):
        notes.append("[not listed]")
    if child.get("error"):
        notes.append("[could not list]")  # why: in the command's error, one line a directory
    return "  ".join([name] + notes)


def more_text(more: dict[str, Any]) -> str:
    if more["count"] is None:
        return "… more"
    return f"… {more['count']} more" if more["exact"] else f"… about {more['count']} more"


def draw(node: dict[str, Any], prefix: str = "") -> list[str]:
    rows = [(label(c), c) for c in node["children"]]
    if node.get("more"):
        rows.append((more_text(node["more"]), None))
    if node.get("partial"):
        rows.append(("… [not listed]", None))
    lines: list[str] = []
    for i, (text, child) in enumerate(rows):
        last = i == len(rows) - 1
        lines.append(f"{prefix}{'└── ' if last else '├── '}{text}")
        if child is not None and "children" in child:
            lines += draw(child, prefix + ("    " if last else "│   "))
    return lines


def tally(node: dict[str, Any], counts: dict[str, int]) -> dict[str, int]:
    for c in node.get("children", ()):
        kind = Kind(c["kind"])
        counts["directories" if kind in DIRECTORIES else "links" if kind == Kind.LINK else "files"] += 1
        tally(c, counts)
        counts["cut"] += 1 if c.get("more") else 0
    return counts


def report(counts: dict[str, int]) -> str:
    def n(key: str, one: str) -> str:
        return f"{counts[key]} {one if counts[key] == 1 else key}"

    parts = [n("directories", "directory"), n("files", "file")] + ([n("links", "link")] if counts["links"] else [])
    return ", ".join(parts)


def run(sh: "Shell", a: Args, res: Result) -> None:
    depth = number(a, "level", "-L", DEPTH, least=1)
    limit = number(a, "limit", "--limit", LIMIT, least=0) or None  # 0: every entry ls would list
    dirs_only, show_all = "dirs" in a.flags, "all" in a.flags
    targets = sh.expand(a.positional) or [None]
    texts: list[str] = []
    outputs: list[dict[str, Any]] = []
    stops: list[str] = []

    def one(t):
        logical = sh.abs_path(t)
        res.path = logical
        node = sh.dir_node(logical)
        sh.exists(node, logical)
        w = walked(sh, node, logical, depth, limit, show_all)
        top: dict[str, Any] = {"path": logical, "depth": depth, "limit": limit}
        if logical in w.listings:
            top.update(branch(sh, w, node, logical, dirs_only, show_all))
        else:
            top["children"] = []
        if logical in w.skipped:  # PATH itself could not be listed
            top["error"] = walk.brief(w.skipped[logical])
        counts = tally(top, {"directories": 0, "files": 0, "links": 0, "cut": 0})
        counts["cut"] += 1 if top.get("more") else 0
        cut = counts.pop("cut")
        top.update(counts, complete=w.stopped is None and not w.skipped, stopped=w.stopped,
                   skipped=[{"path": p, "error": e} for p, e in w.skipped.items()])
        outputs.append(top)
        lines = [logical + ("  [could not list]" if "error" in top else "")] + draw(top) + ["", report(counts)]
        if cut:
            lines.append(f"(long directories are cut at {limit} entries: --limit N for more, ls DIR for all)")
        texts.append("\n".join(lines))
        stops.extend(f"{p}: {walk.brief(e)}" for p, e in w.skipped.items())
        if w.stopped:
            how = w.stopped.replace("searched", "listed").replace("-maxdepth", "-L")
            stops.append(f"{logical + ': ' if len(targets) > 1 else ''}stopped early: {how}; "
                         f"what is marked [not listed] was not read: narrow PATH or lower -L")

    sh.each(targets, res, one)
    res.output = outputs[0] if len(outputs) == 1 else (outputs or None)
    res.text = "\n\n".join(texts) or None
    if stops:  # what it printed is not the whole tree
        res.ok = False
        res.error = "\n".join(([res.error] if res.error else []) + stops)
        res.detail = "\n".join(([res.detail] if res.detail else []) + stops)


TREE = Command(
    "tree", USAGE[len("usage: "):],
    f"what is below PATH as a tree, {DEPTH} levels deep (-L LEVELS; -d directories only,\n"
    f"-a hidden entries; a long directory shows its first {LIMIT} entries: --limit N, 0 for all)",
    run,
    spec=ArgSpec(short={"d": "dirs", "a": "all"}, long={"--all": "all"}, values={"-L": "level", "--limit": "limit"}),
    walks=True, globs=True,
)
