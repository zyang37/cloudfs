"""What a shell command is: a name, its options, a line of help, and a run
function that fills a Result.

A command declares the options it takes (`ArgSpec`) and the one generic
`parse` reads them Unix-style; a command whose options have a shape of their
own (grep's) gives its own parser. The shell only dispatches: it looks the
command up, parses, sizes the request budget from what the command declares,
and runs it. Nothing in the shell names a command.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .. import style
from ..globbing import GLOB
from ..model import UsageError

if TYPE_CHECKING:
    from ..shell import Shell


@dataclass
class Result:
    command: str
    ok: bool = True
    error: str | None = None
    output: Any = None          # command-specific: document, stat dict, target, listing
    text: str | None = None     # text rendering of output
    exit: bool = False
    json: bool = False          # this command asked for --json
    name: str | None = None     # the command name, for error messages ("ls: ...")
    path: str | None = None     # the path the command was working on (for error messages)
    detail: str | None = None   # the underlying error (API code and message), JSON only
    clear_screen: bool = False  # `clear`: wipe the terminal (text output to a terminal only)

    @property
    def status(self) -> int:
        """An exit status, as grep's: 0 ok, 1 nothing to say (no line
        selected), 2 an error or an early stop."""
        return 0 if self.ok else 2 if self.error else 1

    @property
    def why(self) -> str:
        """The plain message and the underlying detail, lower-cased (for tests)."""
        return f"{self.error or ''} {self.detail or ''}".lower()

    def to_json(self) -> dict[str, Any]:
        out = {"command": self.command, "ok": self.ok, "error": self.error, "output": self.output}
        if self.detail and self.detail != self.error:
            out["detail"] = self.detail
        return out


@dataclass
class Args:
    positional: list[str] = field(default_factory=list)
    flags: set[str] = field(default_factory=set)
    values: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ArgSpec:
    """A command's options.

    `short`: letter -> flag name (None: accepted and ignored, like ls -1);
    `long`: "--word" -> flag name; `values`: options that take the next token
    or --opt=value, "--since" -> "since", and find's single-dash words,
    "-name" -> "name". Specs combine with `|` (the right one wins)."""

    short: dict[str, str | None] = field(default_factory=dict)
    long: dict[str, str | None] = field(default_factory=dict)
    values: dict[str, str] = field(default_factory=dict)

    def __or__(self, other: ArgSpec) -> ArgSpec:
        return ArgSpec({**self.short, **other.short}, {**self.long, **other.long}, {**self.values, **other.values})


# What every command takes.
COMMON = ArgSpec(short={"h": "help"}, long={"--help": "help", "--json": "json"})


def parse(tokens: list[str], spec: ArgSpec = COMMON) -> Args:
    """Unix-style: --long flags, --opt=value or --opt value, bundled short
    flags (-la), find's -name X; "--" ends the options, "-" is an operand."""
    a = Args()
    it = iter(tokens)
    for t in it:
        if t == "--":
            a.positional.extend(it)
            break
        if t in spec.values:
            try:
                a.values[spec.values[t]] = next(it)
            except StopIteration:
                raise UsageError(f"{t} needs a value") from None
        elif "=" in t and t.split("=", 1)[0] in spec.values:
            k, v = t.split("=", 1)
            a.values[spec.values[k]] = v
        elif t in spec.long:
            if spec.long[t]:
                a.flags.add(spec.long[t])
        elif t.startswith("--") and len(t) > 2:
            raise UsageError(f"unknown option {t}")
        elif t.startswith("-") and len(t) > 1:
            for ch in t[1:]:
                if ch not in spec.short:
                    raise UsageError(f"invalid option -- '{ch}'")
                if spec.short[ch]:
                    a.flags.add(spec.short[ch])
        else:
            a.positional.append(t)
    return a


Run = Callable[["Shell", Args, Result], None]


