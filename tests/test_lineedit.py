"""The interactive shell's line editor, driven through prompt_toolkit with
typed bytes and a terminal that records what is written to it."""

from __future__ import annotations

import io
import re
from contextlib import contextmanager

import pytest
from fakes import make_shell
from prompt_toolkit.application import create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.document import Document
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output.vt100 import Vt100_Output
from test_core import queues_setup
from test_terminal_style import Tty

from cloudfs import lineedit
from cloudfs.debug import DebugLog
from cloudfs.lineedit import LineEditor, ShellCompleter, load_history, save_history

# What libedit wrote for six typed lines (Python's readline on macOS).
LIBEDIT_HISTORY = rb"""_HiStOrY_V2_
ls\040-l\040sqs
grep\040"a\040b"\040x\134\040y
back\134slash\040\134040\040literal
tab\011here
ctrl\^A\^[\^?
""" + "cd\\040héllo/日本\n".encode()


@pytest.fixture(autouse=True)
def _color_by_terminal(monkeypatch):
    for name in ("NO_COLOR", "FORCE_COLOR", "CLICOLOR_FORCE"):
        monkeypatch.delenv(name, raising=False)


def shell():
    sh, _, _ = make_shell(queues_setup(), start="/us-east-1")
    sh.out = Tty()
    sh.interactive = True
    sh.startup()
    return sh


@contextmanager
def terminal():
    """Keys sent to the first are typed; the second receives what is shown."""
    screen = Tty()
    with create_pipe_input() as keys:
        output = Vt100_Output(screen, lambda: Size(rows=24, columns=80), term="xterm-256color")
        with create_app_session(input=keys, output=output):
            yield keys, screen


def test_the_prompt_is_drawn_with_each_color_ahead_of_its_own_text(tmp_path):
    with terminal() as (keys, screen):
        editor = LineEditor(shell(), tmp_path / "history")
        keys.send_text("pwd\r")
        assert editor.read() == "pwd"
    shown = screen.getvalue()
    codes = r"(?:\x1b\[[0-9;]*m)*"
    assert re.search(rf"\x1b\[[0-9;]*;2m{codes}cloudfs{codes}:", shown)          # dim
    assert re.search(rf"\x1b\[[0-9;]*34[0-9;]*m{codes}/us-east-1{codes}\$", shown)  # blue


def test_control_c_and_control_d_end_a_read_as_input_does(tmp_path):
    with terminal() as (keys, screen):
        editor = LineEditor(shell(), tmp_path / "history")
        keys.send_text("ls\x01\x03")  # typed, cursor moved home, then ^C
        with pytest.raises(KeyboardInterrupt):
            editor.read()
        keys.send_text("\x04")
        with pytest.raises(EOFError):
            editor.read()
    assert "^C" in screen.getvalue()


def paste(text):
    return f"\x1b[200~{text}\x1b[201~"  # as a terminal marks pasted text


def test_each_pasted_line_is_read_on_its_own_and_an_unfinished_one_can_be_edited(tmp_path):
    with terminal() as (keys, _):
        editor = LineEditor(shell(), tmp_path / "history")
        keys.send_text(paste("pwd\r\ncd sqs\n\nls"))
        assert [editor.read(), editor.read(), editor.read()] == ["pwd", "cd sqs", ""]
        keys.send_text(" -l\r")  # the last line had no line end: it waits for Enter
        assert editor.read() == "ls -l"
        editor.close()
    assert (tmp_path / "history").read_text() == "pwd\ncd sqs\nls -l\n"


def test_lines_pasted_inside_a_line_split_it(tmp_path):
    with terminal() as (keys, _):
        editor = LineEditor(shell(), tmp_path / "history")
        keys.send_text("abcd\x02\x02" + paste("1\n2"))  # pasted between b and c
        assert editor.read() == "ab1"
        keys.send_text("\r")
        assert editor.read() == "2cd"
        keys.send_text("ls " + paste("sqs") + "\r")  # one line: inserted, not run
        assert editor.read() == "ls sqs"


