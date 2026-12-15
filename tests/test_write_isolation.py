"""Write mode is isolated from the read engine.

Three layers, each checked here: a read-only session never loads the write
package; its guard knows no write; and in a write session a write passes only
from the write scope the shell opens for a command marked `mutates` (push).
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest
from fakes import make_shell

from cloudfs import write as write_mode
from cloudfs.commands import COMMANDS, WRITE_NAMES
from cloudfs.guard import Budget, Guard, OperationNotAllowed, default_allowlist

SRC = Path(__file__).resolve().parent.parent / "src" / "cloudfs"
WRITES = sorted(write_mode.WRITES)


def imports(path: Path) -> set[str]:
    """Every module a file imports, as absolute dotted names."""
    package = ["cloudfs", *path.relative_to(SRC).parts[:-1]]
    out: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = package[:len(package) - node.level + 1] if node.level else []
            module = ".".join([*base, *(node.module.split(".") if node.module else [])])
            out.add(module)
            out.update(f"{module}.{a.name}" for a in node.names)
    return out


def test_only_the_cli_imports_the_write_package():
    for f in sorted(SRC.rglob("*.py")):
        if "write" in f.relative_to(SRC).parts[:-1] or f.name == "cli.py":
            continue
        bad = {m for m in imports(f) if m == "cloudfs.write" or m.startswith("cloudfs.write.")}
        assert not bad, f"{f.relative_to(SRC)} imports {sorted(bad)}"
    assert "cloudfs.write" in imports(SRC / "cli.py")


def test_a_read_only_session_never_loads_the_write_package(tmp_path):
    """In its own process (this one has the package loaded): build a session
    as the CLI does, use it, type a write command, and look at sys.modules."""
    code = """
import io, json, sys
from cloudfs.cli import build
sh = build(None, "us-east-1", index_path=":memory:", ttl=60,
                     budget=5, json_mode=False, out=io.StringIO())
res = [sh.run(line) for line in ("help", "new sqs/q", "push")]
print(json.dumps({"loaded": sorted(m for m in sys.modules if m.startswith("cloudfs.write")),
                  "writes": sorted(sh.guard.writes), "writable": sh.writable,
                  "errors": [r.error for r in res[1:]], "help": res[0].text}))
"""
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "AWS_EC2_METADATA_DISABLED": "true",
                              "AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x"})
    got = json.loads(out.stdout)
    assert got["loaded"] == [] and got["writes"] == [] and got["writable"] is False
    assert got["errors"] == ["this session is read-only (start cloudfs with --write)"] * 2
    assert "read-only file system" in got["help"] and "push" not in got["help"]


def test_a_read_only_session_knows_the_write_commands_by_name_only():
    sh, f, _ = make_shell()
    assert sh.guard.writes == frozenset() and not sh.writable
    assert not set(WRITE_NAMES) & {c.name for c in COMMANDS}
    for name in WRITE_NAMES:
        res = sh.run(f"{name} sqs/q")
        assert not res.ok and res.error == "this session is read-only (start cloudfs with --write)"
    assert f.calls == []


def test_the_writes_and_the_read_allowlist_are_disjoint():
    assert not write_mode.WRITES & default_allowlist()
    assert not write_mode.WRITES & write_mode.READS
    assert {op for _, op in write_mode.WRITES} == {"CreateResource", "UpdateResource", "DeleteResource"}
    sh, _, _ = make_shell(write=True)
    assert sh.guard.writes == write_mode.WRITES and not sh.guard.writes & sh.guard.allowlist
    assert sh.guard.allowlist - default_allowlist() == write_mode.READS


@pytest.mark.parametrize("key", WRITES, ids=[op for _, op in WRITES])
def test_a_read_only_guard_refuses_a_write_even_in_a_write_scope(key):
    sh, _, _ = make_shell()
    with sh.ctx.scope(Budget(5), "write", writes=True):
        with pytest.raises(OperationNotAllowed, match="read-only"):
            sh.guard.check(*key[:1], "us-east-1", key[1], {})


@pytest.mark.parametrize("key", WRITES, ids=[op for _, op in WRITES])
def test_in_a_write_session_a_write_passes_only_inside_the_write_scope(key):
    sh, _, _ = make_shell(write=True, parallel=4)
    guard, ctx = sh.guard, sh.ctx
    service, op = key

    def send(_=None):
        guard.check(service, "us-east-1", op, {})

    def refused(fn):
        with pytest.raises(OperationNotAllowed, match="is a write: only push may send it"):
            fn()

    refused(send)                                              # no scope at all
    with ctx.scope(Budget(5), "command"):                      # an ordinary command
        refused(send)
    for phase in ("lookahead", "refresh", "stat", "display"):
        with ctx.scope(Budget(5), phase):
            refused(send)
    with ctx.scope(Budget(9), "write", writes=True):           # push
        send()
        with ctx.scope(Budget(5), "lookahead"):                # a scope opened inside it is read-only again
            refused(send)
        refused(lambda: ctx.map(send, [1, 2, 3]))              # and so are its pool workers
        send()                                                 # back in the write scope
    refused(send)                                              # and out of it


def test_only_a_command_marked_mutates_runs_in_the_write_scope():
    """Every command of a write session, run through the shell: the guard's
    flag is set while a `mutates` command runs, and for no other."""
    sh, _, _ = make_shell(write=True)
    seen: dict[str, bool] = {}
    for cmd in sh.command_list:
        inner = cmd.run

        def spy(s, a, r, name=cmd.name, inner=inner):
            seen[name] = s.guard.writes_allowed

        cmd.run = spy
        try:
            sh.run(cmd.name)
        finally:
            cmd.run = inner
    assert {name for name, allowed in seen.items() if allowed} == {c.name for c in sh.command_list if c.mutates}
    assert {c.name for c in sh.command_list if c.mutates} <= {"push"}
    assert not sh.guard.writes_allowed


def test_a_mutating_command_is_refused_in_a_read_only_session():
    from cloudfs.commands import Command

    ran = []
    cmd = Command("zap", "zap", "", lambda s, a, r: ran.append(1), mutates=True)
    sh, _, _ = make_shell()
    sh.commands["zap"] = cmd
    res = sh.run("zap")
    assert not res.ok and "read-only" in res.error and ran == []


def test_call_records_redact_write_settings():
    guard = Guard(writes=write_mode.WRITES)
    guard.set_budget(Budget(5), "write", writes=True)
    secret = json.dumps({"MasterUserPassword": "hunter2-hunter2"})
    rec = guard.check("cloudcontrol", "us-east-1", "CreateResource",
                      {"TypeName": "AWS::RDS::DBInstance", "DesiredState": secret, "ClientToken": "t"})
    patch = guard.check("cloudcontrol", "us-east-1", "UpdateResource", {"PatchDocument": secret})
    assert rec.params == {"TypeName": "AWS::RDS::DBInstance", "DesiredState": f"<{len(secret)} characters>",
                          "ClientToken": "t"}
    assert patch.params == {"PatchDocument": f"<{len(secret)} characters>"}
    assert "hunter2" not in repr((rec, patch))


def test_the_banner_prompt_and_help_say_write_mode():
    from cloudfs.cli import _mode

    sh, _, _ = make_shell(write=True)
    assert sh.startup().output["writable"] is True
    assert _mode(sh).startswith("Write mode:")
    text = sh.run("help").text
    assert text.startswith("cfs: your cloud as a file system. Write mode")
    assert "Nothing can be changed" not in text and "push sends them" in text
    ro, _, _ = make_shell()
    assert _mode(ro) == "Read-only." and "Nothing can be changed" in ro.run("help").text
