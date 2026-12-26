"""The session: shell-like commands over the cloud file system.

Commands print only their own output, like a normal shell: `cd` prints nothing,
`ls` prints names, `cat` prints a file, errors print `cmd: message`.

The commands themselves live in cloudfs.commands; this module keeps the
session (working directory, budgets, look-ahead), dispatches a line to its
command, and holds what every command needs: resolving the paths it was
given, globbing them, checking that a directory exists, wording errors.
The background scheduler observes which directories a command used."""

from __future__ import annotations

import difflib
import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TextIO

from . import globbing, paths, render, style
from .commands import ALIASES, COMMANDS, WRITE_NAMES, Args, Command, Result, command_help
from .errors import NEEDS, identify_error
from .guard import Budget, BudgetExceeded, GuardError
from .model import Denied, IsADirectory, Kind, NodeError, NotADirectory, NotFound, Status, Unavailable, UsageError
from .nodes import GLOBAL, GLOBAL_SERVICES, Node, ServiceNode
from .prefetch import Lookahead, Signal
from .scheduler import Scheduler
from .vfs import VFS

API_TEXT = re.compile(r"^[A-Z][A-Za-z0-9]+: [A-Za-z0-9.]+(: |$)")  # errors.classify's "Op: Code: msg"

# Errors the way a file system words them (Shell.plain). NotFound is worded
# apart, with its hints. The second element: whether CloudFS's own hint is
# appended (never for the kinds whose message is the API's).
FS_WORDS: dict[type, tuple[str, bool]] = {
    Denied: ("Permission denied", False),
    Unavailable: ("Not available in this region", True),
    NotADirectory: ("Not a directory", False),
    IsADirectory: ("Is a directory", True),
}
READ_ONLY = "this session is read-only (start cfs with --write)"

__all__ = ["Shell", "Result", "Args", "load_state", "save_state"]


def load_state(path: str | Path | None) -> dict[str, Any] | None:
    """A session file's contents (`Shell.state`), for `Shell.restore_state`;
    None when there is no file yet, or it cannot be read."""
    if not path or not Path(path).exists():
        return None
    try:
        state = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) else None


