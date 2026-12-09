"""A CloudFS path -> the region, resource type and identifier a write needs.

Nothing here parses paths: `VFS.resolve` (the read engine's own resolver)
walks the tree, and the node it ends on already knows its region and Cloud
Control type:

    /us-east-1/logs/log-groups            CategoryNode  -> a type in a region: where a create goes
    /us-east-1/logs/log-groups/app        ResourceNode  -> one resource: update, delete, copy source
    /us-east-1/sqs/orders/metadata.json   a file of a resource: `update` takes it as the resource
    /us-east-1/ec2/instances/i-1/volumes/vol-9   a link: refused, the message names its target
    /global/iam/users/ann                 a global service: requests go to the home region

Resolution is structural (no request for a type or a resource path): a
resource path resolves whether or not the resource exists, which is what a
create's destination needs.

Two ways to name a target. A path the user gave must name the type directory
or the resource itself (`inside_ok` lets `update` take a resource's own file
too). With no path the working directory is climbed to the resource it is
inside, or to its type directory.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .. import paths
from ..model import Kind, UsageError
from ..nodes import CategoryNode, ResourceDef, ResourceNode, ServiceNode
from ..vfs import VFS, Ctx


class Refused(UsageError):
    """Write mode will not plan this; the message says why and what to do."""


class NoTarget(Refused):
    """The path names no resource type (/, a region, a service with several types)."""


@dataclass
class Target:
    path: str                 # canonical path of the type directory or the resource
    kind: str                 # "type" | "resource"
    region: str               # where the Cloud Control request goes
    scope: str                # the first path segment: a region, or "global"
    service: str
    category: str
    type_name: str
    name: str | None = None   # a resource's display name (the last path segment, unescaped)
    node: Any = None
    known: str | None = None  # the identifier, when the journal already holds it (`of`): no node to ask

    def identifier(self, ctx: Ctx) -> str:
        """The Cloud Control identifier of the resource: from the cached
        listing, else derived from the name by the type's definition (may
        take a request: an SQS queue URL needs the account id)."""
        assert self.kind == "resource"
        return self.known if self.known is not None else self.node.identifier(ctx)

    def type_dir(self) -> str:
        return self.path if self.kind == "type" else paths.parent(self.path)

    def place(self) -> str:
        """Where the requests go, as a template header says it."""
        return self.region if self.scope == self.region else f"{self.scope}; requests go to {self.region}"



def _example(vfs: VFS) -> str:
    home = vfs.ctx.aws.home_region
    return f"{paths.join(home, 'sqs')} or {paths.join(home, 'logs', 'log-groups', 'app')}"


def _no_target(vfs: VFS, node, logical: str) -> NoTarget:
    if isinstance(node, ServiceNode):
        types = [c.category for c in node.service.categories if isinstance(c, ResourceDef)]
        if types:
            shown = ", ".join(paths.child(logical, t) for t in types[:4]) + (", ..." if len(types) > 4 else "")
            return NoTarget(f"{logical} has {len(types)} resource types: name one ({shown})")
    return NoTarget(f"{logical}: name a type directory or a resource (such as {_example(vfs)})")


def _target(node) -> Target:
    rdef = node.rdef
    common = dict(region=node.region, scope=paths.split(node.path)[0], service=rdef.service, category=rdef.category,
                  type_name=rdef.type_name, node=node)
    if isinstance(node, CategoryNode):
        return Target(path=node.path, kind="type", **common)
    return Target(path=node.path, kind="resource", name=node.display_name, **common)


def _climb(vfs: VFS, node, logical: str) -> tuple[Any, list[str]]:
    """The nearest resource or type directory at or above `node`, and the
    names passed on the way up."""
    inside: list[str] = []
    canonical = paths.split(node.path)
    top = node
    while not isinstance(node, (CategoryNode, ResourceNode)):
        if len(canonical) <= 1:
            raise _no_target(vfs, top, logical)
        inside.insert(0, paths.unescape(canonical.pop()))
        node = vfs.resolve(paths.join(*canonical), "dir")
        canonical = paths.split(node.path)
    return node, inside


def named(vfs: VFS, logical: str, *, inside_ok: bool = False) -> Target:
    """The target a path the user gave names: a type directory or a
    resource. A link is refused (its target is the thing to name), and so is
    anything inside a resource; `inside_ok` takes the resource's
    configuration file (`metadata.json`) as the resource."""
    node = vfs.resolve(logical, "any", follow_last=False)
    if node.kind == Kind.LINK:
        to = f" to {node.target}: name that path" if node.target else ""
        raise Refused(f"{logical} is a link{to}")
    if isinstance(node, (CategoryNode, ResourceNode)):
        return _target(node)
    owner, inside = _climb(vfs, node, logical)
    if isinstance(owner, CategoryNode):  # nothing lies between a type directory and its resources
        raise _no_target(vfs, node, logical)
    if inside_ok and node.kind == Kind.FILE and inside == [owner.config_file(vfs.ctx)]:
        return _target(owner)
    raise Refused(f"{logical} is inside the resource {owner.path}: name {owner.path}")


def here(vfs: VFS, cwd: str) -> Target:
    """The target the working directory stands for: the resource it is
    inside, or its type directory."""
    node = vfs.resolve(cwd, "dir")
    owner, _ = _climb(vfs, node, cwd)
    return _target(owner)


def of(action: Any, path: str, identifier: str | None = None) -> Target:
    """The target of a resource the journal already knows: an earlier
    action's place in the tree (region, service, type), at `path`. With
    `identifier` it is that resource; without, `path` is its type directory
    (where a create goes). Nothing is resolved and nothing is asked: a
    resource that was deleted has no node, and its record says all of this."""
    return Target(path=path, kind="type" if identifier is None else "resource", region=action.region,
                  scope=action.scope, service=action.service, category=action.category, type_name=action.type_name,
                  known=identifier)


__all__ = ["Target", "Refused", "NoTarget", "named", "here", "of"]