def test_discard_drops_the_pasted_lines_not_read_yet(tmp_path):
    with terminal() as (keys, _):
        editor = LineEditor(shell(), tmp_path / "history")
        keys.send_text(paste("pwd\nls\n"))
        assert editor.read() == "pwd"
        editor.discard()
        keys.send_text("cd sqs\r")
        assert editor.read() == "cd sqs"


def test_history_is_kept_between_sessions_readable_by_its_owner_only(tmp_path):
    path = tmp_path / "state" / "cloudfs" / "history"
    with terminal() as (keys, _):
        first = LineEditor(shell(), path)
        keys.send_text("ls ec2\rcd sqs\r")
        assert [first.read(), first.read()] == ["ls ec2", "cd sqs"]
        first.close()
        assert path.read_text() == "ls ec2\ncd sqs\n"
        assert path.stat().st_mode & 0o777 == 0o600  # commands name accounts and resources

        second = LineEditor(shell(), path)
        keys.send_text("\x1b[A\x1b[A\r")  # up, up
        assert second.read() == "ls ec2"
        second.close()
    assert path.read_text() == "ls ec2\ncd sqs\nls ec2\n"

    LineEditor(shell(), path).close()  # a session in which no line was read keeps them all
    assert path.read_text() == "ls ec2\ncd sqs\nls ec2\n"


def test_a_history_written_through_libedit_is_read_as_it_was_typed(tmp_path):
    path = tmp_path / "history"
    path.write_bytes(LIBEDIT_HISTORY)
    lines = load_history(path)
    assert lines == ["ls -l sqs", 'grep "a b" x\\ y', "back\\slash \\040 literal", "tab\there",
                     "ctrl\x01\x1b\x7f", "cd héllo/日本"]
    save_history(path, lines)
    assert load_history(path) == lines and not path.read_bytes().startswith(b"_HiStOrY_V2_")


def test_history_is_cut_to_its_length(tmp_path, monkeypatch):
    monkeypatch.setattr(lineedit, "HISTORY_LENGTH", 2)
    save_history(tmp_path / "history", ["a", "b", "c"])
    assert load_history(tmp_path / "history") == ["b", "c"]


def test_history_that_cannot_be_kept_does_not_stop_the_shell(tmp_path):
    path = tmp_path / "history"
    path.mkdir()  # cannot be read or written as a file
    assert load_history(path) is None
    save_history(path, ["ls"])  # no exception
    with terminal() as (keys, _):
        editor = LineEditor(shell(), path)
        keys.send_text("ls\r")
        assert editor.read() == "ls"
        editor.close()


def test_tab_completes_commands_then_paths_from_the_index():
    sh = shell()
    sh.run("ls sqs")
    completer = ShellCompleter(sh)

    def complete(before):
        return [(c.text, c.start_position) for c in completer.get_completions(Document(before), None)]

    assert ("pwd ", -2) in complete("pw")
    assert ("sqs/", -2) in complete("ls sq")
    assert ("sqs/q0-0/", -5) in complete("ls sqs/q")


def test_a_debug_line_that_arrives_at_the_prompt_is_printed_above_it(tmp_path, monkeypatch):
    with terminal() as (keys, screen):
        sh = shell()
        stderr = Tty()
        log = DebugLog(stderr, color=True)
        sh.guard.listeners.append(log)
        editor = LineEditor(sh, tmp_path / "history")
        prompt = editor._session.prompt

        def prompt_with_a_background_line(message, **kwargs):
            log.say("look-ahead line")
            keys.send_text("pwd\r")
            return prompt(message, **kwargs)

        monkeypatch.setattr(editor._session, "prompt", prompt_with_a_background_line)
        assert editor.read() == "pwd"
    assert "\x1b[2mlook-ahead line\x1b[0m" in screen.getvalue()  # on the screen, colors intact
    assert stderr.getvalue() == "" and log.stream is stderr     # restored once the line is read


def test_a_debug_log_that_is_not_on_a_terminal_is_left_where_it_goes(tmp_path):
    with terminal() as (keys, _):
        sh = shell()
        out = io.StringIO()
        sh.guard.listeners.append(DebugLog(out, color=False))
        editor = LineEditor(sh, tmp_path / "history")
        keys.send_text("pwd\r")
        sh.guard.listeners[-1].say("kept")
        assert editor.read() == "pwd"
    assert out.getvalue() == "kept\n"
