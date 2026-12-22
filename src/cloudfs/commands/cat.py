"""cat: a file's text: a resource's configuration, an object's metadata
(HeadObject, never the body), or a metric read (--since, --period, --stat).

`cat RESOURCE` prints the resource's configuration file (metadata.json): a
resource is a directory here, and what a user asking to see it wants is that
file. Users typed it in every round, and the hint that named the file cost
them a second command each time. Any other directory is still a directory."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .. import paths, render, style
from ..model import IsADirectory, Kind, UsageError
from .base import Args, ArgSpec, Command, Result

if TYPE_CHECKING:
    from ..shell import Shell


def run(sh: Shell, a: Args, res: Result) -> None:
    if not a.positional:
        raise UsageError("usage: cat PATH [--since 15m] [--period 60] [--stat Average]")
    docs, texts = [], []
    targets = sh.expand(a.positional)

    def one(t):
        logical = sh.abs_path(t)
        res.path = logical
        node = sh.vfs.resolve(logical, "file")
        if node.kind in (Kind.DIR, Kind.RESOURCE):
            sh.exists(node, logical)  # a missing resource is not "a directory"
            name = node.config_file(sh.ctx) if node.kind == Kind.RESOURCE else None
            if name is None:
                raise IsADirectory(sh.config_hint(node, logical))
            node = sh.vfs.resolve(paths.child(logical, name), "file")  # the resource's configuration
        if node.kind == Kind.LINK and node.target and node.target.startswith("/"):
            raise IsADirectory(f"{logical}: is a directory (it points to {node.target})")
        doc = sh.vfs.reader.read(node, a.values, refresh="refresh" in a.flags)
        docs.append(doc)
        text = render.format_doc(doc)
        if sh.color and isinstance(doc, (dict, list)):  # the interactive shell on a terminal
            text = style.json_colors(text)
        # Several files: each under a header, as head and tail print them

        texts.append(f"==> {t} <==\n{text}" if len(targets) > 1 else text)

    sh.each(targets, res, one)
    res.output = docs[0] if len(docs) == 1 else (docs or None)
    res.text = ("\n\n" if len(targets) > 1 else "\n").join(texts) or None


CAT = Command(
    "cat", "cat PATH", "print a file, or a resource's configuration (its metadata.json); an object's metadata", run,
    spec=ArgSpec(long={"--refresh": "refresh"},
                 values={"--since": "since", "--period": "period", "--stat": "stat", "--start": "start",
                         "--end": "end"}),
    globs=True,
)
