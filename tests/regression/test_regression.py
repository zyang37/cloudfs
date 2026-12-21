"""Run real commands on a made-up account and compare what they print with saved output.

Each folder in golden/ is a case: commands.txt is one `cloudfs exec` session started in /us-east-1, one
command per line, and output.txt and output.json are what it printed, as text and as JSON, when it was
last known to be right. After an intended change, refresh the output and review the diff:

    uv run pytest -q tests/regression --update-golden
"""

from __future__ import annotations

import difflib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
GOLDEN = HERE / "golden"

CASES = {path.parent.name: path.read_text(encoding="utf-8").splitlines() for path in sorted(GOLDEN.glob("*/commands.txt"))}


def run(tmp_path: Path, commands: list[str], *options: str) -> subprocess.CompletedProcess[str]:
    """One `cloudfs exec` on the made-up account, with no AWS settings of yours in reach."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("AWS_")}
    env |= {"HOME": str(tmp_path), "AWS_CONFIG_FILE": os.devnull, "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
            "AWS_EC2_METADATA_DISABLED": "true", "NO_COLOR": "1", "TERM": "dumb", "TZ": "UTC", "PYTHONUTF8": "1"}
    return subprocess.run(
        [sys.executable, str(HERE / "run_cli.py"), "exec", "--region", "us-east-1", *options, *commands],
        env=env, cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", timeout=60)


def steady(text: str) -> str:
    """`text` without what differs from run to run: the session's ID, when a listing was read, and how
    long ago something was read (`rel`'s ages are real seconds: a slow runner makes 0.0 into 0.2)."""
    text = re.sub(r'(Session: |"session_id": ")[0-9a-f-]{36}', r"\1<session>", text)
    text = re.sub(r'("scanned_at": )[\d.]+', r'\1"<time>"', text)
    text = re.sub(r'("(?:oldest_)?age_seconds": )[\d.]+', r'\1"<age>"', text)
    return re.sub(r"\b\d+s ago\b", "<age> ago", text)


def check(name: str, actual: str, update: bool) -> None:
    path = GOLDEN / name
    if update:
        path.write_text(actual, encoding="utf-8")
        return
    assert path.is_file(), f"no saved output in {path}: run with --update-golden and review what it writes"
    expected = path.read_text(encoding="utf-8")
    if actual != expected:
        diff = difflib.unified_diff(expected.splitlines(), actual.splitlines(), f"saved {name}", "now", lineterm="")
        pytest.fail("\n".join([*diff, "If this change is intended, run with --update-golden."]), pytrace=False)


@pytest.mark.parametrize("name", CASES)
def test_text_output(name, tmp_path, update_golden):
    done = run(tmp_path, CASES[name], "--text")
    actual = f"{done.stdout}--- stderr\n{done.stderr}--- exit {done.returncode}\n"
    assert done.returncode in (0, 1, 2), actual
    check(f"{name}/output.txt", steady(actual), update_golden)


@pytest.mark.parametrize("name", CASES)
def test_json_output(name, tmp_path, update_golden):
    done = run(tmp_path, CASES[name])
    assert done.returncode in (0, 1, 2), done.stdout + done.stderr
    rows = [json.loads(line) for line in done.stdout.splitlines()]
    actual = json.dumps({"exit": done.returncode, "stderr": done.stderr, "rows": rows}, indent=2, ensure_ascii=False)
    check(f"{name}/output.json", steady(actual) + "\n", update_golden)


def test_every_case_is_complete():
    found = {str(path.relative_to(GOLDEN)) for path in GOLDEN.rglob("[!.]*") if path.is_file()}
    assert CASES
    assert found == {f"{name}/{file}" for name in CASES for file in ("commands.txt", "output.txt", "output.json")}