@dataclass
class Command:
    """One shell command.

    `usage` is the synopsis `help` prints ("ls [-l] [-a] [-R] [-d] [PATH]"),
    `summary` the words beside it (several lines allowed; empty: listed by
    name only, like help and exit). `spec` adds the command's options to
    COMMON's (-h/--help, --json); `parse`, if given, replaces the generic
    parser. `globs`: PATH operands are glob-expanded (the command calls
    sh.expand), and a glob gets the walk budget. `walks`: whether a call gets
    the walk budget instead of the command budget (find and grep always,
    ls with -R), given its parsed Args. `mutates`: the command sends writes
    to the cloud: the shell runs it inside the write scope (guard.py), the
    only place a declared write passes, and does not resume look-ahead after
    it (what look-ahead would read is what just changed)."""

    name: str
    usage: str
    summary: str
    run: Run
    spec: ArgSpec = field(default_factory=ArgSpec)
    parse: Callable[[list[str]], Args] | None = None
    globs: bool = False
    walks: bool | Callable[[Args], bool] = False
    hidden: bool = False  # kept for scripts; not in `help`
    mutates: bool = False

    def args(self, tokens: list[str]) -> Args:
        if self.parse is not None:
            return self.parse(tokens)
        return parse(tokens, COMMON | self.spec)

    def needs_walk_budget(self, a: Args) -> bool:
        w = self.walks(a) if callable(self.walks) else self.walks
        return bool(w) or (self.globs and any(GLOB.search(p) for p in a.positional))


# --------------------------------------------------------------------------
# help: assembled from the commands, so a new one appears by being listed
# --------------------------------------------------------------------------
HELP_HEAD = "cloudfs: your cloud as a read-only file system."
HELP_HEAD_WRITE = "cloudfs: your cloud as a file system. Write mode: changes are planned first, and only push sends them."
HELP_FOOT = """\
Paths look like /us-east-1/ec2/instances/i-0abc/volumes or /us-east-1/s3/my-bucket/logs.
*, ? and [...] in paths match names, as in a shell: '/*/sqs' is sqs in every region.
ls -la shows hidden directories, including empty and unindexed ones. "At least N" is a lower bound.
ls --refresh checks listings directly. ls --next loads more pages.
"Not checked" means the request budget ran out before that directory was looked at.
{changes}
Metric files accept --since 15m --period 60 --stat Average. Add --json for JSON.
history shows what CloudTrail recorded for where you are (last 24h; --since 7d, --action 'Delete*', --user U).
Add --debug anywhere (cfs --debug ls) to see every AWS call, printed on stderr."""
READ_ONLY_LINE = "Nothing can be changed, and object bodies and queue messages are never read."
WRITE_LINE = ("new, update, cp and rm plan a change as a YAML file you edit; status says whether each is valid; "
              "push sends them\nthrough Cloud Control. undo N plans the reverse of a pushed action: settings and "
              "what refers to what,\nnot what a deleted resource held. "
              "Object bodies and queue messages are never read or written.")
COLUMN = 29  # where the summary starts


def help_text(commands: list[Command], writable: bool = False, color: bool = False) -> str:
    """The help page of this kind of session: the head and the line on what
    may change differ in a write session (the commands themselves are the
    ones the session was given). `color`: a terminal's, usages bold and the notes dim."""
    lines = [HELP_HEAD_WRITE if writable else HELP_HEAD, ""]
    bare: list[str] = []
    for c in commands:
        if c.hidden:
            continue
        if not c.summary:
            bare.append(c.name)
            continue
        lines += _entry(c, color)
    if bare:
        lines.append("  " + ", ".join(bare))
    foot = HELP_FOOT.format(changes=WRITE_LINE if writable else READ_ONLY_LINE)
    return "\n".join([*lines, "", style.paint(style.DIM, foot) if color else foot])


def _entry(c: Command, color: bool = False) -> list[str]:
    """A command's lines in the help page: its usage, then its summary from COLUMN."""
    desc = c.summary.splitlines() or [""]
    usage = style.paint(style.BOLD, c.usage) if color else c.usage
    if len(c.usage) <= COLUMN - 4:
        lines = [f"  {usage}{' ' * (COLUMN - 2 - len(c.usage))}{desc[0]}".rstrip()]
    else:
        lines = [f"  {usage}", " " * COLUMN + desc[0]]
    return lines + [" " * COLUMN + d for d in desc[1:]]


def command_help(c: Command, color: bool = False) -> str:
    """`help CMD` and `CMD --help`: that command's entry of the help page, not the whole page."""
    usage = style.paint(style.BOLD, c.usage) if color else c.usage
    return "\n".join([usage, *("  " + d for d in c.summary.splitlines()), "", "help lists every command."])
