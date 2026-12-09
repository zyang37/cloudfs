"""history: the cloud actions recorded where you are, newest first.

`history [PATH]` shows the successful mutating actions CloudTrail recorded in
the scope the path names (the working directory by default): a resource
directory (the actions on that resource, deleted or not), a type directory
(every resource of the type), a service, a region, or `/` (the home region;
one region at a time, as CloudTrail keeps them). Actions made outside CloudFS
are there too: the console, the CLI, Terraform, a service acting for you
(named by its domain: `cloudformation.amazonaws.com`).

Each row: local date and time, the action, who did it, through what
interface, and (above a resource) the resource it was about. Under the table,
one line: the window and scope, a count of failed attempts left out (shown
with `--failed`), for an empty table how many did not match, and `more:
history --next` when pages remain; then the source. The window is the last 24 hours
(`--since 7d`, `--since 2026-11-01T00:00Z`, `--until 1h`), at most 90 days
back; `--limit` rows at a time, and `history --next` carries on from where
the last one stopped. `-l` lists every resource an action touched.
Requests: two per read, a page of 50 events each. `history` reads the
region's newest 100 write events (the one lookup: `ReadOnly=false` and the
window), keeps those the path and the flags ask for, and holds the pages
three minutes in the index (`trail.Stream`), so any `history` in the region
within that time, whatever its path or flags, costs nothing; `history --next`
always reads the next 100 and shows the next rows; `--refresh` reads again.
trail.py has the design and the costs.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .. import paths
from ..model import NotFound, UsageError
from ..nodes import GLOBAL, CustomCategory, ResourceDef
from ..services.metrics import parse_duration, parse_time
from ..trail import (
    GLOBAL_EVENTS_REGION,
    PAGES,
    RETENTION,
    SOURCE,
    SOURCE_OF,
    WRITES,
    Action,
    Lookup,
    Query,
    Stream,
    short_name,
)
from .base import Args, ArgSpec, Command, Result

if TYPE_CHECKING:
    from ..shell import Shell

DEFAULT_SINCE = "24h"
DEFAULT_LIMIT = 20
LEVELS = ("region", "service", "type", "resource")   # --scope words, outermost first
DURATION = re.compile(r"\d+(?:\.\d+)?\s*[smhdw]?", re.IGNORECASE)
WIDTHS = {"ACTION": 40, "USER": 40, "INTERFACE": 40, "RESOURCE": 64, "ERROR": 40}


@dataclass
class Scope:
    """What part of the cloud a history is about, from a path."""

    path: str                     # canonical path of the scope
    level: str                    # account | region | service | type | resource
    region: str                   # the CloudTrail region to ask
    service: str | None = None
    type_name: str | None = None  # a type directory's CloudFormation type
    name: str | None = None       # a resource's directory name
    candidates: list[str] = field(default_factory=list)  # the names CloudTrail may record the resource under

    @property
    def label(self) -> str:
        if self.level == "account":
            return f"{self.region} (your region)"
        return self.path.lstrip("/") + ("/" if self.level != "resource" else "")

    @property
    def sources(self) -> frozenset[str]:
        """The eventSource labels a service scope keeps (none: any)."""
        if self.level in ("service", "type") and self.service and not self.type_name:
            return frozenset({SOURCE_OF.get(self.service, self.service), self.service})
        return frozenset()

    def to_json(self) -> dict[str, Any]:
        return {"path": self.path, "level": self.level, "region": self.region, "service": self.service,
                "type": self.type_name, "resource": self.name}


def scope_of(sh: "Shell", logical: str) -> Scope:
    """The scope a path names. Resolution is structural, so a resource that no
    longer exists (the point of asking) still has a scope; a service or
    region that never existed is No such file or directory."""
    ctx = sh.ctx
    node = sh.vfs.resolve(logical, "any")
    segs = paths.split(node.path)
    if not segs:
        return Scope("/", "account", ctx.aws.home_region)
    region = GLOBAL_EVENTS_REGION if segs[0] == GLOBAL else segs[0]
    if len(segs) == 1:
        return Scope(paths.join(segs[0]), "region", region)
    service = ctx.services_by_name.get(segs[1])
    if service is None:
        raise NotFound(f"no such service: {paths.join(*segs[:2])}")
    if service.flat:
        rdef, depth = service.categories[0], 2
    else:
        if len(segs) == 2:
            return Scope(paths.join(*segs[:2]), "service", region, service.name)
        cat = service.category(segs[2])
        if not isinstance(cat, ResourceDef):   # a custom category (cloudwatch/metrics): the service's events
            kind = "type" if isinstance(cat, CustomCategory) else "service"
            return Scope(paths.join(*segs[:3]), kind, region, service.name)
        rdef, depth = cat, 3
    assert isinstance(rdef, ResourceDef)
    if len(segs) == depth:
        return Scope(paths.join(*segs[:depth]), "type", region, service.name, rdef.type_name)
    path = paths.join(*segs[:depth + 1])
    name = paths.unescape(segs[depth])
    return Scope(path, "resource", region, service.name, rdef.type_name, name, _candidates(sh, path, region, rdef, name))


def _candidates(sh: "Shell", path: str, region: str, rdef: ResourceDef, name: str) -> list[str]:
    """The names CloudTrail may record the resource under: its Cloud Control
    identifier (an id, a name, a queue URL, a topic ARN), its ARN, its
    directory name. An event is the resource's when `Resources` has any."""
    ctx = sh.ctx
    out: list[str] = []
    try:
        node = sh.vfs.resolve(path, "dir")
        ident = getattr(node, "identifier", None)
        if callable(ident):
            out.append(str(ident(ctx)))
    except Exception:  # noqa: BLE001 - a candidate, not the answer
        pass
    entry, rec = ctx.index.entry_at(path), ctx.index.get_resource(path)
    for arn in ((rec.arn if rec else None), (entry.arn if entry else None)):
        if arn:
            out.append(arn)
    if rdef.arn_of is not None and not any(a.startswith("arn:") for a in out):
        try:
            arn = rdef.arn_of(ctx, region, name, None)
            if arn:
                out.append(arn)
        except Exception:  # noqa: BLE001
            pass
    out.append(name)
    return list(dict.fromkeys(c for c in out if c))


