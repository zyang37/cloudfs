"""Check Cloud Control write arguments against the API model and resource schema.

    the call          boto3's model of the Cloud Control API (botocore's
                      ParamValidator: required, unknown and mistyped
                      arguments, minimum lengths), plus the maximum lengths
                      and patterns the same model states but botocore does
                      not apply. In this model, as in AWS's Smithy model,
                      DesiredState and PatchDocument are plain strings: it
                      knows nothing of what is inside them.
    the properties    the type's CloudFormation schema, with jsonschema.
                      This is the document Cloud Control itself validates a
                      desired state against. Patterns go through the `regex`
                      module, which takes AWS's Java-style ones.
    the patch         jsonpatch (RFC 6902): the operations' form, and with
                      the current properties, whether they apply and what results.

The schema lists further restrictions: a patch may not touch
a read-only or create-only property, and a type without the handler cannot
do the operation at all.

"error": Cloud Control refuses the call. "warning": it is accepted, or we
cannot tell, and it is probably not what was meant. What only the service
knows (a value out of its range, a name already taken) is not found here.

"""

from __future__ import annotations

import difflib
import json
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Any

import botocore.session
import botocore.validate
import jsonpatch
import jsonpointer
import regex as _engine
from jsonschema import Draft7Validator, ValidationError, validators

from . import template as tpl
from .cloudcontrol import OPERATIONS
from .schema import Path_, Schema, below, collect, covered

CALL, SCHEMA, LISTS, PATCH, JSON_ = "boto3 model", "type schema", "type schema lists", "json patch", "json"


@dataclass
class Finding:
    level: str    # "error" | "warning"
    source: str   # which model says so
    at: str       # the argument, or argument plus the JSON pointer inside it
    message: str


# --------------------------------------------------------------------------
# jsonschema, with a pattern engine that takes AWS's patterns
# --------------------------------------------------------------------------
_compiled: dict[str, Any] = {}


def _rx(pattern: str):
    if pattern not in _compiled:
        try:
            _compiled[pattern] = _engine.compile(pattern)
        except _engine.error:
            _compiled[pattern] = None
    return _compiled[pattern]


def _pattern(validator, pattern, instance, schema):
    rx = _rx(pattern)
    if rx is not None and validator.is_type(instance, "string") and not rx.search(instance):
        yield ValidationError(f"{instance!r} does not match {pattern!r}")


def _pattern_properties(validator, patterns, instance, schema):
    if validator.is_type(instance, "object"):
        for pattern, subschema in patterns.items():
            rx = _rx(pattern)
            for k, v in instance.items():
                if rx is None or rx.search(k):
                    yield from validator.descend(v, subschema, path=k, schema_path=pattern)


def _additional_properties(validator, allowed, instance, schema):
    if not validator.is_type(instance, "object"):
        return
    named = schema.get("properties", {})
    patterns = [_rx(p) for p in schema.get("patternProperties", {})]
    extras = [k for k in instance if k not in named and not any(rx is None or rx.search(k) for rx in patterns)]
    if validator.is_type(allowed, "object"):
        for k in extras:
            yield from validator.descend(instance[k], allowed, path=k)
    elif allowed is False and extras:
        said = []
        for k in extras:  # a typo is the usual reason: name the property it is closest to
            near = difflib.get_close_matches(k, named, 1)
            said.append(repr(k) + (f" (did you mean {near[0]}?)" if near else ""))
        yield ValidationError("not a property here: " + ", ".join(said))


Validator = validators.extend(Draft7Validator, {"pattern": _pattern, "patternProperties": _pattern_properties,
                                                "additionalProperties": _additional_properties})


_NAMES_ONLY = ("required", "additionalProperties")  # their message names properties, never a value


