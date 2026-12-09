"""cd and pwd. Through a link `cd` lands on its target (like cd -P), so the
working directory is always a real path; `cd -` goes back."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..model import UsageError
from .base import GLOB, Args, ArgSpec, Command, Result

if TYPE_CHECKING:
    from ..shell import Shell

PHYSICAL = ArgSpec(short={"P": "physical", "L": "logical"})  # accepted; both mean the same here


def run_cd(sh: "Shell", a: Args, res: Result) -> None:
    if len(a.positional) > 1:
        raise UsageError("usage: cd [PATH]")
    target = a.positional[0] if a.positional else "~"
    if target != "-" and GLOB.search(target):
        found = sh.expand([target])
        if len(found) > 1:
            raise UsageError(f"too many arguments ({target} matches {len(found)} paths)")
        target = found[0]
    if target == "-":
        if sh.prev is None:
            raise UsageError("no previous directory")
        target = sh.prev
    sh.visit(target, res)


def run_pwd(sh: "Shell", a: Args, res: Result) -> None:
    # cd resolves links, so the working directory is always the real path
    # (-P and -L are accepted and mean the same).
    res.output = {"path": sh.cwd}
    res.text = sh.cwd


CD = Command(
    "cd", "cd [PATH]",
    "change directory (no PATH, or ~: your home region;\nthrough a link you land on its target; cd - goes back)",
    run_cd, spec=PHYSICAL, globs=True,
)

PWD = Command("pwd", "pwd", "print the working directory", run_pwd, spec=PHYSICAL)
