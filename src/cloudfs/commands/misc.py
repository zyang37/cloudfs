"""whoami, clear, help, exit, and the unadvertised refresh.

Refresh renders a detached view of the observations it just updated.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .. import render
from ..model import Kind, Status, UsageError
from .base import Args, Command, Result, command_help, help_text

if TYPE_CHECKING:
    from ..shell import Shell


def run_whoami(sh: Shell, a: Args, res: Result) -> None:
    account = sh.ctx.account()
    profile = getattr(sh.ctx.aws, "profile", None)
    res.output = {"account": account, "profile": profile, "home": sh.start}
    res.text = f"account {account}" + (f" (profile {profile})" if profile else "") + f", home {sh.start}"


def run_clear(sh: Shell, a: Args, res: Result) -> None:
    """Like clear(1), and the cloud is read afresh: every cached listing,
    resource and file is dropped, so the next command reads the cloud."""
    if a.positional:
        raise UsageError("usage: clear")
    sh.lookahead.cancel()
    sh.ctx.forget()
    res.clear_screen = True
    res.output = {"cleared": True, "path": sh.cwd}
    # Nothing is re-read here: the next command reads what it needs, as the
    # message says.


def run_help(sh: Shell, a: Args, res: Result) -> None:
    """The help page, or with a command's name (`help ls`, `help ll`) that command's entry."""
    if not a.positional:
        res.output = help_text(sh.command_list, sh.writable)
        res.text = help_text(sh.command_list, sh.writable, sh.color)
        return
    if len(a.positional) > 1:
        raise UsageError("usage: help [COMMAND]")
    name = a.positional[0]
    name = sh.aliases.get(name, name).split()[0]  # ll: ls, quit: exit
    cmd = sh.commands.get(name)
    if cmd is None or cmd.hidden:
        raise UsageError(f"no such command: {a.positional[0]} (help lists them)")
    res.output, res.text = command_help(cmd), command_help(cmd, sh.color)


def run_exit(sh: Shell, a: Args, res: Result) -> None:
    res.exit = True


def run_refresh(sh: Shell, a: Args, res: Result) -> None:
    if len(a.positional) > 1:
        raise UsageError("usage: refresh [PATH]")
    logical = sh.abs_path(a.positional[0] if a.positional else None)
    node = sh.node(logical)
    if node.kind in (Kind.DIR, Kind.RESOURCE):
        lst = sh.vfs.listing(node, "refresh")
        res.output = render.display_json(sh.vfs.directory_view(node, lst, logical))
        if lst.status == Status.OK:
            sh.after_visit(node, lst)
    else:
        res.output = sh.vfs.reader.read(node, {}, refresh=True)
        res.text = render.format_doc(res.output)


WHOAMI = Command("whoami", "whoami", "the account you are looking at", run_whoami)
CLEAR = Command("clear", "clear", "clear the screen and read the cloud afresh (drops cached results)", run_clear)
HELP = Command("help", "help [COMMAND]", "", run_help)
EXIT = Command("exit", "exit", "", run_exit)  # `quit` too: commands.ALIASES
REFRESH = Command("refresh", "refresh [PATH]", "", run_refresh, hidden=True)  # kept for scripts
