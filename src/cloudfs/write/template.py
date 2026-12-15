"""The files a planned action is edited in, made from a type schema, and what an edit means.

Four templates, one format (YAML: easy to read, and the form AWS's
CloudFormation documentation shows every resource type in):

    create   every settable property, as a line to fill in: `Name: "<string>"`.
             Read-only ones are left out
    update   only what can change in place: the resource's current values,
             then the settings it does not have yet, one line each. What
             only a new resource can change (create-only, always or for
             some values) and what AWS sets are commented out below them
    copy     the current properties of another resource without what AWS
             assigned, the identifying ones replaced by <CHANGE ...>
    delete   nothing to set: the resource's settings, as comments

(`recreate_template` is the create form filled in with the settings a
deleted resource had: what `undo` plans a delete's reverse from.)

A template is a form. Every setting is a live line, and **a value left as
its placeholder is not set** (`fill`): nobody uncomments the lines they want
or deletes the ones they do not. A required setting left as its placeholder
is an error, and so is a `<CHANGE ...>` (a copy's name), which must be
replaced. (Templates once commented every optional line out; having to
uncomment them one by one was the wrong way round.)

and two readings of an edited file:

    parse         the file's properties. YAML syntax with JSON's values: only
                  true, false, null and plain numbers are not strings, so
                  `Version: 2012-10-17` stays text and `NO` is not false.
                  A duplicate key is an error, unless one of the two is a
                  form line still holding its placeholder.
    plan_update   edited vs current as RFC 6902 operations, each with a
                  verdict: in place, re-create (create-only), refused (read-only)

The header ends at the first blank line. Prose inside the body starts with
`##` or `# ---`. The only YAML the generator comments out is an update's
reference blocks: what is fixed at creation and what AWS set itself.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

import yaml

from .schema import Path_, Schema, below, collect, covered, strip, unpointer

PLACEHOLDER = re.compile(r"^<[^<>]*>$")
# What the generator writes where a value goes. Left as it is, the setting is not set.
UNSET = frozenset({"<string>", "<integer>", "<number>", "<boolean>", "<choose one>", "<object>", "<list>",
                   "<value>"})
NOTE_COLUMN = 36  # where a line's trailing note starts, when the line is shorter


# --------------------------------------------------------------------------
# Reading: YAML syntax, JSON values
# --------------------------------------------------------------------------
class TemplateError(ValueError):
    """The file is not a mapping of properties in valid YAML. `line` and
    `column` are 1-based, None when the error has no place."""

    def __init__(self, message: str, line: int | None = None, column: int | None = None):
        where = f"line {line}" + (f", column {column}" if column else "") + ": " if line else ""
        super().__init__(where + message)
        self.message, self.line, self.column = message, line, column


class _Loader(yaml.SafeLoader):
    """PyYAML's safe loader with its implicit resolvers replaced: a plain
    scalar is a string unless it is one of JSON's (true, false, null, a
    number). The stock loader reads 2012-10-17 as a date, yes / NO / on as
    booleans and 010 as 8."""

    yaml_implicit_resolvers: dict = {}  # shadows the stock ones; filled below

    def construct_mapping(self, node, deep=False):
        if not isinstance(node, yaml.MappingNode):
            raise yaml.constructor.ConstructorError(None, None, "expected a mapping", node.start_mark)
        out: dict[str, Any] = {}
        first: dict[str, int] = {}
        blank: set[str] = set()   # keys whose value so far is an untouched placeholder
        for key_node, value_node in node.value:
            if not isinstance(key_node, yaml.ScalarNode):
                raise yaml.constructor.ConstructorError(None, None, "a key must be a plain name", key_node.start_mark)
            key = key_node.value  # as written: a key is always text, as in JSON
            unset = isinstance(value_node, yaml.ScalarNode) and value_node.value in UNSET
            if key in first:
                # A line added for a setting whose form line was left as its
                # placeholder is not a duplicate: the placeholder sets nothing.
                if unset:
                    continue
                if key not in blank:
                    raise yaml.constructor.ConstructorError(
                        None, None, f"duplicate key {key!r} (also on line {first[key]})", key_node.start_mark)
            first[key] = key_node.start_mark.line + 1
            blank.discard(key)
            if unset:
                blank.add(key)
            out[key] = self.construct_object(value_node, deep=deep)
        return out


_Loader.add_implicit_resolver("tag:yaml.org,2002:bool", re.compile(r"^(?:true|false)$"), list("tf"))
_Loader.add_implicit_resolver("tag:yaml.org,2002:null", re.compile(r"^(?:null|)$"), ["n", ""])
_Loader.add_implicit_resolver("tag:yaml.org,2002:int", re.compile(r"^-?(?:0|[1-9][0-9]*)$"), list("-0123456789"))
_Loader.add_implicit_resolver("tag:yaml.org,2002:float",
                              re.compile(r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][-+]?[0-9]+)?$"), list("-0123456789"))


def _json_only(value: Any, at: str = "") -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            _json_only(v, f"{at}/{k}")
    elif isinstance(value, list):
        for v in value:
            _json_only(v, at)
    elif not (value is None or isinstance(value, (str, int, float, bool))):
        raise TemplateError(f"{at.lstrip('/') or 'the file'}: a {type(value).__name__} is not a value JSON can hold")


def parse(text: str) -> dict[str, Any]:
    """The properties an action file sets. A file with every line commented
    out sets nothing ({}). Raises TemplateError, with the line, for a syntax
    error, a duplicate key, or a file that is not one mapping."""
    try:
        value = yaml.load(text, Loader=_Loader)  # noqa: S506 - a SafeLoader subclass
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark or exc.context_mark
        message = " ".join(str(x) for x in (exc.context, exc.problem) if x) or "not valid YAML"
        raise TemplateError(message, mark.line + 1 if mark else None, mark.column + 1 if mark else None) from exc
    except yaml.YAMLError as exc:
        raise TemplateError(f"not valid YAML: {exc}") from exc
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TemplateError(f"the file must be a mapping of properties (Name: value), not a {type(value).__name__}")
    _json_only(value)
    return value


def base_hash(schema: Schema, current: dict[str, Any]) -> str:
    """A fingerprint of what an update template showed as editable."""
    text = json.dumps(schema.canonical(strip(schema.read_only, current)), sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def placeholders(value: Any, path: Path_ = ()) -> list[tuple[Path_, str]]:
    if isinstance(value, dict):
        return [x for k, v in value.items() for x in placeholders(v, path + (k,))]
    if isinstance(value, list):
        return [x for v in value for x in placeholders(v, path)]
    return [(path, value)] if isinstance(value, str) and PLACEHOLDER.match(value) else []


def fill(value: dict[str, Any], current: dict[str, Any] | None = None
         ) -> tuple[dict[str, Any], list[tuple[Path_, str]]]:
    """What a filled-in file really sets, and what it left alone.

    A value that is still one of the generator's placeholders (UNSET) is not
    set, and neither is a list or an object that is left with nothing once
    those are gone (`Tags:` with its one sample entry untouched). What the
    user wrote stays as written, an empty `[]` or `{}` included. `current`:
    the resource the file was written from (an update's or a copy's); a
    string there that happens to read like a placeholder is the resource's
    own value, and stays. Returns the properties to send and
    [(path, placeholder)] of what was left out."""
    left: list[tuple[Path_, str]] = []

    def walk(v: Any, path: Path_, cur: Any) -> tuple[Any, bool]:
        if isinstance(v, str) and v in UNSET and v != cur:
            left.append((path, v))
            return None, False
        if isinstance(v, dict) and v:
            sub = cur if isinstance(cur, dict) else {}
            kept = {k: y for k, (y, keep) in ((k, walk(x, path + (k,), sub.get(k))) for k, x in v.items()) if keep}
            return kept, bool(kept)
        if isinstance(v, list) and v:
            sub = cur if isinstance(cur, list) else []
            items = [y for y, keep in (walk(x, path, sub[i] if i < len(sub) else None) for i, x in enumerate(v))
                     if keep]
            return items, bool(items)
        return v, True

    out, keep = walk(value, (), current)
    return (out if keep else {}), left


def unfinished(schema: Schema, desired: dict[str, Any], unset: list[tuple[Path_, str]], base: dict[str, Any]
               ) -> tuple[dict[str, Any], list[tuple[Path_, str]]]:
    """A copy's objects left as they were copied whose required setting, one
    no read returns, is still its placeholder: those are not set either. An
    IAM user's LoginProfile with its Password not filled in: the copy gets no
    console password, and nobody deletes the block to say so. An object the
    user did change keeps the error (they meant to set it). Only objects
    reached through objects (not a list's items). Returns the properties
    without them, and [(the object's path, the setting not filled in)]."""
    source = strip(schema.read_only, base)
    out, dropped, gone = desired, [], set()
    for p in dict.fromkeys(p for p, _ in unset):
        at, name = p[:-1], p[-1]
        node = schema.node_at(at) if at else None
        if not node or name not in (node.get("required") or []):
            continue
        if at not in gone:
            here = _get(out, at)
            if not (isinstance(here, dict) and here and name not in here and here == _get(source, at)):
                continue
            out = _without(out, at)
            gone.add(at)
        dropped.append((at, name))   # every required one not filled in, not only the first
    return out, dropped


def _get(value: Any, path: Path_) -> Any:
    """The value at `path` through objects only; None past a list or a missing key."""
    for k in path:
        if not isinstance(value, dict) or k not in value:
            return None
        value = value[k]
    return value


def _without(value: dict[str, Any], path: Path_) -> dict[str, Any]:
    """A copy of `value` without the key at `path` (reached through objects)."""
    if len(path) == 1:
        return {k: v for k, v in value.items() if k != path[0]}
    return {**value, path[0]: _without(value[path[0]], path[1:])}


def empties(value: Any, path: Path_ = ()) -> list[Path_]:
    """Where a key was left with nothing under it (`Tags:` followed by no
    value reads as null)."""
    if isinstance(value, dict):
        return [x for k, v in value.items() for x in empties(v, path + (k,))]
    if isinstance(value, list):
        return [x for v in value for x in empties(v, path)]
    return [path] if value is None else []


# --------------------------------------------------------------------------
# Writing YAML
# --------------------------------------------------------------------------
_PLAIN_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_.\-]*$")
# What cannot stand raw inside a double-quoted scalar: what PyYAML's reader
# refuses, and the characters YAML takes for line breaks (NEL, LS, PS).
_UNPRINTABLE = re.compile("[^\x09\x20-\x7e\xa0-\u2027\u202a-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def quote(text: str) -> str:
    """A string as a YAML double-quoted scalar (JSON's form, which YAML reads)."""
    out = json.dumps(text, ensure_ascii=False)
    return _UNPRINTABLE.sub(lambda m: f"\\u{ord(m.group()):04x}", out)


def _key(name: str) -> str:
    return name if _PLAIN_KEY.match(name) else quote(name)


def _scalar(value: Any) -> str:
    if isinstance(value, str):
        return quote(value)  # every string is quoted: "<CHANGE: was x>" unquoted is a syntax error
    return json.dumps(value)


def _dash(block: list[str]) -> list[str]:
    """A block as one sequence item. A block that opens with a comment line
    gets the dash on a line of its own, so the item still reads as YAML."""
    if block and not block[0].lstrip().startswith("#"):
        return ["- " + block[0]] + ["  " + line for line in block[1:]]
    return ["-"] + ["  " + line for line in block]


def _inside(value: Any) -> tuple[str | None, list[str]]:
    """A value as (what goes on the key's line, the lines below it)."""
    if isinstance(value, dict) and value:
        return None, [line for k, v in value.items() for line in emit(k, v)]
    if isinstance(value, list) and value:
        lines: list[str] = []
        for item in value:
            inline, block = _inside(item)
            lines += [f"- {inline}"] if inline is not None else _dash(block)
        return None, lines
    if isinstance(value, (dict, list)):
        return ("{}" if isinstance(value, dict) else "[]"), []
    return _scalar(value), []


def _lines(name: str, inline: str | None, block: list[str], note: str | None) -> list[str]:
    """`name: inline` and the block below it, the note as a comment on the first line."""
    first = f"{_key(name)}:" + (f" {inline}" if inline is not None else "")
    return [f"{first.ljust(NOTE_COLUMN)}  # {note}" if note else first] + ["  " + line for line in block]


def emit(name: str, value: Any, note: str | None = None) -> list[str]:
    """`name: value` as YAML lines, the note as a comment on the first."""
    return _lines(name, *_inside(value), note)


def _commented(lines: list[str]) -> list[str]:
    return ["# " + line for line in lines]


def _sentence(text: Any, limit: int = 72) -> str:
    """A description's first sentence, cut at a word when it is long."""
    text = " ".join(str(text).replace("``", "`").split())
    m = re.search(r"(?<=[.!?])\s", text)
    if m:
        text = text[:m.start()]
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0] if " " in text[:limit] else text[:limit]
    return cut.rstrip(" ,;:") + " …"


# --------------------------------------------------------------------------
# Placeholders from the schema
# --------------------------------------------------------------------------
class Renderer:
    """Placeholder values and one-line annotations for a type's properties."""

    def __init__(self, schema: Schema):
        self.s = schema

    def signature(self, node: dict[str, Any]) -> str:
        node, _ = self.s.deref(node)
        if node.get("enum"):
            vals = [str(v) for v in node["enum"]]
            return "one of " + " | ".join(vals[:30]) + (f" | … ({len(vals)} values)" if len(vals) > 30 else "")
        t = node.get("type")
        kind = self.s.kind(node)
        if isinstance(t, list) and len([x for x in t if x != "null"]) > 1:
            return " or ".join(x for x in t if x != "null")
        if kind == "string":
            hi = node.get("maxLength")
            return "string" + (f" (len {node.get('minLength', 0)}..{hi})" if hi is not None else "")
        if kind in ("integer", "number"):
            lo, hi = node.get("minimum"), node.get("maximum")
            return kind + (f" {'' if lo is None else lo}..{'' if hi is None else hi}" if (lo, hi) != (None, None) else "")
        if kind == "array":
            item, _ = self.s.deref(node.get("items") or {})
            return "list of " + (self.signature(item) if item.get("enum") else self.s.kind(item))
        if kind == "object" and not node.get("properties"):
            return "object (free-form)"
        return kind

    def note(self, sub: dict[str, Any], path: Path_, required: bool, within: str | None = None) -> str:
        """`within`: the optional property this one is required in, if any:
        `[required if Policies is set]`, not a bare `[required]` that reads
        as if the form could not be sent without it."""
        node, _ = self.s.deref(sub)
        word = f"required if {within} is set" if within else "required"
        marks = ([word] if required else []) + self.s.marks(path)
        parts = ["".join(f"[{m}] " for m in marks) + self.signature(node)]
        if "default" in node and not isinstance(node["default"], (dict, list)):
            parts.append(f"default {json.dumps(node['default'])}")
        text = sub.get("description") or node.get("description")
        if text:
            parts.append(_sentence(text))
        return " · ".join(parts)

    def shape(self, sub: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        """A property's node, its $ref followed (and the ref): when the node
        is only a choice of forms (oneOf / anyOf), the first form."""
        node, ref = self.s.deref(sub)
        alts = node.get("oneOf") or node.get("anyOf")
        if alts and "type" not in node and not node.get("properties"):
            first, _ = self.s.deref(alts[0])
            node = {**node, **first}
        return node, ref

    def blank(self, sub: dict[str, Any]) -> str:
        """The single placeholder a property's whole value is written as."""
        node, _ = self.shape(sub)
        if node.get("enum"):
            return "<choose one>"
        kind = self.s.kind(node)
        return {"array": "<list>", "object": "<object>", "any": "<value>"}.get(kind, f"<{kind}>")

    def sample(self, sub: dict[str, Any], path: Path_, depth: int, stack: tuple[str, ...],
               required: bool = False) -> tuple[str | None, list[str]]:
        """What to write where one property's value goes, as (what goes on
        the key's line, the lines below it): a placeholder that says the
        type, or for an object or a list the lines of what is inside.
        `depth`: how many more levels of optional properties to spell out.
        `required`: the property must be set whatever else is (it and
        everything above it is required), so a value the schema fixes or
        defaults is written as it is. Anything else always gets a
        placeholder: left alone it is not set, and neither is the optional
        object it sits in."""
        node, ref = self.shape(sub)
        if ref is not None:
            if ref in stack or len(stack) > 8:  # a type that contains itself
                return quote("<object>"), []
            stack = stack + (ref,)
        if required:
            for key in ("const", "default"):
                if key in node and not isinstance(node[key], (dict, list)):
                    return _scalar(node[key]), []
        if node.get("enum"):
            return quote("<choose one>"), []
        kind = self.s.kind(node)
        if kind == "object":
            block = self.object(node, path, depth, stack, required) if node.get("properties") else []
            if any(not line.lstrip().startswith("#") for line in block):
                return None, block
            return quote("<object>"), []   # free-form, or too deep to spell out: the note names its keys
        if kind == "array":
            inline, block = self.sample(node.get("items") or {}, path, depth, stack, required)
            return None, ([f"- {inline}"] if inline is not None else _dash(block))
        return quote(f"<{kind if kind != 'any' else 'value'}>"), []

    def object(self, node: dict[str, Any], path: Path_, depth: int, stack: tuple[str, ...],
               must: bool = False) -> list[str]:
        """The lines of an object's properties, each one to fill in: the
        required ones first, the optional ones while `depth` lasts, the rest
        only named. `must`: the object itself has to be set."""
        required = set(node.get("required") or [])
        lines: list[str] = []
        named: list[str] = []
        props = node.get("properties") or {}
        for name in sorted(props, key=lambda n: n not in required):  # required first, schema order within
            p = path + (name,)
            if covered(self.s.read_only, p):
                continue
            if name in required:
                lines += self.prop(name, props[name], p, True, depth, stack, must=must)
            elif depth > 0:
                lines += self.prop(name, props[name], p, False, depth - 1, stack, must=False)
            else:
                named.append(name)
        if named and lines:
            lines.append("## also settable here: " + ", ".join(named))
        return lines

    def keys(self, sub: dict[str, Any], path: Path_) -> list[str]:
        """The settable property names of an object (or of a list's items)."""
        node, _ = self.s.deref(sub)
        while self.s.kind(node) == "array":
            node, _ = self.s.deref(node.get("items") or {})
        return [k for k in node.get("properties") or {} if not covered(self.s.read_only, path + (k,))]

    def prop(self, name: str, sub: dict[str, Any], path: Path_, required: bool, depth: int,
             stack: tuple[str, ...] = (), must: bool | None = None) -> list[str]:
        """One property's lines, to fill in. `required`: it is required where
        it sits (its note says so). `must`: it has to be set whatever else is
        (default: `required`; False inside an optional object)."""
        must = required if must is None else must
        within = path[-2] if required and not must and len(path) > 1 else None
        note = self.note(sub, path, required, within)
        inline, block = self.sample(sub, path, depth, stack, must)
        if quote("<object>") in (inline, *(line[2:] for line in block if line.startswith("- "))):
            note += self.inside(name, sub, path)
        return _lines(name, inline, block, note)

    def line(self, name: str, sub: dict[str, Any], path: Path_) -> list[str]:
        """One optional property as a single line to fill in, nothing below
        it spelled out: `VpcConfig: "<object>"`, `Tags: "<list>"`, the note
        naming what goes inside."""
        blank = self.blank(sub)
        note = self.note(sub, path, False)
        if blank == "<object>":
            note += self.inside(name, sub, path)
        elif blank == "<list>":
            item, _ = self.shape(self.shape(sub)[0].get("items") or {})
            if self.s.kind(item) == "object":
                note += self.inside(name, sub, path)
        return _lines(name, quote(blank), [], note)

    def copied(self, value: Any, path: Path_) -> tuple[str | None, list[str]]:
        """A copied value as `_inside` writes it, plus a line to fill in for
        each write-only setting that belongs inside one of its objects
        (LoginProfile's Password): no read returns those, so the copy has
        the object without them. A required one left alone leaves its
        object out of the copy (`unfinished`)."""
        if isinstance(value, list) and value:
            lines: list[str] = []
            for item in value:
                inline, block = self.copied(item, path)
                lines += [f"- {inline}"] if inline is not None else _dash(block)
            return None, lines
        if not (isinstance(value, dict) and value):
            return _inside(value)
        lines = [line for k, v in value.items() for line in _lines(k, *self.copied(v, path + (k,)), None)]
        node = self.s.node_at(path) if path else None
        while node and self.s.kind(node) == "array":
            node, _ = self.s.deref(node.get("items") or {})
        required = set((node or {}).get("required") or [])
        for k, sub in ((node or {}).get("properties") or {}).items():
            if k not in value and covered(self.s.write_only, path + (k,)):
                lines += self.prop(k, sub, path + (k,), k in required, 0)
        return None, lines

    def inside(self, name: str, sub: dict[str, Any], path: Path_) -> str:
        """For an object not spelled out (or a list of them): what goes in it."""
        keys = self.keys(sub, path)
        if keys:
            return " · keys: " + ", ".join(keys[:8]) + (" …" if len(keys) > 8 else "")
        # free-form: the schema names no key, its description often does (`deadLetterTargetArn`)
        node, _ = self.s.deref(sub)
        text = str(sub.get("description") or node.get("description") or "")
        named = [w for w in dict.fromkeys(re.findall(r"`+([A-Za-z][A-Za-z0-9_.]*)`+", text)) if w != name]
        return " · keys in its description: " + ", ".join(named[:6]) if named else ""


FORM = '# a value left as "<...>" is not set'


def create_template(schema: Schema, *, where: str, region: str, name: str | None = None, depth: int = 2) -> str:
    """Every settable property of the type. `name`: the new resource's name,
    filled into the type's name property when the schema shows which it is."""
    r = Renderer(schema)
    settable = [n for n in schema.properties if schema.settable(n)]
    required = [n for n in settable if n in schema.required]
    optional = [n for n in settable if n not in schema.required]
    name_prop = schema.name_property() if name is not None else None
    out = [f"# type: {schema.type_name}", "# action: create", f"# in: {where} ({region})", FORM]
    alts = schema.alternatives()
    if alts:
        out.append("# also required: " + "; ".join(alts))
    read_only = [n for n in schema.properties if not schema.settable(n)]
    if read_only:
        out.append("# read-only: " + ", ".join(read_only))
    out.append("")
    if name_prop:
        out += emit(name_prop, name, r.note(schema.properties[name_prop], (name_prop,), name_prop in required))
    required = [n for n in required if n != name_prop]
    optional = [n for n in optional if n != name_prop]
    if required:
        out.append("# --- required ---")
        for n in required:
            out += r.prop(n, schema.properties[n], (n,), True, depth)
    if optional:
        out.append("# --- optional ---")
        for n in optional:
            out += r.prop(n, schema.properties[n], (n,), False, depth - 1)
    return "\n".join(out) + "\n"


def ordered(schema: Schema, value: Any, path: Path_ = ()) -> Any:
    """`value` with the keys of each object in the order the schema lists
    its properties (a tag reads Key then Value, however AWS returned it);
    keys the schema does not name keep their place after them."""
    if isinstance(value, list):
        return [ordered(schema, v, path) for v in value]
    if not isinstance(value, dict):
        return value
    node = schema.node_at(path) if path else {"properties": schema.properties}
    while node and schema.kind(node) == "array":   # a list's items are what has the properties
        node, _ = schema.deref(node.get("items") or {})
    rank = {name: i for i, name in enumerate((node or {}).get("properties") or {})}
    keys = sorted(value, key=lambda k: rank.get(k, len(rank))) if path else list(value)
    return {k: ordered(schema, value[k], path + (k,)) for k in keys}


def _current_body(schema: Schema, r: Renderer, base: dict[str, Any], replaced: dict[str, Any] | None = None,
                  copy: bool = False) -> list[str]:
    """The body of an update or copy template: what is set, then what could
    be. A copy is a create, so it may still set a create-only property and
    must supply a required one no read returned; an update can do neither."""
    replaced = replaced or {}
    base = ordered(schema, base)
    order = [n for n in schema.properties if n in base] + [n for n in base if n not in schema.properties]
    out: list[str] = []
    for n in order:
        sub = schema.properties.get(n)
        if sub is None:
            note = "not in the schema"
        else:
            inner = ["/".join(p[1:]) for p in below(schema.create_only, (n,))]
            some = ["/".join(p[1:]) for p in below(schema.conditional_create_only, (n,))]
            note = " · ".join(x for x in (f"was {json.dumps(base[n])}" if n in replaced else "",
                                          r.note(sub, (n,), False),
                                          f"create-only inside: {', '.join(inner)}" if inner else "",
                                          f"create-only for some values inside: {', '.join(some)}" if some else "")
                              if x)
        value = replaced.get(n, base[n])
        out += _lines(n, *r.copied(value, (n,)), note) if copy else emit(n, value, note)
    missing = [n for n in schema.properties if n not in base and schema.settable(n)]
    must = [n for n in missing if n in schema.required] if copy else []
    if must:  # required but unreadable: write-only (a Lambda function's Code)
        out.append("# --- required, write-only ---")
        for n in must:
            out += r.prop(n, schema.properties[n], (n,), True, 1)
    # A copy is a create, so anything settable; an update only what changes in place, one line each.
    rest = [n for n in missing if n not in must and (copy or schema.mutability((n,)) == "mutable")]
    if rest:
        out.append("# --- not set ---")
        for n in rest:
            out += r.prop(n, schema.properties[n], (n,), False, 0) if copy else r.line(n, schema.properties[n], (n,))
    return out


def update_template(schema: Schema, current: dict[str, Any], *, where: str, region: str, identifier: str,
                    live: tuple[str, ...] = ()) -> str:
    """What an update can change: the resource's settings that change in
    place, as Cloud Control returns them, then the ones not set yet, one line
    each. What only a new resource can change (Schema.fixed) and what AWS
    sets are shown below them, commented out, for reference. `live`: fixed
    settings to write as lines all the same, because the file is to change
    them (undo puts back a value that is fixed only for some values)."""
    r = Renderer(schema)
    base = strip(schema.read_only, current)
    out = [f"# type: {schema.type_name}", "# action: update", f"# resource: {where} ({region})",
           f"# identifier: {identifier}", FORM + "; a line deleted is removed"]
    if not schema.updatable:
        out.append("# handlers: " + ", ".join(schema.handlers) + " (no update)")
    out.append("")
    out += _current_body(schema, r, {k: v for k, v in base.items() if not schema.fixed(k) or k in live})
    # A conditional setting the resource does not have is named, not offered: it may change in place.
    unset = [n for n in schema.properties if n not in base and schema.mutability((n,)) == "conditional"]
    fixed = {k: v for k, v in base.items() if k not in live}
    blocks = [("# --- create-only ---",
               {k: v for k, v in fixed.items() if schema.mutability((k,)) == "create-only"}, []),
              ("# --- create-only for some values ---",
               {k: v for k, v in fixed.items() if schema.mutability((k,)) == "conditional"}, unset),
              ("# --- read-only ---", {k: v for k, v in current.items() if not schema.settable(k)}, [])]
    for title, shown, named in blocks:
        if shown or named:
            out.append(title)
            for n, v in ordered(schema, shown).items():
                out += _commented(emit(n, v))
            if named:
                out.append("## not set: " + ", ".join(named))
    return "\n".join(out) + "\n"


def copy_template(schema: Schema, current: dict[str, Any], *, source: str, region: str, identifier: str,
                  name: str | None = None) -> str:
    """A create template that starts from another resource's properties:
    what AWS assigned is dropped, what identifies the source must change
    (`name` fills the name property), and write-only properties, which no
    read returns, are listed to supply again."""
    r = Renderer(schema)
    base = strip(schema.read_only, current)
    # A setting the source reads back empty ({}, [], "") is one it does not have. A create that
    # names it can fail where leaving it out does not (SNS: "Unknown attribute ArchivePolicy").
    base = {k: v for k, v in base.items() if v not in ({}, [], "", None)}
    name_prop = schema.name_property()
    replaced = {}
    for n in schema.identity_properties():
        if n in base:
            replaced[n] = name if (name is not None and n == name_prop) else f"<CHANGE: was {base[n]}>"
    if name is not None and name_prop and name_prop not in base:
        base = {name_prop: name, **base}
    out = [f"# type: {schema.type_name}", "# action: create", f"# copy-of: {source} ({region})",
           f"# source-identifier: {identifier}", FORM + '; replace "<CHANGE: ...>"']
    lost = ["/".join(p) for p in schema.write_only]
    if lost:
        out.append("# write-only, not copied: " + ", ".join(lost))
    out.append("")
    out += _current_body(schema, r, base, replaced, copy=True)
    return "\n".join(out) + "\n"


def recreate_template(schema: Schema, settings: dict[str, Any], *, where: str, region: str) -> str:
    """A create file already filled in: the settings a deleted resource had,
    to make it again (undo). Nothing in it is a placeholder to replace
    except a required setting the journal does not hold."""
    out = [f"# type: {schema.type_name}", "# action: create", f"# in: {where} ({region})", FORM, ""]
    out += _current_body(schema, Renderer(schema), settings, copy=True)
    return "\n".join(out) + "\n"


def headed(text: str, *lines: str) -> str:
    """A template with more header lines, after the two every one opens with (type, action)."""
    rows = text.split("\n")
    return "\n".join(rows[:2] + list(lines) + rows[2:])


def delete_template(schema: Schema, current: dict[str, Any], *, where: str, region: str, identifier: str,
                    number: int | None = None) -> str:
    """Nothing to set: the file shows what a push will delete."""
    how = f"drop {number}" if number is not None else "drop the action"
    out = [f"# type: {schema.type_name}", "# action: delete", f"# resource: {where} ({region})",
           f"# identifier: {identifier}",
           f"# push deletes it; {how} keeps it", "# current settings:"]
    out += ["#   " + line for k, v in ordered(schema, current).items() for line in emit(k, v)]
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------
# Reading an edited update template
# --------------------------------------------------------------------------
def _same(a: Any, b: Any) -> bool:
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def _pointer(path: Path_) -> str:
    return "".join("/" + s.replace("~", "~0").replace("/", "~1") for s in path)


def diff(old: Any, new: Any, path: Path_ = ()) -> list[dict[str, Any]]:
    """RFC 6902 operations turning `old` into `new`: objects are compared
    key by key, anything else (a list included) is replaced whole."""
    if isinstance(old, dict) and isinstance(new, dict):
        ops = [{"op": "remove", "path": _pointer(path + (k,))} for k in old if k not in new]
        for k, v in new.items():
            if k not in old:
                ops.append({"op": "add", "path": _pointer(path + (k,)), "value": v})
            else:
                ops += diff(old[k], v, path + (k,))
        return ops
    return [] if _same(old, new) else [{"op": "replace", "path": _pointer(path), "value": new}]


@dataclass
class Change:
    op: dict[str, Any]
    path: Path_
    old: Any
    verdict: str   # "in place" | "re-create" | "maybe re-create" | "refused"
    why: str

    def to_json(self) -> dict[str, Any]:
        return {"op": self.op, "was": self.old, "verdict": self.verdict, "why": self.why}


def plan_update(schema: Schema, current: dict[str, Any], edited: dict[str, Any]) -> list[Change]:
    """Each difference between the resource and the edited template, and
    whether Cloud Control can make it in place. A property only a new
    resource can change (Schema.fixed) is not in an update file: one the
    file leaves out keeps its value."""
    base = schema.canonical(strip(schema.read_only, current))
    edited = {**{k: v for k, v in base.items() if schema.fixed(k) and k not in edited}, **edited}
    changes = []
    for op in diff(base, schema.canonical(edited)):
        path = unpointer(op["path"])
        old = (collect(base, path) or [None])[0]
        new = op.get("value")

        def moved(pointers: list[Path_]) -> list[str]:
            return ["/".join(q) for q in below(pointers, path)  # noqa: B023 - called in this iteration only
                    if not _same(collect(old, q[len(path):]), collect(new, q[len(path):]))]  # noqa: B023

        if covered(schema.read_only, path):
            verdict, why = "refused", "read-only: AWS sets it"
        elif not schema.updatable:
            verdict, why = "re-create", "the type has no update handler"
        elif covered(schema.create_only, path):
            verdict, why = "re-create", "create-only"
        elif fixed := moved(schema.create_only):
            verdict, why = "re-create", "create-only: " + ", ".join(fixed)
        elif covered(schema.conditional_create_only, path) or moved(schema.conditional_create_only):
            verdict, why = "maybe re-create", "create-only for some values (the schema does not say which)"
        else:
            verdict, why = "in place", ""
        changes.append(Change(op, path, old, verdict, why))
    return changes


def patch(changes: list[Change], current: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """The patch document. With `current`, each replace or remove of a plain
    value is preceded by a `test` of the value the edit was made against, so
    the update fails, changing nothing, if it has changed since. Lists and
    objects are not tested: a `test` compares them exactly, and AWS does not
    return an unordered list in the same order twice."""
    out = []
    for c in changes:
        if current is not None and c.op["op"] in ("replace", "remove"):
            was = collect(current, c.path)
            if was and not isinstance(was[0], (dict, list)):
                out.append({"op": "test", "path": c.op["path"], "value": was[0]})
        out.append(c.op)
    return out
