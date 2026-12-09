"""Open an action's file in the user's editor.

The whole of the terminal path: a planning command at an interactive shell
runs `$VISUAL` or `$EDITOR` (else vi) on the file and checks the action when
the editor closes. Everywhere else (exec, a pipe, an agent) the command
prints the file's path instead and the next `status` or `push` checks it;
which of the two happens is decided by the session (`Session.terminal`), and
everything after the edit is the same code.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path


def command() -> list[str]:
    """The editor to run, as argv: $VISUAL, else $EDITOR, else vi. The value
    may carry arguments ("code --wait")."""
    for var in ("VISUAL", "EDITOR"):
        value = os.environ.get(var, "").strip()
        if value:
            try:
                return shlex.split(value)
            except ValueError:
                return [value]
    return ["vi"]


def edit(path: str | Path) -> str | None:
    """Run the editor on `path` and wait for it to close. None when it ran;
    otherwise why it could not (the action is planned all the same: the
    caller says where the file is)."""
    argv = [*command(), str(path)]
    try:
        code = subprocess.call(argv)
    except OSError as exc:
        return f"could not run {argv[0]}: {exc.strerror or exc} (set EDITOR)"
    return None if code == 0 else f"{argv[0]} exited with status {code}"


__all__ = ["command", "edit"]