# --- options --------------------------------------------------------------
def when(text: str | None, now: dt.datetime, ago: dt.timedelta | None) -> dt.datetime:
    """A moment: a duration back from now ("24h", "7d"), an ISO 8601 time,
    or, with no text, `ago` back from now (None: now)."""
    if text is None:
        return now - ago if ago else now
    if DURATION.fullmatch(text.strip()):
        return now - parse_duration(text)
    return parse_time(text)


def window(a: Args, now: dt.datetime) -> tuple[dt.datetime, dt.datetime, str]:
    """(start, end, how to say it) from --since and --until."""
    since, until = a.values.get("since"), a.values.get("until")
    end = when(until, now, None)
    start = when(since, now, parse_duration(DEFAULT_SINCE)) if not (since is None and until) \
        else end - parse_duration(DEFAULT_SINCE)
    if start >= end:
        raise UsageError("the window is empty: --since must be before --until")
    if now - start > RETENTION + dt.timedelta(hours=1):
        raise UsageError(f"CloudTrail's event history covers the last {RETENTION.days} days: --since at most "
                         f"{RETENTION.days}d, or a time within them")
    if until is None and (since is None or DURATION.fullmatch(since.strip())):
        text = f"Last {(since or DEFAULT_SINCE).strip()}"
    else:
        text = f"From {start.astimezone():%Y-%m-%d %H:%M} to {end.astimezone():%Y-%m-%d %H:%M}"
    return start, end, text


def limit_of(a: Args) -> int:
    raw = a.values.get("limit")
    if raw is None:
        return DEFAULT_LIMIT
    try:
        n = int(raw)
    except ValueError:
        n = 0
    if n <= 0:
        raise UsageError(f"bad --limit {raw!r}: a positive number of rows")
    return n


def _scope_target(sh: "Shell", a: Args) -> str:
    """The logical path the scope comes from: PATH, `--scope PATH`, or
    `--scope region|service|type|resource` cut from the working directory."""
    word = a.values.get("scope")
    if len(a.positional) > 1:
        raise UsageError("usage: history [PATH]")
    if a.positional and word is not None and word not in LEVELS:
        raise UsageError(f"--scope {word}: with a PATH, --scope takes a level ({'|'.join(LEVELS)}), not a path")
    if a.positional and word is None:
        return sh.abs_path(a.positional[0])
    if word is None:
        return sh.cwd
    if word not in LEVELS:
        return sh.abs_path(word)
    # `--scope LEVEL` cuts PATH when one is given, else the working directory. PATH is
    # resolved first, as `cd PATH` would be: a link is cut at its target, and a PATH
    # that is not there is No such file or directory, not a level above it.
    base = sh.vfs.resolve(sh.abs_path(a.positional[0]), "any").path if a.positional else sh.cwd
    segs = paths.split(base)
    if not segs:
        raise UsageError(f"--scope {word}: PATH is /; give a region first" if a.positional
                         else f"--scope {word}: you are at /; cd into a region first")
    service = sh.ctx.services_by_name.get(segs[1]) if len(segs) > 1 else None
    flat = bool(service and service.flat)
    depth = {"region": 1, "service": 2, "type": 2 if flat else 3, "resource": 3 if flat else 4}[word]
    if len(segs) < depth:
        raise UsageError(f"--scope {word}: nothing at that level under {base}")
    return paths.join(*segs[:depth])


