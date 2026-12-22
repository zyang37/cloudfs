"""The shell's commands, in the order `help` lists them.

To add a command: write a module with a `Command` (see base.py: its options,
its usage line, and `run(sh, args, res)`), and list it in COMMANDS. The shell
dispatches by name, sizes the request budget from what the command declares
(`walks`, `globs`), and prints what it puts in the Result. A spelling that
stands for another command line goes in ALIASES.

The commands of write mode are not here: they live in cloudfs/write/, which
only a session started with --write imports (cli.build). WRITE_NAMES is just
their names, so a read-only session can answer "this session is read-only"
instead of "command not found".
"""

from __future__ import annotations

from .base import Args, ArgSpec, Command, Result, command_help, help_text, parse
from .cat import CAT
from .cd import CD, PWD
from .find import FIND
from .grep import GREP
from .history import HISTORY
from .ls import LS
from .misc import CLEAR, EXIT, HELP, REFRESH, WHOAMI
from .rel import REL
from .stat import READLINK, STAT
from .tree import TREE

COMMANDS: list[Command] = [LS, CD, CAT, TREE, FIND, GREP, PWD, STAT, READLINK, REL, HISTORY, WHOAMI, CLEAR, HELP,
                           EXIT, REFRESH]

# The commands of write mode (cloudfs/write/commands.py), by name only.
WRITE_NAMES: tuple[str, ...] = ("new", "update", "cp", "rm", "edit", "status", "push", "drop", "undo")

# A first word that stands for another command line; the rest of the line follows it.
ALIASES: dict[str, str] = {"quit": "exit", "ll": "ls -l", "dir": "ls", "?": "help", "--help": "help", "-h": "help"}

__all__ = ["Args", "ArgSpec", "Command", "Result", "ALIASES", "COMMANDS", "WRITE_NAMES", "command_help", "help_text", "parse"]
