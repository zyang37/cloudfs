"""The write engine: plan an action, check it, send it, and say how it went.

    plan_*     a path's target -> an Action in the store, with its editable file. Reads only.
               A create or an update starts as a `draft`: planning writes the template and
               does not judge it. A delete has nothing to set and is checked at once.
    check      the file as it is now -> `draft` or `valid`. Sends nothing.
    refresh    check every file that changed; ask Cloud Control once about each accepted request.
    push       send the valid actions in order: token saved, call, wait, read back.
               `retry`: the named failed actions are checked again first, so each is sent
               again as a new request (a new client token), as `edit N` would make it.

Nothing here decides whether a write may be sent: every request goes through
`ctx.call`, and the guard passes the three Cloud Control writes only from the
write scope the shell opens for `push` (guard.py). The plan functions, check
and refresh run as ordinary commands and could not send one by mistake.

States (store.Action.state):

    draft      the file does not pass the checks yet
    valid      passes every check made offline; push will send it
    rejected   Cloud Control refused the call; no request exists
    accepted   Cloud Control took the request; the request token is saved
    succeeded  the request ended SUCCESS and the resource was read back
    failed     accepted, then ended FAILED

Three rules keep a write from being made twice or by mistake:

- **The record on disk is the truth.** Several processes may work on one plan
  (each `exec` is one). Whatever changes a record first reads it again under
  the store's lock, and leaves alone an action another process has sent.
- **A client token outlives everything but a known end.** It is saved before
  the call and dropped only once Cloud Control said no (`rejected`) or the
  request ended (`failed`). A send that got no answer keeps it, edited file
  or not: sending the token again is the same request, and if Cloud Control
  answers that it already has that token with other arguments, the earlier
  request is the one that exists, and it is followed.
- **What will be changed is read again just before it is.** An update or a
  delete whose resource no longer matches the reading the file was written
  from is stale and is not sent.

Undo adds no second engine. `undo N` (undo.py) plans ordinary actions through
the plan functions here, each marked with the operations it reverses
(`Action.undoes`) and the actions of its plan it comes after (`Action.needs`),
and everything above applies to them as to any action. Three things are
theirs alone, and all three are decided again whenever the action is checked
or sent, from the journal as it is then (`history`):

- **Ids are bound late.** Its file names resources by the ids the journal
  recorded. An id of a resource that was deleted and made again since is
  replaced by the id it has now (`_bound`), so a file written before the new
  id existed is still sent right.
- **Order is kept.** It is not sent before the actions it needs have
  succeeded (`_held`), whichever numbers `push` was given.
- **A recreate is stale once the resource exists again** (`_stale_create`).
"""

from __future__ import annotations

import datetime
import time
import uuid
from collections.abc import Callable
from typing import Any

from ..guard import GuardError
from ..model import NodeError, NotFound
from . import cloudcontrol as cc, template as tpl
from .history import History
from .schema import NoSchema, Path_, Schema, collect, covered, load, strip, unpointer
from .store import BASE, PLANNED, REQUEST, RESULT, Action, Store, now_iso, text_hash
from .target import Refused, Target

MASK = "<write-only, not shown>"
FILE = "(file)"
ADOPTED = ("an earlier send of this action had been accepted, and that is what ran: what the file says now was "
           "not sent")
# What `push --retry N` says about an action that has not failed: where it goes instead.
RETRY_HINT = {
    "rejected": " (Cloud Control refused it: fix the file and push {n}, or edit {n} to send it as it is)",
    "draft": " (status {n} says what is wrong)",
    "valid": " (push {n} sends it)",
    "accepted": " (its request is still running: push {n} waits for it)",
    "succeeded": " (it is done)",
}
RECREATE = ("Cloud Control only updates in place. To change it, cp this resource to a new one with the value you "
            "want, then rm this one (what it holds does not move)")

Report = Callable[[Action, str], None]
Progress = Callable[[Action, dict[str, Any], float], None]


def finding(level: str, at: str, message: str, source: str = "cloudfs", line: int | None = None) -> dict[str, Any]:
    out = {"level": level, "source": source, "at": at, "message": message}
    if line is not None:
        out["line"] = line
    return out


def mask(schema: Schema, value: Any, at: Path_ = ()) -> Any:
    """`value`, which sits at property path `at` of a resource of this type,
    with every write-only value in it replaced: what is kept on disk and
    shown. A value at or below a write-only property goes whole; an object or
    a list above one is walked, so a password three levels down goes too."""
    if covered(schema.write_only, at):
        return MASK
    if isinstance(value, list):
        return [mask(schema, v, at) for v in value]
    if isinstance(value, dict):
        return {k: mask(schema, v, at + (k,)) for k, v in value.items()}
    return value


def _path(pointer: str) -> Path_:
    """A patch path as a property path: array positions dropped, as the schema's lists have none."""
    return tuple(s for s in unpointer(pointer) if not (s.isdigit() or s == "-"))


class _NotSent(Exception):
    """`_send` did not send the action. `ok`: that is no failure (another
    push has it); else `message` says why not."""

    def __init__(self, action: Action, ok: bool, message: str):
        super().__init__(message)
        self.action, self.ok, self.message = action, ok, message


