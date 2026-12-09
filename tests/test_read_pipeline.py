"""Offline AWS responses -> reader -> persistent SQLite -> projection -> real CLI.

No credentials or live AWS calls: separate exec processes prove that SQLite
remains the state store and that cached reads survive process boundaries.
"""

from __future__ import annotations

import json


INSTANCE = "i-0123456789abcdef0"
RESOURCE = f"/us-east-1/ec2/instances/{INSTANCE}"


def test_read_pipeline_reuses_sqlite_across_exec_and_clear_reads_again(tmp_path, fixture_exec):
    def run(*args):
        result = fixture_exec("--debug", *args)
        assert result.returncode == 0, result.stdout + result.stderr
        return result

    def rows(result):
        return [json.loads(line) for line in result.stdout.splitlines()]

    initial = run(f"cd {RESOURCE}", "ls -l", "cat metadata.json", "grep InstanceId metadata.json",
                  "stat metadata.json", "find . -maxdepth 1 -type f", "readlink subnet")
    first = rows(initial)
    session_id = first[0]["output"]["session_id"]
    assert all(row["ok"] for row in first)
    listing = next(row["output"] for row in first if row["command"] == "ls -l")
    assert listing["canonical"] == RESOURCE
    assert any(e["name"] == "metadata.json" for e in listing["entries"])
    metadata = next(row["output"] for row in first if row["command"] == "cat metadata.json")
    assert metadata["InstanceId"] == INSTANCE
    index, = (tmp_path / "xdg-cache/cloudfs/identities").glob("*/index.sqlite")
    assert index.read_bytes().startswith(b"SQLite format 3")
    assert "GetResource" in initial.stderr

    cached = run("--session", session_id, "pwd", "ls -l", "cat metadata.json")
    second = rows(cached)
    assert all(row["ok"] for row in second)
    assert second[0]["output"] == {"path": RESOURCE}
    assert second[2]["output"] == metadata
    assert cached.stderr.count("aws: no calls") == len(second)
    assert [line for line in cached.stderr.splitlines() if line.startswith("aws ")] == [
        "aws us-east-1 sts GetCallerIdentity"]

    text = run("--session", session_id, "--text", "ls", "cat metadata.json")
    assert "metadata.json" in text.stdout and f'"InstanceId": "{INSTANCE}"' in text.stdout
    assert text.stderr.count("aws: no calls") == 2
    assert [line for line in text.stderr.splitlines() if line.startswith("aws ")] == [
        "aws us-east-1 sts GetCallerIdentity"]

    cleared = run("--session", session_id, "clear", "ls -l", "cat metadata.json")
    assert all(row["ok"] for row in rows(cleared))
    assert rows(cleared)[-1]["output"] == metadata
    assert "GetResource" in cleared.stderr
