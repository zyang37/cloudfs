"""rel: the known relationships of a resource or of a resource type directory.

What the resource refers to, what refers to it, and the rules about its type,
found in the metadata CloudFS has already read (relations.py). The one
request it can make is reading the resource it names when that is not cached,
as `ls` of it would; the scan itself runs with no request allowed. A path
below a resource (its metadata.json, a link collection) asks about the
resource; a link is followed first.

A relationship is not always a dependency: the links under a resource are the
dependencies, and `rel` shows those and every other reference it can match.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .. import paths, render
from ..guard import Budget
from ..model import UsageError
from ..nodes import CategoryNode, Node, RegionNode, ResourceNode, RootNode, ServiceNode
from .base import Args, ArgSpec, Command, Result

if TYPE_CHECKING:
    from ..shell import Shell


def subject(sh: "Shell", logical: str) -> Node:
    """The resource or the resource type directory `logical` is about: the
    node itself, or the resource it sits under."""
    node = sh.node(logical)
    path = node.path
    while not isinstance(node, (ResourceNode, CategoryNode)):
        if isinstance(node, (RootNode, RegionNode, ServiceNode)) or path == "/":
            raise UsageError(f"{logical}: not a resource or a resource type directory")
        path = paths.parent(path)
        node = sh.vfs.resolve(path, "dir")
    return node


def run(sh: "Shell", a: Args, res: Result) -> None:
    if len(a.positional) > 1:
        raise UsageError("usage: rel [-a] [PATH]")
    logical = sh.abs_path(a.positional[0] if a.positional else None)
    res.path = logical
    node = subject(sh, logical)
    if isinstance(node, ResourceNode):
        node.props(sh.ctx)  # the resource named, read as `ls` of it reads it; nothing else is
    with sh.ctx.scope(Budget(0, label="rel reads what is cached only"), "display"):
        view = sh.vfs.rel_view(logical, node)
    res.output = render.rel_json(view)
    res.text = render.rel_text(view, "all" in a.flags)


REL = Command(
    "rel", "rel [-a] [PATH]",
    "known relationships of a resource or resource type: what it refers to,\n"
    "what refers to it, rules about its type (from what was read so far; -a every row)",
    run, spec=ArgSpec(short={"a": "all"}, long={"--all": "all"}),
)
