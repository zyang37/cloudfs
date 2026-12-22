"""The interactive shell on a terminal: a colored prompt, and plain `ls` in
columns, in ls --color's colors. Anywhere else (exec, serve, a pipe,
NO_COLOR) what is printed stays as it was."""

from __future__ import annotations

import io
import os
import shutil

import pytest
from fakes import make_shell
from test_core import queues_setup

from cloudfs import style
from cloudfs.model import Entry, Kind
from cloudfs.render import colored_label, name_lines

BOLD_BLUE, CYAN, DIM, BOLD_YELLOW, RESET = "\033[1m\033[34m", "\033[36m", "\033[2m", "\033[1m\033[33m", "\033[0m"


class Tty(io.StringIO):
    def isatty(self):
        return True


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    """No color setting from the environment the tests run in, and an
    80-column terminal whatever the real one is."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("CLICOLOR_FORCE", raising=False)
    monkeypatch.setattr(shutil, "get_terminal_size", lambda fallback=(80, 24): os.terminal_size((80, 24)))


def shell(out, *, interactive=True, write=False, setup=None, **kw):
    sh, f, _ = make_shell(setup or queues_setup(n_pages=1, per_page=6), start="/us-east-1", budget=50,
                          write=write, **kw)
    sh.out = out
    sh.interactive = interactive
    sh.startup()
    return sh


# --- the prompt ---------------------------------------------------------------
def test_on_a_terminal_the_prompt_is_colored_and_wrapped_for_readline():
    sh = shell(Tty())
    assert sh.prompt == "cloudfs:/us-east-1$ "  # unchanged: serve echoes it, tests read it
    wrapped = sh.styled_prompt(wrap=True)
    assert wrapped == (f"\001{DIM}\002cloudfs\001{RESET}\002:"
                       f"\001{BOLD_BLUE}\002/us-east-1\001{RESET}\002$ ")
    assert style.visible(wrapped) == sh.prompt
    # Every escape sequence sits between \001 and \002, and nothing else does.
    assert "\033" not in wrapped.split("\001")[0]
    for chunk in wrapped.split("\001")[1:]:
        code, _, rest = chunk.partition("\002")
        assert code.startswith("\033[") and "\033" not in rest
    plain_colored = sh.styled_prompt()
    assert plain_colored == f"{DIM}cloudfs{RESET}:{BOLD_BLUE}/us-east-1{RESET}$ "


def test_write_mode_shows_write_in_its_own_color(tmp_path):
    sh = shell(Tty(), write=True, action_state=tmp_path / "actions")
    assert sh.prompt == "cloudfs[write]:/us-east-1$ "
    assert f"{BOLD_YELLOW}[write]{RESET}" in sh.styled_prompt()
    assert f"\001{BOLD_YELLOW}\002[write]\001{RESET}\002" in sh.styled_prompt(wrap=True)
    assert style.visible(sh.styled_prompt(wrap=True)) == "cloudfs[write]:/us-east-1$ "


def test_the_prompt_is_plain_with_no_color_off_a_terminal_and_outside_the_interactive_shell(monkeypatch):
    assert shell(io.StringIO()).styled_prompt(wrap=True) == "cloudfs:/us-east-1$ "      # not a terminal
    assert shell(Tty(), interactive=False).styled_prompt(wrap=True) == "cloudfs:/us-east-1$ "  # exec, serve
    monkeypatch.setenv("NO_COLOR", "1")
    assert shell(Tty()).styled_prompt(wrap=True) == "cloudfs:/us-east-1$ "


def test_force_color_colors_the_prompt_off_a_terminal(monkeypatch):
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert DIM in shell(io.StringIO()).styled_prompt()


def test_the_repl_reads_at_the_colored_prompt_only_where_readline_draws_it(monkeypatch):
    from cloudfs import cli

    sh = shell(Tty())
    seen = []
    monkeypatch.setattr("builtins.input", lambda text: seen.append(text) or "pwd")
    monkeypatch.setattr(cli.sys, "stdin", Tty())
    monkeypatch.setattr(cli.sys, "stdout", Tty())
    cli.prompt(sh, editing=True)
    cli.prompt(sh, editing=False)  # no readline: input() prints the prompt as it is
    assert seen == [sh.styled_prompt(wrap=True), sh.styled_prompt()]
    assert "\001" in seen[0] and "\001" not in seen[1] and DIM in seen[1]
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO())  # input() does not use readline with stdin piped
    cli.prompt(sh, editing=True)
    assert seen[-1] == sh.styled_prompt()


def test_a_debug_line_redraws_the_colored_prompt_without_readline_markers(monkeypatch):
    from cloudfs import cli
    from cloudfs.debug import DebugLog, OverPrompt

    sh = shell(Tty())
    log = DebugLog(Tty(), color=False)
    sh.guard.listeners.append(log)
    monkeypatch.setattr(cli.sys, "stdin", Tty())
    monkeypatch.setattr(cli.sys, "stdout", Tty())
    seen = {}

    def fake_input(text):
        assert isinstance(log.stream, OverPrompt)
        seen["redraw"] = log.stream.prompt
        return "pwd"

    monkeypatch.setattr("builtins.input", fake_input)
    cli.prompt(sh, editing=True)
    assert seen["redraw"] == sh.styled_prompt() and "\001" not in seen["redraw"]


# --- columns --------------------------------------------------------------------
NAMES = ["alpha/", "b/", "charlie/", "d", "echo-echo/", "f", "golf/"]


def test_columns_fill_top_to_bottom_then_left_to_right():
    assert style.columns(NAMES, 80) == ["alpha/  b/  charlie/  d  echo-echo/  f  golf/"]
    assert style.columns(NAMES, 30) == [
        "alpha/    d           golf/",
        "b/        echo-echo/",
        "charlie/  f",
    ]
    assert style.columns(NAMES, 20) == [
        "alpha/    echo-echo/",
        "b/        f",
        "charlie/  golf/",
        "d",
    ]


def test_columns_fit_exactly_and_never_pad_the_last_column():
    names = ["aaaa", "bbbb", "cccc"]
    assert style.columns(names, 16) == ["aaaa  bbbb  cccc"]  # 16 columns: exactly fits
    assert style.columns(names, 15) == ["aaaa  cccc", "bbbb"]
    assert all(not line.endswith(" ") for w in range(1, 40) for line in style.columns(NAMES, w))


def test_a_name_wider_than_the_terminal_leaves_one_name_a_line():
    long = "x" * 100
    assert style.columns(["a/", long, "b"], 80) == ["a/", long, "b"]
    assert style.columns(NAMES, 5) == NAMES
    assert style.columns(["only/"], 80) == ["only/"]
    assert style.columns([], 80) == []


def test_column_widths_are_measured_on_the_visible_text():
    entries = [Entry("alpha", Kind.DIR), Entry("b", Kind.FILE), Entry("dlq", Kind.LINK, target="/us-east-1/sqs/q"),
               Entry("delta", Kind.RESOURCE), Entry("e", Kind.FILE)]
    for width in (10, 20, 30, 40, 80):
        plain = name_lines(entries, width)
        colored = name_lines(entries, width, color=True)
        assert [style.visible(line) for line in colored] == plain
        assert all(len(style.visible(line)) <= width or len(plain) == len(entries) for line in colored)
    assert style.visible(f"{BOLD_BLUE}ab/{RESET}") == "ab/"
    assert len(style.visible("\001\033[2m\002cloudfs\001\033[0m\002")) == len("cloudfs")


def test_directories_are_bold_blue_links_cyan_and_files_plain():
    assert colored_label(Entry("vpcs", Kind.DIR)) == f"{BOLD_BLUE}vpcs/{RESET}"
    assert colored_label(Entry("vol-0a1", Kind.RESOURCE)) == f"{BOLD_BLUE}vol-0a1/{RESET}"
    assert colored_label(Entry("dead-letter-queue", Kind.LINK, target="/us-east-1/sqs/orders-dlq")) == \
        f"{CYAN}dead-letter-queue{RESET} -> /us-east-1/sqs/orders-dlq"
    assert colored_label(Entry("metadata.json", Kind.FILE)) == "metadata.json"
    assert name_lines([Entry("a", Kind.DIR), Entry("b", Kind.FILE)]) == ["a/", "b"]  # no width, no color: as before


# --- ls in the shell ---------------------------------------------------------------
QUEUES = ["q0-0/", "q0-1/", "q0-2/", "q0-3/", "q0-4/", "q0-5/"]


def test_ls_on_a_terminal_prints_columns_in_color(monkeypatch):
    sh = shell(Tty())
    res = sh.run("ls /us-east-1/sqs")
    assert style.visible(res.text) == "  ".join(QUEUES)
    assert f"{BOLD_BLUE}q0-0/{RESET}" in res.text
    monkeypatch.setattr(shutil, "get_terminal_size", lambda fallback=(80, 24): os.terminal_size((20, 24)))
    assert style.visible(sh.run("ls /us-east-1/sqs").text).splitlines() == ["q0-0/  q0-2/  q0-4/", "q0-1/  q0-3/  q0-5/"]
    assert style.visible(sh.run("ls -1 /us-east-1/sqs").text).splitlines() == QUEUES  # -1: one a line


def test_ls_with_no_color_still_prints_columns_on_a_terminal(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    sh = shell(Tty())
    assert sh.run("ls /us-east-1/sqs").text == "  ".join(QUEUES)


def test_ls_prints_one_plain_name_a_line_off_a_terminal_and_outside_the_interactive_shell():
    expected = "\n".join(QUEUES)
    assert shell(io.StringIO()).run("ls /us-east-1/sqs").text == expected
    assert shell(Tty(), interactive=False).run("ls /us-east-1/sqs").text == expected  # exec, serve


def test_ls_l_colors_only_its_names_on_a_terminal_and_json_is_untouched():
    tty, pipe = shell(Tty()), shell(io.StringIO())
    colored, plain = tty.run("ls -l /us-east-1/sqs").text, pipe.run("ls -l /us-east-1/sqs").text
    assert style.visible(colored) == plain and f"{BOLD_BLUE}q0-0/{RESET}" in colored
    assert all(line.split("\033")[0] == p.split("q0-")[0] for line, p in zip(colored.splitlines()[1:], plain.splitlines()[1:]))
    a, b = tty.run("ls --json /us-east-1/sqs"), pipe.run("ls --json /us-east-1/sqs")
    assert {**a.output, "scanned_at": None} == {**b.output, "scanned_at": None}
    tty.out.truncate(0)
    tty.emit(tty.run("ls --json /us-east-1/sqs"))
    assert "\033" not in tty.out.getvalue() and '"q0-5"' in tty.out.getvalue()


def test_notes_after_the_names_keep_their_own_lines():
    sh, f, _ = make_shell(queues_setup(n_pages=3, per_page=3), start="/us-east-1", budget=50)
    sh.out, sh.interactive, sh.max_pages = Tty(), True, 1
    sh.startup()
    lines = sh.run("ls /us-east-1/sqs").text.splitlines()
    assert [style.visible(x) for x in lines] == [
        "q0-0/  q0-1/  q0-2/",
        "… more entries not loaded (showing the first 3; ls --next for more)",
    ]
    assert "\033" not in lines[-1]


def test_ls_r_and_several_paths_print_columns_too():
    sh = shell(Tty())
    text = style.visible(sh.run("ls /us-east-1/sqs /us-east-1/sqs/q0-0").text)
    assert text == "/us-east-1/sqs:\n" + "  ".join(QUEUES) + \
        "\n\n/us-east-1/sqs/q0-0:\nmetadata.json  attributes.json  metrics/"
    rec = style.visible(sh.run("ls -R /us-east-1/sqs/q0-0").text)
    assert rec.splitlines()[:2] == ["/us-east-1/sqs/q0-0:", "metadata.json  attributes.json  metrics/"]


# --- cat's JSON ---------------------------------------------------------------
def test_json_colors_paint_keys_strings_literals_and_null_and_keep_the_text():
    import json

    text = json.dumps({"Name": 'web "1" : x', "Size": 8, "Ok": True, "Gone": None, "Rate": -1.5e3,
                       "Tags": [{"Key": "a:b", "Value": "-3"}]}, indent=2)
    colored = style.json_colors(text)
    assert style.visible(colored) == text
    assert f'{BOLD_BLUE}"Name"{RESET}: \033[32m"web \\"1\\" : x"{RESET}' in colored   # a colon inside a value
    assert f"{CYAN}8{RESET}" in colored and f"{CYAN}true{RESET}" in colored and f"{CYAN}-1500.0{RESET}" in colored
    assert f"{DIM}null{RESET}" in colored
    assert f'\033[32m"-3"{RESET}' in colored                                           # a number in a string


def test_cat_colors_json_only_in_the_interactive_shell_on_a_terminal(monkeypatch):
    path = "/us-east-1/sqs/q0-0/metadata.json"
    plain = shell(io.StringIO()).run(f"cat {path}").text
    assert "\033[" not in plain
    colored = shell(Tty()).run(f"cat {path}").text
    assert colored != plain and style.visible(colored) == plain
    assert "\033[" not in shell(Tty(), interactive=False).run(f"cat {path}").text   # exec, serve
    monkeypatch.setenv("NO_COLOR", "1")
    assert shell(Tty()).run(f"cat {path}").text == plain


# --- paging -------------------------------------------------------------------
def _pager(monkeypatch, tty, rows=24):
    """sys.stdout as the terminal, its size, and the pager's calls recorded."""
    import subprocess
    import sys

    monkeypatch.setattr(sys, "stdout", tty)
    monkeypatch.setattr(shutil, "get_terminal_size", lambda fallback=(80, 24): os.terminal_size((80, rows)))
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw["input"], kw["env"]["LESS"])))
    return calls


