"""The terminal path of write mode: a planning command opens $EDITOR on the
action's file and checks the action when the editor closes.

No person is needed: EDITOR is a script that rewrites the file and exits (the
way `git commit` is tested), and the shell runs on a pseudo-terminal so that
it sees one on both ends."""

from __future__ import annotations

import os
import pty
import re
import stat
import subprocess
import sys
from pathlib import Path

from fakes import make_write_shell

from cloudfs.write import editor

TESTS = Path(__file__).resolve().parent
DRIVER = """
import sys
from pathlib import Path
sys.path.insert(0, {tests!r})
from fakes import make_write_shell
sh, cloud, out = make_write_shell(Path(sys.argv[1]), interactive=True)
sh.out = sys.stdout
for line in sys.argv[2:]:
    sh.emit(sh.run(line))
print("writes sent:", cloud.writes())
"""


def script(path: Path, body: str) -> str:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def on_a_pty(argv: list[str], env: dict[str, str]) -> str:
    """Run argv with a pseudo-terminal as its stdin, stdout and stderr; what it printed."""
    master, slave = pty.openpty()
    proc = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, env=env, close_fds=True)
    os.close(slave)
    out = b""
    while True:
        try:
            data = os.read(master, 4096)
        except OSError:  # the child closed its end
            break
        if not data:
            break
        out += data
    os.close(master)
    assert proc.wait(timeout=60) == 0, out.decode()
    # As a terminal shows it: "\\r" + erase-line (push redraws its progress line) wipes what the line held.
    lines = [line.split("\r\x1b[K")[-1] for line in out.decode().replace("\r\n", "\n").split("\n")]
    return "\n".join(lines)


def shell_on_a_pty(tmp_path: Path, editor_script: str, *lines: str) -> str:
    env = {**os.environ, "EDITOR": editor_script, "XDG_CACHE_HOME": str(tmp_path / "cache")}
    env.pop("VISUAL", None)
    return on_a_pty([sys.executable, "-c", DRIVER.format(tests=str(TESTS)), str(tmp_path), *lines], env)


def test_the_editor_is_visual_then_editor_then_vi(monkeypatch):
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.delenv("EDITOR", raising=False)
    assert editor.command() == ["vi"]
    monkeypatch.setenv("EDITOR", "nano")
    assert editor.command() == ["nano"]
    monkeypatch.setenv("VISUAL", "code --wait")
    assert editor.command() == ["code", "--wait"]


def test_edit_runs_the_editor_on_the_file_and_says_when_it_could_not(tmp_path, monkeypatch):
    f = tmp_path / "a.yaml"
    f.write_text("A: 1\n")
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.setenv("EDITOR", script(tmp_path / "ed", 'echo "B: 2" >> "$1"\n'))
    assert editor.edit(f) is None and f.read_text() == "A: 1\nB: 2\n"
    monkeypatch.setenv("EDITOR", script(tmp_path / "bad", "exit 3\n"))
    assert editor.edit(f) == f"{tmp_path}/bad exited with status 3"
    monkeypatch.setenv("EDITOR", "/no/such/editor")
    assert editor.edit(f).startswith("could not run /no/such/editor: ")


def test_at_a_terminal_new_opens_the_editor_and_checks_when_it_closes(tmp_path):
    ed = script(tmp_path / "ed", 'echo "VisibilityTimeout: 45" >> "$1"\n')
    out = shell_on_a_pty(tmp_path, ed, "new sqs/orders", "status")
    lines = out.splitlines()
    assert lines[0] == "[1] new /us-east-1/sqs/orders (AWS::SQS::Queue): valid"   # checked: no path line, no "draft"
    assert lines[2].split()[:4] == ["1", "new", "/us-east-1/sqs/orders", "valid"]
    assert lines[-1] == "writes sent: []"
    assert (tmp_path / "actions" / "001-new-sqs-orders.yaml").read_text().endswith("VisibilityTimeout: 45\n")


def test_leaving_the_editor_with_the_file_unfinished_is_a_draft(tmp_path):
    out = shell_on_a_pty(tmp_path, script(tmp_path / "ed", "exit 0\n"), "new sqs")       # saved as the template stands
    assert out.splitlines()[0] == "[1] new /us-east-1/sqs (AWS::SQS::Queue): draft (1 error; status 1)"
    broken = script(tmp_path / "ed2", 'echo "Tags: [" >> "$1"\n')
    out = shell_on_a_pty(tmp_path / "b", broken, "new sqs/orders", "status 1")
    assert out.splitlines()[0] == "[1] new /us-east-1/sqs/orders (AWS::SQS::Queue): draft (1 error; status 1)"
    assert "(file) (line " in out


def test_at_a_terminal_edit_reopens_the_file(tmp_path):
    ed = script(tmp_path / "ed", 'if grep -q "^QueueName: \\"orders\\"" "$1"; then echo "DelaySeconds: 5" >> "$1"; '
                                 'else echo "QueueName: \\"orders\\"" >> "$1"; fi\n')
    out = shell_on_a_pty(tmp_path, ed, "new sqs", "edit 1", "push")
    lines = out.splitlines()
    assert lines[:2] == ["[1] new /us-east-1/sqs (AWS::SQS::Queue): valid", "[1] new /us-east-1/sqs: valid"]
    assert re.fullmatch(r"\[1\] new /us-east-1/sqs/orders: succeeded in \d+ s", lines[2])   # real time: a slow machine takes 1 s
    assert lines[-1] == "writes sent: ['CREATE']"


def test_an_editor_that_cannot_run_still_leaves_the_action_planned_and_says_where(tmp_path):
    out = shell_on_a_pty(tmp_path, "/no/such/editor", "new sqs/orders")
    assert out.splitlines()[0] == "[1] new /us-east-1/sqs/orders (AWS::SQS::Queue): valid"
    assert f"{tmp_path}/actions/001-new-sqs-orders.yaml (could not run /no/such/editor: " in out.splitlines()[1]


def test_without_a_terminal_no_editor_runs_even_in_an_interactive_session(tmp_path, monkeypatch):
    marker = tmp_path / "ran"
    monkeypatch.setenv("EDITOR", script(tmp_path / "ed", f'touch "{marker}"\n'))
    sh, cloud, out = make_write_shell(tmp_path, interactive=True)      # its output is not a terminal
    res = sh.run("new sqs/orders")
    assert res.text.splitlines() == ["[1] new /us-east-1/sqs/orders (AWS::SQS::Queue): draft",
                                     f"    {tmp_path}/actions/001-new-sqs-orders.yaml"]
    assert not marker.exists()
