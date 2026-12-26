"""The commands of write mode. Thin: parse, call the engine, word the result.

    new [PATH]            plan a create: a form of the type's settings to fill in
    update [PATH]         plan an update: the resource's current settings to edit
    cp [SRC]              plan a create that starts from SRC's settings
    rm [-f] [PATH...]     plan a delete
    edit N                reopen action N's file
    status [N]            every action and its state; with N, one in full
    push [N...]           send the valid actions (the only command marked `mutates`);
                          --retry N...: send failed actions again, as new requests
    drop N...             take actions out of the plan
    undo N                plan the reverse of a completed action, and of what depends on it (undo.py)

`Commands(session).list()` gives them bound to one session's engine and
store, so nothing here is global and the shell needs to know nothing about
write mode.
"""

from __future__ import annotations

import calendar
import json
import shutil
import time
from typing import TYPE_CHECKING, Any

from .. import style
from ..commands.base import Args, ArgSpec, Command, Result
from ..globbing import GLOB
from ..model import NotFound, UsageError
from ..views import count_text
from . import editor, target, undo as undoing
from .store import PLANNED, Action
from .target import Refused

if TYPE_CHECKING:
    from ..shell import Shell
    from . import Session

# What `status` says after each count of a state: {them} = it / them, {n} = the action's number, or N.
HINTS = {
    "valid": "push sends {them}",
    "draft": "status {n} says why",
    "rejected": "status {n} says why",
    "failed": "status {n} says why",
    "accepted": "still running: status asks again",
}
ORDER = ("valid", "draft", "accepted", "rejected", "failed", "succeeded")
SLOW = 5.0  # seconds of waiting after which push says, once, that the write is still going


