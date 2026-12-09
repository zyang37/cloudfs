"""The action-state directory (cloudfs/write/store.py): ids, atomic records,
the lock across processes, the journal, and what editing the directory by hand means."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time

from cloudfs.write import store as st
from cloudfs.write.store import Action, Store


def action(verb="rm", path="/us-east-1/sqs/old", **more) -> Action:
    return Action(id=0, verb=verb, op={"rm": "delete", "new": "create", "update": "update", "cp": "create"}[verb],
                  state="draft", account="123456789012", profile="test", path=path, region="us-east-1",
                  scope="us-east-1", service=path.split("/")[2], category="", type_name="AWS::SQS::Queue", **more)


def add(s: Store, **kw) -> Action:
    return s.add(action(**kw), lambda a: f"# action {a.id}\n")


def mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def test_the_layout_and_the_file_names(tmp_path):
    s = Store(tmp_path / "plan")
    a = add(s, verb="new", path="/us-east-1/sqs/orders", name="orders")
    b = add(s, verb="update", path="/us-east-1/logs/log-groups/app%2Fweb")
    c = add(s)
    d = add(s, verb="new", path="/us-east-1/ec2/instances")
    e = add(s, verb="new", path="/us-east-1/sqs")
    assert [x.file for x in (a, b, c, d, e)] == [
        "001-new-sqs-orders.yaml", "002-update-logs-app-2Fweb.yaml", "003-rm-sqs-old.yaml",
        "004-new-ec2-instances.yaml", "005-new-sqs.yaml"]
    assert (s.dir / a.file).read_text() == "# action 1\n"      # the text may name the action's number
    assert sorted(p.name for p in s.dir.iterdir()) == [".state", *sorted(x.file for x in (a, b, c, d, e)), "done"]
    assert json.loads((s.state / "001" / "action.json").read_text())["path"] == "/us-east-1/sqs/orders"
    assert a.created_at == a.state_at and a.created_at.endswith("Z")


def test_the_directory_is_private(tmp_path):
    s = Store(tmp_path / "plan")
    a = add(s)
    s.put(a.id, "base.json", {"Password": "x"})
    s.event(a.id, {"OperationStatus": "IN_PROGRESS"})
    assert mode(s.dir) == 0o700 and mode(s.state) == 0o700
    for f in (s.dir / a.file, s.state / "001" / "action.json", s.state / "001" / "base.json",
              s.state / "001" / "events.jsonl", s.state / "journal.jsonl", s.state / "next_id"):
        assert mode(f) == 0o600, f


def test_ids_count_up_and_are_never_reused(tmp_path):
    s = Store(tmp_path)
    a, b = add(s), add(s)
    s.drop(b)
    assert add(s).id == 3                       # not 2 again: `edit 2` means one action for the whole session
    assert [x.id for x in s.actions()] == [1, 3]
    (s.state / "next_id").unlink()              # even without the counter, never below what exists
    assert add(Store(tmp_path)).id == 4


def test_a_record_survives_the_round_trip_and_unknown_fields(tmp_path):
    s = Store(tmp_path)
    a = add(s, identifier="url")
    a.findings = [{"level": "error", "source": "cloudfs", "at": "(file)", "message": "x", "line": 3}]
    a.changes = [{"op": {"op": "replace", "path": "/A", "value": 1}, "was": 0, "verdict": "in place", "why": ""}]
    s.save(a)
    back = s.get(a.id)
    assert back == a and back.errors == a.findings and back.label == "[1] rm /us-east-1/sqs/old"
    raw = json.loads((s.state / "001" / "action.json").read_text())
    (s.state / "001" / "action.json").write_text(json.dumps({**raw, "a_field_of_a_later_version": 1}))
    assert s.get(a.id) == a
    assert not list(s.state.rglob("*.tmp"))     # written to a temp file and renamed


def test_a_state_change_is_timed_and_journaled(tmp_path):
    s = Store(tmp_path)
    a = add(s)
    before = a.state_at
    time.sleep(1.1)
    s.save(a)                                    # no state change: the time stays
    assert s.get(a.id).state_at == before
    s.save(a, "valid")
    s.save(a, "accepted", "accepted", request_token="tok")
    assert s.get(a.id).state == "accepted" and s.get(a.id).state_at > before
    lines = s.journal_lines()
    assert [(x["what"], x.get("to")) for x in lines] == [("planned", None), ("state", "valid"), ("accepted", "accepted")]
    assert lines[2]["request_token"] == "tok" and lines[2]["id"] == 1 and lines[2]["state"] == "valid"  # from -> to


def test_a_missing_file_never_costs_the_record_and_other_files_are_ignored(tmp_path):
    """A file can be away for a moment (a stash, an editor that saves by
    renaming), and the record may be all that says what a write left behind."""
    s = Store(tmp_path)
    a, b, c = add(s), add(s), add(s)
    s.save(c, "accepted")
    (s.dir / a.file).unlink()
    (s.dir / c.file).unlink()
    (s.dir / "notes.yaml").write_text("Mine: true\n")
    os.replace(s.dir / b.file, s.dir / "renamed.yaml")   # a renamed file is a file CloudFS did not create
    assert [x.id for x in s.actions()] == [1, 2, 3] and s.read_file(a) is None
    assert all((s.state / n / "action.json").exists() for n in ("001", "002", "003"))
    assert not [x for x in s.journal_lines() if x["what"] == "dropped"]
    assert (s.dir / "notes.yaml").exists() and (s.dir / "renamed.yaml").exists()
    s.drop(a)                                            # only drop removes one
    assert [x.id for x in s.actions()] == [2, 3] and not (s.state / "001").exists()
    assert [x["id"] for x in s.journal_lines() if x["what"] == "dropped"] == [1]


def test_a_succeeded_actions_file_moves_to_done(tmp_path):
    s = Store(tmp_path)
    a = add(s)
    s.save(a, "succeeded")
    s.finish(a)
    assert not (s.dir / a.file).exists() and s.file_path(a) == s.done / a.file
    assert s.read_file(a) == "# action 1\n" and [x.id for x in s.actions()] == [1]


def test_a_directory_is_resumed_by_opening_it_again(tmp_path):
    first = Store(tmp_path / "plan")
    a = add(first, verb="new", path="/us-east-1/sqs/orders", name="orders")
    first.save(a, "valid")
    first.put(a.id, "base.json", {"k": 1})
    again = Store(tmp_path / "plan")
    (b,) = again.actions()
    assert b == first.get(a.id) and again.get_side(1, "base.json") == {"k": 1} and add(again).id == 2


PROCESS = """
import sys, time
from cloudfs.write.store import Action, Store
s = Store(sys.argv[1])
for i in range(15):
    a = Action(id=0, verb="rm", op="delete", state="draft", account="1", profile=None, path="/r/sqs/q" + sys.argv[2],
               region="r", scope="r", service="sqs", category="", type_name="T")
    s.add(a, lambda a: "x")
