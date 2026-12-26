"""`cloudfs serve`: a session that outlives its commands, for an agent.

An agent runs one command per tool call. With `exec` every call is a process
of its own: it starts cold, and nothing reads the cloud while the agent
thinks. A served session is the interactive shell with a socket where the
terminal was. It is opened once, when the agent starts: at the home
directory. Each command the agent sends runs in it, and between commands
the prefetch scheduler can read ahead, as it does while a person types.
`cloudfs.client` is the other end: one command per run.

What a client gets back is what a terminal would show: the prompt with the
command typed at it (`cloudfs[write]:/us-east-2$ ls`), then the command's
output. The prompt line goes to the client's stderr and the output to its
stdout, so `cfs cat x.json | jq .` still parses; an agent, whose tool reads
both, sees them in order. Before the session's first command comes the line
that says which account and directory this is, on stderr too.

A `cd` that worked prints nothing, so its result ends with the next prompt
(`cloudfs[write]:/us-west-2$`): where the session stands now, which may not
be the path that was typed (through a link you land on its target). A `cd`
that failed says why, as any command does, and no prompt follows: the
session is where it was.

The protocol, over a Unix stream socket, one JSON object per line:

    client -> server   {"line": "ls -l sqs", "prompt": true, "budget": 600}
                       {"control": "open"}, {"control": "ping"}  or  {"control": "stop"}
    server -> client   {"err": "cloudfs:/us-east-1$ ls -l sqs\\n"}    any number of "out"
                       {"out": "orders/\\n"}                           and "err", in order,
                       {"exit": 0}                                    then one "exit"

`open` answers with what a terminal shows when a shell opens: the account
line (once: the first command then does not repeat it) and the prompt where
the session stands. An agent's runner asks for it as the agent starts and
puts it in front of the task, so the agent knows where it is before its
first command.

One command runs at a time, in the order the clients connected: a second
waits its turn, as it would at one terminal. A client that goes away before
its command ends (the agent's tool timed out and killed it, or its output
was piped into `head`) interrupts the command as ^C does at the prompt, and
the session carries on. `exit` ends nothing: the session stays for the next
command.

The listener stays available until explicitly stopped. After an idle interval
it saves the browsing state and releases the shell and background scheduler.
The next command restores that state from the managed session file.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import signal
import socket
import stat
import sys
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from . import style
from .shell import load_state, save_state

if TYPE_CHECKING:
    from .commands import Result
    from .shell import Shell

SESSION_IDLE_SECONDS = 1800.0
BACKLOG = 32
REQUEST_WAIT = 10.0     # seconds a connected client has to send its request
REQUEST_MAX = 1 << 20   # bytes of one request
TICK = 1.0              # how often a waiting server looks at its clock and its stop flag
INTERRUPTED = 130       # the exit status of a command that was interrupted (128 + SIGINT)


def frame(obj: dict[str, Any]) -> bytes:
    return json.dumps(obj).encode() + b"\n"


class Stream:
    """A served session's output (`Shell.out`) or debug stream (`Shell.err`):
    what is written goes to the client whose command is running, as frames
    of `kind`. Written with no client there (a --debug line of look-ahead
    between two commands), it goes to `fallback`, or nowhere."""

    def __init__(self, server: Server, kind: str, fallback: TextIO | None = None):
        self._server, self._kind, self._fallback = server, kind, fallback

    def write(self, text: str) -> int:
        if text and not self._server.send(self._kind, text) and self._fallback is not None:
            try:
                self._fallback.write(text)
            except (OSError, ValueError):
                pass
        return len(text)

    def flush(self) -> None:
        if self._fallback is not None:
            try:
                self._fallback.flush()
            except (OSError, ValueError):
                pass

    def isatty(self) -> bool:
        return False


def _unlink_socket(path: Path, expected: os.stat_result) -> None:
    """Remove the socket only while its original directory entry is still present."""
    current = path.lstat()
    if not stat.S_ISSOCK(current.st_mode) or not os.path.samestat(current, expected):
        raise FileExistsError(errno.EEXIST, "Socket path has been replaced", str(path))
    path.unlink()


class Server:
    """Accept commands and manage the lifetime of the active browsing session."""

    def __init__(self, path: str | Path, *, session: str | Path | None = None):
        self.path = Path(path)
        self.session = Path(session) if session else None
        self._resources = ExitStack()
        self.log: TextIO = sys.stderr           # the server's own words, and --debug lines with no client there
        self.out = Stream(self, "out")
        self.err = Stream(self, "err", self.log)
        self.sh: Shell | None = None
        self.commands = 0                       # commands run so far
        self._sock: socket.socket | None = None
        self._listener = ExitStack()
        self._lock = threading.Lock()           # the client being written to
        self._conn: socket.socket | None = None
        self._serial = 0                        # the command being run: its number
        self._interrupt = 0                     # the command a watcher asked to interrupt
        self._running = False                   # inside a command: an interrupt is raised only then
        self._stop = False
        self._main: int | None = None           # the main thread, once it takes the signals
        self._greeting: str | None = None       # said before the first command's prompt
        self._startup: Result | None = None   # a startup that failed: shown with the first command
        self._last = time.monotonic()

    # --- the socket -----------------------------------------------------------
    def open(self) -> bool:
        """Take the socket: False when another server holds it (its lock
        file `<socket>.lock`; a socket file left by one that died is
        replaced)."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lockpath = f"{self.path}.lock"
        with ExitStack() as startup:
            fd = os.open(lockpath, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            startup.callback(os.close, fd)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(errno.EINVAL, "Expected a regular lock file", lockpath)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False

            try:
                existing = self.path.lstat()
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISSOCK(existing.st_mode):
                    raise FileExistsError(errno.EEXIST, "Expected a Unix socket", str(self.path))
                # A listener started by another program need not hold our lock.
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                    probe.setblocking(False)
                    try:
                        probe.connect(str(self.path))
                    except ConnectionRefusedError:
                        _unlink_socket(self.path, existing)
                    else:
                        raise OSError(errno.EADDRINUSE, "Socket is in use", str(self.path))

            sock = startup.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            mask = os.umask(0o177)  # the socket is its owner's alone
            try:
                sock.bind(str(self.path))
            finally:
                os.umask(mask)
            identity = self.path.lstat()
            startup.callback(_unlink_socket, self.path, identity)
            sock.listen(BACKLOG)
            self._listener = startup.pop_all()
            self._sock = sock
        return True

    def close(self) -> None:
        try:
            self._listener.close()
        except OSError:
            # The socket path may have been removed or replaced while serving.
            pass
        self._sock = None

    # --- what the session's streams write ------------------------------------------
    def send(self, kind: str, text: str) -> bool:
        """Write to the client whose command is running; False when there is none."""
        with self._lock:
            conn = self._conn
            if conn is None:
                return False
            try:
                conn.sendall(frame({kind: text}))
            except OSError:
                self._conn = None  # it went away; its watcher interrupts the command
                self._abandoned(self._serial)
            return True

    # --- the loop ----------------------------------------------------------------
    def run(self, open_shell: Callable[[], AbstractContextManager[Shell]],
            greeting: Callable[[Shell, Result], str] | None = None) -> None:
        """Serve a shell, releasing its resources while the listener is idle."""
        self._signals()
        with self._resources:
            self.sh = self._resources.enter_context(open_shell())
            self._begin(greeting)
            self._last = time.monotonic()
            while not self._stop:
                conn = self._accept()
                if conn is not None:
                    self._serve(conn, open_shell)
                if self.sh is not None and time.monotonic() - self._last >= SESSION_IDLE_SECONDS:
                    if self._save():
                        self._idle_cwd = self.sh.cwd
                        self._idle_writable = self.sh.writable
                        self._resources.close()
                        self.sh = None
                        self._say("idle session unloaded")
                    self._last = time.monotonic()

    def _signals(self) -> None:
        """SIGUSR1 (from a watcher: the client left) interrupts the command
        that client sent; SIGTERM and SIGINT stop the server, interrupting a
        command if one runs. Only the main thread can take signals: a server
        run elsewhere (a test's) has no interrupts."""
        if threading.current_thread() is not threading.main_thread():
            return
        self._main = threading.main_thread().ident
        signal.signal(signal.SIGUSR1, self._on_abandoned)
        signal.signal(signal.SIGTERM, self._on_stop)
        signal.signal(signal.SIGINT, self._on_stop)

    def _on_abandoned(self, signum, frame_) -> None:
        if self._running and self._interrupt == self._serial:
            self._interrupt = 0
            raise KeyboardInterrupt

    def _on_stop(self, signum, frame_) -> None:
        self._stop = True
        if self._running:
            raise KeyboardInterrupt

    def _abandoned(self, serial: int) -> None:
        """The client of command `serial` is gone: interrupt the command if
        it runs; if it has not begun yet, `_command` sees the mark and does
        not begin it."""
        if self._serial != serial:
            return
        self._interrupt = serial
        if self._main is not None and self._running:
            signal.pthread_kill(self._main, signal.SIGUSR1)

    def _begin(self, greeting: Callable[[Shell, Result], str] | None, *, restoring: bool = False) -> None:
        sh = self.sh
        state = load_state(self.session)
        if state is None:
            if restoring:
                raise ValueError("Saved session is missing or unreadable")
            res = sh.startup()
            if res.ok:
                self._greeting = greeting(sh, res) if greeting is not None else None
            else:
                self._startup = res
            self._save()
        else:
            sh.restore_state(state)
        if self._startup is None:
            sh.warm_explorer()
        self._say(f"serving {self.path}: {sh.prompt.rstrip()}")

    def _accept(self) -> socket.socket | None:
        self._sock.settimeout(TICK)
        try:
            conn, _ = self._sock.accept()
        except (TimeoutError, InterruptedError):
            return None
        except OSError:
            if not self._stop:
                raise
            return None
        conn.settimeout(None)
        return conn

    def _serve(self, conn: socket.socket, open_shell: Callable[[], AbstractContextManager[Shell]]) -> None:
        try:
            req = self._request(conn)
        except (OSError, ValueError) as exc:
            self._reply(conn, {"err": f"cloudfs: bad request: {exc}\n"}, 2)
            return
        if req is None:  # connected and left: a client checking that someone listens
            conn.close()
            return
        control = req.get("control")
        if control in (None, "open") and self.sh is None:
            try:
                self.sh = self._resources.enter_context(open_shell())
                self._begin(None, restoring=True)
            except Exception as exc:  # noqa: BLE001 - report a failed restore and keep listening
                self._resources.close()
                self.sh = None
                self._reply(conn, {"err": f"cannot restore session: {exc}\n"}, 2)
                return
        if control == "open":
            self._last = time.monotonic()
            self._reply(conn, {"out": self._opening()}, 0)
        elif control == "ping":
            sh = self.sh
            info = {"pid": os.getpid(), "socket": str(self.path), "cwd": sh.cwd if sh else self._idle_cwd,
                    "writable": sh.writable if sh else self._idle_writable, "loaded": sh is not None,
                    "commands": self.commands, "session_id": self.session.stem if self.session else None}
            self._reply(conn, {"out": json.dumps(info) + "\n"}, 0)
        elif control == "stop":
            self._stop = True
            self._reply(conn, None, 0)
        elif control is not None:
            self._reply(conn, {"err": f"cloudfs: unknown request: {control}\n"}, 2)
        elif _gone(conn):  # it left while it waited its turn: its command is not run
            conn.close()
        else:
            self._command(conn, req)

    def _opening(self) -> str:
        """What a terminal shows when a shell opens: the account line, said
        once (so not again before the first command), or why the startup
        failed; then the prompt, where the session stands."""
        lines = []
        if self._greeting is not None:
            lines.append(self._greeting)
            self._greeting = None
        if self._startup is not None:
            lines.append(f"cloudfs: {self._startup.error}")
            self._startup = None
        lines.append(self.sh.prompt.rstrip())
        return "\n".join(lines) + "\n"

    @staticmethod
    def _request(conn: socket.socket) -> dict[str, Any] | None:
        conn.settimeout(REQUEST_WAIT)
        buf = b""
        while b"\n" not in buf:
            chunk = conn.recv(65536)
            if not chunk:
                return None
            buf += chunk
            if len(buf) > REQUEST_MAX:
                raise ValueError("too long")
        conn.settimeout(None)
        req = json.loads(buf.split(b"\n", 1)[0])
        if not isinstance(req, dict):
            raise ValueError("not a JSON object")
        return req

    def _command(self, conn: socket.socket, req: dict[str, Any]) -> None:
        sh = self.sh
        line = str(req.get("line") or "")
        prompt = req.get("prompt", True)
        with self._lock:
            self._conn = conn
            self._serial += 1
            serial = self._serial
        threading.Thread(target=self._watch, args=(conn, serial), name="cloudfs-client", daemon=True).start()
        budgets = sh.command_budget, sh.walk_budget
        code = INTERRUPTED
        try:
            try:
                self._running = True
                if self._interrupt == serial:  # it left before its command began
                    raise KeyboardInterrupt
                if self._greeting is not None:
                    self.err.write(self._greeting + "\n")
                    self._greeting = None
                if self._startup is not None:
                    sh.emit(self._startup)
                    self._startup = None
                if prompt:
                    self.err.write(f"{sh.prompt}{line}\n")
                budget = req.get("budget")
                if isinstance(budget, int) and budget > 0:  # this command's own (push polls: more)
                    sh.command_budget = sh.walk_budget = budget
                res = sh.run(line)
                sh.emit(res)
                if prompt and res.name == "cd" and res.ok and not res.text:
                    # A cd that worked printed nothing: the next prompt says where it led.
                    self.err.write(sh.prompt.rstrip() + "\n")
                code = res.status
            finally:
                self._running = False
        except KeyboardInterrupt:  # the client left, or the server is stopping
            self._running = False
            self.out.write("interrupted\n")  # what the shell says after ^C
        except Exception as exc:  # noqa: BLE001 - the session survives
            self.out.write(f"cloudfs: internal error: {type(exc).__name__}: {style.safe(str(exc))}\n")
            code = 2
        sh.command_budget, sh.walk_budget = budgets
        self.commands += 1
        self._last = time.monotonic()
        self._save()
        with self._lock:
            self._conn = None
        self._reply(conn, None, code)

    def _watch(self, conn: socket.socket, serial: int) -> None:
        """Wait for the client of command `serial` to go away (it sends
        nothing after its request, so anything read is the end)."""
        try:
            while conn.recv(4096):
                pass
        except OSError:
            pass
        self._abandoned(serial)

    @staticmethod
    def _reply(conn: socket.socket, obj: dict[str, Any] | None, code: int) -> None:
        try:
            conn.sendall((frame(obj) if obj is not None else b"") + frame({"exit": code}))
        except OSError:
            pass
        try:
            conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        conn.close()

    def _save(self) -> bool:
        """Keep the session file current, so a session started later carries on."""
        if self.session is None:
            return False
        try:
            save_state(self.session, self.sh.state())
            return True
        except (OSError, TypeError, ValueError) as exc:
            self._say(f"cannot write {self.session}: {exc}")
            return False

    def _say(self, text: str) -> None:
        try:
            self.log.write(f"{time.strftime('%H:%M:%S')} cloudfs serve: {text}\n")
            self.log.flush()
        except (OSError, ValueError):
            pass


def _gone(conn: socket.socket) -> bool:
    """Whether the other end has closed (nothing is consumed)."""
    conn.setblocking(False)
    try:
        return conn.recv(1, socket.MSG_PEEK) == b""
    except BlockingIOError:
        return False
    except OSError:
        return True
    finally:
        conn.setblocking(True)


__all__ = ["Server", "Stream"]
