"""Resource identity: one logical resource across deletion and recreation.

AWS gives a resource that is made again a new identifier, so what the journal
recorded about it, and about everything that referred to it, names an id that
no longer exists. A logical resource is what stays the same:

    R3  AWS::EC2::VPC in us-east-1
        vpc-111   made by operation 3, deleted by operation 9
        vpc-999   made by operation 12, which undoes 9          <- what it is now

`Resource` is the logical one (its key never changes), `Life` one physical
resource it has been. A reference recorded as `vpc-111` is a reference to R3,
and is sent as `vpc-999` (`resolve`).

Nothing is stored for this. `Identities` is replayed from the completed
operations in the order they happened (history.py does it, `record`), by
three rules:

- an update or a delete is about the resource that holds its identifier now,
  or about one the journal sees for the first time;
- a create that undoes a delete continues the resource that delete ended:
  this is the one thing a record adds for identity (`Action.undoes`);
- any other create starts a new resource, unless it gives back the very
  identifier a deleted one had (a queue made again under its name by hand).

A resource is referred to by one of its names: its identifier, and what its
schema says names it (Schema.own_names: identifier properties, its ARN).
Only a value with the shape of an id counts (relations.is_id, the rule `rel`
matches by): a plain name such as `default` names too many things. A
reference inside the type's tag property is an association, not a
dependency (`Ref.structural`): it is never followed and never rewritten.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..relations import is_id
from .schema import Path_

ID = ""   # the role of the identifier itself among a life's names


@dataclass(eq=False)
class Life:
    """One physical resource: from its create, or from the first time the
    journal saw it, to its delete."""
    identifier: str
    made_by: int | None = None       # the create operation; None: it was there before the journal knew it
    ended_by: int | None = None      # the delete operation; None: it exists
    ops: list[int] = field(default_factory=list)          # the operations on it, in order
    names: dict[str, str] = field(default_factory=dict)   # role (ID, or a property) -> the value that names it


@dataclass(eq=False)
class Resource:
    """A logical resource: every life it has had, oldest first."""
    key: str                         # R<the operation that first touched it>: stable, never reused
    type_name: str
    region: str
    lives: list[Life] = field(default_factory=list)

    @property
    def current(self) -> Life | None:
        """The life it has now; None when it was deleted."""
        return self.lives[-1] if self.lives and self.lives[-1].ended_by is None else None

    @property
    def ids(self) -> list[str]:
        """Every physical identifier it has had, oldest first."""
        return list(dict.fromkeys(life.identifier for life in self.lives))


@dataclass(frozen=True)
class Ref:
    """A value in a document that names a resource."""
    path: Path_          # the property it sits in (no array positions, as the schema's paths have none)
    value: str
    resource: Resource
    life: Life           # the life the value names
    role: str            # which of that life's names it is
    structural: bool     # False inside the type's tag property: a label, not a dependency


class Identities:
    def __init__(self) -> None:
        self.resources: dict[str, Resource] = {}
        self._of: dict[int, tuple[Resource, Life]] = {}          # operation -> what it was about
        self._kinds: dict[int, str] = {}
        self._live: dict[tuple[str, str, str], Resource] = {}    # (type, region, identifier) of what exists
        self._gone: dict[tuple[str, str, str], Resource] = {}    # ... of what was deleted, by its last identifier
        self._names: dict[str, tuple[Resource, Life, str] | None] = {}   # None: two resources share the value

    # --- replay -----------------------------------------------------------
    def record(self, op: Any) -> tuple[Resource, Life] | None:
        """Take in one completed operation, in the order they happened: the
        resource and the life it was about. None when the record does not
        say (a create that ended without an identifier)."""
        a = op.action
        if not a.identifier:
            return None
        where = (a.type_name, a.region, a.identifier)
        if op.kind == "create":
            resource = next((self._of[u][0] for u in a.undoes
                             if self._kinds.get(u) == "delete" and self._of[u][0].current is None), None)
            if resource is None and where in self._gone and self._gone[where].current is None:
                resource = self._gone[where]
            if resource is None:
                resource = self.resources[f"R{a.id}"] = Resource(f"R{a.id}", a.type_name, a.region)
            life = Life(a.identifier, made_by=a.id)
            resource.lives.append(life)
            self._live[where] = resource
        else:
            resource = self._live.get(where)
            if resource is None:   # the first the journal sees of it
                resource = self.resources[f"R{a.id}"] = Resource(f"R{a.id}", a.type_name, a.region,
                                                                 [Life(a.identifier)])
                self._live[where] = resource
            life = resource.lives[-1]
            if op.kind == "delete":
                life.ended_by = a.id
                self._gone[where] = self._live.pop(where)
        life.ops.append(a.id)
        self._of[a.id], self._kinds[a.id] = (resource, life), op.kind
        for role, value in {ID: a.identifier, **op.names()}.items():
            life.names.setdefault(role, value)
            if not is_id(value):
                continue
            known = self._names.get(value, False)
            if known is False or (known is not None and known[0] is resource and known[1] is not life):
                self._names[value] = (resource, life, role)   # the newest life that goes by this name
            elif known is not None and known[0] is not resource:
                self._names[value] = None                     # ambiguous: it names nothing
        return resource, life

    # --- queries ----------------------------------------------------------
    def of(self, action: Any) -> Resource | None:
        """The resource an action is about, completed or still planned. A
        planned create is about one only when it undoes a delete."""
        if action.id in self._of:
            return self._of[action.id][0]
        if action.op == "create":
            return next((self._of[u][0] for u in action.undoes if self._kinds.get(u) == "delete"), None)
        return self._live.get((action.type_name, action.region, action.identifier or ""))

    def refs(self, doc: Any, tags: Path_ | None = None, _at: Path_ = ()) -> list[Ref]:
        """Every value in `doc` that names a resource the journal knows.
        `tags`: the type's tag property, inside which a reference is only an
        association."""
        if isinstance(doc, dict):
            return [r for k, v in doc.items() for r in self.refs(v, tags, _at + (k,))]
        if isinstance(doc, list):
            return [r for v in doc for r in self.refs(v, tags, _at)]
        known = self._names.get(doc) if isinstance(doc, str) else None
        if known is None:
            return []
        resource, life, role = known
        return [Ref(_at, doc, resource, life, role, not (tags and _at[:len(tags)] == tags))]

    def resolve(self, doc: Any, tags: Path_ | None = None, own: Resource | None = None, _at: Path_ = ()
                ) -> tuple[Any, list[Ref]]:
        """`doc` with every structural reference to an earlier life of a
        resource replaced by the name its current life goes by, and the
        references that could not be: the resource does not exist now (or
        its new name was never read). `own`: the resource the document
        describes; what names itself is left as it is."""
        if isinstance(doc, dict):
            out, pending = {}, []
            for k, v in doc.items():
                out[k], more = self.resolve(v, tags, own, _at + (k,))
                pending += more
            return out, pending
        if isinstance(doc, list):
            pairs = [self.resolve(v, tags, own, _at) for v in doc]
            return [v for v, _ in pairs], [r for _, more in pairs for r in more]
        for ref in self.refs(doc, tags, _at):
            now = ref.resource.current
            if not ref.structural or ref.resource is own or now is ref.life:
                break
            name = now.names.get(ref.role) if now is not None else None
            return (name, []) if name is not None else (doc, [ref])
        return doc, []


__all__ = ["Identities", "Resource", "Life", "Ref", "ID"]