def clock(iso: str | None) -> str:
    """A record's time as the local wall clock: 14:02:11, with the date when
    it is not today's."""
    if not iso:
        return ""
    try:
        ts = calendar.timegm(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return iso
    local = time.localtime(ts)
    fmt = "%H:%M:%S" if local[:3] == time.localtime()[:3] else "%m-%d %H:%M"
    return time.strftime(fmt, local)


def state_words(a: Action) -> str:
    """The state; for a draft how much is wrong and where to look, for a
    valid update how much it changes."""
    if a.state == "draft" and a.errors:
        return f"draft ({count_text(len(a.errors), True, 'error')}; status {a.id})"
    if a.state == "valid" and a.op == "update" and a.changes:
        return f"valid ({count_text(len(a.changes), True, 'change')}, in place)"
    return a.state


def change_words(c: dict[str, Any]) -> str:
    """One change of an update: `replace /RetentionInDays: 30 -> 90 (in place)`."""
    op = c["op"]
    was, now = json.dumps(c.get("was"), ensure_ascii=False), json.dumps(op.get("value"), ensure_ascii=False)
    what = {"add": f"add {op['path']}: {now}", "remove": f"remove {op['path']} (was {was})",
            "replace": f"replace {op['path']}: {was} -> {now}"}.get(op["op"], json.dumps(op))
    return f"{what} ({c['verdict']})"


def one_line(a: Action, with_type: bool = False) -> str:
    return f"{a.label}" + (f" ({a.type_name})" if with_type else "") + f": {state_words(a)}"


def table(actions: list[Action], color: bool = False) -> str:
    if not actions:
        return "no planned actions (new, update, cp and rm plan one)"
    rows = [(str(a.id), a.verb, a.path, a.state, clock(a.state_at)) for a in actions]
    head = ("#", "ACTION", "PATH", "STATE", "TIME")
    w = [max(len(r[i]) for r in [head, *rows]) for i in range(5)]
    lines = [f"  {r[0]:>{w[0]}}  {r[1]:<{w[1]}}  {r[2]:<{w[2]}}  {r[3]:<{w[3]}}  {r[4]}".rstrip() for r in [head, *rows]]
    if color:  # a terminal: the header bold
        lines[0] = style.paint(style.BOLD, lines[0])
    parts = []
    for state in ORDER:
        group = [a for a in actions if a.state == state]
        if group:
            one = len(group) == 1
            hint = HINTS.get(state, "").format(them="it" if one else "them", n=group[0].id if one else "N")
            parts.append(f"{len(group)} {state}" + (f" ({hint})" if hint else ""))
    return "\n".join([*lines, ", ".join(parts)])


def number(token: str) -> int:
    if not token.isdigit():
        raise UsageError(f"{token}: not an action's number (status lists them)")
    return int(token)


class Commands:
    """The nine commands of one write session."""

    def __init__(self, session: Session):
        self.session = session
        self.engine = session.engine
        self.store = session.store

    def list(self) -> list[Command]:
        # A person at the shell may send and come back (--no-wait); a scripted run (exec: an agent's
        # one call) always waits, so that the call that sent a write is the one that says how it ended.
        shell = self.session.interactive
        return [
            Command("new", "new [PATH]",
                    "plan a create: a file of the type's settings to fill in. PATH is a type directory (sqs,\n"
                    "logs/log-groups) or the new resource's path (sqs/orders names it); none: the type you are in",
                    self.new),
            Command("update", "update [PATH]",
                    "plan an update of a resource (or of the one you are in): a file of its current settings;\n"
                    "what you change in it is what push changes", self.update),
            Command("cp", "cp [SRC]",
                    "plan a create that starts from SRC's settings: a new resource beside it, named in the file",
                    self.cp),
            Command("rm", "rm [-f] [PATH...]",
                    "plan a delete of each resource, or of the one you are in\n(-f: a missing one is no error)",
                    self.rm, ArgSpec(short={"f": "force"})),
            Command("edit", "edit N", "reopen action N's file (your editor at a terminal; else its path) and check "
                                      "it;\na rejected or failed action becomes a new attempt", self.edit),
            Command("status", "status [N]",
                    "the planned actions and whether each is valid; status N: one in full\n"
                    "(what is wrong, the exact request, the result)", self.status),
            Command("push", "push [--retry] [N...]",
                    "send the valid actions (or the named ones) through Cloud Control, in order,\n"
                    "wait for each and print what AWS returned: --timeout S (300), "
                    + ("--no-wait, " if shell else "") + "-k keeps going after a failure,\n"
                    "--retry N... sends failed actions again as they are, each as a new request",
                    self.push, ArgSpec(short={"k": "keep_going"},
                                       long={"--retry": "retry", **({"--no-wait": "no_wait"} if shell else {})},
                                       values={"--timeout": "timeout"}),
                    walks=True, mutates=True),
            Command("drop", "drop N...", "take actions out of the plan", self.drop),
            Command("undo", "undo N",
                    "plan the reverse of a succeeded action: what it made is deleted, what it deleted is made\n"
                    "again from the settings it had, what it changed is put back; with whatever else has to be\n"
                    "reversed for that to work, in order. Plans only: status lists the actions, push sends them",
                    self.undo, walks=True),
        ]

    # --- what several commands need ------------------------------------------
    def where(self, a: Action) -> str:
        return str(self.store.file_path(a))

    def by_number(self, tokens: list[str], usage: str) -> list[Action]:
        if not tokens:
            raise UsageError(f"usage: {usage}")
        known = {a.id: a for a in self.store.actions()}
        out = []
        for t in tokens:
            if number(t) not in known:
                raise UsageError(f"no action {t} (status lists them)")
            out.append(known[int(t)])
        return out

    def show(self, sh: Shell, a: Action, res: Result, with_type: bool = False, check: bool = False,
             also: str = "") -> None:
        """Put the action's file in front of whoever works on it. A person at
        a terminal gets their editor, and the action is checked when it
        closes. Anyone else gets the path: a freshly planned action is left
        for the next status or push to check, an edited one (`check`) is
        checked now. `also`: more words for the action's line."""
        problem = None
        if self.session.terminal(sh):
            problem = editor.edit(self.where(a))
            check = True
        if check:
            a = self.engine.check(a)
        path = f"\n    {self.where(a)}"
        shown = "" if self.session.terminal(sh) and not problem else path + (f" ({problem})" if problem else "")
        res.text = one_line(a, with_type) + also + shown
        res.output = {"action": a.to_json(), "file": self.where(a), "directory": str(self.store.dir)}

    def resource(self, sh: Shell, res: Result, token: str | None, what: str, inside_ok: bool = False
                 ) -> target.Target:
        """The resource a planning command works on: the path given, or the
        resource the working directory is inside."""
        if token is None:
            res.path = sh.cwd
            try:
                t = target.here(sh.vfs, sh.cwd)
            except target.NoTarget:
                raise Refused("name a resource") from None
            if t.kind != "resource":
                raise Refused("name a resource")
            return t
        if GLOB.search(token):
            raise Refused(f"{token}: {what} takes one resource path at a time, not a pattern")
        res.path = sh.abs_path(token)
        t = target.named(sh.vfs, res.path, inside_ok=inside_ok)
        if t.kind != "resource":
            raise Refused(f"{t.path} is a directory of {t.type_name}: name one resource in it")
        return t

    # --- planning -------------------------------------------------------------
    def new(self, sh: Shell, a: Args, res: Result) -> None:
        """Where a create goes: the path given (a type directory, or the new
        resource's own path), or the type of the directory you are in."""
        if len(a.positional) > 1:
            raise UsageError("usage: new [PATH]")
        if not a.positional:
            res.path = sh.cwd
            t = target.here(sh.vfs, sh.cwd)
            if t.kind == "resource":   # inside a resource: another of its type
                t = target.named(sh.vfs, t.type_dir())
        elif GLOB.search(a.positional[0]):
            raise Refused(f"{a.positional[0]}: new takes one path, not a pattern")
        else:
            res.path = sh.abs_path(a.positional[0])
            t = target.named(sh.vfs, res.path)
        self.show(sh, self.engine.plan_new(t), res, with_type=True)

    def update(self, sh: Shell, a: Args, res: Result) -> None:
        if len(a.positional) > 1:
            raise UsageError("usage: update [PATH]")
        t = self.resource(sh, res, a.positional[0] if a.positional else None, "update", inside_ok=True)
        self.show(sh, self.engine.plan_update(t), res)

    def cp(self, sh: Shell, a: Args, res: Result) -> None:
        if len(a.positional) > 1:
            raise UsageError("usage: cp [SRC] (no destination: the copy is created beside SRC, and its file names it)")
        t = self.resource(sh, res, a.positional[0] if a.positional else None, "cp")
        self.show(sh, self.engine.plan_copy(t), res, with_type=True)

    def rm(self, sh: Shell, a: Args, res: Result) -> None:
        made: list[Action] = []

        def plan(token: str | None) -> None:
            try:
                made.append(self.engine.plan_remove(self.resource(sh, res, token, "rm")))
            except NotFound:
                if "force" not in a.flags:
                    raise

        sh.each(a.positional or [None], res, plan)
        res.text = "\n".join(one_line(x) for x in made) or None   # nothing to edit, so no file line: status N has it
        res.output = {"actions": [x.to_json() for x in made], "directory": str(self.store.dir)}

    def edit(self, sh: Shell, a: Args, res: Result) -> None:
        if len(a.positional) != 1:
            raise UsageError("usage: edit N")
        (action,) = self.by_number(a.positional, "edit N")
        if action.state not in PLANNED:
            raise Refused(f"{action.id} is {action.state}: there is nothing left to edit")
        again = (f" (it was {action.state}: push sends it as a new attempt)"
                 if action.state in ("rejected", "failed") else "")
        self.show(sh, action, res, check=True, also=again)

    # --- status ---------------------------------------------------------------
    def detail(self, a: Action, request: dict[str, Any] | None, events: list[dict[str, Any]],
               earlier: list[dict[str, Any]]) -> str:
        rows: list[tuple[str, str]] = [
            ("type", f"{a.type_name} in {a.region}" + (f" ({a.scope})" if a.scope != a.region else "")),
        ]
        if a.identifier:  # a copy's is its source's until the copy exists
            rows.append(("copy of" if a.verb == "cp" and a.result_path is None else "identifier", a.identifier))
        rows.append(("file", self.where(a)))
        rows.append(("planned", f"{clock(a.created_at)}; {a.state} since {clock(a.state_at)}"))
        rows += self.links(a)
        for f in a.findings:
            line = f" (line {f['line']})" if f.get("line") else ""
            rows.append((f["level"], f"{f['at']}{line}: {f['message']}"))
        if a.op == "update":
            rows += [("change", change_words(c)) for c in a.changes]
        if request is not None:
            rows.append(("request", json.dumps(request, ensure_ascii=False)))
            needs = self.engine.schema(a.region, a.type_name).permissions(a.op)
            if needs:
                rows.append(("needs IAM", ", ".join(needs)))
        for e in earlier:   # attempts a retry left behind: the record keeps only the last one
            words = ": ".join(x for x in (e["code"], e["message"]) if x)   # a "lost" line written before had no code
            rows.append((f"attempt {e['attempt']}", f"{e['state']} {clock(e['at'])}: {words}"
                         + (f"; {e['note']}" if e["note"] else "")))
        if a.attempts:
            rows.append(("sent", f"{clock(a.sent_at)}, attempt {a.attempts}"
                         + (f", request token {a.request_token}" if a.request_token else "")))
        if events:
            rows.append(("events", " -> ".join(f"{e.get('OperationStatus')} {clock(e.get('ts'))}" for e in events)))
        if a.error_code and a.state in ("rejected", "failed"):   # a retried one's is under its attempt
            rows.append((a.state, f"{a.error_code}: {a.status_message}"))
        if a.state == "succeeded":
            rows.append(("result", (f"in {a.seconds:.0f} s" if a.seconds is not None else "done")
                         + (f"; now at {a.result_path}" if a.result_path else "")))
        if a.note:
            rows.append(("note", a.note))
        rows += self.read_back(a)
        w = max(len(k) for k, _ in rows)
        return "\n".join([one_line(a), *(f"  {k:<{w}}  {v}" for k, v in rows)])

    def links(self, a: Action) -> list[tuple[str, str]]:
        """How an action stands to the others, from the journal as it is
        (history.py): what it reverses and comes after, what reverses it,
        the resource it is about once that has had more than one id, and
        the earlier actions a completed one depended on."""
        history = self.engine.history(a.account)
        rows: list[tuple[str, str]] = []

        def label(n: int) -> str:
            other = history.actions.get(n)
            return f"{other.label} ({other.state})" if other is not None else f"[{n}] (dropped)"

        if a.undoes:
            rows.append(("undoes", "; ".join(label(n) for n in a.undoes)))
        if a.needs:
            rows.append(("after", "; ".join(label(n) for n in a.needs) + ": sent only once "
                         + ("it" if len(a.needs) == 1 else "they") + " succeeded"))
        rows += [("undone by", label(x.id)) for x in history.undone_by(a.id)]
        resource = history.identities.of(a)
        if resource is not None and len(resource.ids) > 1:
            rows.append(("resource", f"{resource.key}: " + " -> ".join(resource.ids)
                         + ("" if resource.current is not None else " (deleted)")))
        seen: dict[int, list[str]] = {}
        for e in history.depends_on(a.id):
            seen.setdefault(e.on, []).append(e.kind + (f" {'/'.join(e.via)}" if e.via else ""))
        rows += [("depends on", f"{label(n)}: {', '.join(dict.fromkeys(how))}") for n, how in sorted(seen.items())]
        return rows

    def status(self, sh: Shell, a: Args, res: Result) -> None:
        if len(a.positional) > 1:
            raise UsageError("usage: status [N]")
        wanted = number(a.positional[0]) if a.positional else None
        # A request nobody waited for to the end (^C, --timeout, --no-wait) ends here: this is where
        # its outcome is said, with what AWS returned, as the push would have said it.
        ended: list[str] = []
        actions = self.engine.refresh(report=lambda action, message: ended.extend(self.outcome(action, message)))
        if wanted is None:
            res.output = {"actions": [x.to_json() for x in actions], "directory": str(self.store.dir), "ended": ended}
            res.text = "\n".join([*ended, table(actions, sh.color)])
            return
        action = next((x for x in actions if x.id == wanted), None)
        if action is None:
            raise UsageError(f"no action {wanted} (status lists them)")
        request, events = self.engine.request_of(action), self.store.events(action.id)
        ended = self.store.ended(action.id)
        earlier = ended[:-1] if action.state in ("rejected", "failed") else ended   # the last is the action's own
        res.output = {**action.to_json(), "file_path": self.where(action), "request": request, "events": events,
                      "earlier": earlier, "result": self.engine.result_of(action)}
        res.text = self.detail(action, request, events, earlier)   # one action in full, which covers what just ended

    # --- push -----------------------------------------------------------------
    def read_back(self, a: Action) -> list[tuple[str, str]]:
        """The row that shows the resource as read back after a write that
        succeeded (a delete has none)."""
        result = self.engine.result_of(a) if a.state == "succeeded" else None
        return [("read back", json.dumps(result, ensure_ascii=False))] if result is not None else []

    def outcome(self, a: Action, message: str) -> list[str]:
        """How an action ended, as push and status say it: its line, and
        under a write that succeeded what AWS returned (the identifier AWS
        gave a new resource, the resource as read back). A delete returns
        nothing, and a failure's words are its line."""
        rows = [("identifier", a.identifier)] if a.state == "succeeded" and a.op == "create" and a.identifier else []
        rows += self.read_back(a)
        w = max((len(k) for k, _ in rows), default=0)
        return [f"{a.label}: {message}", *(f"  {k:<{w}}  {v}" for k, v in rows)]

    def push(self, sh: Shell, a: Args, res: Result) -> None:
        ids = [number(t) for t in a.positional]
        try:
            timeout = float(a.values.get("timeout", 300))
        except ValueError:
            raise UsageError("--timeout takes seconds") from None
        # Text output says each action as it ends (a push can take minutes); a
        # terminal also gets a progress line, redrawn in place while it waits.
        live = not (sh.json_mode or "json" in a.flags)
        redraw = live and self.session.terminal(sh)
        lines: list[str] = []
        waiting: set[int] = set()   # actions already said to be taking a while

        def say(text: str, end: str = "\n") -> None:
            sh.out.write(("\r\033[K" if redraw else "") + style.safe(text) + end)
            sh.out.flush()

        def report(action: Action, message: str) -> None:
            said = self.outcome(action, message)
            lines.extend(said)
            if live:
                say("\n".join(said))

        def progress(action: Action, event: dict[str, Any], seconds: float) -> None:
            if redraw:   # redrawn every second; cut to the terminal's width, as a wrapped line cannot be redrawn
                line = (f"{action.label}: AWS is working on it, {seconds:.0f} s (some writes take a minute or two; "
                        "^C stops waiting, not the request)")
                say(line[:max(20, shutil.get_terminal_size().columns - 1)], end="")
            elif live and seconds >= SLOW and action.id not in waiting:
                # No line to redraw (a pipe, a log): say once that it is not hung. An SQS write takes a minute.
                waiting.add(action.id)
                say(f"{action.label}: accepted, AWS is still working on it (some writes take a minute or two)")

        try:
            results = self.engine.push(ids or None, timeout=timeout, wait="no_wait" not in a.flags,
                                       keep_going="keep_going" in a.flags, retry="retry" in a.flags, report=report,
                                       progress=progress)
        except KeyboardInterrupt:
            if not self.session.interactive:
                raise
            # ^C at the shell leaves the wait, not the request: say what is still running and how to see it end.
            running = [x for x in self.store.actions() if x.state == "accepted"]
            res.output = {"results": [], "lines": lines}
            res.ok, res.error = False, "stopped waiting"
            res.text = "\n".join(f"{x.label}: accepted, still running at AWS (nothing is cancelled; status says "
                                 f"how it ended, push {x.id} waits again)" for x in running) or None
            return
        finally:
            if redraw:
                say("", end="")
        after: list[str] = [r["message"] for r in results if r["path"] is None]   # "no action 9"
        held = [r for r in results if r["ok"] is None]
        if held:
            after.append(f"{len(held)} not sent ({', '.join(str(r['id']) for r in held)}): push stopped at the first "
                         "that did not succeed (-k keeps going)")
        if not results:
            n = len([x for x in self.store.actions() if x.state == "draft"])
            after.append("nothing to push: no valid action" + (f" ({n} draft: status says why)" if n else ""))
        res.output = {"results": results, "lines": lines + after}
        bad = [r for r in results if r["ok"] is False]
        if bad:
            res.ok = False
            res.error = f"{len(bad)} of {len(results) - len(held)} did not succeed"
        res.text = "\n".join(after if live else lines + after) or None   # the action lines were said as they happened

    # --- drop -----------------------------------------------------------------
    def drop(self, sh: Shell, a: Args, res: Result) -> None:
        dropped = self.by_number(a.positional, "drop N...")
        for action in dropped:
            self.engine.drop(action)
        res.output = {"dropped": [x.id for x in dropped]}
        res.text = "\n".join(f"{x.label}: dropped" for x in dropped)


    # --- undo -----------------------------------------------------------------
    def undo(self, sh: Shell, a: Args, res: Result) -> None:
        """Plan the reverse of one completed action and stage it. The words
        are the plan: one line per action staged, in the order push sends
        them, each with what it reverses."""
        if len(a.positional) != 1:
            raise UsageError("usage: undo N")
        token = a.positional[0]
        planner = undoing.Planner(self.engine)
        plan = planner.plan(number(token[3:] if token.lower().startswith("op-") else token))
        planner.stage(plan)
        res.output = {"target": plan.target.id, "notes": plan.notes, "directory": str(self.store.dir),
                      "steps": [{"kind": s.kind, "path": s.path, "undoes": s.undoes, "notes": s.notes,
                                 "action": s.action.to_json()} for s in plan.steps]}
        if not plan.steps:
            res.text = "\n".join([f"nothing to undo for {plan.target.action.label}:", *(f"  {n}" for n in plan.notes)])
            return
        rows = [(f"[{s.action.id}]", s.kind.upper(), s.path if s.kind != "create" else
                 f"{s.action.path} (was {s.resource.lives[-1].identifier})",
                 "undoes " + ", ".join(map(str, s.undoes))) for s in plan.steps]
        w = [max(len(r[i]) for r in rows) for i in range(3)]
        lines = [f"Compensation plan for {plan.target.action.label}:", ""]
        for s, r in zip(plan.steps, rows, strict=True):
            lines.append(f"  {r[0]:>{w[0]}}  {r[1]:<{w[1]}}  {r[2]:<{w[2]}}  {r[3]}")
            pad = " " * (w[0] + w[1] + 6)
            lines += [f"{pad}{change_words(c)}" for c in s.action.changes]
            lines += [f"{pad}note: {n}" for n in s.notes]
        lines += ["", *(f"note: {n}" for n in plan.notes),
                  f"{count_text(len(plan.steps), True, 'action')} staged (status lists them; push sends them, "
                  "in this order)."]
        res.text = "\n".join(lines)


__all__ = ["Commands", "table", "one_line", "clock"]
