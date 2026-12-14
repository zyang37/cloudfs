"""Shell-style globbing of PATH operands.

In each segment, `*`, `?` and `[...]` match the names of what exists (a
leading dot only when the pattern has one), sorted, as bash does. cfs does it
itself, quoted or not: a local shell would match local files. A pattern that
matches nothing stays as typed (and the command says No such file or
directory, as after bash). Matches print the way the pattern was typed:
relative under the working directory, else absolute.

A pattern is matched level by level: each pattern segment against the listing
`ls` would show of every candidate so far (side by side on the session pool;
hidden entries are skipped, as `*` skips dotfiles), and a literal segment
after a pattern kept only where it exists: a hidden entry typed by name
counts, as a dotfile does, so `ls -l '/*/sqs'` says `total 0` in the regions
with no queues instead of leaving them out.

A directory can be too large for its listing to reach the end (18,004 log
groups, ten to a page). A pattern is then matched in two ways that do not
pretend the listing was whole:

- A type whose service can search by name prefix (ResourceDef.search) is
  asked for the names that start with the pattern's literal start
  (`app-*` -> `app-`), one request, wherever in the directory they are.
- Otherwise the pattern is matched against what was listed, and the command
  says so: with no match the answer is "no match in the first N entries, and
  it has more", never No such file or directory; with matches a line after
  them says they come from the first N entries only (Ctx.partial).
"""

from __future__ import annotations

import fnmatch
import re
from typing import TYPE_CHECKING

from . import paths
from .model import Kind, NodeError, Status, UsageError

if TYPE_CHECKING:
    from .shell import Shell

GLOB = re.compile(r"[*?\[]")  # a segment with one of these is a pattern


def expand(sh: "Shell", tokens: list[str]) -> list[str]:
    """The PATH operands with each pattern replaced by its matches."""
    out: list[str] = []
    for t in tokens:
        out += _glob(sh, t) if GLOB.search(t) else [t]
    return out


# How to reach what a listing that stopped short did not show.
MORE = "it has more that were not listed (ls --next lists on, and an exact name always works)"


def in_part(n: int) -> str:
    """What is said of a directory that was searched only as far as it was listed."""
    return f"only its first {n} entries were searched; {MORE}"


def searched_in_part(path: str, n: int) -> str:
    """`in_part`, as find's line about the directory at `path`."""
    return f"{path}: {in_part(n)}"


class Incomplete(UsageError):
    """A pattern found no match, and a directory it was matched in was only
    listed in part: nobody knows that nothing matches."""


def _glob(sh: "Shell", t: str) -> list[str]:
    segs = paths.split(sh.abs_path(t))
    cands, globbed = ["/"], False
    partial: list[tuple[str, int]] = []  # (directory, how many of its entries were matched against)
    for seg in segs:
        if GLOB.search(seg):
            found = sh.ctx.map(lambda c, seg=seg: _matches(sh, c, seg), cands)
            partial += [(c, n) for c, (_, n) in zip(cands, found) if n is not None]
            cands, globbed = [p for ps, _ in found for p in ps], True
        elif globbed:  # a literal name after a pattern: only where it exists
            ok = sh.ctx.map(lambda c, seg=seg: _exists(sh, c, seg), cands)
            cands = [paths.child(c, seg) for c, k in zip(cands, ok) if k]
        else:
            cands = [paths.child(c, seg) for c in cands]
        if not cands:
            if partial:  # a listing that stopped short is not "none"
                d, n = partial[0]
                raise Incomplete(f"{t}: no match in the first {n} entries of {d}, and {MORE}")
            return [t]
    sh.ctx.partial += partial
    if t.startswith(("/", "~")):
        return cands
    root = sh.cwd.rstrip("/")
    return [c[len(root) + 1:] if c.startswith(root + "/") else c for c in cands]


def literal_prefix(pattern: str) -> str:
    """What every name a pattern matches must start with (`app-*` -> `app-`),
    unescaped: what a service's own name search can be asked with."""
    return paths.unescape(GLOB.split(pattern, 1)[0])


def beyond(ctx, node, lst, pattern: str | None) -> tuple[list, int | None]:
    """Past the end of a listing that stopped short (Listing.short): the
    entries the service's own search finds for the pattern's literal start
    (Node.search), and how many entries the pattern could be matched against
    when that is not the whole directory (None: it was all of it, or the
    search covered it). Globs and find -name both ask here."""
    if not lst.short:
        return [], None
    page = node.search(ctx, literal_prefix(pattern)) if pattern else None
    if page is None:
        return [], len(lst.entries)
    return list(page.entries), (len(page.entries) if page.next_token else None)


def _matches(sh: "Shell", parent: str, pattern: str) -> tuple[list[str], int | None]:
    """The names in directory `parent` that `pattern` matches (as listed,
    escaped), from the listing ls would show; and, when the directory was
    not matched whole, how many of its entries were (see `beyond`)."""
    try:
        node = sh.vfs.resolve(parent, "dir")
        if node.kind not in (Kind.DIR, Kind.RESOURCE):
            return [], None
        lst = sh.vfs.listing(node, "visit", pages=sh.max_pages, settle=True)
    except NodeError:
        return [], None
    if lst.status != Status.OK:
        return [], None
    dot = pattern.startswith(".")  # only a dot pattern matches hidden entries, as in a shell
    names = {e.name for e in lst.entries if dot or not e.hidden}  # a set: an S3 name can be both
    try:
        more, part = beyond(sh.ctx, node, lst, pattern)
    except NodeError:  # the search failed: go by the listing, and say it was not all
        more, part = [], len(lst.entries)
    found = sorted(names | {e.name for e in more})
    return [paths.child(parent, n) for n in found
            if (dot or not n.startswith(".")) and fnmatch.fnmatchcase(n, pattern)], part


def _exists(sh: "Shell", parent: str, name: str) -> bool:
    """Whether `parent`, which exists, holds `name` (typed literally, so a
    hidden entry counts): a static directory's child by its definition, a
    resource's own files by its definition, anything else by the parent's
    listing."""
    try:
        node = sh.vfs.resolve(parent, "dir")
        if node.static:
            node.child(sh.ctx, paths.unescape(name), "any")  # NotFound when it is no child of it
            return True
        fixed = node.structural_entries(sh.ctx, link_collections=True)
        if fixed is not None and any(e.name == name for e in fixed):
            return True
        lst = sh.vfs.listing(node, "visit", pages=sh.max_pages)
    except NodeError:
        return False
    return lst.status == Status.OK and any(e.name == name for e in lst.entries)