def _schema_errors(document: dict[str, Any], value: Any, source: str, prefix: str, level: str = "error",
                   secret: Iterable[Path_] = (), at: Path_ = ()) -> list[Finding]:
    """`value` against a JSON Schema, one finding per error. `secret`: the
    type's write-only pointers; `at`: the property path `value` itself sits
    at. jsonschema quotes the value it refuses, so an error at, above or
    below a write-only property is worded from the rule it broke instead:
    a finding is kept on disk and shown, and must never hold a password."""
    out = []
    secret = list(secret)
    try:
        errors = sorted(Validator(document).iter_errors(value), key=lambda e: [str(p) for p in e.absolute_path])
    except Exception as exc:  # noqa: BLE001 - a schema this validator cannot follow (a reference outside the document)
        return [Finding("warning", source, prefix, f"could not be checked: {type(exc).__name__}: {exc}")]
    for e in errors:
        path = at + tuple(p for p in e.absolute_path if isinstance(p, str))
        if secret and (covered(secret, path) or below(secret, path)) and e.validator not in _NAMES_ONLY:
            rule = json.dumps(e.validator_value, default=str)
            message = (f"the value does not satisfy {e.validator}: {rule if len(rule) <= 160 else rule[:159] + '…'} "
                       "(it is, or holds, a write-only value, so it is not quoted)")
        else:
            message = e.message if len(e.message) <= 240 else e.message[:239] + "…"
            if e.context:  # oneOf / anyOf: name the closest alternative's complaint
                closest = min(e.context, key=lambda c: len(c.absolute_path) * -1)
                message += f" (closest alternative: {closest.message[:160]})"
        out.append(Finding(level, source, prefix + "".join(f"/{p}" for p in e.absolute_path), message))
    return out


# --------------------------------------------------------------------------
# The call: boto3's model of the Cloud Control API
# --------------------------------------------------------------------------
_service = None


def _model(operation: str):
    global _service
    if _service is None:
        _service = botocore.session.get_session().get_service_model("cloudcontrol")
    return _service.operation_model(operation)


def check_call(operation: str, args: dict[str, Any]) -> list[Finding]:
    shape = _model(operation).input_shape
    report = botocore.validate.ParamValidator().validate(args, shape)
    out = [Finding("error", CALL, "(call)", line) for line in report.generate_report().splitlines() if line.strip()] \
        if report.has_errors() else []
    for name, value in args.items():  # stated by the model, not applied by botocore
        member = shape.members.get(name)
        if member is None or not isinstance(value, str):
            continue
        meta = member.metadata
        if "max" in meta and len(value) > meta["max"]:
            out.append(Finding("error", CALL, name, f"{len(value)} characters, the maximum is {meta['max']}"))
        if "pattern" in meta and value and not re.fullmatch(meta["pattern"], value):
            out.append(Finding("error", CALL, name, f"does not match {meta['pattern']}"))
    return out


# --------------------------------------------------------------------------
# The properties, the patch, the identifier
# --------------------------------------------------------------------------
def _parse(text: Any, name: str, kind: type) -> tuple[Any, list[Finding]]:
    try:
        value = json.loads(text)
    except (TypeError, ValueError) as exc:
        return None, [Finding("error", JSON_, name, f"not JSON: {exc}")]
    if not isinstance(value, kind):
        want = "a JSON object of properties" if kind is dict else "a JSON array of operations"
        return None, [Finding("error", JSON_, name, f"must be {want}, got {type(value).__name__}")]
    return value, []


def check_desired_state(s: Schema, text: Any) -> list[Finding]:
    """A create's DesiredState against the type schema, as AWS publishes it."""
    desired, out = _parse(text, "DesiredState", dict)
    if desired is None:
        return out
    out += _schema_errors(s.raw, desired, SCHEMA, "DesiredState", secret=s.write_only)
    for p in s.read_only:
        if collect(desired, p):
            out.append(Finding("warning", LISTS, "DesiredState/" + "/".join(p),
                               "read-only: AWS sets it. Cloud Control accepts the create and ignores this value"))
    for p in s.deprecated:
        if collect(desired, p):
            out.append(Finding("warning", LISTS, "DesiredState/" + "/".join(p), "deprecated"))
    for p, value in tpl.placeholders(desired):
        out.append(Finding("warning", SCHEMA, "DesiredState/" + "/".join(p), f"a template placeholder was left in: {value}"))
    return out


