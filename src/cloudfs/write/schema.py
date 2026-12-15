"""What a CloudFormation resource type schema says about writing a resource.

A type's schema is the document Cloud Control validates a create against and
its update handler works from. Besides the property definitions it carries
lists of JSON pointers that sort the properties by what a write may do:

    required                          must be in a create's desired state
    createOnlyProperties              settable at create only: a change = a new resource
    conditionalCreateOnlyProperties   create-only for some values (the schema does not say which)
    readOnlyProperties                set by AWS; a write may not name them
    writeOnlyProperties               settable, never returned by a read
    handlers                          which of create/read/update/delete/list exist, and their IAM actions

Schemas come from the session's CloudFormation DescribeType endpoint. Live AWS
responses are cached per region for one day. Emulator responses stay in the session.

Paths here are tuples of property names below `properties`, without array
markers: the pointer `/properties/Tags/*/Key` and the patch path `/Tags/0/Key`
are both `("Tags", "Key")`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .. import registry
from ..registry import NoSchema as NoSchema, cache_dir as cache_dir

Path_ = tuple[str, ...]


def unpointer(pointer: str) -> Path_:
    """The segments of a JSON pointer, unescaped (`/Tags/0/a~1b` -> Tags, 0, a/b)."""
    return tuple(s.replace("~1", "/").replace("~0", "~") for s in pointer.split("/")[1:])


def _pointers(raw: dict[str, Any], key: str) -> list[Path_]:
    out = []
    for p in raw.get(key) or []:
        if isinstance(p, str) and p.startswith("/properties/"):
            out.append(tuple(s for s in unpointer(p)[1:] if s != "*"))
    return out


def covered(pointers: Iterable[Path_], path: Path_) -> bool:
    """Whether `path` is one of `pointers` or lies below one."""
    return any(path[:len(p)] == p for p in pointers)


def below(pointers: Iterable[Path_], path: Path_) -> list[Path_]:
    """The pointers strictly below `path`."""
    return [p for p in pointers if len(p) > len(path) and p[:len(path)] == path]


class Schema:
    def __init__(self, raw: dict[str, Any], source: str):
        self.raw = raw
        self.source = source
        self.hash = hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()[:16]
        self.type_name: str = raw["typeName"]
        self.definitions: dict[str, Any] = raw.get("definitions") or {}
        self.properties: dict[str, Any] = raw.get("properties") or {}
        self.handlers: dict[str, Any] = raw.get("handlers") or {}
        self.required: list[str] = list(raw.get("required") or [])
        self.read_only = _pointers(raw, "readOnlyProperties")
        self.create_only = _pointers(raw, "createOnlyProperties")
        self.conditional_create_only = _pointers(raw, "conditionalCreateOnlyProperties")
        self.write_only = _pointers(raw, "writeOnlyProperties")
        self.deprecated = _pointers(raw, "deprecatedProperties")
        self.primary_identifier = _pointers(raw, "primaryIdentifier")
        self.additional_identifiers = [p for group in raw.get("additionalIdentifiers") or []
                                       for p in _pointers({"k": group}, "k")]

    def has(self, handler: str) -> bool:
        return handler in self.handlers

    def permissions(self, handler: str) -> list[str]:
        """The IAM actions the type's handler needs."""
        return list((self.handlers.get(handler) or {}).get("permissions") or [])

    # --- reading the property tree ---------------------------------------
    def deref(self, node: Any) -> tuple[dict[str, Any], str | None]:
        """`node` with its `$ref` chain followed, and the last definition's
        name (to notice a type that contains itself)."""
        name = None
        seen: set[str] = set()
        while isinstance(node, dict) and "$ref" in node:
            ref = node["$ref"]
            if not ref.startswith("#/definitions/") or ref in seen:
                return {}, name
            seen.add(ref)
            name = ref.rsplit("/", 1)[-1]
            target = self.definitions.get(name)
            if target is None:
                return {}, name
            node = {**target, **{k: v for k, v in node.items() if k != "$ref"}}
        return (node if isinstance(node, dict) else {}), name

    @staticmethod
    def kind(node: dict[str, Any]) -> str:
        """object, array, string, integer, number, boolean, or "any"."""
        t = node.get("type")
        if isinstance(t, list):
            t = next((x for x in t if x == "object" and node.get("properties")), None) \
                or next((x for x in t if x != "null"), None)
        if t is None:
            if node.get("properties") or node.get("patternProperties"):
                return "object"
            return "array" if "items" in node else "any"
        return t

    def node_at(self, path: Path_) -> dict[str, Any] | None:
        """The schema of the property at `path`, through objects and arrays."""
        node: dict[str, Any] = {"properties": self.properties}
        for seg in path:
            node, _ = self.deref(node)
            while self.kind(node) == "array":
                node, _ = self.deref(node.get("items") or {})
            sub = (node.get("properties") or {}).get(seg)
            if sub is None:
                return None
            node = sub
        return self.deref(node)[0]

    def canonical(self, value: Any, path: Path_ = ()) -> Any:
        """`value` with every list the schema calls unordered
        (`insertionOrder: false`, as most Tags are) sorted, so that two reads
        of one resource compare equal whatever order AWS returned them in."""
        if isinstance(value, dict):
            return {k: self.canonical(v, path + (k,)) for k, v in value.items()}
        if isinstance(value, list):
            items = [self.canonical(v, path) for v in value]
            node = self.node_at(path)
            if node is not None and node.get("insertionOrder") is False:
                items.sort(key=lambda v: json.dumps(v, sort_keys=True))
            return items
        return value

    # --- what a write may do with a property ------------------------------
    def marks(self, path: Path_) -> list[str]:
        """The write facts of one property, for a template's annotation."""
        out = []
        if covered(self.create_only, path):
            out.append("create-only")
        elif covered(self.conditional_create_only, path):
            out.append("create-only for some values")
        if covered(self.write_only, path):
            out.append("write-only")
        if covered(self.deprecated, path):
            out.append("deprecated")
        return out

    @property
    def updatable(self) -> bool:
        return "update" in self.handlers

    def mutability(self, path: Path_) -> str:
        """read-only | create-only | conditional | mutable. Without an update
        handler nothing is mutable: every settable property is create-only."""
        if covered(self.read_only, path):
            return "read-only"
        if covered(self.create_only, path) or not self.updatable:
            return "create-only"
        if covered(self.conditional_create_only, path):
            return "conditional"
        return "mutable"

    def settable(self, name: str) -> bool:
        return not covered(self.read_only, (name,))

    def fixed(self, name: str) -> bool:
        """A top-level property only a new resource can change, always
        (create-only) or for some values (conditional). An update file
        leaves it out, and leaving it out changes nothing."""
        return self.mutability((name,)) in ("create-only", "conditional")

    def identity_properties(self) -> list[str]:
        """Top-level properties a copy must change to be another resource:
        the settable parts of the identifiers, and create-only names. The
        second half is a guess from the property's name; the schema has no
        "this is the name" field."""
        out = [p[0] for p in self.primary_identifier + self.additional_identifiers
               if len(p) == 1 and self.settable(p[0])]
        out += [p[0] for p in self.create_only
                if len(p) == 1 and (p[0] == "Name" or p[0].endswith("Name")) and self.settable(p[0])]
        return [n for i, n in enumerate(out) if n in self.properties and n not in out[:i]]

    def name_property(self) -> str | None:
        """The property a path's last segment would set on create, when there
        is exactly one candidate (LogGroupName, QueueName); else None."""
        ids = [p[0] for p in self.primary_identifier if len(p) == 1 and self.settable(p[0])]
        if len(self.primary_identifier) == 1 and len(ids) == 1:
            return ids[0]
        names = [n for n in self.identity_properties() if n == "Name" or n.endswith("Name")]
        return names[0] if len(names) == 1 else None

    # --- what the schema says about reversing a write (undo.py) -----------
    def tag_path(self) -> Path_ | None:
        """Where the type keeps its tags (`tagging.tagProperty`; `Tags` when
        the schema has that property and names none). An id written in a tag
        is a label, not a dependency."""
        pointer = (self.raw.get("tagging") or {}).get("tagProperty")
        if isinstance(pointer, str) and pointer.startswith("/properties/"):
            return tuple(s for s in unpointer(pointer)[1:] if s != "*")
        return ("Tags",) if "Tags" in self.properties else None

    def own_names(self, reading: dict[str, Any]) -> dict[str, str]:
        """The values in a reading of a resource that name that resource,
        by property: its identifier properties, and the ARN AWS gave it (a
        read-only property that holds an ARN). Another resource that holds
        one of them refers to this one."""
        names = [p[0] for p in self.primary_identifier + self.additional_identifiers if len(p) == 1]
        names += [p[0] for p in self.read_only
                  if len(p) == 1 and isinstance(reading.get(p[0]), str) and reading[p[0]].startswith("arn:")]
        return {n: reading[n] for n in dict.fromkeys(names) if isinstance(reading.get(n), str)}

    def irreversible(self, op: str, paths: Iterable[Path_] = ()) -> str | None:
        """Why a completed `op` (create | update | delete) on this type cannot
        be reversed through Cloud Control, as the schema says it; None when
        nothing in the schema rules it out.

            create   reversed by a delete: needs the delete handler
            delete   reversed by a create: needs the create handler
            update   reversed by an update that puts `paths` back: needs the
                     update handler, and each path must change in place (not
                     create-only, not read-only) and be readable (a
                     write-only value was never read, so the one it replaced
                     is not known)

        Every rule is one of the schema's own lists; none is kept per type."""
        handler = {"create": "delete", "delete": "create", "update": "update"}[op]
        if not self.has(handler):
            return f"{self.type_name} has no {handler} handler in Cloud Control"
        for path in paths if op == "update" else ():
            name = "/".join(path)
            if covered(self.write_only, path):
                return f"{name} is write-only: AWS never returns it, so the value it had is not known"
            kind = self.mutability(path)
            if kind in ("read-only", "create-only"):
                return f"{name} is {kind}: an update cannot put it back"
        return None

    def alternatives(self) -> list[str]:
        """Requirements the flat `required` list cannot express, as the schema
        states them at the top level (oneOf / anyOf / allOf / dependencies)."""
        out = []
        for key in ("oneOf", "anyOf", "allOf"):
            groups = [sorted(alt.get("required") or []) for alt in self.raw.get(key) or [] if isinstance(alt, dict)]
            groups = [g for g in groups if g]
            if groups:
                out.append(f"{key}: " + " | ".join("+".join(g) for g in groups))
        deps = self.raw.get("dependencies")
        if isinstance(deps, dict):
            out += [f"{k} needs {'+'.join(v)}" for k, v in deps.items() if isinstance(v, list)]
        return out


def load(ctx, region: str, type_name: str, *, cache: Path | None = None) -> Schema:
    """Read the regional schema; only live AWS sessions share the on-disk cache."""
    retrieved = registry.load(ctx, region, type_name, cache=cache)
    return Schema(retrieved.raw, retrieved.source)


def strip(pointers: Iterable[Path_], value: Any, _at: Path_ = ()) -> Any:
    """A copy of a property document without the properties `pointers` name,
    at any depth and inside every array element."""
    pointers = list(pointers)
    if isinstance(value, list):
        return [strip(pointers, v, _at) for v in value]
    if not isinstance(value, dict):
        return value
    out = {}
    for k, v in value.items():
        p = _at + (k,)
        if p in pointers:
            continue
        out[k] = strip(pointers, v, p) if below(pointers, p) else v
    return out


def collect(value: Any, path: Path_) -> list[Any]:
    """Every value at `path` in a property document (fanning out over arrays)."""
    if not path:
        return [value]
    if isinstance(value, list):
        return [x for v in value for x in collect(v, path)]
    if isinstance(value, dict) and path[0] in value:
        return collect(value[path[0]], path[1:])
    return []