class Engine:
    def __init__(self, ctx, store: Store, *, poll: float = cc.POLL_MIN):
        self.ctx = ctx
        self.store = store
        self.poll = poll   # seconds between status requests when Cloud Control names none (tests: 0)
        self._schemas: dict[tuple[str, str], Schema] = {}
        self._checks = {"create": self._check_create, "update": self._check_update, "delete": self._check_delete}
        # A create reads nothing first; one that undoes a delete asks the journal instead.
        self._stale = {"update": self._stale_update, "delete": self._stale_delete, "create": self._stale_create}
        self._done = {"create": self._done_create, "update": self._done_update, "delete": self._done_delete}
        self._failed = {"create": self._failed_create, "update": self._failed_update}

    # --- schemas ----------------------------------------------------------
    def schema(self, region: str, type_name: str) -> Schema:
        """The type's schema in `region` (schema.load), once per session."""
        key = (region, type_name)
        if key not in self._schemas:
            self._schemas[key] = load(self.ctx, region, type_name)
        return self._schemas[key]

    def _schema_of(self, a: Action) -> Schema | None:
        """The action's schema, or None where a note can do without it."""
        try:
            return self.schema(a.region, a.type_name)
        except (NodeError, GuardError):
            return None

    def writable(self, t: Target, op: str) -> Schema:
        """The schema of `t`'s type, or Refused when Cloud Control cannot do
        `op` on it: not a CloudFormation type, not offered in the region, or
        no handler for the operation."""
        try:
            s = self.schema(t.region, t.type_name)
        except NoSchema as exc:
            raise Refused(f"{t.path}: {exc}, so write mode cannot change it") from exc
        if not s.has(op):
            way = " (to change one, cp it to a new resource and rm this one)" if op == "update" else ""
            raise Refused(f"{t.path}: {t.type_name} has no {op} handler in Cloud Control{way}")
        return s

    # --- planning ---------------------------------------------------------
    def _action(self, verb: str, op: str, t: Target, schema: Schema, **more: Any) -> Action:
        return Action(id=0, verb=verb, op=op, state="draft", account=self.ctx.account(),
                      profile=getattr(self.ctx.aws, "profile", None), path=t.path, region=t.region, scope=t.scope,
                      service=t.service, category=t.category, type_name=t.type_name,
                      schema={"source": schema.source, "hash": schema.hash}, **more)

    def _read(self, t: Target, identifier: str) -> dict[str, Any]:
        """The resource as Cloud Control reads it now (GetResource)."""
        try:
            return self.ctx.cc.get(t.region, t.type_name, identifier)
        except NotFound as exc:
            raise NotFound(f"no such resource: {t.path}") from exc

    def _add(self, action: Action, text: Callable[[Action], str] | str, sides: dict[str, Any] | None = None
             ) -> Action:
        """Store a planned action with its file (`text`, or what gives it once
        the action has its number); one that undoes something says so in the
        file's header."""
        def render(a: Action) -> str:
            body = text(a) if callable(text) else text
            return tpl.headed(body, "# undoes: " + ", ".join(f"action {n}" for n in a.undoes)) if a.undoes else body

        return self.store.add(action, render, sides)

    def plan_new(self, t: Target, *, settings: dict[str, Any] | None = None, **link: Any) -> Action:
        """Plan a create in `t`'s type directory: a form of everything the
        type lets a create set. When `t` is a resource path, its last segment
        is the new resource's name. No request beyond the schema. `settings`:
        the form already filled in with these (undo: what a deleted resource
        had). `link`: `undoes` and `needs`, for an action undo plans."""
        schema = self.writable(t, "create")
        name = t.name if t.kind == "resource" else None
        if name is not None and schema.name_property() is None:
            tag = " and set a Name tag in the file" if "Tags" in schema.properties else ""
            raise Refused(f"{t.path}: AWS assigns the id of a new {t.type_name}, and the type has no name to set "
                          f"from a path: use `new {t.type_dir()}`{tag}")
        if settings is None:
            text = tpl.create_template(schema, where=t.type_dir(), region=t.place(), name=name)
        else:
            text = tpl.recreate_template(schema, settings, where=t.type_dir(), region=t.place())
        return self._add(self._action("new", "create", t, schema, name=name, **link), text)

    def _from_resource(self, verb: str, op: str, t: Target, current: dict[str, Any] | None = None, **link: Any
                       ) -> tuple[Action, Schema, dict[str, Any]]:
        """An action on an existing resource, with its schema and the
        resource as read now: the reading the action's file is written from.
        `current`: that reading, when the caller has just made it."""
        schema = self.writable(t, {"cp": "create"}.get(verb, op))
        identifier = t.identifier(self.ctx)
        if current is None:
            current = self._read(t, identifier)
        return (self._action(verb, op, t, schema, identifier=identifier, base_hash=tpl.base_hash(schema, current),
                             **link), schema, current)

    def plan_update(self, t: Target, *, current: dict[str, Any] | None = None, to: dict[str, Any] | None = None,
                    **link: Any) -> Action:
        """Plan an update of the resource `t`: its current settings, read
        through Cloud Control and kept as the action's base, become the file
        to edit: what can change in place (template.update_template). `to`:
        the settings the file starts from instead (undo: the current ones
        with earlier values put back), so the file already says the change."""
        action, schema, current = self._from_resource("update", "update", t, current, **link)
        # A fixed setting is not a line of an update file, and one left out keeps its value: one
        # that `to` changes has to be written, or the file would not say the change.
        live = tuple(k for k in (to or {}) if schema.fixed(k) and not tpl._same(to[k], current.get(k)))
        text = tpl.update_template(schema, current if to is None else to, where=t.path, region=t.place(),
                                   identifier=action.identifier, live=live)
        return self._add(action, text, {BASE: current})

    def plan_copy(self, t: Target) -> Action:
        """Plan a create that starts from the resource `t`: its settings
        without what AWS assigned, the identifying ones left as placeholders
        to change. The copy is created beside the source."""
        action, schema, current = self._from_resource("cp", "create", t)
        text = tpl.copy_template(schema, current, source=t.path, region=t.place(), identifier=action.identifier)
        return self._add(action, text, {BASE: current})

    def plan_remove(self, t: Target, *, current: dict[str, Any] | None = None, **link: Any) -> Action:
        """Plan a delete of the resource `t`. Reads it once, to prove it
        exists and to show it; the action is `valid` at once."""
        action, schema, current = self._from_resource("rm", "delete", t, current, **link)
        shown = mask(schema, current)
        self._add(action, lambda a: tpl.delete_template(schema, shown, where=t.path, region=t.place(),
                                                        identifier=a.identifier, number=a.id), {BASE: shown})
        return self.check(action)

    # --- what the file says -----------------------------------------------
    def _base(self, action: Action) -> dict[str, Any] | None:
        """The resource as read when the action was planned (update, cp, rm)."""
        return self.store.get_side(action.id, BASE)

    # --- the journal, for the actions undo plans ----------------------------
    def history(self, account: str | None = None) -> History:
        """The journal as it is on disk now, read as completed operations
        (history.py): what undo plans from, and what an action it planned is
        checked against. Built afresh each time: another process may have
        pushed since. `account`: whose operations (this session's unless given)."""
        return History(self.store, account or self.ctx.account(), self._schema_of, self.desired)

    def _bound(self, action: Action, desired: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """An undo action's settings as they are sent: an id the journal
        recorded, of a resource deleted and made again since, replaced by
        the id that resource has now (Identities.resolve). And what to say
        about an id that cannot be replaced yet: nothing wrong when an
        action this one comes after will make the resource (its id is known
        once that succeeded, and this is decided again at the send); an
        error when nothing will. Any other action's settings are its own."""
        if not action.undoes:
            return desired, []
        history, schema = self.history(action.account), self._schema_of(action)
        ids = history.identities
        out, pending = ids.resolve(desired, schema.tag_path() if schema is not None else None, ids.of(action))
        found = []
        for ref in pending:
            maker, at = history.making(ref.resource), "/".join(ref.path)
            if maker is not None and maker.id in action.needs:
                found.append(finding("note", at, f"{ref.value} is made again by action {maker.id}: the id it gets "
                                                 "is filled in when this is sent"))
            elif ref.resource.current is None:
                found.append(finding("error", at, f"{ref.value} no longer exists (action {ref.life.ended_by} "
                                                  f"deleted it): undo {ref.life.ended_by} first"))
            else:
                found.append(finding("error", at, f"{ref.value} was made again as {ref.resource.current.identifier}, "
                                                  "and what stands for this value there was never read: set it "
                                                  "in the file"))
        return out, found

    def _held(self, a: Action) -> str | None:
        """Why an action of an undo plan cannot be sent yet: one it comes
        after (`needs`) has not succeeded. A delete sent before what refers
        to the resource is gone, or a create before what it refers to
        exists, is at best refused."""
        for n in a.needs:
            other = self.store.get(n)
            if other is None:
                return f"action {n}, which it comes after, was dropped: drop {a.id} and plan the undo again"
            if other.state != "succeeded":
                return f"action {n} has to succeed first (it is {other.state})"
        return None

    def _written(self, action: Action) -> tuple[dict[str, Any] | None, list[dict[str, Any]], str | None]:
        """The action's file as it parses, what is wrong with it as a file,
        and its hash (None: there is no file to have one)."""
        text = self.store.read_file(action)
        if text is None:
            return None, [finding("error", FILE, f"{action.file} is gone: put it back, or drop {action.id}")], None
        try:
            return tpl.parse(text), [], text_hash(text)
        except tpl.TemplateError as exc:
            return None, [finding("error", FILE, exc.message, line=exc.line)], text_hash(text)

    def _fill(self, action: Action, raw: dict[str, Any], schema: Schema | None
              ) -> tuple[dict[str, Any], list[tuple[Path_, str]], list[tuple[Path_, str]]]:
        """What the file sets, the placeholders it left alone (template.fill),
        and for a copy the objects left out because a required setting in
        them was not filled in (template.unfinished; needs the schema)."""
        base = self._base(action) if action.verb in ("update", "cp") else None
        desired, unset = tpl.fill(raw, base)
        if action.verb != "cp" or schema is None:
            return desired, unset, []
        desired, dropped = tpl.unfinished(schema, desired, unset, base or {})
        return desired, unset, dropped

    def desired(self, action: Action) -> dict[str, Any] | None:
        """The properties the action's file sets; None when it does not parse."""
        raw, _, _ = self._written(action)
        if raw is None:
            return None
        filled = self._fill(action, raw, self._schema_of(action) if action.verb == "cp" else None)[0]
        return self._bound(action, filled)[0]

    def settings(self, action: Action, desired: dict[str, Any], schema: Schema) -> dict[str, Any]:
        """A create's desired state: what the file sets, with the name the
        path gave filled in when the file leaves it out."""
        prop = schema.name_property() if action.name is not None else None
        return {prop: action.name, **desired} if prop and prop not in desired else desired

    def patch(self, action: Action, desired: dict[str, Any], schema: Schema) -> list[dict[str, Any]]:
        """An update's JSON Patch: the differences between the base reading
        and the file, each replace or remove of a plain value guarded by a
        `test` of the value the edit was made against."""
        base = self._base(action) or {}
        return tpl.patch(tpl.plan_update(schema, base, desired), base)

    def request(self, action: Action, desired: dict[str, Any], schema: Schema,
                token: str = "00000000-0000-0000-0000-000000000000") -> dict[str, Any]:
        """The exact Cloud Control arguments the action is sent with (the
        default token stands in where only the shape is checked)."""
        if action.op == "delete":
            return cc.delete_args(action.type_name, action.identifier or "", token)
        if action.op == "create":
            return cc.create_args(action.type_name, self.settings(action, desired, schema), token)
        return cc.update_args(action.type_name, action.identifier or "", self.patch(action, desired, schema), token)

    def shown_request(self, a: Action, desired: dict[str, Any], schema: Schema, token: str | None = None
                      ) -> dict[str, Any]:
        """The request as it is kept and shown: the operation and its
        arguments, the settings as data (not JSON text), write-only values masked."""
        out: dict[str, Any] = {"operation": f"cloudcontrol:{cc.OPERATIONS[a.op]}", "region": a.region,
                               "TypeName": a.type_name}
        if a.op == "create":
            out["DesiredState"] = mask(schema, self.settings(a, desired, schema))
        else:
            out["Identifier"] = a.identifier
        if a.op == "update":
            out["PatchDocument"] = [self._shown_op(schema, op) for op in self.patch(a, desired, schema)]
        if token:
            out["ClientToken"] = token
        return out

    @staticmethod
    def _shown_op(schema: Schema, op: dict[str, Any]) -> dict[str, Any]:
        """One patch operation with the write-only values in its value masked,
        wherever in the value they sit (an operation may replace a whole object)."""
        return {**op, "value": mask(schema, op["value"], _path(op["path"]))} if "value" in op else op

    def request_of(self, action: Action) -> dict[str, Any] | None:
        """The request an action was, or would be, sent with (write-only
        values masked); None while its file does not say."""
        sent = self.store.get_side(action.id, REQUEST)
        if sent is not None and action.state not in ("draft", "valid"):
            return sent
        desired, schema = self.desired(action), self._schema_of(action)
        if desired is None or schema is None:
            return None
        return self.shown_request(action, desired, schema)

    def result_of(self, action: Action) -> dict[str, Any] | None:
        """The resource as read back after the write, when it was."""
        return self.store.get_side(action.id, RESULT)

    # --- checking ---------------------------------------------------------
    def check(self, action: Action) -> Action:
        """Decide `draft` or `valid` from the file as it is now. Sends
        nothing (it may read the type's schema). A rejected or failed action
        that is checked again becomes a new attempt."""
        return self._check(action)[0]

    def _check(self, action: Action) -> tuple[Action, dict[str, Any] | None, Schema | None]:
        """`check`, returning also what it parsed, for the push that follows.

        Under the lock, and on the record as it is on disk now: the caller's
        copy may be older than a push in another process, and saving it back
        would turn an accepted action into a valid one that is sent again."""
        with self.store.lock():
            current = self.store.get(action.id)
            if current is None or current.state not in PLANNED:
                return current or action, None, None   # dropped, or sent meanwhile: not ours to judge
            action = current
            raw, findings, file_hash = self._written(action)
            schema = None
            if raw is not None:
                try:
                    schema = self.schema(action.region, action.type_name)
                except NodeError as exc:
                    # Not a verdict on the file: leave it unjudged (no hash), so the next check tries again.
                    findings.append(finding("error", "(schema)", f"the type's schema could not be read: {exc}"))
                    file_hash = None
            desired, unset, dropped = self._fill(action, raw, schema) if raw is not None else (None, [], [])
            if desired is not None:
                desired, unbound = self._bound(action, desired)
                findings += unbound
            missing: dict[Path_, list[str]] = {}
            for at, name in dropped:
                missing.setdefault(at, []).append(name)
            findings += [finding("warning", "/".join(at), f"left out of the copy: {', '.join(names)} not filled in "
                                                         f"(fill in to keep {at[-1]})") for at, names in missing.items()]
            if desired is not None and schema is not None:
                findings += self._judge(action, desired, unset, schema)
            if action.state in ("rejected", "failed"):
                action.client_token = None   # that request is over: another attempt is another request
            action.file_hash, action.findings = file_hash, findings
            self.store.save(action, "draft" if action.errors else "valid", errors=len(action.errors) or None)
            return action, desired, schema

    def _judge(self, action: Action, desired: dict[str, Any], unset: list[tuple[Path_, str]], schema: Schema
               ) -> list[dict[str, Any]]:
        """What is wrong with what the file sets."""
        base = self._base(action) or {}
        # A value left as its "<type>" placeholder is not set (fill), so only one that must be
        # replaced is still here: a copy's "<CHANGE: ...>", or something the user typed. One
        # that is the resource's own value is neither.
        out = [finding("error", "/".join(p), f"placeholder left: {v}") for p, v in tpl.placeholders(desired)
               if v not in collect(base, p)]
        out += [finding("error", "/".join(p), "nothing is set under it: give it a value, or delete the line")
                for p in tpl.empties(desired)]
        if action.op == "create":
            given = self.settings(action, desired, schema)
            out += [finding("error", name, 'required: replace its "<...>" with a value') for name in schema.required
                    if name not in given and any(p[:1] == (name,) for p, _ in unset)]
            # The same inside an object the file does set: LoginProfile without its Password.
            out += [finding("error", "/".join(p), 'required: replace its "<...>" with a value')
                    for p in dict.fromkeys(p for p, _ in unset) if _missing_inside(schema, desired, p)]
        out += self._checks[action.op](action, desired, schema)
        if not [f for f in out if f["level"] == "error"]:
            out += self._validated(action, desired, schema)
        return out

    def _validated(self, action: Action, desired: dict[str, Any], schema: Schema) -> list[dict[str, Any]]:
        """The exact call, checked offline (validate.py). For an update the
        patch is applied to the base reading and the result checked whole; a
        complaint the resource already earned before the edit is a warning,
        not a reason to hold the edit back."""
        from . import validate as val  # jsonschema and botocore's model: loaded when something is checked

        args = self.request(action, desired, schema)
        if action.op != "update":
            return val.findings(action.op, args, schema=schema)
        base = self._base(action)
        found = val.findings("update", args, current=base, schema=schema)
        whole = [f for f in found if f["level"] == "error" and f["at"].startswith("after the patch")]
        if whole:
            before = {(f["at"], f["message"])
                      for f in val.findings("update", {**args, "PatchDocument": "[]"}, current=base, schema=schema)}
            for f in whole:
                if (f["at"], f["message"]) in before:
                    f["level"] = "warning"
                    f["message"] += " (the resource is already so; not this edit's doing)"
        return found

    def _check_create(self, action: Action, desired: dict[str, Any], schema: Schema) -> list[dict[str, Any]]:
        out = []
        prop = schema.name_property()
        if action.name is not None and prop in desired and desired[prop] != action.name:
            out.append(finding("error", prop, f"the file says {desired[prop]!r} and the path it was planned at says "
                                              f"{action.name!r}: put it back, or drop this and plan `new` at the other path"))
        if action.verb == "cp" and prop in desired:
            source = (self._base(action) or {}).get(prop)
            if source is not None and desired[prop] == source:
                out.append(finding("error", prop, f"still the source's name ({source!r}): a copy needs its own"))
        if not self.settings(action, desired, schema):
            # No type lists every property a create needs (an instance's schema requires nothing),
            # and for some an empty create is not harmless: AWS would name a queue and create it.
            out.append(finding("error", FILE, 'nothing is set: replace the "<...>" of the settings the new '
                                              "resource needs"))
        return out

    def _check_update(self, action: Action, desired: dict[str, Any], schema: Schema) -> list[dict[str, Any]]:
        base = self._base(action)
        if base is None:
            return [finding("error", FILE, f"the reading this update was planned from is gone: plan it again "
                                           f"(update {action.path})")]
        changes = tpl.plan_update(schema, base, desired)
        action.changes = [{**c.to_json(), "op": self._shown_op(schema, c.op),
                           "was": mask(schema, c.old, _path(c.op["path"]))} for c in changes]
        if not changes:
            return [finding("error", FILE, "no change: the file says what the resource already is (edit a value, "
                                           f"or drop {action.id})")]
        out = []
        for c in changes:
            at = "/".join(c.path)
            if c.verdict == "re-create":
                out.append(finding("error", at, f"{c.why}: {RECREATE}", "type schema lists"))
            elif c.verdict == "refused":
                out.append(finding("error", at, "read-only: AWS sets it, a write cannot", "type schema lists"))
            elif c.verdict == "maybe re-create":
                out.append(finding("warning", at, f"{c.why}: Cloud Control decides when the update is sent",
                                   "type schema lists"))
        return out

    def _check_delete(self, action: Action, desired: dict[str, Any], schema: Schema) -> list[dict[str, Any]]:
        if desired:
            return [finding("error", FILE, "a delete sets nothing: remove " + ", ".join(desired)
                            + " (the file only shows what push will delete)")]
        return []

    # --- keeping the plan up to date ----------------------------------------
    def refresh(self, poll: bool = True, report: Report | None = None) -> list[Action]:
        """Bring every action up to date: check a planned one whose file
        changed since it was last checked; ask Cloud Control once about each
        accepted request (`poll`), and tell `report` the outcome of one that
        has ended since it was last asked about (a push that stopped waiting
        for it never said)."""
        out = []
        for a in self.store.actions():
            if a.state in PLANNED:
                text = self.store.read_file(a)
                if text is None or text_hash(text) != a.file_hash:
                    a = self.check(a)
            elif a.state == "accepted" and poll:
                a, event = self._asked(a)
                if event is not None:
                    a = self._finish(a, event)
                    ended = self._outcome(a, event)
                    if ended is not None and report is not None:
                        report(a, ended[1])
            out.append(a)
        return out

    def _asked(self, a: Action) -> tuple[Action, dict[str, Any] | None]:
        """Ask Cloud Control how an accepted request is doing: the action and
        its current event. No event: either it could not be asked just now,
        or not with these credentials (the action stays accepted), or Cloud
        Control does not know the
        request any more (it keeps a status seven days), and the action is
        then `failed` with that said, so that it can be looked at and dropped
        instead of staying accepted for ever."""
        lost = None
        if a.account != self.ctx.account():
            return a, None   # another account's request: these credentials cannot ask about it
        if not a.request_token:
            lost = "no request token was saved"
        else:
            try:
                event = cc.status(self.ctx, a.region, a.request_token)
            except GuardError:
                return a, None
            except NodeError as exc:
                if not (isinstance(exc, NotFound) or exc.code == "RequestTokenNotFoundException"):
                    return a, None   # not now: the next status asks again
                lost = "Cloud Control no longer knows this request (it keeps a request's status for seven days)"
            else:
                self._note(a, event)
                return a, event
        a.error_code, a.status_message = "Unknown", f"{lost}: read the resource to see what became of it"
        return self.store.save(a, "failed", "lost", code=a.error_code, message=a.status_message), None

    def drop(self, action: Action) -> None:
        """Take a planned action out of the plan. One that Cloud Control is
        working on cannot be taken back, and one that succeeded stays listed."""
        with self.store.lock():
            current = self.store.get(action.id)
            if current is None:
                return   # already dropped
            action = current   # another process may have sent it
            if action.state == "accepted":
                action, event = self._asked(action)
                if event is not None:
                    action = self._finish(action, event)
            if action.state == "accepted":
                raise Refused(f"{action.id}: Cloud Control is working on it; an accepted request cannot be taken back")
            if action.state == "succeeded":
                raise Refused(f"{action.id} has succeeded: there is nothing left to drop (it stays listed for the "
                              "session)")
            try:
                self.store.drop(action)
            except OSError as exc:
                raise Refused(f"could not drop action {action.id}: {exc}") from exc

    # --- push -------------------------------------------------------------
    def push(self, ids: list[int] | None = None, *, timeout: float = 300.0, wait: bool = True,
             keep_going: bool = False, retry: bool = False, report: Report | None = None,
             progress: Progress | None = None) -> list[dict[str, Any]]:
        """Send the valid actions (all, or `ids`) one at a time, in id order.
        Stops at the first that does not succeed unless `keep_going`. Returns
        one {"id", "verb", "path", "state", "ok", "message", "identifier",
        "result"} per action it looked at (`ok` None: not reached; `result`:
        the resource as read back after a write that succeeded), and tells
        `report` each outcome as it happens. `retry`: `ids` are failed actions
        to send again (`_retry`)."""
        if retry:
            self._retry(ids or [])
        account = self.ctx.account()
        actions = {a.id: a for a in self.refresh(poll=False)}
        results: list[dict[str, Any]] = []

        def row(a: Action | None, ok: bool | None, message: str, action_id: int | None = None) -> None:
            results.append({"id": a.id if a else action_id, "verb": a.verb if a else None,
                            "path": a.path if a else None, "state": a.state if a else None, "ok": ok,
                            "message": message, "identifier": a.identifier if a else None,
                            "result": self.result_of(a) if a and a.state == "succeeded" else None})
            if a is not None and ok is not None and report is not None:
                report(a, message)

        for i in ids or []:
            if i not in actions:
                row(None, False, f"no action {i}", i)
        chosen = [actions[i] for i in ids if i in actions] if ids else [a for a in actions.values()
                                                                        if a.state == "valid"]
        stopped = False
        for a in sorted(chosen, key=lambda a: a.id):
            if stopped:
                row(a, None, "not sent: push stopped before it")
                continue
            a, ok, message = self._push_one(a, account, timeout, wait, progress)
            row(a, ok, message)
            stopped = not ok and not keep_going
        return results

    def _retry(self, ids: list[int]) -> None:
        """`push --retry N...`: every named action must have failed, or
        nothing is retried. Each is checked again as its file is, which ends
        the failed request's client token (`_check`), so the push that follows
        sends it as a new request. The action keeps its number and its place
        in the order; the journal keeps what the earlier attempts ended with.
        A failed create may have left a resource behind (its note says so):
        sending it again is the caller's choice."""
        if not ids:
            raise Refused("--retry takes the numbers of failed actions (status lists them)")
        known = {a.id: a for a in self.store.actions()}
        for i in ids:
            a = known.get(i)
            if a is not None and a.state != "failed":
                raise Refused(f"{i} is {a.state}: --retry sends only a failed action again"
                              + RETRY_HINT.get(a.state, "").format(n=i))
        for i in dict.fromkeys(ids):
            if i in known:   # an unknown one is said by push: "no action N"
                self.store.journal("retry", known[i])
                self.check(known[i])

    def _push_one(self, a: Action, account: str, timeout: float, wait: bool, progress: Progress | None
                  ) -> tuple[Action, bool, str]:
        """Send one action, or take up one already accepted, and see it to
        its end: the action as it now is, whether that is fine, and the words."""
        if a.account != account:
            return a, False, f"not sent: planned for account {a.account}, and these credentials are for {account}"
        if a.state == "draft":
            return a, False, f"draft, not sent (status {a.id} says why)"
        if a.state == "rejected":
            return a, False, f"rejected, not sent again as it is (edit {a.id} makes it a new attempt)"
        if a.state == "failed":
            return a, False, (f"failed, not sent again as it is (push --retry {a.id} sends it again; "
                              f"edit {a.id} to change it first)")
        if a.state == "succeeded":
            return a, True, "already succeeded"
        started = time.monotonic()
        if a.state == "valid":
            try:
                a, event = self._send(a)
            except _NotSent as not_sent:
                return not_sent.action, not_sent.ok, not_sent.message
        else:  # accepted earlier (a timeout, --no-wait, another process): take it up again
            a, event = self._asked(a)
            if event is None:
                words = (f"failed: {a.status_message}" if a.state == "failed"
                         else "accepted; its status could not be read just now")
                return a, False, words
        if wait and not cc.ended(event):
            event = cc.wait(self.ctx, a.region, event, started + timeout, poll=self.poll,
                            progress=(lambda e, s: progress(a, e, s)) if progress else None)
            self._note(a, event)
        a = self._finish(a, event, seconds=time.monotonic() - started)
        ended = self._outcome(a, event)
        if ended is not None:
            return a, *ended
        if not wait:
            return a, True, f"accepted (status {a.id} follows it)"
        return a, False, (f"accepted, still running after {timeout:.0f} s (nothing is cancelled; status {a.id} "
                          f"follows it, push {a.id} waits again)")

    @staticmethod
    def _outcome(a: Action, event: dict[str, Any]) -> tuple[bool, str] | None:
        """Whether an ended request went fine, and the words; None while it runs."""
        if a.state == "succeeded":
            took = f" in {a.seconds:.0f} s" if a.seconds is not None else ""
            return True, f"succeeded{took}" + (f": {a.note}" if a.note else "")
        if a.state == "failed":
            return False, f"failed: {cc.explain(cc.failure(event))}" + (f"; {a.note}" if a.note else "")
        return None

    def _send(self, a: Action) -> tuple[Action, dict[str, Any]]:
        """Check once more, save a client token, send: the action as it now
        is and the first progress event. Raises _NotSent when nothing was
        accepted."""
        with self.store.lock():
            a, desired, schema = self._check(a)
            if a.state in ("accepted", "succeeded"):
                raise _NotSent(a, True, f"{a.state} (another push sent it)")
            if a.state != "valid" or desired is None or schema is None:
                raise _NotSent(a, False, f"draft, not sent (status {a.id} says why)")
            held = self._held(a)
            if held:
                raise _NotSent(a, False, f"not sent: {held}")
            stale = self._stale.get(a.op)
            if stale is not None:
                try:
                    why = stale(a, schema)
                except NodeError as exc:  # the re-read failed (a throttle, say): nothing is known, nothing is sent
                    raise _NotSent(a, False, f"not sent: the resource could not be read again ({_brief(exc)}). "
                                             "It is still valid: push again") from exc
                if why:
                    if a.client_token:
                        why += ("; an earlier push of this action got no answer from Cloud Control, and may itself "
                                "be what changed it")
                    a.findings = [finding("error", FILE, why)]
                    self.store.save(a, "draft", "stale")
                    raise _NotSent(a, False, f"draft, not sent: {why}")
            if a.client_token is None:   # one already there was saved by a push that never heard back:
                a.client_token = str(uuid.uuid4())   # sending it again is the same request to Cloud Control
                a.attempts += 1
            args = self.request(a, desired, schema, a.client_token)
            a.sent_at = now_iso()
            a.error_code = a.status_message = a.operation_status = a.request_token = a.note = None
            earlier = self.store.get_side(a.id, REQUEST)   # what a send that got no answer was made with
            self.store.put(a.id, REQUEST, self.shown_request(a, desired, schema, a.client_token))
            self.store.save(a, journal="sending", attempt=a.attempts, client_token=a.client_token)
        try:
            event = cc.send(self.ctx, a.region, a.op, args)
        except NodeError as exc:   # (a GuardError passes: nothing was sent, the action stays valid with its token)
            token = cc.existing_request(exc)
            if token is None:
                raise self._unsent(a, exc) from exc
            # Cloud Control has this client token already, with other arguments: an earlier send was
            # accepted and never heard back from, and the file was edited since. That request is the
            # one that exists: follow it, and say that the edit is not in it.
            event = {"RequestToken": token, "OperationStatus": "IN_PROGRESS"}
            a.note = ADOPTED
            if earlier is not None:
                self.store.put(a.id, REQUEST, earlier)
        a.request_token, a.operation_status = event.get("RequestToken"), event.get("OperationStatus")
        self._note(a, event)
        self.store.save(a, "accepted", "accepted", request_token=a.request_token)
        return a, event

    def _unsent(self, a: Action, exc: NodeError) -> _NotSent:
        """What a send that raised means for the action (cloudcontrol.outcome)."""
        kind = cc.outcome(exc)
        if kind == "later":
            return _NotSent(a, False, f"not sent: {_brief(exc)}. It is still valid: push again")
        if kind == "unknown":   # the token stays: only sending it again can tell, and cannot send twice
            self.store.journal("no answer", a, error=_brief(exc))
            return _NotSent(a, False, f"no answer from Cloud Control ({_brief(exc)}): it may or may not have taken "
                                      "the request. Push again: the same request is never made twice")
        a.error_code, a.status_message = exc.code or type(exc).__name__, self._scrub(a, exc.message or str(exc))
        self.store.save(a, "rejected", "rejected", code=a.error_code, message=a.status_message)
        return _NotSent(a, False, f"rejected: {cc.explain(cc.refused(exc))}")

    def _stale_update(self, action: Action, schema: Schema) -> str | None:
        """An update is a diff against the base reading: if the resource
        moved since, sending it would also undo what changed."""
        return self._moved(action, schema, "so its differences would also undo those changes. Plan the update "
                                           f"again (update {action.path}) and redo the edit")

    def _stale_delete(self, action: Action, schema: Schema) -> str | None:
        """A delete planned days ago may name something else by now: a
        resource deleted and made again under the name, or one changed since
        the file that was reviewed."""
        return self._moved(action, schema, "so the file no longer shows what would be deleted. Plan it again "
                                           f"(rm {action.path})")

    def _stale_create(self, action: Action, schema: Schema) -> str | None:
        """A create that undoes a delete makes one resource again: once the
        journal shows that resource existing (another undo of the same
        delete was pushed), a second create would make a second one. Any
        other create reads nothing first."""
        resource = self.history(action.account).identities.of(action) if action.undoes else None
        if resource is None or resource.current is None:
            return None
        return (f"stale: what it would make again exists (action {resource.current.made_by} made "
                f"{resource.current.identifier}): drop {action.id}")

    def _moved(self, action: Action, schema: Schema, then: str) -> str | None:
        """Read the resource again: why the action is stale, or None."""
        try:
            current = self.ctx.cc.get(action.region, action.type_name, action.identifier or "")
        except NotFound:
            return f"stale: the resource no longer exists (drop {action.id})"
        if action.base_hash is None or tpl.base_hash(schema, current) == action.base_hash:
            return None
        return f"stale: the resource changed since this file was written, {then}"

    # --- how it went ------------------------------------------------------
    def _note(self, a: Action, event: dict[str, Any]) -> None:
        """Keep a progress event, unless it only repeats the last one's status."""
        seen = self.store.events(a.id)
        if not seen or seen[-1].get("OperationStatus") != event.get("OperationStatus"):
            self.store.event(a.id, cc.summary(event))

    def _scrub(self, a: Action, text: str) -> str:
        """AWS's own words about a refusal or a failure, without the
        write-only values of the action's file, should AWS have quoted one.
        Best effort: these are not our messages, so only the exact text of a
        value can be looked for."""
        schema, desired = self._schema_of(a), self.desired(a)
        if schema is None or not desired:
            return text
        for value in (v for p in schema.write_only for v in collect(desired, p)):
            if isinstance(value, str) and len(value) >= 4:
                text = text.replace(value, MASK)
        return text

    def _finish(self, a: Action, event: dict[str, Any], seconds: float | None = None) -> Action:
        """Record where an accepted request stands; when it ended, read the
        resource back and move the action to succeeded or failed."""
        status = event.get("OperationStatus")
        a.operation_status = status
        if seconds is None:   # nobody waited for it: how long AWS took, from its own clock
            seconds = _took(a.sent_at, event.get("EventTime"))
        adopted = ADOPTED if a.note == ADOPTED else None   # said when the request was taken up; kept beside the outcome

        def notes(*parts: str | None) -> str | None:
            return "; ".join(x for x in parts if x) or None

        if status == cc.DONE:
            a.seconds = seconds
            a.error_code = a.status_message = None
            a.note = notes(self._done[a.op](a, event), adopted)
            self.store.save(a, "succeeded", "succeeded", identifier=event.get("Identifier"), seconds=seconds)
            self.store.finish(a)
            return a
        if status in cc.FAILED:
            a.seconds = seconds
            a.error_code = str(event.get("ErrorCode") or status)
            a.status_message = self._scrub(a, str(event.get("StatusMessage") or ""))
            failed = self._failed.get(a.op)
            a.note = notes(failed(a, event) if failed is not None else None, adopted)
            self.ctx.changed(a.path)  # a failed write may still have changed something
            return self.store.save(a, "failed", "failed", code=a.error_code, message=a.status_message, note=a.note)
        return self.store.save(a, "accepted")

    def _gone(self, a: Action, identifier: str) -> bool:
        try:
            self.ctx.cc.get(a.region, a.type_name, identifier)
        except NotFound:
            return True
        return False

    def _path_of(self, a: Action, identifier: str, props: dict[str, Any] | None) -> str | None:
        """Where the resource shows in the tree (AWS assigns the identifier
        of most types, so this is known only once it exists)."""
        service = self.ctx.services_by_name.get(a.service)
        rdef = service.category(a.category) if service is not None else None
        if rdef is None:
            return None
        return self.ctx.resource_path(a.region, a.service, a.category, rdef.name_of(identifier, props))

    def _read_back(self, a: Action, identifier: str) -> tuple[dict[str, Any] | None, str | None]:
        """The resource after a write, kept as result.json; or why not."""
        try:
            props = self.ctx.cc.get(a.region, a.type_name, identifier)
        except (NodeError, GuardError) as exc:
            return None, f"it could not be read back ({_brief(exc)})"
        schema = self._schema_of(a)   # no read returns a write-only value; masked all the same, should one ever
        self.store.put(a.id, RESULT, mask(schema, props) if schema is not None else props)
        return props, None

    @staticmethod
    def _unreadable(schema: Schema | None, paths: list[Path_]) -> str | None:
        """The note on write-only settings a write set: no read can confirm them."""
        unread = ["/".join(p) for p in paths if schema is not None and covered(schema.write_only, p)]
        return "write-only, so not readable to confirm: " + ", ".join(dict.fromkeys(unread)) if unread else None

    def _done_create(self, a: Action, event: dict[str, Any]) -> str | None:
        identifier = event.get("Identifier")
        if not identifier:
            return "Cloud Control reports success without an identifier"
        a.identifier = identifier
        props, note = self._read_back(a, identifier)
        path = self._path_of(a, identifier, props)
        if path:
            self.ctx.changed(a.path)   # the type directory, or the path it was planned at
            a.result_path = a.path = path
            self.ctx.changed(path, created=True)   # its directory is not empty, whatever the index still says
        schema, desired = self._schema_of(a), self.desired(a) or {}
        sent = [p for p in (schema.write_only if schema is not None else []) if collect(desired, p)]
        return "; ".join(x for x in (self._unreadable(schema, sent), note) if x) or None

    def _failed_create(self, a: Action, event: dict[str, Any]) -> str | None:
        """A failed create can leave what it made behind. One that failed
        because the name was taken names somebody else's resource: not ours."""
        identifier = event.get("Identifier")
        if not identifier or event.get("ErrorCode") == "AlreadyExists":
            return None
        try:
            if self._gone(a, identifier):
                return None
        except (NodeError, GuardError):
            return f"it may have left {identifier} behind (it could not be read to tell)"
        return f"left behind: {self._path_of(a, identifier, None) or identifier} exists (rm it, or fix the file " \
               "and push again)"

    def _done_update(self, a: Action, event: dict[str, Any]) -> str | None:
        """Read the resource back and compare it with the file: what the
        file asked for and the read does not show is said."""
        self.ctx.changed(a.path)
        after, note = self._read_back(a, a.identifier or "")
        schema, desired = self._schema_of(a), self.desired(a)
        if after is None or schema is None or desired is None:
            return note
        left = [c for c in tpl.plan_update(schema, after, desired) if not covered(schema.write_only, c.path)]
        asked = [c.path for c in tpl.plan_update(schema, self._base(a) or {}, desired)]
        differs = "read back differently from the file: " + ", ".join("/".join(c.path) for c in left) if left else None
        return "; ".join(x for x in (differs, self._unreadable(schema, asked)) if x) or None

    def _failed_update(self, a: Action, event: dict[str, Any]) -> str | None:
        """A failed update is not rolled back: say what, if anything, it changed."""
        schema = self._schema_of(a)
        try:
            after = self.ctx.cc.get(a.region, a.type_name, a.identifier or "")
        except (NodeError, GuardError):
            after = None
        if schema is None or after is None:
            return "a failed update is not rolled back: read the resource to see what it changed"
        moved = tpl.plan_update(schema, self._base(a) or {}, strip(schema.read_only, after))
        if not moved:
            return "nothing was changed"
        return "not rolled back; changed before it failed: " + ", ".join("/".join(c.path) for c in moved)

    def _done_delete(self, a: Action, event: dict[str, Any]) -> str | None:
        note = None
        try:
            if not self._gone(a, a.identifier or ""):
                note = "Cloud Control reports it deleted, but it can still be read (AWS may take a moment)"
        except (NodeError, GuardError) as exc:
            note = f"deleted; reading it back failed ({_brief(exc)})"
        self.ctx.changed(a.path)
        return note


def _took(sent_at: str | None, ended: Any) -> float | None:
    """Seconds from when a request was sent (our clock) to its last event (AWS's)."""
    if not sent_at or not isinstance(ended, datetime.datetime):
        return None
    sent = datetime.datetime.strptime(sent_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.UTC)
    if ended.tzinfo is None:
        ended = ended.replace(tzinfo=datetime.UTC)
    return max(0.0, (ended - sent).total_seconds())


def _brief(exc: Exception) -> str:
    """An error as `Code: message`, on one line."""
    return cc.brief(getattr(exc, "code", None), getattr(exc, "message", None) or str(exc))


__all__ = ["Engine", "finding", "mask", "MASK"]


def _missing_inside(schema: Schema, desired: dict[str, Any], path: Path_) -> bool:
    """Whether the setting at `path` is required by an object the file sets
    (one of a list's items, say) and that object lacks it."""
    if len(path) < 2:
        return False
    node = schema.node_at(path[:-1])
    while node and schema.kind(node) == "array":
        node, _ = schema.deref(node.get("items") or {})
    if not node or path[-1] not in (node.get("required") or []):
        return False
    found = collect(desired, path[:-1])
    objects = [x for v in found for x in (v if isinstance(v, list) else [v])]
    return any(isinstance(o, dict) and path[-1] not in o for o in objects)
