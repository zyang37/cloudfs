"""The interactive shell's line editor: the line read at the prompt, Tab
completion, and the history kept between sessions.

prompt_toolkit draws the prompt, so it looks the same whichever library
Python's `readline` module was built on (macOS's libedit writes a prompt's
color codes ahead of its text, which leaves the text uncolored). Only cli.repl
imports this module, and only on a terminal.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterator
from pathlib import Path

from prompt_toolkit import PromptSession
from prompt_toolkit.application import get_app_session
from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.enums import DEFAULT_BUFFER
from prompt_toolkit.filters import has_focus
from prompt_toolkit.formatted_text import ANSI
from prompt_toolkit.history import History
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.keys import Keys
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.shortcuts import CompleteStyle

from . import paths, style
from .debug import DebugLog
from .shell import Shell

HISTORY_LENGTH = 1000  # lines of the interactive shell's history kept between sessions

# A history file written through libedit (CloudFS used `readline`) starts with this
# line, and writes a space or a control character as \040 or \^A.
_LIBEDIT_HEADER = b"_HiStOrY_V2_"
_LIBEDIT_ESCAPE = re.compile(rb"\\(?:([0-7]{3})|\^(.))")


def _unescape(m: re.Match[bytes]) -> bytes:
    if m[1]:
        return bytes([int(m[1], 8) & 0xFF])
    return b"\x7f" if m[2] == b"?" else bytes([m[2][0] & 0x1F])


def load_history(path: Path) -> list[str] | None:
    """The lines of earlier sessions, oldest first; None when the file cannot be
    read, so it is left as it is."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        data = path.read_bytes() if path.exists() else b""
    except OSError:
        return None
    lines = data.split(b"\n")
    if lines[0] == _LIBEDIT_HEADER:
        lines = [_LIBEDIT_ESCAPE.sub(_unescape, line) for line in lines[1:]]
    return [line.decode("utf-8", "surrogateescape") for line in lines if line][-HISTORY_LENGTH:]


def save_history(path: Path, lines: list[str]) -> None:
    """Keep the history for the next session, readable by its owner only
    (commands name accounts and resources). Best effort: a shell that cannot
    save still ends normally."""
    text = "".join(line.replace("\n", " ") + "\n" for line in lines[-HISTORY_LENGTH:])
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))  # never readable by others, even briefly
        path.chmod(0o600)
        path.write_bytes(text.encode("utf-8", "surrogateescape"))
    except OSError:
        pass


class _Lines(History):
    """prompt_toolkit's history over a list that always holds every line:
    its own copy is filled only once a prompt is up."""

    def __init__(self, lines: list[str]):
        super().__init__()
        self.lines = list(lines)

    def load_history_strings(self) -> Iterator[str]:
        yield from reversed(self.lines)  # newest first

    def store_string(self, string: str) -> None:
        self.lines.append(string)


class ShellCompleter(Completer):
    """Tab: command names for the first word, then paths, from what the index
    already knows (never a request)."""

    def __init__(self, sh: Shell):
        self.sh = sh

    def get_completions(self, document: Document, complete_event: CompleteEvent) -> Iterator[Completion]:
        before = document.text_before_cursor
        word = re.split(r"[ \t]", before)[-1]
        for candidate in self.candidates(before, word):
            yield Completion(candidate, start_position=-len(word))

    def candidates(self, before: str, text: str) -> list[str]:
        """What the word `text`, at the end of `before`, can be completed to."""
        sh = self.sh
        words = [*sh.commands, *(a for a in sh.aliases if a.isidentifier())]  # quit, ll, dir
        if " " not in before.lstrip():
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


class LineEditor:
    """Reads the interactive shell's lines on a terminal, with the history in
    `history_path`."""

    def __init__(self, sh: Shell, history_path: Path):
        self.sh = sh
        saved = load_history(history_path)
        self._path = None if saved is None else history_path
        self._history = _Lines(saved or [])
        self._pasted = ""  # what a paste of several lines has still to give
        output = get_app_session().output
        # Nothing drawn here needs the cursor's position, and asking a terminal
        # that does not answer prints a warning.
        if hasattr(output, "enable_cpr"):
            output.enable_cpr = False
        self._session: PromptSession[str] = PromptSession(
            history=self._history, completer=ShellCompleter(sh), complete_style=CompleteStyle.READLINE_LIKE,
            complete_while_typing=False, enable_suspend=True, key_bindings=self._key_bindings())

    def _key_bindings(self) -> KeyBindings:
        keys = KeyBindings()

        @keys.add("c-c")
        @keys.add("<sigint>")
        def interrupt(event: KeyPressEvent) -> None:  # ^C after what was typed, as a shell shows it
            buffer = event.current_buffer
            buffer.cursor_position = len(buffer.text)
            buffer.insert_text("^C")
            event.app.exit(exception=KeyboardInterrupt)

        @keys.add(Keys.BracketedPaste, filter=has_focus(DEFAULT_BUFFER))
        def paste(event: KeyPressEvent) -> None:  # each pasted line is a command, not one long one
            buffer = event.current_buffer
            first, newline, rest = event.data.replace("\r\n", "\n").replace("\r", "\n").partition("\n")
            if not newline:
                buffer.insert_text(first)
                return
            self._pasted = rest + buffer.document.text_after_cursor
            buffer.document = Document(buffer.document.text_before_cursor + first)
            buffer.validate_and_handle()

        return keys

    def discard(self) -> None:
        """Drop the pasted lines not run yet (^C while a command ran)."""
        self._pasted = ""

    def read(self) -> str:
        """One line at the prompt, in color when the shell colors (Shell.color).
        A --debug line that arrives meanwhile from a background read is printed
        above the prompt, which is redrawn with what was typed. Raises EOFError
        (^D) and KeyboardInterrupt (^C)."""
        message = ANSI(self.sh.styled_prompt())
        # The next pasted line runs as it is; an unfinished last one can still be edited.
        line, newline, self._pasted = self._pasted.partition("\n")
        # A log sent to a file or a pipe stays where it goes.
        logs = [x for x in self.sh.guard.listeners if isinstance(x, DebugLog) and style.isatty(x.stream)]
        if not logs:
            return self._session.prompt(message, default=line, accept_default=bool(newline))
        with patch_stdout(raw=True):  # sys.stdout now writes above the prompt; raw: colors pass through
            streams = [log.redirect(sys.stdout) for log in logs]
            try:
                return self._session.prompt(message, default=line, accept_default=bool(newline))
            finally:
                for log, stream in zip(logs, streams):
                    log.redirect(stream)

    def close(self) -> None:
        """Save the history, this session's lines included."""
        if self._path is not None:
            save_history(self._path, self._history.lines)
