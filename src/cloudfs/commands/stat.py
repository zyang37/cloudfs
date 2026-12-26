"""stat and readlink: what an entry is, and where a link points."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from .. import style
from ..guard import GuardError
from ..model import Kind, NodeError, Status, UsageError
from ..nodes import name_tag
from .base import Args, Command, Result

if TYPE_CHECKING:
    from ..shell import Shell


def run_stat(sh: Shell, a: Args, res: Result) -> None:
    outputs, texts = [], []

    def one(t):
        r = Result(command=res.command)
        _stat_one(sh, t, r)
        outputs.append(r.output)
        texts.append(r.text)

    sh.each(sh.expand(a.positional) or [None], res,
            lambda t: (setattr(res, "path", sh.abs_path(t)), one(t)))
    res.output = outputs[0] if len(outputs) == 1 else (outputs or None)
    res.text = "\n\n".join(t for t in texts if t) or None


def _stat_one(sh: Shell, target: str | None, res: Result) -> None:
    logical = sh.abs_path(target)
    res.path = logical
    link = sh.vfs.resolve(logical, "any", follow_last=False)
    node = sh.vfs.resolve(link.target, "any") if link.kind == Kind.LINK and (link.target or "").startswith("/") \
        else link
    lst = sh.exists(node, logical)
    kind = {Kind.DIR: "directory", Kind.RESOURCE: "directory", Kind.FILE: "file", Kind.LINK: "link"}[link.kind]
    out: dict[str, Any] = {"path": logical, "type": kind}
    if link.kind == Kind.LINK:
        out["target"] = link.target
    elif node.path != logical:
        out["canonical"] = node.path
    try:
        out.update({k: v for k, v in node.describe(sh.ctx).items()
                    if k not in ("name", "persisted", "source", "record")})
    except (NodeError, GuardError):
        pass
    if link.kind == Kind.RESOURCE:
        tag = _name_tag(sh, node)
        if tag:
            out["name_tag"] = tag
    if lst is not None and lst.scanned and lst.status == Status.OK:
        n = sum(1 for e in lst.entries if not e.hidden)
        h = len(lst.entries) - n
        out["entries"] = f"{n}{'' if lst.complete else '+'}" + (f" (+{h} hidden: ls -a)" if h else "")
    res.output = out
    res.text = "\n".join(f"{k}: {style.inline(str(v)) if isinstance(v, (str, int, float)) else json.dumps(v, default=str)}"
                         for k, v in out.items())


def _name_tag(sh: Shell, node) -> str | None:
    """The resource's Name tag: from its record when it was read, else from
    its listing entry (a service's summary may keep the tags)."""
    rec = sh.vfs.ctx.index.get_resource(node.path)
    if rec is not None and isinstance(rec.properties, dict):
        tag = name_tag(rec.properties)
        if tag:
            return tag
    e = sh.vfs.ctx.index.entry_at(node.path)
    return name_tag(e.summary) if e is not None else None


def run_readlink(sh: Shell, a: Args, res: Result) -> None:
    if len(a.positional) != 1:
        raise UsageError("usage: readlink PATH")
    res.output = sh.vfs.readlink(sh.abs_path(a.positional[0]))
    res.text = res.output


STAT = Command("stat", "stat PATH...", "what an entry is: type, identity, entry count", run_stat, globs=True)
READLINK = Command("readlink", "readlink PATH", "print where a link points", run_readlink)