def _locate(s: Schema, parts: list[str]) -> tuple[str, dict[str, Any] | None, Path_]:
    """Follow a patch path through the type schema. ("ok", the property's
    schema, its property path) | ("free", None, path so far) where the schema
    allows any key | ("unknown" | "scalar", None, path so far)."""
    node: dict[str, Any] = {"type": "object", "properties": s.properties,
                            "additionalProperties": s.raw.get("additionalProperties", False)}
    path: Path_ = ()
    for seg in parts:
        node, _ = s.deref(node)
        if (node.get("oneOf") or node.get("anyOf")) and not node.get("properties") and "type" not in node:
            return "free", None, path
        kind = s.kind(node)
        if kind == "array" and (seg == "-" or seg.isdigit()):
            node = node.get("items") or {}
            continue
        if kind == "any":
            return "free", None, path
        if kind != "object":
            return "scalar", None, path
        props = node.get("properties") or {}
        if seg in props:
            node, path = props[seg], path + (seg,)
        elif node.get("additionalProperties") is False and not node.get("patternProperties"):
            return "unknown", None, path + (seg,)
        else:
            return "free", None, path
    return "ok", node, path


def check_patch(s: Schema, text: Any, current: dict[str, Any] | None = None) -> list[Finding]:
    """An update's PatchDocument: its form (RFC 6902), each operation against
    the type schema and its lists, and with `current`, the patch applied."""
    patch, out = _parse(text, "PatchDocument", list)
    if patch is None:
        return out
    try:
        jsonpatch.JsonPatch(patch)
    except (jsonpatch.InvalidJsonPatch, jsonpointer.JsonPointerException, TypeError, AttributeError) as exc:
        return out + [Finding("error", PATCH, "PatchDocument", f"not an RFC 6902 patch: {exc}")]
    for i, op in enumerate(patch):
        at = f"PatchDocument/{i}"
        name = op["op"]
        if name in ("add", "replace", "test") and "value" not in op:
            out.append(Finding("error", PATCH, at, f"{name} needs a value"))
        if name in ("move", "copy") and "from" not in op:
            out.append(Finding("error", PATCH, at, f"{name} needs a from"))
        for key in ("path", "from") if name in ("move", "copy") else ("path",):
            pointer = op.get(key)
            if not isinstance(pointer, str):
                continue
            status, node, path = _locate(s, jsonpointer.JsonPointer(pointer).parts)
            where = f"{at} ({name} {pointer})"
            if status == "unknown":
                out.append(Finding("error", SCHEMA, where, f"{'/'.join(path)} is not a property of {s.type_name}"))
                continue
            if status == "scalar":
                out.append(Finding("error", SCHEMA, where, f"{'/'.join(path)} holds a plain value: nothing below it"))
                continue
            writes = name != "test" and not (name == "copy" and key == "from")
            if writes and covered(s.read_only, path):
                out.append(Finding("error", LISTS, where, "read-only: Cloud Control refuses the update "
                                                         "(readOnlyProperties cannot be updated)"))
            elif writes and covered(s.create_only, path):
                out.append(Finding("error", LISTS, where, "create-only: Cloud Control refuses the update "
                                                         "(NotUpdatableException). Changing it means a new resource"))
            elif writes and covered(s.conditional_create_only, path):
                out.append(Finding("warning", LISTS, where, "create-only under conditions the schema does not state: "
                                                           "Cloud Control decides when the update is sent"))
            elif writes and status == "ok":
                inside = ["/".join(p) for p in below(s.create_only, path)]
                if inside:
                    out.append(Finding("warning", LISTS, where, "holds create-only properties, which must keep their "
                                                               "current values: " + ", ".join(inside)))
            if writes and name in ("remove", "move") and key == ("path" if name == "remove" else "from") \
                    and len(path) == 1 and path[0] in s.required and len(jsonpointer.JsonPointer(pointer).parts) == 1:
                out.append(Finding("error", SCHEMA, where, f"{path[0]} is required: it cannot be removed"))
            if status == "ok" and key == "path" and "value" in op and name in ("add", "replace"):
                out += _schema_errors({"allOf": [node], "definitions": s.definitions}, op["value"], SCHEMA,
                                      f"{at} ({name} {pointer}) value", secret=s.write_only, at=path)
    if current is not None and not [f for f in out if f.level == "error" and f.source == PATCH]:
        try:
            result = jsonpatch.apply_patch(current, patch)
        except jsonpatch.JsonPatchTestFailed as exc:
            said = re.sub(r" \(<class '[^']*'>\)", "", str(exc))  # jsonpatch names the Python types
            out.append(Finding("error", PATCH, "PatchDocument", f"a test does not hold for the current properties: {said}. "
                               "Cloud Control refuses the whole patch ([TEST Operation] value mismatch)"))
        except (jsonpatch.JsonPatchException, jsonpointer.JsonPointerException) as exc:
            out.append(Finding("error", PATCH, "PatchDocument", f"does not apply to the current properties: {exc}"))
        else:
            out += _schema_errors(s.raw, result, SCHEMA, "after the patch", secret=s.write_only)
    return out


