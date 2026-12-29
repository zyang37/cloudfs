"""`cloudfs shell` (interactive), `cloudfs exec` (scripted, JSON lines) and
`cloudfs serve` (a session kept open for an agent's commands: serve.py).
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import resource
import sys
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID, uuid4

import typer
from botocore.exceptions import ProfileNotFound

from . import paths, style
from .aws import AwsSession, Boto3Factory
from .commands import COMMANDS, Result
from .errors import identify_error
from .guard import Budget, Guard
from .index import Index, cache_root
from .prefetch import Lookahead
from .scheduler import PrefetchPolicy, Scheduler
from .service_apis import ALL, OFF, TRUST
from .services import all_services
from .shell import SessionIdentityError, Shell, load_state, save_state
from .vfs import VFS, Ctx

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="Browse AWS resources like a read-only, metadata-only filesystem.")


def _version(value: bool) -> None:
    if value:
        from . import __version__

        print(f"cloudfs {__version__}")
        raise typer.Exit()


@app.callback()
def _main(version: bool = typer.Option(False, "--version", callback=_version, is_eager=True,
                                       help="Print the version and exit.")) -> None:
    """Browse AWS resources like a read-only, metadata-only filesystem."""


def state_root() -> Path:
    """Where CloudFS keeps what outlives a process: saved sessions, the shell's history."""
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "cloudfs"


HISTORY_LENGTH = 1000  # lines of the interactive shell's history kept between sessions


def load_history(readline) -> Path | None:
    """Give the interactive shell the history of earlier sessions; the file to
    save it to at the end, or None when there is nowhere to keep it."""
    path = state_root() / "history"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            readline.read_history_file(str(path))
    except OSError:
        return None
    readline.set_history_length(HISTORY_LENGTH)
    return path


def save_history(readline, path: Path | None) -> None:
    """Keep the history for the next session, readable by its owner only
    (commands name accounts and resources). Best effort: a shell that cannot
    save still ends normally."""
    if path is None:
        return
    try:
        readline.write_history_file(str(path))
        path.chmod(0o600)
    except OSError:
        pass


def default_index_path(identity: str | None, emulator=None) -> Path:
    if emulator is not None:
        from .emulator import index_path

        return index_path(emulator, cache_root())  # one per start of the emulator
    if not identity:
        raise ValueError("Missing cache identity")
    return cache_root() / "identities" / identity / "index.sqlite"


def _startup_failed(error: str, home: str, write: bool, json_mode: bool, err, cause: Exception | None = None):
    """End a session that could not start: its startup result, as JSON or a line."""
    result = Result(command="startup", ok=False, error=error, output={"home": home, "writable": write})
    print(json.dumps(result.to_json()) if json_mode else f"cloudfs: {style.safe(error)}", file=err or sys.stdout)
    raise typer.Exit(2) from cause