"""


def test_two_processes_on_one_directory_never_share_an_id(tmp_path):
    procs = [subprocess.Popen([sys.executable, "-c", PROCESS, str(tmp_path), str(i)]) for i in range(3)]
    assert [p.wait(timeout=60) for p in procs] == [0, 0, 0]
    s = Store(tmp_path)
    ids = [a.id for a in s.actions()]
    assert ids == list(range(1, 46))
    assert len([x for x in s.journal_lines() if x["what"] == "planned"]) == 45   # no torn journal line


def test_the_lock_makes_another_process_wait(tmp_path):
    s = Store(tmp_path)
    holder = subprocess.Popen([sys.executable, "-c", """
import sys, time
from cloudfs.write.store import Store
s = Store(sys.argv[1])
with s.lock():
    print("held", flush=True)
    time.sleep(1.0)
""", str(tmp_path)], stdout=subprocess.PIPE, text=True)
    assert holder.stdout.readline().strip() == "held"
    t0 = time.monotonic()
    with s.lock():
        waited = time.monotonic() - t0
        with s.lock():                           # re-entrant in one process
            pass
    holder.wait(timeout=10)
    assert waited > 0.5


def test_the_default_directory_is_action_state_in_the_current_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from pathlib import Path

    assert st.default_directory() == Path.cwd() / "action-state" and Path.cwd().samefile(tmp_path)
