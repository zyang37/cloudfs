"""The schema check on a record built from a service's own API.

Every resource type has a CloudFormation schema, the document that fixes the
shape of what Cloud Control returns: which properties exist, their JSON
types, which are write-only (never returned) and which make the identifier.
Native readers ask the session's regional registry for that document.

`Shape.problem(record)` says in what a record does not fit, or None. It
checks shape only: names and JSON types, all the way down.

A type without a schema here has no shape to check against, and no record of
it is built: its reads stay on Cloud Control.
"""

from __future__ import annotations

import threading
import time
from typing import Any

from .. import registry
from .order import M, bucket, set_order, table_size, value_hash

JSON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,), "boolean": (bool,), "array": (list,), "object": (dict,),
    "integer": (int,), "number": (int, float), "null": (type(None),),
}


def _is(value: Any, name: str) -> bool:
    if name in ("integer", "number") and isinstance(value, bool):
        return False  # True is an int to Python, not to JSON
    return isinstance(value, JSON_TYPES.get(name, (object,)))


class Shape:
    """What a type's schema says a record may look like."""

    def __init__(self, schema: dict[str, Any]):
        self.schema = schema
        self.properties: dict[str, Any] = schema.get("properties") or {}
        self.identifier = [p.rsplit("/", 1)[-1] for p in schema.get("primaryIdentifier") or []]
        # Top-level write-only properties: a read never returns them. (A nested
        # one, /properties/Code/ZipFile, is its parent's business.)
        self.write_only = {p.split("/")[2] for p in schema.get("writeOnlyProperties") or [] if p.count("/") == 2}

    def problem(self, record: Any, beyond: frozenset[str] = frozenset()) -> str | None:
        """In what `record` does not fit the schema (the first thing found), or
        None. `beyond`: properties Cloud Control's own record has that the
        schema does not declare (native.Reader.beyond): they are let through."""
        if not isinstance(record, dict):
            return "the record is not an object"
        for name in self.identifier:
            if record.get(name) in (None, ""):
                return f"no {name} (the identifier)"
        for name, value in record.items():
            if name in beyond:
                continue
            if name not in self.properties:
                return f"{name} is not a property of the type"
            if name in self.write_only:
                return f"{name} is write-only: a read never returns it"
            why = self._check(self.properties[name], value, name, 0)
            if why:
                return why
        return None

    def ordered(self, value: Any, by_name: bool = False) -> Any:
        """`value` with its properties in the order Cloud Control gives them
        in (order.py): each object's keys by HashMap bucket, and within a
        bucket in the order the schema declares them, which is the order
        Cloud Control puts them in (`by_name`: by name instead, for a type
        whose handler puts them in that way, native.Reader.by_name). An
        object the schema says nothing about (a policy document, a map of
        tags) keeps the order it came in. An array the schema marks
        `uniqueItems` is a set there, and comes in a HashSet's order; any
        other array as it is."""
        return self._ordered({"properties": self.properties}, value, 0, by_name)

    def _ordered(self, node: Any, value: Any, depth: int, by_name: bool = False) -> Any:
        node = self._resolve(node) if depth < 12 else {}
        if isinstance(value, list):
            items = [self._ordered(node.get("items"), v, depth + 1, by_name) for v in value]
            if node.get("uniqueItems") is True:
                items = set_order(items, lambda item: self._hash(node.get("items"), item, depth + 1))
            return items
        if not isinstance(value, dict):
            return value
        declared = node.get("properties") if isinstance(node.get("properties"), dict) else {}
        position = {name: i for i, name in enumerate(declared)}
        capacity = table_size(len(value))
        if by_name and declared:
            keys = sorted(value, key=str)                                    # by name first ...
        else:
            keys = sorted(value, key=lambda k: position.get(k, len(position)))  # the schema's order first ...
        keys.sort(key=lambda k: bucket(str(k), capacity))                    # ... then by bucket (stable)
        return {k: self._ordered(declared.get(k), value[k], depth + 1, by_name) for k in keys}

    def _hash(self, node: Any, value: Any, depth: int) -> int:
        """The Java hash of `value` as the handler holds it (order.value_hash):
        an object the schema declares is a generated class, hashed over its
        declared fields in order; an array marked `uniqueItems` is a set,
        whose hash is the sum of its items'."""
        node = self._resolve(node) if depth < 12 else {}
        if isinstance(value, dict) and isinstance(node.get("properties"), dict):
            declared = node["properties"]
            # A tag is hashed key first, whichever way round the schema lists the two
            # (Lambda's says Value, Key; its records come in the order Key, Value gives).
            names = ["Key", "Value"] if set(declared) == {"Key", "Value"} else list(declared)
            fields = [(name, (lambda v, sub=declared[name]: self._hash(sub, v, depth + 1))) for name in names]
            return value_hash(value, fields)
        if isinstance(value, list):
            hashes = [self._hash(node.get("items"), v, depth + 1) for v in value]
            if node.get("uniqueItems") is True:
                return sum(hashes) & M
            h = 1
            for x in hashes:
                h = (31 * h + x) & M
            return h
        return value_hash(value)

    def _resolve(self, node: Any) -> dict[str, Any]:
        seen = 0
        while isinstance(node, dict) and "$ref" in node and seen < 8:
            node = (self.schema.get("definitions") or {}).get(str(node["$ref"]).rsplit("/", 1)[-1])
            seen += 1
        return node if isinstance(node, dict) else {}

    def _check(self, node: Any, value: Any, where: str, depth: int) -> str | None:
        node = self._resolve(node)
        if depth > 12 or any(k in node for k in ("oneOf", "anyOf", "allOf")):
            return None  # Only concrete property types are checked here.
        wanted = node.get("type")
        names = [wanted] if isinstance(wanted, str) else list(wanted or [])
        if names and not any(_is(value, n) for n in names):
            return f"{where} is {type(value).__name__}, the schema says {' or '.join(names)}"
        if isinstance(value, list) and "items" in node:
            for i, item in enumerate(value):
                why = self._check(node["items"], item, f"{where}[{i}]", depth + 1)
                if why:
                    return why
        if isinstance(value, dict) and isinstance(node.get("properties"), dict):
            known = node["properties"]
            closed = node.get("additionalProperties") is False and not node.get("patternProperties")
            for key, item in value.items():
                if key in known:
                    why = self._check(known[key], item, f"{where}.{key}", depth + 1)
                    if why:
                        return why
                elif closed:
                    return f"{where}.{key} is not in the schema"
        return None


class RegionalShapes:
    """Validated shapes for one session. Concurrent reads share a lookup per region and type."""

    def __init__(self, ctx):
        self.ctx = ctx
        self._cached: dict[tuple[str, str], tuple[float, Shape]] = {}
        self._locks: dict[tuple[str, str], threading.Lock] = {}
        self._lock = threading.Lock()

    def get(self, region: str, type_name: str) -> Shape | None:
        key = region, type_name
        with self._lock:
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:
            hit = self._cached.get(key)
            if hit and time.time() < hit[0]:
                return hit[1]
            try:
                retrieved = registry.load(self.ctx, region, type_name)
            except registry.NoSchema:
                return None
            raw = retrieved.raw
            if not isinstance(raw.get("properties"), dict) or not raw["properties"]:
                return None
            for field in ("primaryIdentifier", "writeOnlyProperties"):
                pointers = raw.get(field, [])
                if not isinstance(pointers, list) or not all(isinstance(p, str) for p in pointers):
                    return None
            shape = Shape(raw)
            self._cached[key] = retrieved.expires_at, shape
            return shape
