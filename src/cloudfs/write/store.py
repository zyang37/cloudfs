"""The action-state directory: every planned action of a write session.

A plain directory on the machine's own file system, outside the CloudFS
tree, so any tool can read and edit it. By default it is `action-state/`
in the directory cloudfs was started from (`--action-state DIR` puts it
elsewhere), and it outlives the session: the next one started there carries
the plan on.

    <action-state>/
      001-new-sqs-orders.yaml         the file to edit, one per planned action
      003-rm-sqs-old.yaml             a delete: nothing to set, shows what will go
      done/                           files of actions that succeeded
      .state/
        lock                          flock, held for every change
        next_id                       ids count up and are never reused
        journal.jsonl                 append-only: every state change, every request and answer
        001/action.json               the record (authoritative for path, type, identifier, state)
        002/base.json                 update, cp, rm: the resource as read when planned
        002/request.json              what was sent (write-only values masked)
        002/events.jsonl              Cloud Control's progress events
        002/result.json               the resource as read back

The same records are the operation journal `undo` works from (history.py):
a succeeded action is a completed operation, base.json its before-state,
result.json its after-state, and the journal's lines the order things
happened in. Two fields of a record tie a compensation to it: `undoes` (the
operations an action reverses) and `needs` (the actions of its plan that
must succeed before it is sent). A succeeded action is never removed.

What is done in the directory by hand is honoured: an edited file is checked
again by the next `status` or `push`, and a file CloudFS did not create is
ignored. An action whose file has gone missing is not forgotten (a file can
be away for a moment, and the record may be all that says a failed create
left something behind): it is a draft that says so until the file is back or
the action is dropped. `.state/` is the engine's own.

The directory is 0700 and its files 0600: a write-only property (a password)
is typed into an action file in plain text. Records are JSON files written
atomically (temp file, rename), and every change happens under the lock, so
two `exec` processes on one session see each other's work whole.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from .. import paths

PLANNED = ("draft", "valid", "rejected", "failed")   # may be edited and dropped
STATES = ("draft", "valid", "rejected", "accepted", "succeeded", "failed")
BASE, REQUEST, RESULT = "base.json", "request.json", "result.json"   # an action's files under .state/NNN/


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def slug(*parts: str | None, limit: int = 48) -> str:
    text = "-".join(re.sub(r"[^A-Za-z0-9._]+", "-", p).strip("-.") for p in parts if p)
    return text[:limit].strip("-.") or "action"


@dataclass
class Action:
    id: int
    verb: str                      # new | update | cp | rm: the command that planned it
    op: str                        # create | update | delete: the Cloud Control operation
    state: str                     # draft | valid | rejected | accepted | succeeded | failed
    account: str
    profile: str | None
    path: str                      # where it was planned (cp: the source); a create's new path once it succeeded
    region: str
    scope: str                     # the path's first segment: the region, or "global"
    service: str
    category: str
    type_name: str
    identifier: str | None = None  # update, rm: the resource; cp: the source; new: set once created
    name: str | None = None        # new: the name the path gave
    file: str = ""
    file_hash: str | None = None   # of the file as last checked; None: never checked
    base_hash: str | None = None
    schema: dict[str, Any] | None = None
    findings: list[dict[str, Any]] = field(default_factory=list)
    changes: list[dict[str, Any]] = field(default_factory=list)
    attempts: int = 0
    client_token: str | None = None
    request_token: str | None = None
    operation_status: str | None = None
    error_code: str | None = None
    status_message: str | None = None
    result_path: str | None = None
    note: str | None = None        # one line of outcome: what a read-back showed, what a failure left behind
    seconds: float | None = None   # how long the request took, once it ended
    sent_at: str | None = None
    undoes: list[int] = field(default_factory=list)   # the completed operations this action reverses (undo)
    needs: list[int] = field(default_factory=list)    # actions of the same plan that must succeed before it is sent
    created_at: str = ""
    updated_at: str = ""
    state_at: str = ""

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> Action:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})

    @property
    def errors(self) -> list[dict[str, Any]]:
        return [f for f in self.findings if f.get("level") == "error"]

    @property
    def label(self) -> str:
        return f"[{self.id}] {self.verb} {self.path}"


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


class Store:
    def __init__(self, directory: str | Path):
        self.dir = Path(directory).expanduser().resolve()
        self.state = self.dir / ".state"
        self.done = self.dir / "done"
        for d in (self.dir, self.state, self.done):
            d.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(d, 0o700)
            except OSError:
                pass
        self._tlock = threading.RLock()
        self._fd: int | None = None
        self._depth = 0

    # --- the lock ---------------------------------------------------------
    @contextmanager
    def lock(self) -> Iterator[None]:
        """Hold the directory's lock (re-entrant in this process); another
        process changing the same session waits."""
        with self._tlock:
            if self._depth == 0:
                self._fd = os.open(self.state / "lock", os.O_RDWR | os.O_CREAT, 0o600)
                fcntl.flock(self._fd, fcntl.LOCK_EX)
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
                if self._depth == 0 and self._fd is not None:
                    fcntl.flock(self._fd, fcntl.LOCK_UN)
                    os.close(self._fd)
                    self._fd = None

    # --- files ------------------------------------------------------------
    @staticmethod
    def _write(path: Path, text: str) -> None:
        """Atomically, 0600."""
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)

    @staticmethod
    def _append(path: Path, line: dict[str, Any]) -> None:
        """One JSON line at the end of a 0600 file."""
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(json.dumps({"ts": now_iso(), **line}, default=str, ensure_ascii=False) + "\n")

    @staticmethod
    def _read_lines(path: Path) -> list[dict[str, Any]]:
        try:
            return [json.loads(line) for line in path.read_text().splitlines()]
        except (OSError, ValueError):
            return []

    def _record_dir(self, action_id: int) -> Path:
        return self.state / f"{action_id:03d}"

    def file_path(self, action: Action) -> Path:
        """Where the action's editable file is now: at the top while it is
        planned, under done/ once it succeeded."""
        top = self.dir / action.file
        return top if top.exists() or action.state != "succeeded" else self.done / action.file

    def read_file(self, action: Action) -> str | None:
        try:
            return self.file_path(action).read_text()
        except OSError:
            return None

    def put(self, action_id: int, name: str, value: Any) -> None:
        """One of an action's files under .state/ (action.json, base.json,
        request.json, result.json), written whole."""
        d = self._record_dir(action_id)
        d.mkdir(exist_ok=True)
        self._write(d / name, json.dumps(value, indent=1, default=str, ensure_ascii=False) + "\n")

    def get_side(self, action_id: int, name: str) -> Any:
        try:
            return json.loads((self._record_dir(action_id) / name).read_text())
        except (OSError, ValueError):
            return None

    def event(self, action_id: int, event: dict[str, Any]) -> None:
        self._record_dir(action_id).mkdir(exist_ok=True)
        self._append(self._record_dir(action_id) / "events.jsonl", event)

    def events(self, action_id: int) -> list[dict[str, Any]]:
        return self._read_lines(self._record_dir(action_id) / "events.jsonl")

    def journal(self, what: str, action: Action | None = None, **more: Any) -> None:
        line: dict[str, Any] = {"what": what}
        if action is not None:
            line.update(id=action.id, verb=action.verb, path=action.path, state=action.state)
        line.update({k: v for k, v in more.items() if v is not None})
        self._append(self.state / "journal.jsonl", line)

    def journal_lines(self) -> list[dict[str, Any]]:
        return self._read_lines(self.state / "journal.jsonl")

    def ended(self, action_id: int) -> list[dict[str, Any]]:
        """Every attempt of one action that ended `rejected` or `failed`, from
        the journal, oldest first: {"attempt", "state", "at", "code",
        "message", "note"}. The record keeps only the last attempt; a retry
        (`push --retry`, `edit N`) reuses the action, so this is where the
        earlier ones are."""
        out, attempt = [], 0
        for line in self.journal_lines():
            if line.get("id") != action_id:
                continue
            if line.get("what") == "sending":
                attempt = line.get("attempt", attempt)
            elif line.get("to") in ("rejected", "failed"):
                out.append({"attempt": attempt, "state": line["to"], "at": line.get("ts"),
                            "code": line.get("code"), "message": line.get("message"), "note": line.get("note")})
        return out

    def completed(self, actions: list[Action] | None = None) -> list[Action]:
        """The actions that succeeded, in the order they did: the journal's
        order, which is the order things happened in (ids are the order they
        were planned in, and `push 3` may run before `push 2`). One the
        journal has no line for comes last, by id. `actions`: the plan as
        already read, to judge one reading of it."""
        done = {a.id: a for a in (self.actions() if actions is None else actions) if a.state == "succeeded"}
        order = dict.fromkeys(line.get("id") for line in self.journal_lines() if line.get("to") == "succeeded")
        return [done[i] for i in order if i in done] + [done[i] for i in sorted(done.keys() - order.keys())]

    # --- actions ----------------------------------------------------------
    def _next_id(self) -> int:
        f = self.state / "next_id"
        try:
            n = int(f.read_text().strip())
        except (OSError, ValueError):
            n = max(self._ids(), default=0) + 1
        self._write(f, f"{n + 1}\n")
        return n

    def _ids(self) -> list[int]:
        return sorted(int(d.name) for d in self.state.iterdir() if d.is_dir() and d.name.isdigit())

    def add(self, action: Action, render, sides: dict[str, Any] | None = None) -> Action:
        """Give a new action its id, write its file, its side files (`sides`:
        name -> value, the base reading) and then its record, so that nobody
        ever sees the record without them. `render(action)` returns the
        file's text, so the text can name the action's number."""
        with self.lock():
            action.id = self._next_id()
            action.file = f"{action.id:03d}-{action.verb}-{slug(action.service, action.name or _last(action))}.yaml"
            action.created_at = action.state_at = now_iso()
            self._write(self.dir / action.file, render(action))
            for name, value in (sides or {}).items():
                self.put(action.id, name, value)
            self._save(action)
            self.journal("planned", action, type=action.type_name, identifier=action.identifier, file=action.file)
        return action

    def _save(self, action: Action) -> None:
        action.updated_at = now_iso()
        self.put(action.id, "action.json", action.to_json())

    def save(self, action: Action, state: str | None = None, journal: str | None = None, **more: Any) -> Action:
        """Write the record; with `state`, move the action there (and note
        when). `journal`: a line for the journal, with `more`."""
        with self.lock():
            if state is not None and state != action.state:
                assert state in STATES, state
                self.journal(journal or "state", action, to=state, **more)
                action.state, action.state_at = state, now_iso()
            elif journal:
                self.journal(journal, action, **more)
            self._save(action)
        return action

    def get(self, action_id: int) -> Action | None:
        raw = self.get_side(action_id, "action.json")
        try:
            return Action.from_json(raw) if isinstance(raw, dict) else None
        except TypeError:
            return None

    def actions(self) -> list[Action]:
        """Every action of the plan, by id. Nothing is ever removed here: an
        action whose file has gone missing stays, and the check says so (a
        file can be away for a moment: a `git stash`, an editor that saves by
        renaming)."""
        with self.lock():
            return [a for a in (self.get(i) for i in self._ids()) if a is not None]

    def drop(self, action: Action) -> None:
        """Take an action out of the plan: its file and its record go; the
        journal keeps a line."""
        with self.lock():
            record = self._record_dir(action.id)
            removed = record.with_name(f".{record.name}-dropped")
            # Hide the record in one step before removing the editable file.
            # Cleaning up side files must not leave an active action behind.
            record.rename(removed)
            try:
                (self.dir / action.file).unlink(missing_ok=True)
            except OSError:
                removed.rename(record)
                raise
            self.journal("dropped", action)
            shutil.rmtree(removed, ignore_errors=True)

    def finish(self, action: Action) -> None:
        """A succeeded action's file moves to done/, so the top level is what
        is still planned."""
        src = self.dir / action.file
        if src.exists():
            os.replace(src, self.done / action.file)


def _last(action: Action) -> str | None:
    """A word for the file name when the action has no name of its own: the
    resource's path segment, else the type directory's."""
    segs = paths.split(action.path)
    tail = segs[-1] if segs else None
    return None if tail == action.service else tail


# --------------------------------------------------------------------------
# Where a session's directory is
# --------------------------------------------------------------------------
def default_directory() -> Path:
    """`action-state/` in the directory cloudfs was started from: the plan
    sits beside the work of whoever runs it, and an agent finds and edits
    the action files with its ordinary file tools."""
    return Path.cwd() / "action-state"


__all__ = ["Action", "Store", "PLANNED", "STATES", "BASE", "REQUEST", "RESULT", "now_iso", "slug", "text_hash",
           "default_directory"]
