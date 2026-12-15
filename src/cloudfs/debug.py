"""--debug: one line per AWS call on stderr, in color on a terminal.

    aws us-east-1 sqs ListQueues  ok 132ms
    aws us-east-1 cloudcontrol ListResources TypeName=AWS::EC2::Volume  ok 288ms  look-ahead
    aws us-east-1 s3 HeadBucket Bucket=sample-lake  NoSuchBucket 95ms
    aws us-east-1 s3 GetObject Bucket=b Key=k  refused: s3:GetObject is not allowed: …
    aws us-east-1 ec2 DescribeVpcs  skipped: request budget of 200 used up (command)

Botocore reports the result and duration when a call finishes. Calls without
a completion hook are printed when they start. Each command ends with a
summary (`aws: 3 calls in 0.8s`, or `aws: no calls (answered from the cache, read 12s ago)`).
Color follows the terminal: NO_COLOR turns it off, FORCE_COLOR forces it on.
"""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Callable
from typing import Any, TextIO

from .guard import CallRecord

RESET = "\033[0m"
BOLD, DIM = "\033[1m", "\033[2m"
RED, GREEN, YELLOW, MAGENTA, CYAN = "\033[31m", "\033[32m", "\033[33m", "\033[35m", "\033[36m"

PARAM_MAX = 48     # characters per parameter value
PARAMS_MAX = 120   # characters for all parameters


def want_color(stream: TextIO) -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR") or os.environ.get("CLICOLOR_FORCE"):
        return True
    isatty = getattr(stream, "isatty", None)
    return bool(isatty and isatty())


def brief(params: dict[str, Any] | None) -> str:
    """`Key=value` for the parameters that say what was asked; long values and
    tokens are cut."""
    out: list[str] = []
    for k, v in (params or {}).items():
        if v is None or v == "" or v == [] or v == {}:
            continue
        if isinstance(v, (dict, list)):
            text = f"[{len(v)}]" if isinstance(v, list) else "{…}"
        else:
            text = str(v)
        if k.endswith("Token") and len(text) > 12:
            text = text[:8] + "…"
        elif len(text) > PARAM_MAX:
            text = text[:PARAM_MAX - 1] + "…"
        out.append(f"{k}={text}")
    line = ""
    for part in out:  # whole parameters only: never cut one mid-value
        if len(line) + len(part) + 1 > PARAMS_MAX:
            return (line + " …").strip()
        line = f"{line} {part}" if line else part
    return line


class DebugLog:
    """A Guard listener (see Guard.listeners)."""

    def __init__(self, stream: TextIO | None = None, color: bool | None = None):
        self.stream = stream or sys.stderr
        self.color = want_color(self.stream) if color is None else color
        self._lock = threading.Lock()

    def _c(self, code: str, text: str) -> str:
        return f"{code}{text}{RESET}" if self.color and text else text

    def redirect(self, stream: TextIO) -> TextIO:
        """Write to `stream` from now on (between lines, never inside one);
        returns the stream written to so far."""
        with self._lock:
            prev, self.stream = self.stream, stream
        return prev

    # --- Guard listener -------------------------------------------------------
    def started(self, rec: CallRecord, pending: bool) -> None:
        """A call passed (or failed) the guard. `pending`: a result will follow."""
        if not rec.sent:
            err = rec.error or ""
            # Index-only probes and cancelled look-ahead never were calls, and
            # look-ahead stopping at its small budget is how it always ends.
            if err.startswith("no requests allowed here") or "cancelled" in err \
                    or (rec.phase in ("lookahead", "refresh") and "used up" in err):
                return
            color = RED if not rec.allowlisted else YELLOW
            word = "refused" if not rec.allowlisted else "skipped"
            self._write(rec, self._c(color, f"{word}: {err}"))
        elif not pending:
            self._write(rec, "")

    def finished(self, rec: CallRecord) -> None:
        ok = rec.outcome == "ok"
        result = self._c(GREEN if ok else RED, rec.outcome or "?")
        if rec.ms is not None:
            result += " " + self._c(DIM, f"{rec.ms:.0f}ms")
        self._write(rec, result)

    def command_done(self, calls: int, seconds: float, why: str | None = None) -> None:
        """The closing line of one command."""
        text = f"{calls} call{'s' if calls != 1 else ''} in {seconds:.1f}s" if calls else "no calls"
        if why:
            text += f" ({why})"
        with self._lock:
            self.stream.write(self._c(DIM, f"aws: {text}") + "\n")
            self.stream.flush()

    def say(self, text: str) -> None:
        """A line that is not a request (the heat scheduler's table, after a command)."""
        with self._lock:
            self.stream.write(self._c(DIM, text) + "\n")
            self.stream.flush()

    # --- output -----------------------------------------------------------------
    def _write(self, rec: CallRecord, result: str) -> None:
        parts = [self._c(MAGENTA, "aws"), self._c(CYAN, rec.region), self._c(BOLD, f"{rec.service} {rec.operation}")]
        args = brief(rec.params)
        if args:
            parts.append(self._c(DIM, args))
        line = " ".join(parts)
        if result:
            line += "  " + result
        if rec.phase == "lookahead":
            line += "  " + self._c(YELLOW, "look-ahead")
        elif rec.phase == "refresh":
            line += "  " + self._c(YELLOW, "keep fresh")
        elif rec.phase == "warmup":
            line += "  " + self._c(YELLOW, "warmup")
        elif rec.phase == "write":
            line += "  " + self._c(RED, "write")
        with self._lock:
            self.stream.write(line + "\n")
            self.stream.flush()


class OverPrompt:
    """The debug stream while the shell waits at its prompt: a line that
    arrives during a background read is printed above the prompt, and
    the prompt is redrawn with what was typed so far, so no call lands in
    the middle of your input. When the stream is not a terminal, lines are
    written as they are. `typed` gives the input so far (readline's buffer)."""

    def __init__(self, stream: TextIO, prompt: str, typed: Callable[[], str] | None = None):
        self.stream = stream
        self.prompt = prompt
        self._typed = typed if typed is not None else _line_buffer
        self._tty = bool(getattr(stream, "isatty", lambda: False)())

    def write(self, text: str) -> None:
        if self._tty and text.endswith("\n"):
            text = "\r\033[K" + text + self.prompt + self._typed()  # clear the prompt line, print, redraw
        self.stream.write(text)

    def flush(self) -> None:
        self.stream.flush()

    def isatty(self) -> bool:
        return self._tty


def _line_buffer() -> str:
    try:
        import readline

        return readline.get_line_buffer()
    except Exception:  # noqa: BLE001 - no readline: nothing to redraw
        return ""