# --- the command ----------------------------------------------------------
@dataclass
class View:
    """One history as asked: its scope, window and filters, the stream
    attribute that answered it, and how many rows were shown (for --next).
    JSON-able; kept in `sh.memo` and so in the `exec --session` file."""

    scope: Scope
    window: str
    start: dt.datetime
    end: dt.datetime
    failed: bool = False
    action: str | None = None
    user: str | None = None
    interface: str | None = None
    shown: int = 0

    @property
    def filters(self) -> dict[str, str | None]:
        return {"action": self.action, "user": self.user, "interface": self.interface}

    def describe(self) -> str:
        """The query as it was asked, for messages: `/us-east-1/ec2, Last 24h, --action Delete*`."""
        parts = [self.scope.path, self.window] + [f"--{k} {v}" for k, v in self.filters.items() if v]
        if self.failed:
            parts.append("--failed")
        return ", ".join(parts)

    def query(self) -> Query:
        """What to keep of the region's write stream: the scope and the filters."""
        sc = self.scope
        return Query(sc.region, self.start, self.end, WRITES, sc.sources, self.action, self.user, self.interface,
                     self.failed,
                     resources=frozenset(sc.candidates) if sc.level == "resource" else frozenset(),
                     types=frozenset({sc.type_name}) if sc.level == "type" and sc.type_name else frozenset())

    def to_state(self) -> dict[str, Any]:
        return {"scope": self.scope.__dict__, "window": self.window, "start": self.start.isoformat(),
                "end": self.end.isoformat(), "failed": self.failed, "action": self.action, "user": self.user,
                "interface": self.interface, "shown": self.shown}

    @classmethod
    def from_state(cls, d: dict[str, Any]) -> "View":
        return cls(Scope(**d["scope"]), d["window"], dt.datetime.fromisoformat(d["start"]),
                   dt.datetime.fromisoformat(d["end"]), bool(d.get("failed")), d.get("action"), d.get("user"),
                   d.get("interface"), d.get("shown", 0))


def run(sh: "Shell", a: Args, res: Result) -> None:
    ctx = sh.ctx
    limit = limit_of(a)
    if "next" in a.flags:
        state = sh.memo.get("history")
        if not state:
            raise UsageError("nothing to carry on from: run history first")
        view = View.from_state(state)
        if a.positional:  # an error resolving PATH is said by its name
            res.path = sh.abs_path(a.positional[0])
        other = _differs(sh, a, view)
        if other:
            raise UsageError(f"--next carries on from the last history ({view.describe()}), but this asks for "
                             f"{other}: run it without --next")
        res.path = view.scope.path
        # --next never answers from the cache: it reads the stored stream's next pages. The stream
        # is the region's, shared by every session on the index: one swept meanwhile, or replaced
        # by another session's over a narrower window (it would end early and say "no more"), is
        # read again from the top over this view's window, and the rows after `shown` are the same.
        stream = Stream.load(ctx, view.scope.region, WRITES)
        if stream is None or not stream.spans(view.start, view.end):
            stream = Stream(view.scope.region, WRITES, view.start, view.end)
        lookup = Lookup(view.query(), stream, offset=view.shown)
        rows = lookup.take(ctx, limit, PAGES)
        cont = True
    else:
        if a.positional:  # an error resolving PATH is said by its name
            res.path = sh.abs_path(a.positional[0])
        logical = _scope_target(sh, a)
        res.path = logical
        scope = scope_of(sh, logical)
        res.path = scope.path
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        start, end, text = window(a, now)
        view = View(scope, text, start, end, "failed" in a.flags, a.values.get("action"), a.values.get("user"),
                    a.values.get("interface"))
        # The one lookup: the region's write stream over the window, from the cache when it is fresh.
        stream = Stream.get(ctx, scope.region, WRITES, start, end, refresh="refresh" in a.flags)
        lookup = Lookup(view.query(), stream)
        rows = lookup.take(ctx, limit, 0 if stream.cached else PAGES)
        cont = False
    view.shown += len(rows)
    sh.memo["history"] = view.to_state()
    res.output = _json(view, lookup, rows, limit)
    res.text = _text(view, lookup, rows, cont, long="long" in a.flags)