def check_identifier(s: Schema, identifier: Any) -> list[Finding]:
    """An Identifier against the type's primaryIdentifier: a string (several
    values joined with |), or a JSON object of an identifier's properties."""
    if not isinstance(identifier, str) or not identifier:
        return []  # the call's check has said so
    primary = ["/".join(p) for p in s.primary_identifier]
    out: list[Finding] = []
    if identifier.lstrip().startswith("{"):
        value, out = _parse(identifier, "Identifier", dict)
        if value is None:
            return out
        groups = [primary] + [[p.split("/", 2)[2] for p in group] for group in s.raw.get("additionalIdentifiers") or []]
        if not any(set(value) == set(g) for g in groups):
            return [Finding("error", SCHEMA, "Identifier", "as JSON it must hold exactly "
                            + " or ".join("{" + ", ".join(g) + "}" for g in groups) + f", got {{{', '.join(value)}}}")]
        pairs = list(value.items())
    else:
        parts = identifier.split("|") if len(primary) > 1 else [identifier]
        if len(parts) != len(primary):
            return [Finding("error", SCHEMA, "Identifier", f"{s.type_name} is identified by {len(primary)} values joined "
                            f"with | ({'|'.join(primary)}), got {len(parts)}")]
        pairs = list(zip(primary, parts))
    for name, part in pairs:
        node = s.node_at(tuple(name.split("/")))
        if node and (isinstance(part, str) and s.kind(node) == "string" or not isinstance(part, str)):
            out += _schema_errors({"allOf": [node], "definitions": s.definitions}, part, SCHEMA, f"Identifier ({name})",
                                  level="warning")
    return out


# --------------------------------------------------------------------------
def _check(op: str, args: dict[str, Any], current: dict[str, Any] | None, s: Schema
           ) -> list[Finding]:
    """Every finding about one Cloud Control write, against its API model and type schema."""
    findings = check_call(OPERATIONS[op], args)
    type_name = args.get("TypeName")
    if not isinstance(type_name, str) or [f for f in findings if f.at == "TypeName"]:
        return findings
    if s.type_name != type_name:
        return findings + [Finding("error", SCHEMA, "TypeName", f"expected a schema for {type_name}, got {s.type_name}")]
    if op not in s.handlers:
        findings.append(Finding("error", LISTS, "TypeName", f"{type_name} has no {op} handler: Cloud Control "
                                f"answers UnsupportedActionException"))
    if op == "create" and "DesiredState" in args:
        findings += check_desired_state(s, args["DesiredState"])
    if op == "update" and "PatchDocument" in args:
        findings += check_patch(s, args["PatchDocument"], current)
    if op in ("update", "delete"):
        findings += check_identifier(s, args.get("Identifier"))
    return findings


def findings(op: str, args: dict[str, Any], current: dict[str, Any] | None = None, *,
             schema: Schema) -> list[dict[str, Any]]:
    """What is wrong with one Cloud Control write, as plain records
    ({level, source, at, message}): what write mode's check asks for.
    `args`: the keyword arguments boto3's create_resource / update_resource /
    delete_resource would get. `schema`: the type's schema to check against
    from the current session and region.
    `current`: an update's base, so the patch is applied and the result
    checked whole."""
    return [asdict(f) for f in _check(op, args, current, schema)]