def build(profile: str | None, region: str | None, *, ttl: float, budget: int, json_mode: bool,
          background: bool = False, debug: bool = False, write: bool = False, action_state: Path | None = None,
          interactive: bool = False, out=None, err=None, session_limit: int | None = 2000,
          prefetch_rate: float | None = None, prefetch: PrefetchPolicy = PrefetchPolicy.near,
          service_apis: str = OFF, emulator=None, index_path: str | None = None, parallel: int = 16) -> Shell:
    """Build a session with background reads for shell/serve or child-directory reads for exec."""
    fast = service_apis != "off"
    prefetch_rate = prefetch_rate if prefetch_rate is not None else (SERVICE_APIS_PREFETCH_RATE if fast else PREFETCH_RATE)
    prefetch_width = SERVICE_APIS_PREFETCH_WIDTH if fast else PREFETCH_WIDTH
    if background:
        parallel = max(parallel, prefetch_width)  # connections for every read the scheduler may have in flight
    write_mode = None
    if write:
        from . import write as write_mode

        guard = write_mode.guard(session_limit=session_limit)
    else:
        guard = Guard(session_limit=session_limit)
    if debug:
        from .debug import DebugLog

        guard.listeners.append(DebugLog(err or sys.stderr))
    try:
        factory = Boto3Factory(guard, profile=profile, parallel=parallel, emulator=emulator)
    except ProfileNotFound as exc:  # a mistyped --profile: said like any other startup failure
        _startup_failed(identify_error(exc), region or "/", write, json_mode, err)
    # Your region is your home directory: --region, else AWS_REGION /
    # AWS_DEFAULT_REGION, else the profile's region (the AWS CLI's order;
    # with --aws-emu, the region in the emulator's config).
    current = region or os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") \
        or _profile_region(factory)
    home = current or "us-east-1"
    aws = AwsSession(factory, guard, profile=profile, home_region=home)
    namespace = None
    startup_budget = None
    if index_path is None:
        if emulator is None:
            startup_budget = Budget(budget)
            guard.set_budget(startup_budget)
            try:
                namespace = aws.cache_identity()
            except Exception as exc:  # noqa: BLE001 - said as the startup's error, then the session ends
                _startup_failed(identify_error(exc), current or "/", write, json_mode, err, exc)
            finally:
                guard.set_budget(None)
        index_path = default_index_path(namespace, emulator)
        if emulator is not None:
            namespace = index_path.stem
    index = Index(index_path)
    ctx = Ctx(aws, index, guard, all_services(), ttl=ttl, parallel=parallel,
              service_apis=service_apis, cache_namespace=namespace, explorer=emulator is None)
    vfs = VFS(ctx)
    start = paths.join(current) if current else "/"
    if background:
        look = Scheduler(vfs, policy=prefetch, enabled=prefetch_rate > 0, rate=prefetch_rate, burst=max(1.0, prefetch_rate),
                         cc_rate=CLOUD_CONTROL_RATE, width=prefetch_width, cc_width=CLOUD_CONTROL_READS)
    else:
        look = Lookahead(vfs, 0)
    commands, session = None, None
    if write_mode is not None:
        session = write_mode.Session(vfs, action_state, interactive=interactive)
        commands = COMMANDS + session.commands
    shell = Shell(vfs, start=start, lookahead=look, command_budget=budget, walk_budget=budget, json_mode=json_mode,
                  out=out, commands=commands, writable=write, err=err, startup_budget=startup_budget)
    shell.write = session  # the write session, for the banner and the closing words below; None when read-only
    shell.emulator = emulator  # for the banner: which account this is
    return shell


def _profile_region(factory) -> str | None:
    session = getattr(factory, "session", None)
    return getattr(session, "region_name", None) if session is not None else None


# The groups `--help` lists the options in.
ACCOUNT, READING, PREFETCH, OUTPUT, WRITING, SESSION = (
    "AWS account", "Reading", "Background reads", "Output", "Write mode", "Session")
ProfileOpt = typer.Option(None, "--profile", rich_help_panel=ACCOUNT, help="AWS profile (selects the account).")
# The account without a profile: the AWS Emulator on this machine (emulator.py).
EmuOpt = typer.Option(False, "--aws-emu", rich_help_panel=ACCOUNT,
    help="Browse the AWS Emulator running on this machine instead of an AWS account. No profile needed.")
RegionOpt = typer.Option(None, "--region", rich_help_panel=ACCOUNT, help="Home directory /<region> (default: AWS_REGION or the profile's).")
TtlOpt = typer.Option(60.0, "--ttl", rich_help_panel=READING,
    help="Seconds a directory listing is reused before it is read from AWS again.")
# The prefetch scheduler's share of Cloud Control, which answers about five requests a second for the
# whole account and has four slots in a session (aws.CLOUD_CONTROL_IN_FLIGHT): half of each, so a
# command never waits behind background reads. The services' own APIs have --prefetch-rate.
CLOUD_CONTROL_RATE = 2.0
CLOUD_CONTROL_READS = 2
# What the scheduler asks of the services' own APIs when --prefetch-rate is not given:
# requests a second to one service in one region, and reads in flight.
PREFETCH_RATE, PREFETCH_WIDTH = 2.0, 16
SERVICE_APIS_PREFETCH_RATE, SERVICE_APIS_PREFETCH_WIDTH = 50.0, 64
EXEC_PREFETCH_CALLS = 5


def _finite_rate(value: float | None) -> float | None:
    if value is not None and not math.isfinite(value):
        raise typer.BadParameter("Expected a finite request rate")
    return value


PrefetchOpt = typer.Option(PrefetchPolicy.near, "--prefetch", rich_help_panel=PREFETCH,
    help="What to read ahead between commands: directories near where you are and where you just looked "
         "(near), what you usually open next (learned), or nothing (off).")
PrefetchRateOpt = typer.Option(None, "--prefetch-rate", rich_help_panel=PREFETCH, min=0.0, callback=_finite_rate, metavar="PER_SECOND",
    help="Background requests per second per service and region (default 50, or 2 with --service-apis off).")
SessionOpt = typer.Option(None, "--session", metavar="ID", rich_help_panel=SESSION, help="Resume an existing CloudFS session by ID.")
ServiceApisOpt = typer.Option("on", "--service-apis", metavar="on|off", rich_help_panel=READING,
    help="Read supported resource types via native APIs with Cloud Control fallback (on) or Cloud Control (off). "
         "Resource Explorer discovery is independent of this setting.")