def save_state(path: str | Path, state: dict[str, Any]) -> None:
    """Write a session file, whole or not at all: a process killed while
    writing leaves the file as it was."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, path)


class SessionIdentityError(ValueError):
    """The saved session does not belong to the verified caller."""


class Shell:
    def __init__(self, vfs: VFS, *, start: str = "/", lookahead: Lookahead | Scheduler | None = None,
                 command_budget: int = 200, json_mode: bool = False,
                 out: TextIO | None = None, walk_budget: int = 200, max_pages: int = 10,
                 commands: list[Command] | None = None, writable: bool = False, err: TextIO | None = None,
                 startup_budget: Budget | None = None):
        self.vfs = vfs
        self.ctx = vfs.ctx
        self.guard = vfs.ctx.guard
        self.start = paths.normalize(start)   # the home directory: your region
        self.cwd = "/"
        self.cwd_node: Node = vfs.root
        self.prev: str | None = None
        self.lookahead = lookahead or Lookahead(vfs, 0)
        self._startup_budget = startup_budget
        self.command_budget = command_budget
        self.walk_budget = walk_budget
        self.max_pages = max_pages
        self.json_mode = json_mode
        self.out = out or sys.stdout
        self.err = err or sys.stderr  # where --debug on one command prints its AWS calls
        self.command_list: list[Command] = list(commands if commands is not None else COMMANDS)
        self.commands: dict[str, Command] = {c.name: c for c in self.command_list}  # dispatch and completion
        self.aliases = dict(ALIASES)  # a spelling -> the command line it stands for
        # A session started with --write: its commands include the ones that
        # plan and send changes, and its guard knows the writes (cli.build).
        self.writable = bool(writable)
        self.write: Any = None  # the write session, when cli.build made one; nothing in the shell uses it
        # What a command keeps from one run to its next, by command name
        # (`history --next` carries on from where it stopped). JSON-able
        # values only: `exec --session` saves it with the working directory,
        # so a command run as its own process carries on too.
        self.memo: dict[str, Any] = {}
        # The interactive shell (cli.repl) sets it: on a terminal, its prompt
        # is colored and plain `ls` prints names in columns. exec and serve
        # never do, so what they print does not depend on a terminal.
        self.interactive = False

    @property
    def prompt(self) -> str:
        """The prompt of this session where it stands: `cloudfs:/us-east-1$ `,
        `cloudfs[write]:...` in write mode. The interactive shell reads at
        it (cli.prompt, in color through styled_prompt); a served session
        echoes it before a command's output (serve.py)."""
        return style.prompt(self.cwd, self.writable)

    def styled_prompt(self, wrap: bool = False) -> str:
        """The prompt, colored when `color` says so (the text is the same).
        `wrap`: readline reads at it (style.paint)."""
        return style.prompt(self.cwd, self.writable, color=self.color, wrap=wrap)

    @property
    def color(self) -> bool:
        """Whether the interactive shell colors what it prints: style.want_color
        of the stream it writes to. Never outside the interactive shell."""
        return self.interactive and style.want_color(self.out)

    def columns(self) -> int | None:
        """The terminal's width when the interactive shell writes to one
        (plain `ls` then prints names in columns), else None."""
        if not (self.interactive and style.isatty(self.out)):
            return None
        return shutil.get_terminal_size().columns

    # --- running commands -------------------------------------------------
    def startup(self) -> Result:
        """Open the session at the home directory. Prints nothing: like a shell."""
        res = Result(command="startup")
        info: dict[str, Any] = {"home": self.start}
        with self._command(res):
            try:
                info["account"] = self.ctx.account()
                info["profile"] = getattr(self.ctx.aws, "profile", None)
            except Exception as exc:  # noqa: BLE001 - shown, session continues
                res.ok, res.error = False, identify_error(exc)
            try:
                self.visit(self.start, res)
            except (NodeError, GuardError, UsageError) as exc:
                res.ok, res.error = False, str(exc)
        info["writable"] = self.writable
        res.output = info
        return res

    def restore(self, cwd: str, prev: str | None = None, memo: dict[str, Any] | None = None,
                *, prefetch_state: dict | None = None) -> None:
        """Resume a session at `cwd` without scanning it, with what commands
        kept (`memo`). Falls back to / if the path no longer resolves."""
        self.memo = dict(memo or {})
        with self._command():
            try:
                node = self.vfs.resolve(paths.normalize(cwd), "dir")
                if node.kind in (Kind.DIR, Kind.RESOURCE):
                    self.cwd, self.cwd_node = node.path, node  # a saved path through a link resumes at its target
                self.prev = prev
                if isinstance(self.lookahead, Scheduler):
                    self.lookahead.restore_state(prefetch_state)
            except (NodeError, GuardError):
                pass

    def state(self) -> dict[str, Any]:
        """What a later process needs to carry this session on (JSON-able):
        `exec --session` and a served session save it after their commands."""
        return {"cache_identity": self.ctx.cache_namespace, "cwd": self.cwd, "prev": self.prev, "memo": self.memo,
                "prefetch": self.lookahead.state() if isinstance(self.lookahead, Scheduler) else None}

    def restore_state(self, state: dict[str, Any]) -> None:
        """Carry on from a saved `state()`."""
        if self.ctx.cache_namespace is not None and state.get("cache_identity") != self.ctx.cache_namespace:
            raise SessionIdentityError("Cannot verify this session belongs to the current AWS identity. Start a new session.")
        self.restore(state.get("cwd", "/"), state.get("prev"), state.get("memo"),
                     prefetch_state=state.get("prefetch"))

    def run(self, line: str) -> Result:
        line = line.strip()
        res = Result(command=line)
        if not line:
            return res
        try:
            tokens = shlex.split(line)
        except ValueError as exc:
            res.ok, res.error = False, f"cannot parse: {exc}"
            return res
        if tokens[0] in self.aliases:
            tokens = self.aliases[tokens[0]].split() + tokens[1:]
        name, rest = tokens[0], tokens[1:]
        res.name = name
        json_flag = "--json" in rest
        # --debug on one command: print its AWS calls (like starting cfs with --debug).
        once = None
        if "--debug" in rest:
            rest = [t for t in rest if t != "--debug"]
            if not any(hasattr(x, "command_done") for x in self.guard.listeners):
                from .debug import DebugLog

                once = DebugLog(self.err)
                self.guard.listeners.append(once)
        t0 = time.monotonic()
        cmd = self.commands.get(name)
        wrote = cmd is not None and cmd.mutates  # the command sends changes
        try:
            with self._command(res, wrote=wrote):
                try:
                    if cmd is None:
                        raise UsageError(READ_ONLY if name in WRITE_NAMES and not self.writable
                                         else self.not_a_command(name))
                    args = cmd.args(rest)
                    if cmd.needs_walk_budget(args):  # find, grep, ls -R, a glob: more requests allowed
                        self.guard.set_budget(self._budget(self.walk_budget))
                    if "help" in args.flags:
                        res.output, res.text = command_help(cmd), command_help(cmd, self.color)
                    elif cmd.mutates:
                        if not self.writable:
                            raise UsageError(READ_ONLY)
                        # The one place a declared write passes the guard: this
                        # command's own thread, for as long as it runs.
                        with self.ctx.scope(self.guard.budget, "write", writes=True):
                            cmd.run(self, args, res)
                    else:
                        cmd.run(self, args, res)
                except (NodeError, GuardError, UsageError) as exc:
                    res.ok, res.error = False, self.plain(exc, res.path)
                    res.detail = str(exc)
                except Exception as exc:  # noqa: BLE001 - the session survives
                    res.ok, res.error = False, f"internal error: {type(exc).__name__}: {exc}"
                self._unchecked_note(res, res.path or self.cwd)
                self._partial_note(res)
                self._debug_summary(name, time.monotonic() - t0)
        finally:  # ^C too: --debug on one command never outlives it
            if once is not None:
                self.guard.listeners.remove(once)
        res.json = res.json or json_flag
        # Not after `clear` (the next command reads afresh), nor after a command
        # that wrote (what look-ahead would read is what just changed).
        if isinstance(self.lookahead, Scheduler) and not res.exit and not res.clear_screen and not wrote:
            self.lookahead.resume()  # a command that showed no directory: go on from the last visit
        return res

    def _debug_summary(self, name: str, seconds: float) -> None:
        """--debug: one closing line per command, so a command answered from
        the cache does not look like --debug failed."""
        listeners = [x for x in self.guard.listeners if hasattr(x, "command_done")]
        if not listeners:
            return
        n = self.guard.command_calls
        reads = self.ctx.cache_reads
        note = None
        if reads:
            age = render._age(min(reads))  # the oldest cached result this command used
            note = f"answered from the cache, read {age} ago" if not n else f"plus cached results read {age} ago"
        # Report the scheduler state observed by this command.
        table = getattr(self.lookahead, "debug_line", lambda: None)()
        for x in listeners:
            x.command_done(n, seconds, note)
            if table:
                x.say(table)

    def plain(self, exc: Exception, path: str | None) -> str:
        """Errors the way a file system words them; the API detail goes to
        JSON output (`detail`), not the terminal."""
        if path is None:
            return str(exc)
        text = str(exc)
        # Keep CloudFS's own hints ("bucket … is homed in us-east-1", "no keys
        # with this prefix"); drop raw API errors and restatements of the path.
        raw = getattr(exc, "api", False) or bool(API_TEXT.match(text)) or "HandlerErrorCode" in text
        hint = "" if raw or text.lower().startswith(("no such", "not found", "not a dir", "is a dir")) \
            else f" ({text})"
        if isinstance(exc, NotFound):
            msg = f"{path}: No such file or directory"
            segs = paths.split(path)
            first = segs[0] if segs else ""
            if first in GLOBAL_SERVICES:
                return msg + f" ({first} is global: try {paths.join(GLOBAL, *segs)})"
            if first in self.ctx.services_by_name:
                home = paths.split(self.start)[0] if self.start != "/" else "us-east-1"
                return msg + f" (regions come first: try {paths.join(home, *segs)})"
            if len(segs) > 1 and segs[1] in GLOBAL_SERVICES and first != GLOBAL:
                return msg + f" ({segs[1]} is global, not regional: try {paths.join(GLOBAL, *segs[1:])})"
            if not hint:
                near = self.near_miss(path)
                if near:
                    return msg + f" (did you mean {near}?)"
            return msg + hint
        if isinstance(exc, Denied):  # with the IAM action it needed, when the request said
            needs = NEEDS.search(text)
            return f"{path}: Permission denied" + (f" (needs {needs.group(1)})" if needs else "")
        for kind, (words, hinted) in FS_WORDS.items():
            if isinstance(exc, kind):
                return f"{path}: {words}" + (hint if hinted else "")
        return str(exc)

    def not_a_command(self, name: str) -> str:
        """`lss`: command not found, with the closest command or alias when there is one."""
        known = [c.name for c in self.command_list if not c.hidden] + [a for a in self.aliases if a.isalpha()]
        near = difflib.get_close_matches(name, known, n=1, cutoff=0.6)
        return f"command not found (did you mean {near[0]}?)" if near else "command not found (try help)"

    @property
    def discovering(self) -> bool:
        """Background reads are running (shell and serve, unless --prefetch off or --prefetch-rate 0),
        so a listing can grow between two `ls`."""
        return isinstance(self.lookahead, Scheduler) and self.lookahead.enabled

    def near_miss(self, path: str) -> str | None:
        """A path that is there, for one that is not: a close spelling of the first
        name its directory does not have (sqs/oders/metadata.json:
        sqs/orders/metadata.json), else the same name one or two levels up (`cd
        events` inside ecr: ../events). Only what is already known is consulted
        (cached listings, the service catalog): never a request."""
        segs = paths.split(path)
        if len(segs) < 2 or any(c in path for c in "*?["):
            return None
        found, upward = None, False
        for i in range(1, len(segs)):
            known = self._known_names(paths.join(*segs[:i]))
            if not known or segs[i] in known:
                continue  # nothing known here, or this name is fine: look further down
            near = difflib.get_close_matches(segs[i], known, n=1, cutoff=0.6)
            if near:
                found = paths.join(*segs[:i], near[0], *segs[i + 1:])
            break
        name, up = segs[-1], paths.parent(path)
        for _ in range(2):  # the same name one or two levels up
            if found or up == "/":
                break
            up = paths.parent(up)
            if name in self._known_names(up):
                found, upward = paths.join(*paths.split(up), name), True
        if found is None:
            return None
        # Relative where that is how the user is likely to type it: below here, or
        # the ../events of a name one or two levels up; otherwise the whole path.
        rel = posixpath.relpath(found, self.cwd)
        return rel if (not rel.startswith("..") or upward) and len(rel) < len(found) else found

    def _known_names(self, directory: str) -> set[str]:
        """The names in `directory` known without asking: a region's or /global's
        services, else the cached listing's entries."""
        segs = paths.split(directory)
        if len(segs) == 1:
            if segs[0] == GLOBAL:
                return set(GLOBAL_SERVICES)
            return {n for n in self.ctx.services_by_name if n not in GLOBAL_SERVICES}
        try:
            return {e.name for e in self.ctx.index.get_entries(directory)}
        except Exception:  # noqa: BLE001 - a suggestion is best effort
            return set()

    def unchecked(self, path: str) -> str | None:
        """What to say about emptiness checks the request budget cut short
        since this was last asked (then forgotten): the directories were
        shown, as a failure never reads as "none", but may not exist."""
        u = self.ctx.unchecked
        if not u:
            return None
        why = u[0][1]
        del u[:]
        return f"{path}: not every directory could be checked ({why}); run it again"

    @staticmethod
    def _add_note(res: Result, note: str) -> None:
        """A line after the command's output saying it is not the whole
        answer: the command is then not ok."""
        res.ok = False
        res.error = f"{res.error}\n{note}" if res.error else note
        res.detail = f"{res.detail}\n{note}" if res.detail else note

    def _unchecked_note(self, res: Result, path: str) -> None:
        note = self.unchecked(path)
        if note:
            self._add_note(res, note)

    def _partial_note(self, res: Result) -> None:
        """Say which directories a pattern was matched in only in part
        (Ctx.partial): what the command printed is then not all there is."""
        seen: dict[str, int] = dict(self.ctx.partial)
        self.ctx.partial = []
        for path, n in seen.items():
            self._add_note(res, f"{path}: the pattern was matched against its first {n} entries only; {globbing.MORE}")

    @contextmanager
    def _command(self, result: Result | None = None, wrote: bool = False) -> Iterator[None]:
        """One command's turn: look-ahead stops, the per-command facts start
        afresh, and the work runs under the command budget, its index writes
        pinned to the index as it is now (if a `clear` comes first, after ^C
        say, work still in flight from this command stores nothing: its pool
        workers inherit the pin). `wrote`: the command sends changes
        (look-ahead plans nothing from it)."""
        self.lookahead.cancel()
        scheduler = self.lookahead if isinstance(self.lookahead, Scheduler) else None
        if scheduler is not None:
            scheduler.begin_command((result.name or "startup") if result else "")
        self.ctx.cache_reads = []
        self.ctx.unchecked = []
        self.ctx.partial = []
        self.guard.begin_command()
        # Identity verification and the first directory visit share the startup budget.
        budget = self._startup_budget or self._budget(self.command_budget)
        self._startup_budget = None
        with self.ctx.scope(budget, "command", self.ctx.index.epoch):
            completed = False

            try:
                yield
                completed = True

            finally:
                if scheduler is not None:
                    scheduler.finish_command(
                        completed and result is not None and result.ok and result.status < 2,
                        clear=result is not None and result.clear_screen,
                        cwd=self.cwd, wrote=wrote,
                    )

    def _budget(self, limit: int) -> Budget:
        return Budget(limit, label="command", command=self.guard.command_no)

    def emit(self, res: Result) -> None:
        if self.json_mode or res.json:
            self.out.write(json.dumps(res.to_json(), default=str) + "\n")
        else:
            parts = []
            if res.clear_screen:
                if getattr(self.out, "isatty", lambda: False)():
                    self.out.write("\033[H\033[2J\033[3J")  # home, clear screen, clear scrollback
                else:  # no screen to clear: say what happened
                    parts.append("cache cleared: the next command reads the cloud afresh")
            text = style.safe(res.text, self.color) if res.text else None  # names and values come from the cloud
            if text and (parts or not self.page(text)):  # paged: already shown
                parts.append(text)
            if res.error:
                parts.extend(f"{res.name or 'cloudfs'}: {line}" for line in style.safe(res.error).splitlines())
            if parts:
                self.out.write("\n".join(parts) + "\n")
        self.out.flush()

    def page(self, text: str) -> bool:
        """Show output taller than the terminal through $PAGER (less unless set), as
        git does: only the interactive shell writing to the terminal, never exec,
        serve or a pipe. LESS defaults to FRX: colors pass through, a page that fits
        is just printed, and the screen is not cleared. PAGER="" turns it off. False:
        not paged, so the caller prints the text."""
        if not (self.interactive and self.out is sys.stdout and style.isatty(self.out)):
            return False
        size = shutil.get_terminal_size()
        rows = sum(max(1, -(-len(style.visible(line)) // max(1, size.columns))) for line in text.splitlines())
        pager = os.environ.get("PAGER", "less")
        if rows < size.lines or not pager.strip():
            return False
        env = {**os.environ, "LESS": os.environ.get("LESS", "FRX")}
        self.out.flush()
        try:
            subprocess.run(shlex.split(pager), input=text + "\n", text=True, env=env, check=False)
        except KeyboardInterrupt:
            pass  # Ctrl-C in the pager: back at the prompt
        except (OSError, ValueError):  # no such pager, or one that cannot be parsed: print instead
            return False
        return True

    # --- what commands need: paths ---------------------------------------------
    def abs_path(self, p: str | None) -> str:
        """The logical path a PATH operand names (None or ".": the working
        directory; "~": the home region). Look-ahead is told of it
        (the background scheduler tracks the paths commands name); a pattern names
        nothing itself, its matches do."""
        if p == "~":
            path = self.start
        elif p and p.startswith("~/"):
            path = paths.normalize(p[2:], self.start)
        else:
            path = paths.normalize(p or ".", self.cwd)
        if isinstance(self.lookahead, Scheduler) and not (p and globbing.GLOB.search(p)):
            self.lookahead.named(path)
        return path

    def expand(self, tokens: list[str]) -> list[str]:
        """The PATH operands with each glob replaced by its matches (globbing.py)."""
        return globbing.expand(self, tokens)

    # --- what commands need: directories ----------------------------------------
    def node(self, logical: str, want: str = "any") -> Node:
        """The node at `logical`: the working directory's own when that is
        what it names (no resolution), else resolved with `want`."""
        return self.cwd_node if logical == self.cwd else self.vfs.resolve(logical, want)

    def dir_node(self, logical: str) -> Node:
        """The directory at `logical`; a file or a link is Not a directory."""
        node = self.node(logical, "dir")
        if node.kind == Kind.LINK:
            raise NotADirectory(f"not a directory: {logical} (it points to {node.target})")
        if node.kind == Kind.FILE:
            raise NotADirectory(f"not a directory: {logical}")
        return node

    def visit(self, target: str, res: Result) -> None:
        """cd: resolve, scan the destination if needed, move there."""
        logical = self.abs_path(target)
        res.path = logical
        node = self.dir_node(logical)
        # cd needs only the destination, not which of its children are empty.
        w = self.guard.watch()
        lst = self.vfs.listing(node, "visit", prune=False)
        self.readable(node, lst, logical, cut=w.cut)
        if self.ctx.explorer is not None and node.region is not None:
            try:
                self.ctx.explorer.snapshot(node.region)
                self.ctx.explorer.snapshot(GLOBAL)
            # The visit succeeded even if no budget remains for discovery.
            except BudgetExceeded:
                pass
        # Through a link you land on its target, like `cd -P`: cloud links form
        # loops (instance -> volume -> attachments -> instance -> ...), so the
        # path taken could grow without end; the target path is where the
        # thing lives. `cd -` goes back.
        dest = node.path
        if dest != self.cwd:
            self.prev = self.cwd
        self.cwd, self.cwd_node = dest, node
        res.output = {"path": dest}
        self.after_visit(node, lst)

    def warm_explorer(self) -> None:
        """Warm other regions only in sessions with background reads enabled."""
        if self.ctx.explorer is not None and isinstance(self.lookahead, Scheduler) and self.lookahead.enabled:
            self.ctx.explorer.warm_in_background(rate=self.lookahead.cfg.rate)

    def after_visit(self, node: Node, lst) -> None:
        """Tell look-ahead which directory was displayed, so it can prefetch for
        the next one (the next command cancels any outstanding reads)."""
        self.lookahead.start(Signal(node, lst))

    def config_hint(self, node: Node, logical: str) -> str:
        """`cat DIR`: point at a resource directory's configuration file. Other
        directories (.versions/, a prefix) have none."""
        name = node.config_file(self.ctx) if node.kind == Kind.RESOURCE else None
        return f"its configuration: cat {paths.child(logical, name)}" if name else "is a directory"

    def exists(self, node: Node, logical: str):
        """Visit a directory just enough to know it exists (one cached scan);
        raise NotFound otherwise. Returns its listing (None for files)."""
        if node.kind not in (Kind.DIR, Kind.RESOURCE):
            return None
        w = self.guard.watch()
        lst = self.vfs.listing(node, "visit")
        self.readable(node, lst, logical, cut=w.cut)
        return lst

    def readable(self, node: Node, lst, logical: str, cut: bool = False) -> None:
        """A directory you can stand in. A missing one is No such file or
        directory. One that nothing says exists, whose read failed outright
        (an API error that is not "not found", "denied" or "unavailable"),
        is refused with that error (seen: `cd efs/file-systems/nope` landed
        there on a handler's internal error). Nothing says it exists when it
        is not fixed by its parent's definition (a type under a service is)
        and no cached listing of its parent names it. A denied or unavailable
        directory, one the budget cut short (`cut`: the command says so), or
        one that exists by those lights is entered as before; `ls` says what
        is wrong."""
        if lst.status == Status.NOT_FOUND:
            raise NotFound(lst.error or f"no such directory: {logical}")
        if lst.status != Status.ERROR or lst.scanned or cut or node.path == "/":
            return
        parent, name = paths.parent(node.path), paths.split(node.path)[-1]
        try:
            if self.vfs.resolve(parent, "dir").static:
                return
        except (NodeError, GuardError):
            pass
        if self.ctx.index.find_entry(parent, name) is None:
            raise NodeError(f"error: {logical}: {lst.error}")

    def listing(self, node: Node, logical: str, mode: str):
        """A directory's listing for `ls`: every page up to max_pages; a
        missing directory is NotFound, a failed one an error with its status."""
        lst = self.vfs.listing(node, mode, pages=self.max_pages, settle=isinstance(node, ServiceNode))
        if lst.status == Status.NOT_FOUND:
            raise NotFound(lst.error or f"no such directory: {logical}")
        if lst.status == Status.DENIED and not lst.entries:
            raise Denied(lst.error or "denied")
        if lst.status != Status.OK and not lst.entries:
            raise NodeError(f"{lst.status.text}: {logical}: {lst.error}")
        return lst

    def each(self, targets: list, res: Result, fn: Callable[[Any], None]) -> None:
        """Run `fn` per path; like ls and cat, a failed path is reported and
        the rest still run."""
        if len(targets) == 1:
            fn(targets[0])
            return
        errors, details = [], []
        for t in targets:
            try:
                fn(t)
            except (NodeError, GuardError, UsageError) as exc:
                errors.append(self.plain(exc, res.path) if not isinstance(exc, UsageError) else str(exc))
                details.append(str(exc))
            note = self.unchecked(res.path or self.abs_path(t))
            if note:
                errors.append(note)
                details.append(note)
        if errors:
            res.ok, res.error, res.detail = False, "\n".join(errors), "\n".join(details)
