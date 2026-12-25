"""The journal read as a history: what each completed operation changed, and
which operations depend on which.

Nothing new is kept for this. A succeeded action already is the record of an
operation (store.py), and `History` reads those records as they are on disk:

    operation   a succeeded action (its id is the operation's id)
    order       the order the journal says they succeeded in (Store.completed)
    before      base.json: the resource as read when the action was planned,
                which the stale check proved still true just before the send
    after       result.json: the resource as read back after it
    changes     an update's `changes`: the property paths it was asked to change
    resource    the logical resource it was about (identity.py, replayed here)

So a create has no before, a delete no after, and an update has both at each
path it changed. That is all a compensation needs: a create is undone by a
delete, a delete by a create from `before`, an update by putting `was(path)`
back.

Operations depend on each other in ways the resource graph (`rel`) does not
say: that graph is about what exists now, this one about how it came to be.
`edges` derives them, each from the records alone:

    lifecycle     an update or a delete, on the create that made the resource
    attribute     an update, on an earlier update of a property it also changed
    reference     an operation whose settings name a resource, on the create
                  that made that resource (a subnet's VpcId, on the VPC's create)
    release       a delete, on the operation that stopped referring to what it
                  deleted (a VPC's delete, on the delete of its subnet): to
                  undo the earlier one, the later one must be undone first
    association   as reference, but inside the type's tag property: recorded,
                  never followed

They are derived on demand and stored nowhere: a plan is a handful of
records, and a stored graph could disagree with them. The planner (undo.py)
does not walk these edges blindly: it asks the same questions of one
resource at a time (`introduced`, `later`), and follows a dependency only
while what it left in the cloud is still there.

Paths are tuples of property names without array positions, as in schema.py:
an update's changes never go inside a list (template.diff replaces a list
whole), so a path always ends at a value that can be put back whole.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property
from typing import Any

from .identity import Identities, Life, Ref, Resource
from .schema import Path_, Schema, strip, unpointer
from .store import BASE, REQUEST, RESULT, Action, Store

MISSING: Any = type("Missing", (), {"__repr__": lambda self: "MISSING"})()   # no value at a path
LIFECYCLE, ATTRIBUTE, REFERENCE, RELEASE, ASSOCIATION = "lifecycle", "attribute", "reference", "release", "association"


def at(doc: Any, path: Path_) -> Any:
    """The value at `path` through objects; MISSING when there is none."""
    for key in path:
        if not isinstance(doc, dict) or key not in doc:
            return MISSING
        doc = doc[key]
    return doc


def overlap(p: Path_, q: Path_) -> bool:
    """Whether one path is the other or lies inside it."""
    n = min(len(p), len(q))
    return p[:n] == q[:n]


def same(schema: Schema | None, path: Path_, a: Any, b: Any) -> bool:
    """Whether two values of the property at `path` say the same thing: a
    list the schema calls unordered compares whatever order AWS returned."""
    if a is MISSING or b is MISSING:
        return a is b
    if schema is not None:
        a, b = schema.canonical(a, path), schema.canonical(b, path)
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


@dataclass(frozen=True)
class Edge:
    """Operation `op` depends on the earlier operation `on`."""
    op: int
    on: int
    kind: str
    via: Path_ = ()   # the property that makes it so


class Operation:
    """One completed action, as a change to one resource."""

    def __init__(self, history: History, action: Action, seq: int):
        self.history, self.action, self.seq = history, action, seq
        self.id, self.kind = action.id, action.op   # create | update | delete
        self.resource: Resource | None = None       # set when the history replays identities
        self.life: Life | None = None

    @property
    def path(self) -> str:
        return self.action.result_path or self.action.path

    @cached_property
    def schema(self) -> Schema | None:
        return self.history.schema_of(self.action)

    @cached_property
    def before(self) -> dict[str, Any] | None:
        """The resource before the operation; None for a create (a copy's
        base.json is its source, not what was there)."""
        return None if self.kind == "create" else self.history.store.get_side(self.id, BASE)

    @cached_property
    def after(self) -> dict[str, Any] | None:
        """The resource after it; None for a delete. A create that could not
        be read back is known by what was asked for."""
        if self.kind == "delete":
            return None
        read = self.history.store.get_side(self.id, RESULT)
        if read is None and self.kind == "create":
            read = (self.history.store.get_side(self.id, REQUEST) or {}).get("DesiredState")
        return read

    @cached_property
    def paths(self) -> list[Path_]:
        """The properties an update changed."""
        if self.kind != "update":
            return []
        return list(dict.fromkeys(unpointer(c["op"]["path"]) for c in self.action.changes))

    def was(self, path: Path_) -> Any:
        return at(self.before, path)

    def became(self, path: Path_) -> Any:
        if self.after is not None:
            return at(self.after, path)
        for c in self.action.changes:   # no read-back: what was asked for
            if unpointer(c["op"]["path"]) == path:
                return c["op"].get("value", MISSING)
        return MISSING

    def settable(self, value: Any, path: Path_ = ()) -> Any:
        """A value of this resource without what AWS sets itself: a
        read-only property is derived (an instance's VpcId from its subnet),
        never something an operation gave."""
        return strip(self.schema.read_only, value, path) if self.schema is not None else value

    def gave(self) -> list[tuple[Path_, Any]]:
        """The values it set, by path: a create everything, an update what it changed."""
        if self.kind == "create":
            return [((), self.settable(self.after or {}))]
        return [(p, self.settable(v, p)) for p in self.paths if (v := self.became(p)) is not MISSING]

    def took(self) -> list[tuple[Path_, Any]]:
        """The values it took away: a delete everything, an update what was there."""
        if self.kind == "delete":
            return [((), self.settable(self.before or {}))]
        return [(p, self.settable(v, p)) for p in self.paths if (v := self.was(p)) is not MISSING]

    def names(self) -> dict[str, str]:
        """What names the resource besides its identifier (Schema.own_names)."""
        reading = self.after if self.after is not None else self.before
        return self.schema.own_names(reading) if self.schema is not None and isinstance(reading, dict) else {}

    def asked(self) -> set[str]:
        """The settings it was sent to set, by name: a create's desired
        state, an update's changes. What a reading shows beyond these, AWS
        filled in itself."""
        if self.kind == "create":
            sent = (self.history.store.get_side(self.id, REQUEST) or {}).get("DesiredState")
            return set(sent) if isinstance(sent, dict) else set()
        return {p[0] for p in self.paths if p}

    def unread(self) -> dict[Path_, Any]:
        """The write-only values it set: no reading holds them, only the file it was sent from."""
        desired = self.history.desired_of(self.action) if self.kind != "delete" and self.schema is not None else None
        if not desired:
            return {}
        return {p: v for p in self.schema.write_only if (v := at(desired, p)) is not MISSING}


class History:
    """The journal as it is on disk now. Build one per command: another
    process may have added to it since. One account's operations only: the same
    name in another account is another resource. `actions` holds every action."""

    def __init__(self, store: Store, account: str, schema_of: Callable[[Action], Schema | None],
                 desired_of: Callable[[Action], dict[str, Any] | None] = lambda action: None):
        self.store, self.account, self.schema_of, self.desired_of = store, account, schema_of, desired_of
        with store.lock():
            actions = store.actions()
            done = [a for a in store.completed(actions) if a.account == account]
        self.actions: dict[int, Action] = {a.id: a for a in actions}
        self.ops = [Operation(self, a, seq) for seq, a in enumerate(done)]
        self.by_id: dict[int, Operation] = {op.id: op for op in self.ops}
        self.identities = Identities()
        for op in self.ops:
            known = self.identities.record(op)
            if known is not None:
                op.resource, op.life = known

    # --- operations and what they refer to --------------------------------
    def op(self, action_id: int) -> Operation | None:
        return self.by_id.get(action_id)

    def refs(self, op: Operation, values: list[tuple[Path_, Any]]) -> list[Ref]:
        """The other resources named in some of an operation's values."""
        tags = op.schema.tag_path() if op.schema is not None else None
        return [ref for path, value in values for ref in self.identities.refs(value, tags, path)
                if ref.resource is not op.resource]

    def released(self, op: Operation) -> list[Ref]:
        """What an operation stopped referring to."""
        kept = {id(ref.life) for ref in self.refs(op, op.gave())}
        return [ref for ref in self.refs(op, op.took()) if id(ref.life) not in kept]

    def later(self, op: Operation, path: Path_) -> list[Operation]:
        """The later updates of the same resource that changed `path`, a part
        of it, or what holds it, oldest first."""
        return [o for o in self.ops[op.seq + 1:]
                if o.kind == "update" and o.resource is op.resource and any(overlap(q, path) for q in o.paths)]

    def introduced(self, holder: Resource, path: Path_, target: Resource) -> Operation | None:
        """The operation that made `holder`, as it is now, refer to `target`
        at `path`: going back from the newest one on its current life that
        set `path`, the one whose values there name `target` where the values
        before did not. None when no operation explains the reference: the
        newest one that set `path` set something else, or none ever set it."""
        def names(op: Operation, values: list[tuple[Path_, Any]]) -> bool:
            return any(r.resource is target and r.structural and overlap(r.path, path) for r in self.refs(op, values))

        life = holder.current
        for op in reversed([self.by_id[i] for i in (life.ops if life is not None else [])]):
            if op.kind == "update" and not any(overlap(q, path) for q in op.paths):
                continue   # it did not touch the property
            if not names(op, op.gave()):
                return None
            if not names(op, op.took()):
                return op
        return None

    # --- the dependency graph ---------------------------------------------
    @cached_property
    def edges(self) -> list[Edge]:
        out: dict[Edge, None] = {}
        for op in self.ops:
            if op.life is None:
                continue
            if op.life.made_by not in (None, op.id):
                out[Edge(op.id, op.life.made_by, LIFECYCLE)] = None
            for path in op.paths:
                for newer in self.later(op, path):
                    out[Edge(newer.id, op.id, ATTRIBUTE, path)] = None
            for ref in self.refs(op, op.gave()):
                maker = self.by_id.get(ref.life.made_by) if ref.life.made_by is not None else None
                if maker is not None and maker.seq < op.seq:
                    out[Edge(op.id, maker.id, REFERENCE if ref.structural else ASSOCIATION, ref.path)] = None
            for ref in self.released(op):
                ender = self.by_id.get(ref.life.ended_by) if ref.life.ended_by is not None else None
                if ref.structural and ender is not None and ender.seq > op.seq:
                    out[Edge(ender.id, op.id, RELEASE, ref.path)] = None
        return list(out)

    def depends_on(self, action_id: int) -> list[Edge]:
        return [e for e in self.edges if e.op == action_id]

    # --- what is planned or running ---------------------------------------
    def undone_by(self, action_id: int) -> list[Action]:
        """The actions that reverse an operation, whatever state they are in."""
        return [a for a in self.actions.values() if action_id in a.undoes]

    def unfinished(self, resource: Resource) -> list[Action]:
        """The actions about a resource that have not succeeded: planned,
        running, or ended badly."""
        return [a for a in self.actions.values()
                if a.state != "succeeded" and a.account == self.account and self.identities.of(a) is resource]

    def making(self, resource: Resource) -> Action | None:
        """The planned action that will make a deleted resource again."""
        return next((a for a in self.unfinished(resource) if a.op == "create"), None)


__all__ = ["History", "Operation", "Edge", "MISSING", "at", "overlap", "same",
           "LIFECYCLE", "ATTRIBUTE", "REFERENCE", "RELEASE", "ASSOCIATION"]