def _read_mode(setting: str, emulator: bool) -> str:
    if setting == "off":
        return OFF
    if setting == "on":
        return TRUST if emulator else ALL
    raise typer.BadParameter("--service-apis expects on or off")


@contextmanager
def _managed_session(given: str | None):
    """Hold a session lock across restore, command execution and atomic save."""
    directory = state_root() / "sessions"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if given is None:
        identifier = str(uuid4())
    else:
        try:
            identifier = str(UUID(given))
        except ValueError:
            raise typer.BadParameter("Unknown session ID") from None
    path = directory / f"{identifier}.json"
    if given is not None and not path.is_file():
        raise typer.BadParameter("Unknown session ID")
    with path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise typer.BadParameter("Session is already in use") from None
        if given is not None and load_state(path) is None:
            raise typer.BadParameter("Cannot read saved session")
        yield path


CommandsArg = typer.Argument(..., help="Commands to run in order.")
BudgetOpt = typer.Option(200, "--budget", rich_help_panel=READING,
    help="The most AWS requests one command may send. A command that reaches it stops and says so.")
DebugOpt = typer.Option(False, "--debug", rich_help_panel=OUTPUT, help="Print every AWS call on stderr (in color on a terminal).")
WriteOpt = typer.Option(False, "--write", rich_help_panel=WRITING,
    help="Write mode: new, update, cp and rm plan changes as files in ./action-state, and push sends "
         "them. Without it nothing can be changed.")
ActionStateOpt = typer.Option(None, "--action-state", metavar="DIR", rich_help_panel=WRITING,
                              help="With --write: keep the planned actions in DIR instead of ./action-state.")


@app.command()
def shell(profile: str | None = ProfileOpt, aws_emu: bool = EmuOpt, region: str | None = RegionOpt,
          ttl: float = TtlOpt, budget: int = BudgetOpt,
          debug: bool = DebugOpt, write: bool = WriteOpt, action_state: str | None = ActionStateOpt,
          service_apis: str = ServiceApisOpt,
          json_out: bool = typer.Option(False, "--json", rich_help_panel=OUTPUT, help="JSON output."),
          prefetch_rate: float | None = PrefetchRateOpt, prefetch: PrefetchPolicy = PrefetchOpt):
    """Open an interactive session."""
    action_state = _action_state(write, action_state)
    mode = _read_mode(service_apis, aws_emu)
    emulator = _emulator(aws_emu, profile)
    sh = build(
        profile, region, ttl=ttl, budget=budget,
        debug=debug, service_apis=mode, emulator=emulator, write=write, action_state=action_state,
        background=True, prefetch_rate=prefetch_rate, prefetch=prefetch,
        json_mode=json_out, interactive=True,
    )
    try:
        repl(sh)
    finally:
        if sh.write is not None:
            words = sh.write.closing()
            if words:
                print(words)
        _close(sh)


@app.command("exec")
def exec_(commands: list[str] = CommandsArg,
          profile: str | None = ProfileOpt, aws_emu: bool = EmuOpt, region: str | None = RegionOpt,
          ttl: float = TtlOpt, budget: int = BudgetOpt,
          debug: bool = DebugOpt, write: bool = WriteOpt, action_state: str | None = ActionStateOpt,
          service_apis: str = ServiceApisOpt,
          text: bool = typer.Option(False, "--text", rich_help_panel=OUTPUT, help="Print text instead of JSON."),
          session: str | None = SessionOpt):
    """Run commands, returning a session ID for later use."""
    action_state = _action_state(write, action_state)
    mode = _read_mode(service_apis, aws_emu)
    with _managed_session(session) as path:
        emulator = _emulator(aws_emu, profile)
        sh = build(
            profile, region, ttl=ttl, budget=budget,
            debug=debug, service_apis=mode, emulator=emulator, write=write, action_state=action_state,
            json_mode=not text,
        )
        try:
            _run_exec(sh, commands, path, text)
        finally:
            _close(sh)


