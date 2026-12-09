"""Write mode: plan a change as a file, check it, and send it through Cloud Control.

Only a session started with `--write` imports this package (`cli.build`); the
read engine never does, and a test holds that line. The package imports the
read engine (vfs, nodes, paths, model, errors) and nothing imports it back.

    new / update / cp / rm     plan an action: a record and an editable YAML file
    edit, status, drop         change, see and discard planned actions
    push                       the only command that sends a write
    undo                       plan the reverse of an action that succeeded, as actions
                               of the same kind (history.py, identity.py, undo.py)

What the session may send is declared here and nowhere else: `WRITES`, the
three Cloud Control operations that change a resource, pass the guard only
from the write scope the shell opens for a command marked `mutates` (push);
`READS` is what write mode adds to the read allowlist (asking how a request
is doing changes nothing, so `status` may ask outside that scope).
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING

from ..guard import Guard, default_allowlist

if TYPE_CHECKING:
    from ..commands import Command
    from ..shell import Shell
    from ..vfs import VFS

WRITES: frozenset[tuple[str, str]] = frozenset({
    ("cloudcontrol", "CreateResource"),
    ("cloudcontrol", "UpdateResource"),
    ("cloudcontrol", "DeleteResource"),
})
READS: frozenset[tuple[str, str]] = frozenset({
    ("cloudcontrol", "GetResourceRequestStatus"),
})


def guard(session_limit: int | None = 2000) -> Guard:
    """The guard of a write session: the read allowlist and READS, and the
    three WRITES, which it lets through only from a write scope."""
    return Guard(allowlist=default_allowlist() | READS, writes=WRITES,
                 session_limit=session_limit)


class Session:
    """One write session: its action-state directory (store.py), its engine,
    and its commands. `cli.build` makes one when the session was started
    with --write and gives the commands to the shell.

    `directory`: where the planned actions are kept; None: `action-state/`
    in the current directory (store.default_directory), so that whoever
    works there (an agent, with its own file tools) sees the plan beside its
    other files. A directory that already holds a plan is carried on from.
    `interactive`: a person may be at a terminal, so planning commands may
    open an editor."""

    def __init__(self, vfs: "VFS", directory: str | Path | None = None, *, interactive: bool = False):
        from . import commands, store
        from .engine import Engine

        self.interactive = interactive
        self.store = store.Store(store.default_directory() if directory is None else directory)
        self.engine = Engine(vfs.ctx, self.store)
        self.commands: list["Command"] = commands.Commands(self).list()

    def terminal(self, sh: "Shell") -> bool:
        """Whether a person is at a terminal on both ends of this shell."""
        return self.interactive and bool(getattr(sh.out, "isatty", lambda: False)()) and sys.stdin.isatty()

    def banner(self) -> str:
        n = len(self.store.actions())
        there = f" ({n} there already: status)" if n else ""
        return ("Write mode: new, update, cp and rm plan changes; push sends them. "
                f"Planned actions are YAML files in {self.store.dir}{there}.")

    def closing(self) -> str | None:
        """What to say on leaving while something is still planned or running."""
        counts = {s: sum(1 for a in self.store.actions() if a.state == s) for s in ("valid", "accepted")}
        words = ", ".join(f"{n} {s}" for s, n in counts.items() if n)
        return f"cloudfs: {words} left in {self.store.dir} (a --write session on that directory carries on)" \
            if words else None


__all__ = ["WRITES", "READS", "guard", "Session"]
