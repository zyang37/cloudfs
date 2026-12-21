"""ls: names, one per line (in the interactive shell on a terminal: in
columns and in color, unless -1); -l facts; -a hidden entries; -R recursive;
-d the directory itself. Several PATHs: each failure is reported, the rest still run.
Text and JSON render the same detached view prepared by the VFS."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .. import paths, render, walk
from ..model import Kind
from .base import Args, ArgSpec, Command, Result

if TYPE_CHECKING:
    from ..shell import Shell


def run(sh: Shell, a: Args, res: Result) -> None:
    targets = sh.expand(a.positional) or [None]
    long, show_all = "long" in a.flags, "all" in a.flags
    # The interactive shell on a terminal: names in columns, in color (-1: one a line).
    width = None if long or "one" in a.flags else sh.columns()
    color = not long and sh.color
    mode = "refresh" if "refresh" in a.flags else "next" if "next" in a.flags else "visit"
    texts: list = [None] * len(targets)    # by target, whatever order they are listed in
    outputs: list = [None] * len(targets)
    stops: list[str] = []
    work = list(enumerate(targets))
    if sh.ctx.explorer is not None and len(targets) > 1 and mode == "visit" and "directory" not in a.flags:
        # Check indexed regions first under a shared budget, preserving output order.
        sh.vfs.discovery.prime([sh.abs_path(t) for t in targets], mode)
        missing = set(sh.ctx.explorer.regions_without_index())
        if missing:
            work.sort(key=lambda it: (paths.split(sh.abs_path(it[1])) or [""])[0] in missing)
    slots = iter(i for i, _ in work)

    def one(t):
        i = next(slots)
        logical = sh.abs_path(t)
        res.path = logical
        node = sh.node(logical)
        if node.kind not in (Kind.DIR, Kind.RESOURCE):
            outputs[i] = sh.vfs.stat(logical)
            texts[i] = render.ls_file_line(sh.vfs.file_view(logical, node, t), long)
            return
        if "directory" in a.flags:  # ls -d: the directory itself, not its contents
            sh.exists(node, logical)
            name = ((t if t is not None else ".").rstrip("/") or "/").rstrip("/") + "/"
            outputs[i] = {"path": logical, "type": "directory"}
            d = sh.vfs.file_view(logical, node).detail if long else ""
            texts[i] = f"{d}  {name}" if d else name
            return
        if "recursive" in a.flags:
            sh.exists(node, logical)
            text, out, stopped, skipped = walk.ls_recursive(sh.vfs, node, logical, long, show_all, sh.max_pages,
                                                            home=sh.start, width=width, color=color)
            stops.extend(f"{p}: {walk.brief(e)}" for p, e in skipped)  # could not list it; the rest is shown
            if stopped:
                stops.append(f"{logical}: stopped early: {stopped}" if len(targets) > 1
                             else f"stopped early: {stopped}")
            texts[i] = text
            outputs[i] = out
            return
        lst = sh.listing(node, logical, mode)
        view = sh.vfs.directory_view(node, lst, logical)
        outputs[i] = render.display_json(view, show_all)
        body = render.ls_text(view, long, show_all, width, color, discovering=sh.discovering)
        texts[i] = f"{logical}:\n{body}" if len(targets) > 1 else body
        sh.after_visit(node, lst)

    sh.each([t for _, t in work], res, one)
    texts = [t for t in texts if t is not None]
    outputs = [o for o in outputs if o is not None]
    res.output = outputs[0] if len(outputs) == 1 else (outputs or None)
    res.text = ("\n" if "directory" in a.flags else "\n\n").join(t for t in texts if t) or None
    if stops:  # what it printed is a prefix of the whole
        res.ok = False
        res.error = "\n".join(([res.error] if res.error else []) + stops)
        res.detail = "\n".join(([res.detail] if res.detail else []) + stops)


LS = Command(
    "ls", "ls [-l] [-a] [-R] [-d] [PATH]",
    "list a directory (-l details: Name tag, state, counts; -a hidden entries,\n-R recursive, -d the directory itself)",
    run,
    spec=ArgSpec(short={"l": "long", "a": "all", "A": "all", "R": "recursive", "d": "directory", "1": "one", "F": None},
                 long={"--long": "long", "--all": "all", "--recursive": "recursive", "--directory": "directory",
                       "--refresh": "refresh", "--next": "next"}),
    globs=True, walks=lambda a: "recursive" in a.flags,
)