def _run_exec(sh: Shell, commands: list[str], session: Path, text: bool):
    state = load_state(session)
    if state is None:
        res = sh.startup()
        if not res.ok:
            sh.emit(res)
            raise typer.Exit(2)

        save_state(session, sh.state())
        res.output["session_id"] = session.stem
        if text:
            print(f"Session: {session.stem}", file=sys.stderr)
        else:
            sh.emit(res)
    else:
        try:
            sh.restore_state(state)
        except SessionIdentityError as exc:
            sh.emit(Result(command="startup", ok=False, error=str(exc)))
            raise typer.Exit(2) from exc

    code = 0  # the worst exit status of the commands (Result.status)
    try:
        for index, command in enumerate(commands):
            sh.lookahead.calls = EXEC_PREFETCH_CALLS if index + 1 < len(commands) else 0
            res = sh.run(command)
            sh.emit(res)
            code = max(code, res.status)
            if res.exit:
                break
    finally:
        save_state(session, sh.state())
    raise typer.Exit(code)


SocketOpt = typer.Option(..., "--socket", metavar="PATH", rich_help_panel=SESSION,
                         help="The Unix socket clients send their commands to (python -m cloudfs.client).")


@app.command()
def serve(socket_path: str = SocketOpt, profile: str | None = ProfileOpt, aws_emu: bool = EmuOpt, region: str | None = RegionOpt,
          ttl: float = TtlOpt, budget: int = BudgetOpt,
          debug: bool = DebugOpt, write: bool = WriteOpt, action_state: str | None = ActionStateOpt,
          service_apis: str = ServiceApisOpt,
          session: str | None = SessionOpt, json_out: bool = typer.Option(False, "--json", rich_help_panel=OUTPUT, help="JSON output."),
          prefetch_rate: float | None = PrefetchRateOpt,
          prefetch: PrefetchPolicy = PrefetchOpt):
    """Listen on a local socket and restore the session after idle periods."""
    from .serve import Server

    action_state = _action_state(write, action_state)
    mode = _read_mode(service_apis, aws_emu)
    emulator = _emulator(aws_emu, profile)
    server = Server(socket_path)
    try:
        if not server.open():
            print(f"cloudfs serve: {socket_path} is already served", file=sys.stderr)
            return
    except OSError as exc:
        raise typer.BadParameter(f"cannot open {socket_path}: {exc}") from None

    @contextmanager
    def open_shell():
        sh = build(
            profile, region, ttl=ttl, budget=budget,
            debug=debug, service_apis=mode, emulator=emulator, write=write, action_state=action_state,
            background=True, prefetch_rate=prefetch_rate, prefetch=prefetch,
            json_mode=json_out, out=server.out, err=server.err, session_limit=None,
        )
        try:
            yield sh
        finally:
            _close(sh)

    try:
        with _managed_session(session) as path:
            server.session = path
            print(f"Session: {path.stem}", file=sys.stderr, flush=True)
            try:
                server.run(open_shell, _greeting)
            except SessionIdentityError as exc:
                raise typer.BadParameter(str(exc)) from exc
    finally:
        server.close()


def _emulator(aws_emu: bool, profile: str | None):
    """The emulator --aws-emu browses (None without it), found and asked
    whether it is up before the session is built."""
    if not aws_emu:
        return None
    if profile:
        raise typer.BadParameter("--aws-emu cannot be combined with --profile")
    from . import emulator

    try:
        emu = emulator.find()
        emulator.check(emu)
    except emulator.EmulatorError as exc:
        print(f"cloudfs: {exc}", file=sys.stderr)
        raise typer.Exit(2) from None
    return emu


def _account(sh: Shell, info: dict, *, show_profile: bool = False) -> str:
    """The banner's words on whose resources these are."""
    account = f"account {info.get('account')}"
    emu = getattr(sh, "emulator", None)
    if emu is not None:
        return f"{emu.name}, {account}"
    if show_profile:
        profile = getattr(sh.ctx.aws.factory, "profile", None) or info.get("profile") or "default"
        return f"{account} ({style.inline(profile)})"
    return account


def _greeting(sh: Shell, res) -> str:
    """What a scripted session (`exec --session`, `serve`) says before its
    first command, from its startup: where you are, once."""
    info = res.output or {}
    return (f"cloudfs: {_account(sh, info)}; you are in {sh.start} (your region). "
            f"{_mode(sh)} Type help for commands.")


def _mode(sh: Shell) -> str:
    """The banner's words on what the session may do."""
    return sh.write.banner() if sh.write is not None else "Read-only."


def _action_state(write: bool, given: str | None) -> Path | None:
    """Where a write session keeps its planned actions: --action-state DIR;
    None: the session's own default, `action-state/` in the directory
    cloudfs was started from (write.Session). A later session started in the
    same place finds the plan as it was left."""
    if given and not write:
        raise typer.BadParameter("--action-state needs --write")
    return Path(given).expanduser() if given else None