def _differs(sh: "Shell", a: Args, view: View) -> str | None:
    """`--next` with the last command's options pasted again is fine (round
    20: users re-typed the whole line); an option that names another query is
    not, and this says which (None: the same query, or no option given)."""
    if a.positional or a.values.get("scope"):
        path = scope_of(sh, _scope_target(sh, a)).path
        if path != view.scope.path:
            return f"the scope {path}"
    if a.values.get("since") or a.values.get("until"):
        text = window(a, dt.datetime.now(dt.timezone.utc))[2]
        if text != view.window:
            return f"the window {text}"
    for k, v in view.filters.items():
        if a.values.get(k) is not None and a.values.get(k) != v:
            return f"--{k} {a.values[k]}"
    if "failed" in a.flags and not view.failed:
        return "--failed"
    return None


def _json(view: View, lk: Lookup, rows: list[Action], limit: int) -> dict[str, Any]:
    st = lk.stream
    return {
        "scope": {**view.scope.to_json(), "lookup": dict(zip(("key", "value"), WRITES)), "names": view.scope.candidates},
        "window": {"start": view.start.strftime("%Y-%m-%dT%H:%M:%SZ"), "end": view.end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "text": view.window},
        "actions": [r.to_json() for r in rows],
        "shown": len(rows), "limit": limit, "scanned": lk.scanned, "pages": lk.pages,
        "skipped": dict(lk.skipped), "failed_attempts": dict(lk.failed_actions),
        "more": lk.more, "exhausted": lk.exhausted, "source": SOURCE, "region": view.scope.region,
        "cache": {"events": len(st.events), "pages": st.pages, "from_cache": lk.from_cache,
                  "read_at": dt.datetime.fromtimestamp(st.fetched_at, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                  if st.fetched_at else None},
    }


def _text(view: View, lk: Lookup, rows: list[Action], cont: bool = False, long: bool = False) -> str:
    """The table, then one line saying the window and scope, with a terse
    note only when something was left out (failed attempts, pages not read),
    and the source."""
    scope = view.scope
    lines: list[str] = []
    if rows:
        lines += table(rows, resource=scope.level != "resource", error=view.failed, prefer=scope.type_name, long=long)
        lines.append("")
    parts = [f"{view.window}; {scope.label}"]
    if cont and not rows and not lk.more:
        parts.append("no more")
    other = lk.skipped.get("scope", 0) + lk.skipped.get("filter", 0)
    if other and not rows:   # an empty table says what was looked at
        parts.append(f"{other} not matching")
    failed = lk.skipped.get("failed", 0)
    if failed:
        parts.append(f"{failed} failed not shown (--failed)")
    if lk.note:
        parts.append("request budget used up")
    if lk.more:
        parts.append("more: history --next")
    lines.append("; ".join(parts))
    lines.append(f"Source: {SOURCE}")
    return "\n".join(lines)


def table(rows: list[Action], *, resource: bool, error: bool, prefer: str | None, long: bool = False) -> list[str]:
    """Aligned columns, two spaces apart, the header in capitals; with
    `long`, every resource the action touched on an indented line below it."""
    zone = dt.datetime.now().astimezone().tzname() or "local"
    cols = [f"DATE-TIME ({zone})", "ACTION", "USER", "INTERFACE"] + (["RESOURCE"] if resource else []) \
        + (["ERROR"] if error else [])
    cells = []
    for r in rows:
        row = [f"{r.time.astimezone():%Y-%m-%d %H:%M:%S}", r.action, r.user, r.interface]
        if resource:
            row.append(r.resource(prefer))
        if error:
            row.append(r.error or "")
        cells.append([_fit(c, WIDTHS.get(name.split(" ")[0])) for c, name in zip(row, cols)])
    widths = [max(len(c[i]) for c in [cols, *cells]) for i in range(len(cols))]
    out = []
    for n, row in enumerate([cols, *cells]):
        out.append("  ".join(c.ljust(w) if i < len(cols) - 1 else c for i, (c, w) in enumerate(zip(row, widths))).rstrip())
        if long and n > 0 and rows[n - 1].resources:
            out.append("    " + ", ".join(f"{short_name(name)} ({rtype.rsplit('::', 1)[-1]})"
                                          for rtype, name in rows[n - 1].resources))
    return out


def _fit(text: str, width: int | None) -> str:
    return text if width is None or len(text) <= width else text[: width - 1] + "…"


HISTORY = Command(
    "history",
    "history [-l] [PATH] [--since 24h] [--action A] [--user U] [--limit N] [--next]",
    "the cloud actions recorded here, newest first (CloudTrail): time, action, user,\n"
    "interface, resource (-l: every resource touched); also --until, --interface,\n"
    "--scope region|service|type|resource, --failed (failed attempts too)",
    run,
    spec=ArgSpec(short={"l": "long"}, long={"--next": "next", "--failed": "failed", "--long": "long",
                                            "--refresh": "refresh"},
                 values={"--scope": "scope", "--since": "since", "--until": "until", "--action": "action",
                         "--user": "user", "--interface": "interface", "--limit": "limit"}),
)
