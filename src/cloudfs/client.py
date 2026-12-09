"""The other end of `cloudfs serve`: send one command, print what comes back.

    python -m cloudfs.client --socket PATH [--serve SERVE-OPTION ...] -- COMMAND [WORD ...]
    python -m cloudfs.client --socket PATH --start [--serve SERVE-OPTION ...]
    python -m cloudfs.client --socket PATH --ping
    python -m cloudfs.client --socket PATH --stop

The command runs in the session `cloudfs serve --socket PATH` keeps open.
What it prints is what a terminal would show: the prompt with the command
(`cloudfs:/us-east-1$ ls -l sqs`) on stderr, then the command's output on
stdout, and the exit status is the command's (0 ok, 1 nothing selected, 2 an
error or an early stop, as `exec`; 130 interrupted). After a `cd` that
worked, the next prompt follows (`cloudfs:/us-east-1/sqs$`): where you are
now. `--no-prompt` leaves the prompt lines out. `--budget N` is this
command's request budget.

`--serve` and every word after it, up to `--`, are options for `cloudfs
serve`: when nothing listens at PATH, a session is started with them (in the
background, in a session of its own so it outlives this process; its log is
PATH.log) and the command is sent to it. Without `--serve`, no session at
PATH is an error. `--start` runs no command: it makes sure a session is
running and prints how it opens, as a terminal shows a shell that has just
started: the line naming the account (which the first command then does not
repeat) and the prompt. An agent's runner calls it when the agent starts and
shows the agent those lines, so the session is warm and the agent knows
where it is before its first command. `--ping` prints what the session says
about itself; `--stop` ends it.

Standard library only, and nothing else of cloudfs is imported: an agent
runs this once per command, so it starts in a few tens of milliseconds (the
session's process holds boto3 and the rest).
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import socket
import sys
import time

USAGE = "python -m cloudfs.client --socket PATH [--serve SERVE-OPTION ...] -- COMMAND [WORD ...]"
STARTS = 3  # how many times a session that would not stay up is started before giving up


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    words: list[str] | None = None
    if "--" in argv:
        i = argv.index("--")
        argv, words = argv[:i], argv[i + 1:]
    serve: list[str] | None = None
    if "--serve" in argv:
        i = argv.index("--serve")
        argv, serve = argv[:i], argv[i + 1:]
    p = argparse.ArgumentParser(prog="python -m cloudfs.client", usage=USAGE, description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--socket", required=True, metavar="PATH")
    p.add_argument("--budget", type=int, metavar="N")
    p.add_argument("--no-prompt", action="store_true")
    p.add_argument("--wait", type=float, default=60.0, metavar="SECONDS",
                   help="how long to wait for a session being started (default 60)")
    what = p.add_mutually_exclusive_group()
    what.add_argument("--start", action="store_true")
    what.add_argument("--ping", action="store_true")
    what.add_argument("--stop", action="store_true")
    p.add_argument("words", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    a = p.parse_args(argv)
    if words is None:
        words = a.words
    elif a.words:
        p.error(f"unexpected {' '.join(a.words)!r} before --")
    try:
        if a.stop or a.ping:
            try:
                sock = _connect(a.socket)
            except OSError:
                if a.stop:
                    return 0  # nothing to stop
                print(f"cfs: no session at {a.socket}", file=sys.stderr)
                return 1
            return _exchange(sock, {"control": "stop" if a.stop else "ping"})
        sock = connect(a.socket, serve, a.wait)
        if a.start:
            return _exchange(sock, {"control": "open"})
        if "--debug" in words[:1]:  # a cfs flag wherever it is typed: the shell takes it after the command
            words = [w for w in words if w != "--debug"] + ["--debug"]
        req = {"line": shlex.join(words), "prompt": not a.no_prompt}
        if a.budget:
            req["budget"] = a.budget
        return _exchange(sock, req)
    except Failed as exc:
        print(f"cfs: {exc}", file=sys.stderr)
        return 2
    except BrokenPipeError:  # `cfs find … | head`: the reader has what it wanted; end as any tool does
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())  # nothing more to flush there
        except OSError:
            pass
        return 141
    except KeyboardInterrupt:
        return 130


class Failed(Exception):
    pass


def _connect(path: str) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(path)
    except OSError:
        sock.close()
        raise
    return sock


def connect(path: str, serve: list[str] | None, wait: float = 60.0) -> socket.socket:
    """The session's socket; with `serve` (options for `cloudfs serve`), a
    session is started when nothing listens there, and waited for."""
    try:
        return _connect(path)
    except OSError as exc:
        if serve is None:
            raise Failed(f"no session at {path} ({exc.strerror or exc}): start one with "
                         f"cloudfs serve --socket {path}") from None
    deadline = time.monotonic() + wait
    proc, starts = None, 0
    while time.monotonic() < deadline:
        if proc is None or (proc.poll() is not None and starts < STARTS):
            # None yet, or the one we started has ended: another was already
            # serving (the connect below then succeeds), or was still closing.
            proc = _spawn(path, serve)
            starts += 1
        try:
            return _connect(path)
        except OSError:
            time.sleep(0.05)
        if starts >= STARTS and proc.poll() not in (None, 0):
            break  # it cannot start: its log says why
    raise Failed(f"the session at {path} did not start{_log_tail(path)}")


def _spawn(path: str, serve: list[str]):
    """`cloudfs serve` in the background, in a session of its own: it
    outlives this process and whatever kills this process's group (an
    agent's tool, when a command times out)."""
    import subprocess

    with open(f"{path}.log", "ab") as log:
        return subprocess.Popen([sys.executable, "-m", "cloudfs.cli", "serve", "--socket", path, *serve],
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)


def _log_tail(path: str, lines: int = 5) -> str:
    try:
        with open(f"{path}.log", errors="replace") as f:
            tail = f.read().strip().splitlines()[-lines:]
    except OSError:
        return ""
    return (":\n" + "\n".join(tail)) if tail else ""


def _exchange(sock: socket.socket, req: dict) -> int:
    """Send one request; relay the session's output as it arrives; its exit status."""
    with sock:
        try:
            sock.sendall(json.dumps(req).encode() + b"\n")
        except OSError:
            raise Failed("the session ended before the command was sent") from None
        with sock.makefile("rb") as frames:
            while True:
                try:
                    raw = frames.readline()
                except OSError:  # the session's process died
                    break
                if not raw:
                    break
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if "err" in msg:
                    _write(sys.stderr, msg["err"])
                if "out" in msg:
                    _write(sys.stdout, msg["out"])
                if "exit" in msg:
                    return int(msg["exit"])
    raise Failed("the session ended before the command did")


def _write(stream, text: str) -> None:
    try:
        stream.write(text)
    except UnicodeEncodeError:
        stream.write(text.encode("ascii", "replace").decode())
    stream.flush()


if __name__ == "__main__":
    sys.exit(main())