def test_output_taller_than_the_terminal_goes_through_the_pager(monkeypatch):
    from cloudfs.commands import Result

    tty = Tty()
    calls = _pager(monkeypatch, tty, rows=5)
    monkeypatch.delenv("PAGER", raising=False)
    monkeypatch.delenv("LESS", raising=False)
    sh = shell(tty)
    tall = "\n".join(f"line {i}" for i in range(10))
    sh.emit(Result(command="cat", text=tall))
    assert calls == [(["less"], tall + "\n", "FRX")] and tty.getvalue() == ""  # shown by the pager only
    sh.emit(Result(command="cat", text="short"))                                 # fits: printed
    assert len(calls) == 1 and tty.getvalue() == "short\n"
    monkeypatch.setenv("PAGER", "most -s")
    monkeypatch.setenv("LESS", "R")
    sh.emit(Result(command="cat", text=tall))
    assert calls[-1] == (["most", "-s"], tall + "\n", "R")                       # the user's own settings


def test_no_pager_off_the_terminal_outside_the_shell_or_with_pager_empty(monkeypatch):
    from cloudfs.commands import Result

    tall = "\n".join(f"line {i}" for i in range(50))
    tty = Tty()
    calls = _pager(monkeypatch, tty)
    shell(Tty()).emit(Result(command="cat", text=tall))                 # not the process's stdout
    shell(tty, interactive=False).emit(Result(command="cat", text=tall))  # exec, serve
    monkeypatch.setenv("PAGER", "")
    shell(tty).emit(Result(command="cat", text=tall))
    assert calls == [] and tty.getvalue() == (tall + "\n") * 2


