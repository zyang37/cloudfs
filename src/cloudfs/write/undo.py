"""undo: plan the reverse of a completed operation, as ordinary actions.

    undo N    ->    [5] rm  /us-east-1/ec2/instances/i-123      (undoes 4)
                    [6] rm  /us-east-1/ec2/subnets/subnet-456   (undoes 2)
                    [7] rm  /us-east-1/ec2/vpcs/vpc-789         (undoes 1)

The planner sends nothing and executes nothing. It works out which resources
have to change and how, and hands each to the engine's own plan functions
(plan_remove, plan_new, plan_update), in the order they must run. From there
they are actions like any other: `status` shows them, `push` sends them, and
validation, the stale check, the client token and recovery after a crash are
the engine's.

What it reads: the journal (history.py: what each operation changed, and
which operation made a reference), the identities replayed from it
(identity.py), the live state of every resource it means to touch (one
GetResource each, as any plan function reads its resource), and the resource
graph `rel` builds from the cache, for references nothing in the journal
explains.

**The three reverses** (`Planner.undo`)

    a create    its resource must be gone         -> a delete      (absent)
    a delete    its resource must exist again     -> a create      (present)
    an update   each property it changed must be  -> an update     (restore)
                what it was before

A create's settings come from the reading taken before the delete, but not
all of it. A reading shows more than anyone set: AWS fills in the rest, and
a create does not always take back what AWS filled in (a subnet reads back
both its zone's name and its zone's id, and a create refuses the two
together; no schema says so). So a resource the journal made is made again
with the settings its actions asked for, at the values last read. Only one
that was there before the journal is made from the whole reading, and the
plan says that AWS may refuse it. A write-only setting is in no reading; the
file of the action that set it still holds it, and it is taken from there.

Each is judged against the cloud as it is now, not by what was undone
before: a create whose resource is already gone needs nothing, and neither
does an update of a resource that is gone, or one whose value is already
back. That is also what keeps a second `undo N` from doing anything twice.

**What else has to be reversed** (the cascade). Only what the cloud still
shows:

- A resource cannot be deleted while another refers to it. For each one that
  does now, the journal says which operation made that reference
  (History.introduced). A create: that resource goes too. An update: only
  the properties it changed are put back, and the resource stays. No
  operation: the plan is refused, the reference was made somewhere else.
- A property is put back only when the journal explains the value it has
  now. Later updates of the same property are reversed with it, newest
  first, and other properties are left alone. A value nothing in the
  journal explains is a conflict, and the plan is refused.
- Settings that are put back may name a resource a later operation deleted.
  It is made again first (`needs`), from that delete's own reading.

A step is planned once per resource, and a delete takes the place of any
update of the same resource.

**Order** (`order`). A resource is deleted after everything that refers to
it stopped doing so, and made before anything refers to it. Among steps free
to go, the newest change is reversed first. Steps that would each have to
come first are a cycle, which is reported and not broken.

**Refused, never half-planned** (`Unsupported`, `Conflict`). An action made
in another account is refused before anything is read. Whether a type
can be reversed at all is what its schema says (Schema.irreversible: the
handler it takes, create-only and write-only properties); nothing here knows
a type. If any step would not be a valid action, or an action about one of
the resources is still planned or running, nothing is staged.

Not attempted: a resource's contents (a recreated bucket is empty), ids AWS
assigns (a recreated resource has a new one; references follow it), what AWS
made on its own beside a resource, and references by plain name, which
nothing can tell from a coincidence (AWS refuses a delete that breaks one).
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from .. import paths
from ..guard import Budget
from ..model import NodeError, NotFound, UsageError
from ..relations import RESOURCE, Relations, values
from . import target
from .history import MISSING, History, Operation, at, overlap, same
from .identity import Ref, Resource
from .schema import Path_, Schema, covered, strip, unpointer
from .store import Action
from .target import Refused

DELETE, CREATE, UPDATE = "delete", "create", "update"
EMPTY = ({}, [], "", None)   # a setting read back as one of these is one the resource did not have
REMADE = ("what is made again is a new resource with the settings the old one had: it gets a new id where AWS "
          "assigns one (references to it follow), and what the old one held (objects, messages, data) is not "
          "brought back")


class Unsupported(Refused):
    """The operation cannot be reversed: the journal or the type's schema
    does not hold what that takes."""


class Conflict(Refused):
    """No safe reverse can be worked out: the cloud is not what the journal
    left, or the steps cannot be ordered."""


@dataclass(eq=False)
class Step:
    """One resource the plan changes: becomes one action."""
    kind: str                           # delete | create | update
    resource: Resource
    origin: Action                      # an action about the resource: its place in the tree
    path: str                           # where it is (a create: where it was)
    undoes: list[int]                   # the operations this reverses
    current: dict[str, Any] | None = None   # as read now (delete, update)
    desired: dict[str, Any] | None = None   # a create's settings; an update's, with the earlier values back
    reverse: list[tuple[Operation, Path_]] = field(default_factory=list)   # an update: the changes it puts back
    after: list[Step] = field(default_factory=list)                      # the steps that must succeed first
    notes: list[str] = field(default_factory=list)
    action: Action | None = None        # once staged


@dataclass
class Plan:
    target: Operation
    steps: list[Step]                   # in the order they run
    notes: list[str]                    # why something needed nothing


def put(doc: dict[str, Any], path: Path_, value: Any) -> None:
    """Set the value at `path` through objects, or take it away (MISSING)."""
    for key in path[:-1]:
        inner = doc.get(key)
        if not isinstance(inner, dict):
            if value is MISSING:
                return
            inner = doc[key] = {}
        doc = inner
    if value is MISSING:
        doc.pop(path[-1], None)
    else:
        doc[path[-1]] = copy.deepcopy(value)


def _merge(ids: list[int], *more: int | None) -> list[int]:
    return list(dict.fromkeys([*ids, *(i for i in more if i is not None)]))


class Planner:
    def __init__(self, engine: Any):
        self.engine, self.ctx = engine, engine.ctx
        self.history: History = engine.history()
        self.ids = self.history.identities
        self.steps: dict[str, Step] = {}
        self.notes: list[str] = []
        self._now: dict[str, dict[str, Any] | None] = {}

    # --- a resource: where it is, what its type allows, what it is now -----
    def origin(self, r: Resource) -> Action:
        return self.history.by_id[r.lives[-1].ops[0]].action

    def where(self, r: Resource) -> str:
        """The path of the resource's last life."""
        life = r.lives[-1]
        for i in life.ops:
            a = self.history.by_id[i].action
            if a.op != "create" or a.result_path:
                return a.result_path or a.path
        a = self.origin(r)
        return self.engine._path_of(a, life.identifier, None) or paths.child(a.path, paths.escape(life.identifier))

    def schema(self, r: Resource) -> Schema:
        try:
            return self.engine.schema(r.region, r.type_name)
        except NodeError as exc:
            raise Unsupported(f"{self.where(r)}: the schema of {r.type_name} could not be read ({exc}), and it is "
                              "what says whether a change can be reversed") from exc

    def settable(self, r: Resource, doc: Any, path: Path_ = ()) -> Any:
        return strip(self.schema(r).read_only, doc, path)

    def live(self, r: Resource) -> dict[str, Any] | None:
        """The resource as Cloud Control reads it now; None when it is gone."""
        life = r.current
        if life is None:
            return None
        if r.key not in self._now:
            try:
                self._now[r.key] = self.ctx.cc.get(r.region, r.type_name, life.identifier)
            except NotFound:
                self._now[r.key] = None
        return self._now[r.key]

    def exists(self, r: Resource, identifier: str) -> bool:
        """Whether something answers to an identifier the journal saw deleted
        (a name taken again by hand). An error that is not "not found" is no
        answer: the create will get AWS's own."""
        try:
            self.ctx.cc.get(r.region, r.type_name, identifier)
        except NodeError:
            return False
        return True

    def refs(self, r: Resource, doc: Any, path: Path_ = ()) -> list[Ref]:
        """The other resources a value of `r` refers to, as dependencies."""
        found = self.ids.refs(self.settable(r, doc, path), self.schema(r).tag_path(), path)
        return [ref for ref in found if ref.structural and ref.resource is not r]

    # --- the three reverses -------------------------------------------------
    def undo(self, op: Operation) -> None:
        if op.kind == CREATE:
            self.absent(op.resource, op)
        elif op.kind == DELETE:
            self.present(op.resource, op)
        elif not op.paths:
            raise Unsupported(f"the record of action {op.id} does not say what it changed")
        else:
            self.restore(op.resource, op, op.paths)

    def absent(self, r: Resource, op: Operation) -> None:
        """What `op` made must go, and with it every reference to it."""
        step = self.steps.get(r.key)
        if step is not None and step.kind == DELETE:
            step.undoes = _merge(step.undoes, op.id)
            return
        life = r.current
        if life is None:
            self.notes.append(f"{self.where(r)} is already gone (action {r.lives[-1].ended_by} deleted it)")
            return
        current = self.live(r)
        if current is None:
            self.notes.append(f"{self.where(r)} is already gone, though no action in this journal deleted it")
            return
        why = self.schema(r).irreversible(CREATE)
        if why:
            raise Unsupported(f"{self.where(r)} cannot be deleted: {why}")
        # Registered before its referrers are followed (two resources that refer to each other end
        # the recursion here), and in place of an update of the same resource: the delete subsumes it.
        self.steps[r.key] = Step(DELETE, r, self.origin(r), self.where(r), _merge([], op.id, life.made_by),
                                 current=current)
        held = []
        for holder, path in self.referrers(r):
            who = self.history.introduced(holder, path, r)
            if who is None:
                raise Conflict(f"{self.where(holder)} refers to {self.where(r)} (in {'/'.join(path)}), and no "
                               "action in this journal made that reference, so undo cannot tell what to put "
                               "back there. Change it there first")
            held.append((holder, path, who))
        for holder, path, who in sorted(held, key=lambda h: h[2].kind != CREATE):   # deletes first: they subsume
            if who.kind == CREATE:
                self.absent(holder, who)
            else:
                self.restore(holder, who, [q for q in who.paths if overlap(q, path)])

    def referrers(self, r: Resource) -> list[tuple[Resource, Path_]]:
        """What refers to the resource now, and where. Candidates are the
        resources some operation once made refer to it (the journal); each
        is then read, and only a reference it still holds counts (the cloud)."""
        once = {id(o.resource): o.resource for o in self.history.ops if o.resource is not None
                and any(ref.resource is r and ref.structural for ref in self.history.refs(o, o.gave()))}
        out = []
        for holder in once.values():
            now = self.live(holder)
            if now is None:
                continue
            out += [(holder, ref.path) for ref in self.refs(holder, now)
                    if ref.resource is r and ref.life is r.current]
        return list(dict.fromkeys(out))

    def present(self, r: Resource, op: Operation) -> None:
        """What `op` deleted must exist again, with the settings it had (the
        module's docstring says which of a reading those are)."""
        step = self.steps.get(r.key)
        if step is not None:
            if step.kind != CREATE:
                raise Conflict(f"{self.where(r)} would have to be made again and changed in one plan")
            step.undoes = _merge(step.undoes, op.id)
            return
        if r.current is not None:
            self.notes.append(f"{self.where(r)} exists (action {r.current.made_by} made it again)")
            return
        schema, before = self.schema(r), op.before
        why = schema.irreversible(DELETE)
        if why:
            raise Unsupported(f"{op.path} cannot be made again: {why}")
        if not isinstance(before, dict):
            raise Unsupported(f"the journal has no reading of {op.path} from before action {op.id} deleted it")
        if self.exists(r, op.action.identifier or ""):
            self.notes.append(f"{op.path} exists again, though no action in this journal made it")
            return
        had = {k: v for k, v in strip([*schema.read_only, *schema.write_only], before).items() if v not in EMPTY}
        life = op.life
        # What to set again. A reading shows more than anyone set: AWS fills in the rest, and a
        # create does not always take what it filled in (a subnet reads back its zone's name and
        # its zone's id, and a create refuses the two together). So, when the journal made the
        # resource: the settings its actions asked for, at the values last read. Only for one
        # that was there before the journal is the reading all there is to go by.
        first = self.history.by_id[life.made_by].asked() if life.made_by is not None else set()
        asked = first | {name for i in life.ops for name in self.history.by_id[i].asked()} if first else None
        settings = {k: v for k, v in had.items() if k in schema.properties and (asked is None or k in asked)}
        # A write-only value is in no reading. The file of the action that set it still holds it:
        # the newest one of this life wins.
        for i in life.ops:
            for path, value in self.history.by_id[i].unread().items():
                put(settings, path, value)
        lacking = [n for n in schema.required if n not in settings]
        if lacking:
            hidden = [n for n in lacking if covered(schema.write_only, (n,)) or any(p[:1] == (n,)
                                                                                    for p in schema.write_only)]
            raise Unsupported(f"{op.path} cannot be made again as it was: a create requires {', '.join(lacking)}, "
                              "which no reading in the journal holds"
                              + (" (write-only: AWS never returns it)" if hidden else ""))
        step = self.steps[r.key] = Step(CREATE, r, op.action, op.path, [op.id], desired=settings)
        if asked is None:
            step.notes.append("it was there before this journal, which does not hold what it was created with: these "
                              "are the settings last read, and AWS may refuse some of them together")
            extra = sorted(k for k in had if k not in schema.properties)
            if extra:
                step.notes.append("left out, not a setting in the type's schema: " + ", ".join(extra))
            names = list(dict.fromkeys(p[0] for p in schema.write_only))
            if names:
                step.notes.append("settings AWS never returns are not in the journal (" + ", ".join(names[:4])
                                  + (", ..." if len(names) > 4 else "") + "): if it had one, set it in the file")

    def restore(self, r: Resource, op: Operation, wanted: list[Path_]) -> None:
        """Put back what `op` changed at `wanted`. A later update of the same
        property is reversed with it, when the journal explains the value
        the property has now; a value it does not explain is a conflict."""
        step = self.steps.get(r.key)
        if step is not None and step.kind != UPDATE:
            return   # the delete takes its settings with it
        if r.current is None:
            self.notes.append(f"{self.where(r)} is gone (action {r.lives[-1].ended_by} deleted it): nothing of "
                              f"action {op.id} is left to put back")
            return
        current = self.live(r)
        if current is None:
            self.notes.append(f"{self.where(r)} is gone, though no action in this journal deleted it")
            return
        schema = self.schema(r)
        step = step or Step(UPDATE, r, self.origin(r), self.where(r), [], current=current)
        for path in wanted:
            chain = self.history.later(op, path)
            last = chain[-1] if chain else op
            moved = [q for q in last.paths if overlap(q, path) and not same(schema, q, at(current, q), last.became(q))]
            if moved and not chain and same(schema, path, at(current, path), op.was(path)):
                continue   # already what it was before
            if moved:
                raise Conflict(f"{self.where(r)}: {'/'.join(moved[0])} is not what action {last.id} left it as. "
                               "Something outside this journal changed it since, so undo cannot tell what to put "
                               "back")
            standing = self.standing(schema, [op, *chain], path)
            if op not in standing:
                continue   # a later action put back exactly what it changed: nothing of it is left
            step.reverse += [(o, q) for o in standing for q in o.paths
                             if overlap(q, path) and (o, q) not in step.reverse]
        why = schema.irreversible(UPDATE, [q for _, q in step.reverse])
        if why:
            raise Unsupported(f"{self.where(r)} cannot be put back: {why}")
        desired = copy.deepcopy(current)
        for o, q in sorted(step.reverse, key=lambda pair: -pair[0].seq):   # newest first
            put(desired, q, o.was(q))
        if all(same(schema, q, at(desired, q), at(current, q)) for _, q in step.reverse):
            self.notes.append(f"{self.where(r)}: what action {op.id} changed is already what it was before")
            return
        step.desired, step.undoes = desired, sorted({o.id for o, _ in step.reverse})
        self.steps[r.key] = step

    @staticmethod
    def standing(schema: Schema, ops: list[Operation], path: Path_) -> list[Operation]:
        """Of the updates that changed a property, oldest first, the ones
        whose change still stands. One that put back exactly what the one
        before it had changed cancels it, and neither stands: an undo that
        was pushed, or a value set back by hand."""
        def touched(o: Operation) -> list[Path_]:
            return [q for q in o.paths if overlap(q, path)]

        out: list[Operation] = []
        for o in ops:
            top = out[-1] if out else None
            if top is not None and set(touched(o)) == set(touched(top)) \
                    and all(same(schema, q, o.became(q), top.was(q)) for q in touched(o)):
                out.pop()
            else:
                out.append(o)
        return out

    # --- what the plan's settings refer to must exist -------------------------
    def needs(self) -> None:
        """A create's settings, and the values an update puts back, may name
        a resource an operation deleted since. It is made again too, from
        that delete's reading, and so on for what it names."""
        todo = [s for s in self.steps.values() if s.kind != DELETE]
        while todo:
            step = todo.pop()
            r = step.resource
            values = [((), step.desired)] if step.kind == CREATE else [(q, v) for _, q in step.reverse
                                                                       if (v := at(step.desired, q)) is not MISSING]
            for ref in (ref for path, value in values for ref in self.refs(r, value, path)):
                gone = ref.resource
                if gone.current is not None or gone.key in self.steps:
                    continue
                known = set(self.steps)
                self.present(gone, self.history.by_id[gone.lives[-1].ended_by])
                todo += [self.steps[k] for k in self.steps.keys() - known]

    # --- order --------------------------------------------------------------
    def order(self) -> list[Step]:
        """The steps in an order that works: a resource is deleted after
        everything that refers to it stopped, and made before anything
        refers to it. Among those free to go, the newest change first."""
        steps = list(self.steps.values())
        for s in steps:
            now = {ref.resource.key for ref in self.refs(s.resource, s.current or {})
                   if ref.life is ref.resource.current}
            then = {ref.resource.key for ref in self.refs(s.resource, s.desired or {})}
            for key in now - then:      # it lets go of this one
                other = self.steps.get(key)
                if other is not None and other.kind == DELETE:
                    other.after.append(s)
            for key in then:            # it holds on to this one
                other = self.steps.get(key)
                if other is not None and other.kind == DELETE:
                    raise Conflict(f"{s.path} would be left referring to {other.path}, which the plan deletes")
                if other is not None and other.kind == CREATE:
                    s.after.append(other)
        out: list[Step] = []
        while len(out) < len(steps):
            ready = [s for s in steps if s not in out and all(t in out for t in s.after)]
            if not ready:
                stuck = ", ".join(s.path for s in steps if s not in out)
                raise Conflict(f"these depend on each other, and undo does not break a cycle: {stuck}")
            out.append(max(ready, key=lambda s: max(self.history.by_id[i].seq for i in s.undoes)))
        return out

    # --- nothing in the way -----------------------------------------------------
    def clear(self, steps: list[Step]) -> None:
        """Refuse while an action about one of the plan's resources, or one
        that reverses the same operations, has not succeeded: planned,
        running at AWS, or ended badly. What it does, or did, is not in the
        state the plan was worked out from."""
        involved = {s.resource.key for s in steps}
        reversing = {i for s in steps for i in s.undoes}

        def busy(a: Action) -> bool:
            r = self.ids.of(a) if a.account == self.history.account else None
            return a.state != "succeeded" and ((r is not None and r.key in involved) or bool(reversing & set(a.undoes)))

        held = sorted((a for a in self.history.actions.values() if busy(a)), key=lambda a: a.id)
        if not held:
            return
        listed = "; ".join(f"{a.label} is {a.state}" for a in held)
        numbers = " ".join(str(a.id) for a in held)
        if all(a.undoes and a.state in ("draft", "valid") for a in held):
            raise Conflict(f"already planned: {listed}. push sends them; drop {numbers} to plan it again")
        raise Conflict(f"in the way: {listed}. Finish them first (push, or push --retry for a failed one; an "
                       f"accepted one is still running at AWS), or drop them")

    def outside(self, steps: list[Step]) -> None:
        """What the resource graph shows referring to something the plan
        deletes, from outside the plan. `rel`'s graph: the records already
        read, of any age, and no request. Said, not acted on: the journal
        does not explain these, and AWS removes some with the resource (a
        VPC's default security group)."""
        rel, planned = Relations(self.ctx), {s.path for s in steps}
        for s in steps:
            rdef = rel.rdef_at(s.path) if s.kind == DELETE else None
            if rdef is None:
                continue
            with self.ctx.scope(Budget(0, label="undo reads the resource graph from the cache only"), "display"):
                rows = rel.view(s.path, s.path, rdef, RESOURCE).rows
            # What AWS made beside the resource, and names in its own reading (a VPC's default
            # security group and network ACL), goes with it: not worth a word.
            schema = self.schema(s.resource)
            own = set(values({k: v for k, v in (s.current or {}).items() if not schema.settable(k)}))
            others = sorted({row.frm for row in rows if row.to == s.path and row.frm not in planned
                             and paths.unescape(paths.split(row.frm)[-1]) not in own})
            if others:
                s.notes.append("the cache also shows " + ", ".join(others[:3]) + (", ..." if len(others) > 3 else "")
                               + " referring to it, by no action of this journal: unless AWS removes that with "
                               "it, the delete fails and changes nothing")

    # --- the whole of it --------------------------------------------------------
    def plan(self, action_id: int) -> Plan:
        """The steps that reverse a completed action, in order; none when
        nothing of it is left to reverse (`notes` say why). Reads only."""
        action = self.history.actions.get(action_id)
        if action is None:
            raise UsageError(f"no action {action_id} (status lists them)")
        if action.account != self.history.account:   # the same path may be another resource here
            raise Refused(f"action {action_id} was made in account {action.account}, and these credentials are for "
                          f"{self.history.account}: undo it with credentials for {action.account}")
        op = self.history.op(action_id)
        if op is None:
            raise Unsupported(f"{action_id} is {action.state}: undo reverses a change that was made, and only a "
                              "succeeded action made one" + (f" (drop {action_id} takes it out of the plan)"
                                                             if action.state in ("draft", "valid") else ""))
        if op.resource is None:
            raise Unsupported(f"the record of action {action_id} does not say which resource it was about")
        self.undo(op)
        self.needs()
        steps = self.order()
        self.clear(steps)
        self.outside(steps)
        if any(s.kind == CREATE for s in steps):
            self.notes.append(REMADE)
        return Plan(op, steps, self.notes)

    def stage(self, plan: Plan) -> list[Action]:
        """Plan each step as an ordinary action, in order, so that their
        numbers are the order `push` sends them in. All of them or none: a
        step that does not make a valid action takes the others back out."""
        made: list[Action] = []
        with self.engine.store.lock():
            Planner(self.engine).clear(plan.steps)   # as the plan is now: another process may have planned since
            try:
                for s in plan.steps:
                    link = {"undoes": s.undoes, "needs": sorted(t.action.id for t in s.after)}
                    if s.kind == CREATE:
                        a = self.engine.plan_new(target.of(s.origin, paths.parent(s.path)), settings=s.desired, **link)
                    else:
                        t = target.of(s.origin, s.path, s.resource.current.identifier)
                        a = self.engine.plan_remove(t, current=s.current, **link) if s.kind == DELETE \
                            else self.engine.plan_update(t, current=s.current, to=s.desired, **link)
                    made.append(a)
                    s.action = a = self.engine.check(a)
                    if a.state != "valid":
                        wrong = "; ".join(f"{f['at']}: {f['message']}" for f in a.errors) or a.state
                        raise Unsupported(f"{s.kind} {s.path} would not be a valid action ({wrong}), so nothing "
                                          "was planned")
                    self.said(s, a)
            except BaseException:
                for a in made:
                    self.engine.store.drop(a)
                raise
            self.engine.store.journal("undo", plan.target.action, staged=[a.id for a in made])
        return made


    def said(self, s: Step, a: Action) -> None:
        """An update's file must say every value the step puts back. One it
        cannot say: a setting fixed at creation for some values is no line
        of an update file, and leaving it out keeps it, so it cannot be
        taken away again."""
        if s.kind != UPDATE:
            return
        schema = self.schema(s.resource)
        changed = [unpointer(c["op"]["path"]) for c in a.changes]
        for _, q in s.reverse:
            if not same(schema, q, at(s.desired, q), at(s.current, q)) and not any(overlap(c, q) for c in changed):
                raise Unsupported(f"{s.path}: {'/'.join(q)} cannot be put back to what it was. AWS fixes it at "
                                  "creation for some values, and an update cannot take such a setting away, so "
                                  "nothing was planned")


__all__ = ["Planner", "Plan", "Step", "Unsupported", "Conflict", "put"]