def _close(sh: Shell) -> None:
    sh.lookahead.cancel()
    if isinstance(sh.lookahead, Scheduler):
        sh.lookahead.close()  # its own thread and pool
    turned_away = sh.vfs.ctx.reads.report.line()
    if turned_away:  # --service-apis built records that did not fit their schema: said, never silent
        print(style.safe(turned_away), file=sys.stderr)
    if sh.ctx.explorer is not None:
        sh.ctx.explorer.close()
    sh.ctx.close()  # the thread pool: running calls finish, queued ones are dropped
    sh.ctx.index.close()


def repl(sh: Shell) -> None:
    sh.interactive = True  # on a terminal: a colored prompt, ls in columns
    editing, readline, history = False, None, None
    try:
        import readline  # line editing and history

        _setup_completion(sh)
        editing = True
        if sys.stdin.isatty():  # typed commands: keep them for the next session
            history = load_history(readline)
    except ImportError:
        pass
    try:
        _loop(sh, editing)
    finally:
        if readline is not None:
            save_history(readline, history)


def _loop(sh: Shell, editing: bool) -> None:
    res = sh.startup()
    if res.ok:
        account = _account(sh, res.output or {}, show_profile=True)
        print(f"cloudfs: {account}, home {sh.start}. {_mode(sh)} Type help for commands.")
        sh.warm_explorer()
    else:
        sh.emit(res)
    while True:
        try:
            line = prompt(sh, editing)
        except EOFError:
            sys.stdout.write("\n")
            break
        except KeyboardInterrupt:
            sys.stdout.write("^C\n")
            continue
        try:
            res = sh.run(line)
        except KeyboardInterrupt:
            sys.stdout.write("interrupted\n")
            continue
        sh.emit(res)
        if res.exit:
            break


def prompt(sh: Shell, editing: bool = False) -> str:
    """Read one line at the prompt, in color when the shell colors
    (Shell.color). `editing`: readline is loaded; input() uses it when
    stdin and stdout are terminals, and it must be told which characters of
    the prompt take no room. A --debug line that arrives meanwhile from a
    background read is printed above the prompt, which is then redrawn with
    what was typed (debug.OverPrompt)."""
    from .debug import DebugLog, OverPrompt

    shown = sh.styled_prompt()  # what the terminal shows, for the redraw
    wrap = editing and style.isatty(sys.stdin) and style.isatty(sys.stdout)
    text = sh.styled_prompt(wrap=True) if wrap and sh.color else shown
    logs = [x for x in sh.guard.listeners if isinstance(x, DebugLog)]
    streams = [log.redirect(OverPrompt(log.stream, shown)) for log in logs]
    try:
        return input(text)
    finally:
        for log, stream in zip(logs, streams):
            log.redirect(stream)


def _setup_completion(sh: Shell) -> None:
    import readline

    def candidates(text: str) -> list[str]:
        words = [*sh.commands, *(a for a in sh.aliases if a.isidentifier())]  # quit, ll, dir
        if " " not in readline.get_line_buffer().lstrip():
            return [w + " " for w in words if w.startswith(text)]
        head, _, part = text.rpartition("/")
        base = paths.normalize(head or ".", sh.cwd) if head or text.startswith("/") else sh.cwd
        if text.startswith("/") and not head:
            base = "/"
        try:
            node = sh.cwd_node if base == sh.cwd else None
            dir_path = node.path if node is not None else base
            entries = sh.ctx.index.get_entries(dir_path)
            if not entries and node is not None and node.static:
                entries = sh.vfs.listing(node, "cached").entries  # index only: no requests
        except Exception:  # noqa: BLE001 - completion is best effort
            return []
        prefix = (head + "/") if head or text.startswith("/") else ""
        out = []
        for e in entries:
            if e.name.startswith(part):
                suffix = "/" if e.kind.value in ("dir", "resource") else ""
                out.append(prefix + e.name + suffix)
        return out

    state: dict[str, list[str]] = {}

    def complete(text: str, i: int):
        if i == 0:
            state["c"] = candidates(text)
        c = state.get("c", [])
        return c[i] if i < len(c) else None

    readline.set_completer_delims(" \t\n")
    readline.set_completer(complete)
    readline.parse_and_bind("bind ^I rl_complete" if "libedit" in (readline.__doc__ or "") else "tab: complete")


def main() -> None:
    # Parallel AWS requests can exhaust a low inherited limit on open files and sockets.
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        target = 65_536 if hard == resource.RLIM_INFINITY else min(65_536, hard)
        if soft != resource.RLIM_INFINITY and soft < target:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    except (OSError, ValueError):
        pass  # Startup can still proceed if the OS refuses to change the limit.
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