def test_a_missing_pager_prints_the_text_instead(monkeypatch):
    import subprocess
    import sys

    from cloudfs.commands import Result

    tty = Tty()
    monkeypatch.setattr(sys, "stdout", tty)
    monkeypatch.setattr(shutil, "get_terminal_size", lambda fallback=(80, 24): os.terminal_size((80, 3)))
    monkeypatch.setenv("PAGER", "no-such-pager-anywhere")

    def missing(*a, **k):
        raise FileNotFoundError("no-such-pager-anywhere")

    monkeypatch.setattr(subprocess, "run", missing)
    shell(tty).emit(Result(command="cat", text="a\nb\nc\nd"))
    assert tty.getvalue() == "a\nb\nc\nd\n"


# --- help and status ----------------------------------------------------------
def test_help_makes_usages_bold_and_the_notes_dim_on_a_terminal_only(monkeypatch):
    tty, pipe = shell(Tty()), shell(io.StringIO())
    page, plain = tty.run("help").text, pipe.run("help").text
    assert style.visible(page) == plain and "\033[1mls [-l]" in page and f"{DIM}Paths look like" in page
    assert tty.run("help").output == plain                                 # JSON keeps the plain text
    one = tty.run("ls --help")
    assert one.text.startswith("\033[1mls [-l]") and style.visible(one.text) == one.output
    assert "\033" not in shell(Tty(), interactive=False).run("help").text   # exec, serve
    monkeypatch.setenv("NO_COLOR", "1")
    assert shell(Tty()).run("help").text == plain


def test_status_makes_its_header_bold_on_a_terminal(tmp_path):
    from cloudfs.write.commands import table
    from cloudfs.write.store import Action

    action = Action(id=1, verb="rm", op="delete", state="valid", account="123456789012", profile=None,
                    path="/us-east-1/sqs/old", region="us-east-1", scope="us-east-1", service="sqs",
                    category="queues", type_name="AWS::SQS::Queue")
    plain = table([action])
    colored = table([action], color=True)
    assert style.visible(colored) == plain
    assert colored.splitlines()[0] == f"\033[1m{plain.splitlines()[0]}{RESET}"
    assert colored.splitlines()[1:] == plain.splitlines()[1:]
