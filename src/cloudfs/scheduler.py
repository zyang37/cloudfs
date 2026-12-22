"""One background scheduler for shell and serve sessions.

The scheduler keeps a table of available reads and chooses which one to run
when a background request slot is free.

The core is plain data and arithmetic, with the clock passed in: no thread,
no index, no AWS (tests/test_heat_core.py).

- A `Unit` is one read the reader can make and one timestamp in the index:
  a directory's listing ("scan"), a resource's record ("props"), or a static
  directory, whose "read" is naming its fixed children and costs no request
  ("static").
- `Activity` is where the agent is: its working directory and the
  directories its last commands named. `heat` is 1 there and halves with
  each step of tree distance; a named directory's heat fades with time.
- `need` is 1 for what was never read, 0 right after a read, and rises with
  age. `priority = (EPSILON + heat) * need`.
- `Table.plan` says what is due now, in three classes (`Picker` takes them
  in turn): *pinned*, the directories the agent is in or just named,
  re-read before they expire; *coverage*, every `coverage_every`-th read,
  for what was never read, oldest first; *scored*, the rest, best priority
  first. Learned mode orders this last class by expected time saved per request,
  keeping heat order for ties. `Picker` keeps them in one queue per set of services, so what has
  to wait for a service's rate is passed over without a look.
- A `Bucket` is one request rate: tokens refill at `rate` a second, a
  throttle halves the rate, successes bring it back. There is one per
  service and region (`bucket_of`): that is how the services' own limits are
  counted, and seventeen regions of one service are seventeen endpoints.
  Cloud Control's limit is the whole account's, so it has one bucket, at its
  own rate (`cc_rate`).

The driver (`Scheduler`) has the calls the shell makes on prefetch.Lookahead,
so a session takes either. One thread owns the table. It reads through the
shared ReadEngine on a pool of its own (`width` reads at once, at most
`cc_width` of them Cloud Control's, so a command never finds every Cloud
Control slot taken), each read under a budget of its own, pinned to the
index epoch it began in. A ranking is
made at most every `plan_every` seconds (at once when the agent moves) and
used up a few units at a time in between.

Every path a listing or a static directory names is in the table.

A command cancels in-flight background reads. The scheduler resumes when the
command ends unless it wrote, in which case it waits for the next command.

The reader's rule stays the only freshness rule: the time a unit carries
(`Unit.hint`) only ranks it, and the index is asked before any request.
Requests are logged in the phases look-ahead uses: "lookahead" for a first
read, "refresh" for a re-read.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from . import paths
from .guard import Budget, BudgetExceeded, Cancelled, GuardError
from .learned import Learned
from .model import Kind, NodeError, Status
from .nodes import Node, ResourceNode
from .pool import Pool
from .prefetch import Signal, cached_listing, refreshable, scannable
from .service_apis import CLOUD_CONTROL

if TYPE_CHECKING:
    from .vfs import VFS


class PrefetchPolicy(StrEnum):
    """--prefetch: what to read ahead. nearby ranks by heat alone, learned adds
    what this account's browsing opened next, off reads nothing."""
    nearby = "nearby"
    learned = "learned"
    off = "off"


HEAT = "heat"  # the key state() saves the heat sources under (sessions saved before nearby kept it)
CC_BUSY = 1.0  # seconds a unit that waits for a Cloud Control slot asks for (a read coming back comes sooner)


# --------------------------------------------------------------------------
# Core: plain data and arithmetic, the clock passed in
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Config:
    """Prefetch priorities, request limits and scheduling intervals."""

    ttl: float = 60.0            # T: seconds an observation stays fresh (the session's --ttl)
    epsilon: float = 0.05        # what a completely cold unit still scores
    rho: float = 0.5             # heat kept per step of tree distance
    tau: float = 120.0           # seconds for a named directory's heat to fall to 1/e
    touches: int = 8             # named directories remembered, the latest
    refresh_at: float = 0.8  # of the TTL: when a pinned directory is re-read (before it expires)
    pin_weight: float = 0.5      # a named directory is pinned while its weight is at least this
    pinned: int = 5              # directories kept fresh at most
    coverage_every: int = 10     # every this many reads, one goes to what was never read (0: none reserved)
    rate: float = 2.0            # requests a second to one service in one region (bucket_of)
    burst: float = 2.0           # requests such a bucket may send at once after a pause
    cc_rate: float | None = None  # requests a second to Cloud Control, the whole account's (None: `rate`)
    width: int = 2               # background reads in flight
    cc_width: int | None = None  # ... of which Cloud Control's, at most (None: no share of its own)
    refresh_pages: int = 3       # a longer listing is not re-read in the background (pinned ones are)
    idle_stop: float = 600.0     # seconds after the last command the scheduler goes on (0: no end)
    backoff: float = 30.0        # seconds before a failed read is tried again, doubling
    slow: float = 600.0          # the longest back-off; and how often a denied or missing unit is looked at
    static_ttl: float = 300.0    # seconds before a static directory that could not be named is tried again
    static_heat: float = 0.25    # a static directory colder than this (over two steps away) waits for coverage
    job_calls: int = 8           # requests one read may take, at least
    batch: int = 64              # steps that send nothing (cache hits, static directories) before ranking again
    replan_idle: float = 0.25    # seconds before ranking again when slots stand free and there is news
    #                              (doubling, up to plan_every, while such a ranking finds nothing to start)
    plan_every: float = 2.0      # seconds a ranking is used before the table is ranked again (sooner when the
    #                              agent moves, or when it has nothing left to offer and there is news)
    heat_every: float = 5.0      # seconds the heat of every unit is reused (a named directory's fades by 4% in 5 s)
    cold_batch: int = 16         # static directories far from the agent named at once, with capacity to spare
    tick: float = 0.05           # the shortest sleep: several reads coming back are taken in together


def segments(path: str) -> tuple[str, ...]:
    return tuple(paths.split(path))


def distance(a: tuple[str, ...], b: tuple[str, ...]) -> int:
    """Steps between two paths in the tree: up to their common directory and down."""
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return len(a) + len(b) - 2 * n


@dataclass(eq=False)
class Unit:
    """One read the scheduler knows it could make. `hint`: when the index
    last had it read, as the scheduler last saw (None: never). It only ranks
    the unit; the reader is asked before a request is sent."""

    kind: str                    # "scan" | "props" | "static"
    path: str                    # canonical
    seq: int = 0                 # registration order: the tie-break, and coverage's order
    node: Any = None             # the Node to read (nothing in the core looks inside)
    hint: float | None = None
    ready_at: float = 0.0        # not before: a retry after a failure, a slow second look
    in_flight: bool = False
    cc_slot: bool = False        # in flight, and holding one of Cloud Control's slots (Config.cc_width)
    done: bool = False           # a static directory whose children were named: they are fixed, so never again
    failures: int = 0
    expanded: float | None = None       # the listing time its children were last registered from
    clients: frozenset = frozenset()    # the buckets its reads took from (bucket_of): what it waits for
    guess: frozenset = frozenset()      # until it was read once: the bucket its type most likely asks
    segs: tuple[str, ...] = ()
    _dist: tuple[int, ...] = field(default=(), repr=False)
    _version: int = field(default=-1, repr=False)
    _heat: float = field(default=0.0, repr=False)
    _weights: Any = field(default=None, repr=False)  # the weights list `_heat` was computed with

    @property
    def key(self) -> tuple[str, str]:
        return (self.kind, self.path)


class Activity:
    """Where the agent is: the working directory (weight 1, always) and the
    directories its commands named, each with the time it was last named
    (weight exp(-(now - t) / tau)). The only source of heat."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.cwd: str | None = None
        self.touched: dict[str, float] = {}  # path -> when last named, the latest last
        self.version = 0                     # bumped when the list of sources changes
        self._segs: list[tuple[str, ...]] = []
        self._pow = [cfg.rho ** d for d in range(64)]

    def _changed(self) -> None:
        self.version += 1
        self._segs = [segments(p) for p in self.sources()]

    def sources(self) -> list[str]:
        """The working directory first (when there is one), then the named
        directories, in the order `weights` gives theirs."""
        return ([self.cwd] if self.cwd is not None else []) + list(self.touched)

    def move(self, cwd: str | None) -> None:
        if cwd != self.cwd:
            self.cwd = cwd
            self._changed()

    def touch(self, path: str, now: float) -> None:
        """A command named the directory at `path`."""
        self.touched.pop(path, None)
        self.touched[path] = now
        while len(self.touched) > self.cfg.touches:
            del self.touched[next(iter(self.touched))]  # the one named longest ago
        self._changed()

    def forget(self, now: float) -> None:
        """Drop the named directories whose heat has faded below what a cold unit scores."""
        faded = [p for p, t in self.touched.items() if self.weight(t, now) < self.cfg.epsilon]
        for p in faded:
            del self.touched[p]
        if faded:
            self._changed()

    def clear(self) -> None:
        self.cwd, self.touched = None, {}
        self._changed()

    def weight(self, at: float, now: float) -> float:
        return math.exp(-max(0.0, now - at) / self.cfg.tau) if self.cfg.tau > 0 else 0.0

    def weights(self, now: float) -> list[float]:
        return ([1.0] if self.cwd is not None else []) + [self.weight(t, now) for t in self.touched.values()]

    def heat(self, unit: Unit, weights: list[float]) -> float:
        """max over the sources of weight * rho ** distance: in [0, 1]. The
        maximum, so that many weak signals do not add up. Asked again with
        the very same `weights` list, a unit's heat is not computed twice."""
        if unit._version != self.version:
            unit._dist = tuple(distance(unit.segs, s) for s in self._segs)
            unit._version = self.version
        elif unit._weights is weights:
            return unit._heat
        best, pw, last = 0.0, self._pow, len(self._pow) - 1
        for w, d in zip(weights, unit._dist):
            h = w * pw[d if d < last else last]
            if h > best:
                best = h
        unit._heat, unit._weights = best, weights
        return best

    def hottest(self, now: float) -> list[tuple[str, float]]:
        """The directories to keep fresh, best first: the working directory,
        then the named ones still at `pin_weight`; `pinned` at most."""
        named = [(p, self.weight(t, now)) for p, t in self.touched.items() if p != self.cwd]
        named = sorted((x for x in reversed(named) if x[1] >= self.cfg.pin_weight), key=lambda x: -x[1])
        out = ([(self.cwd, 1.0)] if self.cwd is not None else []) + named
        return out[:self.cfg.pinned]

    def dump(self) -> dict:
        return {"cwd": self.cwd, "touched": [[p, t] for p, t in self.touched.items()]}

    def load(self, state: Any) -> None:
        """Take a `dump()` back; anything else leaves it as it is."""
        if not isinstance(state, dict):
            return
        try:
            touched = {str(p): float(t) for p, t in state.get("touched", [])[-self.cfg.touches:]}
        except (TypeError, ValueError):
            return
        self.touched = touched
        self.cwd = state.get("cwd") if isinstance(state.get("cwd"), str) else self.cwd
        self._changed()


@dataclass
class Plan:
    """What is due now. A unit may be in more than one list; `Picker` gives
    it once."""

    pinned: list[Unit]           # the directories to keep fresh that are due, hottest first
    scored: list[Unit]           # everything due, best priority first
    coverage: list[Unit]         # of those, what was never read, oldest first
    next_due: float | None       # when the next unit that is not due yet will be (None: nothing waits)


class Table:
    """Every unit the scheduler knows, by (kind, path)."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.units: dict[tuple[str, str], Unit] = {}
        self._seq = 0

    def __len__(self) -> int:
        return len(self.units)

    def get(self, kind: str, path: str) -> Unit | None:
        return self.units.get((kind, path))

    def add(self, kind: str, path: str, node: Any = None, hint: float | None = None) -> tuple[Unit, bool]:
        """The unit at (kind, path), and whether it is new. Finding one again
        changes nothing: not its place in the order, not what is known of it."""
        unit = self.units.get((kind, path))
        if unit is not None:
            return unit, False
        unit = Unit(kind, path, self._seq, node, hint, segs=segments(path))
        self._seq += 1
        self.units[unit.key] = unit
        return unit, True

    def clear(self) -> None:
        self.units = {}

    def due(self, unit: Unit, pinned: bool = False) -> float:
        """When `unit` is next worth a look: now if it was never read, else
        when what was read expires (a pinned one: at `refresh_at` of the
        TTL, so it never does), and not before `ready_at`."""
        if unit.hint is None:
            return unit.ready_at
        if unit.kind == "static":
            life = self.cfg.static_ttl
        else:
            life = self.cfg.ttl * (self.cfg.refresh_at if pinned else 1.0)
        return max(unit.ready_at, unit.hint + life)

    def plan(self, activity: Activity, now: float, pinned: Iterable[tuple[str, str]] = (),
             weights: list[float] | None = None) -> Plan:
        """Rank what is due at `now`. `pinned`: the keys of the units to keep
        fresh, hottest first. Ties: registered first, then by path.
        `weights`: the sources' weights to use (default: those at `now`); a
        caller that passes the same list again reuses every unit's heat.

        One pass over the table, written flat: this is the scheduler's
        inner loop (thousands of units, about once a second)."""
        cfg = self.cfg
        ttl, eps, static_ttl, early = cfg.ttl, cfg.epsilon, cfg.static_ttl, cfg.ttl * cfg.refresh_at
        pins = {k: i for i, k in enumerate(pinned)}
        if weights is None:
            weights = activity.weights(now)
        heat = activity.heat
        due_pinned: list[tuple[int, Unit]] = []
        scored: list[tuple[float, int, str, Unit]] = []
        coverage: list[tuple[int, Unit]] = []
        next_due: float | None = None
        for unit in self.units.values():
            if unit.in_flight or unit.done:
                continue
            hint = unit.hint
            pin = pins.get(unit.key) if pins else None
            if hint is None:
                at = unit.ready_at
            else:  # `due`, inline
                at = hint + (static_ttl if unit.kind == "static" else early if pin is not None else ttl)
                if unit.ready_at > at:
                    at = unit.ready_at
            if at > now:
                if next_due is None or at < next_due:
                    next_due = at
                continue
            if hint is None:
                score = eps + heat(unit, weights)
                coverage.append((unit.seq, unit))
            else:
                age = now - hint if now > hint else 0.0
                score = (eps + heat(unit, weights)) * (age / (age + ttl) if age + ttl > 0 else 1.0)
            scored.append((-score, unit.seq, unit.path, unit))  # seq is unique: the unit itself is never compared
            if pin is not None:
                due_pinned.append((pin, unit))
        scored.sort()
        due_pinned.sort(key=lambda x: x[0])
        coverage.sort(key=lambda x: x[0])
        return Plan([u for _, u in due_pinned], [x[3] for x in scored], [u for _, u in coverage], next_due)


class Picker:
    """The units of a plan, one at a time, each once: the pinned ones first;
    then the best scored one, except that every `every`-th read goes to the
    oldest unit never read. `sent()` counts a read, so a turn that sent
    nothing (a cache hit, a static directory) stays with its class:
    coverage's turn is not spent on a hit.

    `key`: what a unit has to wait for (the services whose request rate it
    is under). Units are kept in one queue per key, so that `next(ready)`
    passes over everything that has to wait without looking at each unit:
    it gives the best unit among the queues whose key `ready` accepts, and
    the others stay where they are for a later call. Without `key` there is
    one queue and this is plain order."""

    CLASSES = ("pinned", "scored", "coverage")

    def __init__(self, plan: Plan, every: int, sent: int = 0, key: Any = None):
        self.plan = plan
        self.every = every
        self.count = sent  # reads sent so far in the session
        self._seen: set[tuple[str, str]] = set()
        self._queues: dict[str, dict[Any, deque]] = {}
        for name in self.CLASSES:
            queues: dict[Any, deque] = {}
            for rank, unit in enumerate(getattr(plan, name)):
                k = key(unit) if key is not None else None
                q = queues.get(k)
                if q is None:
                    q = queues[k] = deque()
                q.append((rank, unit))
            self._queues[name] = queues

    def _heads(self, name: str) -> Iterator[tuple[Any, deque]]:
        """The queues of a class that still hold a unit not given yet."""
        queues, seen = self._queues[name], self._seen
        for k in list(queues):
            q = queues[k]
            while q and q[0][1].key in seen:
                q.popleft()
            if q:
                yield k, q
            else:
                del queues[k]

    def _take(self, name: str, ready: Any = None) -> Unit | None:
        best = None
        for k, q in self._heads(name):
            if (best is None or q[0][0] < best[0][0]) and (ready is None or ready(k)):
                best = q
        if best is None:
            return None
        _, unit = best.popleft()
        self._seen.add(unit.key)
        return unit

    def coverage_turn(self) -> bool:
        return self.every > 0 and (self.count + 1) % self.every == 0

    def next(self, ready: Any = None) -> tuple[Unit, str] | None:
        """The next unit and the class whose turn it was. `ready(key)`: whether
        units waiting for `key` may be read now (default: all)."""
        order = ["pinned", "coverage", "scored"] if self.coverage_turn() else ["pinned", "scored"]
        for name in order:
            unit = self._take(name, ready)
            if unit is not None:
                return unit, name
        return None

    def waiting(self) -> set:
        """The keys that units not given yet are waiting for."""
        return {k for name in self.CLASSES for k, _ in self._heads(name)}

    def sent(self) -> None:
        self.count += 1

    def __iter__(self) -> Iterator[tuple[Unit, str]]:
        while (x := self.next()) is not None:
            yield x


class Bucket:
    """One service's request rate. A request takes a token; tokens come back
    at `rate` a second, `burst` at most. A read is started only when there
    is a whole token; what it then sends is taken whatever the level, so a
    read of several requests leaves a debt the next one waits out. A
    throttle halves the rate (not below an eighth of the base); each request
    that went well gives a sixteenth of the base back."""

    def __init__(self, rate: float, burst: float = 1.0):
        self.base = self.rate = max(rate, 1e-6)
        self.burst = max(1.0, burst)
        self.level = self.burst
        self._at: float | None = None

    def _fill(self, now: float) -> None:
        if self._at is not None and now > self._at:
            self.level = min(self.burst, self.level + (now - self._at) * self.rate)
        self._at = now

    def ready(self, now: float) -> bool:
        self._fill(now)
        return self.level >= 1.0

    def wait(self, now: float) -> float:
        """Seconds until a read may start (0: now)."""
        self._fill(now)
        return max(0.0, (1.0 - self.level) / self.rate)

    def take(self, now: float, n: float = 1.0) -> None:
        self._fill(now)
        self.level -= n

    def throttled(self) -> None:
        self.rate = max(self.base / 8, self.rate / 2)

    def ok(self) -> None:
        self.rate = min(self.base, self.rate + self.base / 16)


# --------------------------------------------------------------------------
# Driver
# --------------------------------------------------------------------------
# Error codes that mean "too many requests" (errors.TRANSIENT_CODES has these among others).
THROTTLES = frozenset({"ThrottlingException", "Throttling", "ThrottledException", "TooManyRequestsException",
                       "RequestLimitExceeded", "SlowDown", "RequestThrottled"})
NAMED = 32  # the paths of one command the scheduler looks at
READS = 256  # the reads of one command it takes note of


@dataclass(frozen=True)
class Snapshot:
    """The table at one moment, as the scheduler last saw each path (its
    unit's `hint`; the index may know more until the next check). Static
    directories are counted apart: their children are fixed, so there is
    nothing to fetch."""

    paths: int                 # paths that take a request to fetch (listings, resource records)
    static: int                # static directories, besides
    fetched: int               # of the paths, fetched at least once
    fresh: int                 # of the paths, fetched less than a TTL ago
    average_age: float | None  # seconds since the fetch, over the fetched ones (None: nothing fetched)
    in_flight: int             # fetches running
    due: int                   # paths not in flight that want a fetch now: never fetched, or expired
    state: str
    policy: str = PrefetchPolicy.nearby

    @staticmethod
    def _share(n: int, of: int) -> str:
        return f"{100 * n / of:.0f}%" if of else "-"

    def line(self) -> str:
        age = "-" if self.average_age is None else f"{self.average_age:.0f} s"
        return (f"prefetch {self.policy}: {self.paths} paths (+{self.static} static dirs): "
                f"{self._share(self.fetched, self.paths)} fetched, {self._share(self.fresh, self.paths)} fresh, "
                f"avg age {age}; {self.in_flight} in flight, {self.due} due; {self.state}")



def bucket_of(service: str, region: str | None) -> str:
    """Whose rate a request counts against: the service's in that region
    ("ec2@us-east-2"), as the services count their own limits. Cloud
    Control's limit is one for the account, whatever the region."""
    return service if service == CLOUD_CONTROL or not region else f"{service}@{region}"


def _guess(unit: Unit, reads) -> frozenset:
    """The bucket a unit never read will most likely ask: the service's own
    where its module reads it itself, else whoever the session's read path
    (`reads`: ctx.reads) says answers: Cloud Control, or with --service-apis the
    service whose API is asked first."""
    rdef = getattr(unit.node, "rdef", None)
    if rdef is None:
        return frozenset()
    region = getattr(unit.node, "region", None)
    props = unit.kind == "props"
    if (rdef.get if props else rdef.list_page) is not None:
        return frozenset({bucket_of(rdef.service, region)})
    return frozenset({bucket_of(reads.answered_by(rdef, region, "read" if props else "list"), region)})


def _waits_for(unit: Unit) -> frozenset:
    """What a unit waits for (Picker's key): the buckets its reads take
    from, as learned from its last read, else guessed from its type."""
    return unit.clients or unit.guess


@dataclass
class _Run:
    """One stretch between two commands: what its reads are cancelled by and
    which index epoch they belong to."""

    cancel: threading.Event
    epoch: int
    command: int


class Scheduler:
    """The background scheduler of one session. The calls the shell makes are those
    of prefetch.Lookahead; see the module's text for what each one means here.

    `enabled`: False, or policy off, disables background reads. The other keywords are
    `Config` fields; `ttl` is the session's unless given."""

    def __init__(self, vfs: VFS, *, enabled: bool = True, config: Config | None = None,
                 policy: str = PrefetchPolicy.nearby, **overrides: Any):
        self.vfs = vfs
        ctx = vfs.ctx
        cfg = replace(config or Config(ttl=ctx.ttl), **overrides)
        self.cfg = cfg
        self.policy = PrefetchPolicy(policy)
        self.enabled = enabled and ctx.ttl > 0 and self.policy != PrefetchPolicy.off
        self.learned = Learned() if self.policy == PrefetchPolicy.learned else None
        self._command = ""
        self.table = Table(cfg)
        self.activity = Activity(cfg)
        self.buckets: dict[str, Bucket] = {}       # by bucket_of(service, region)
        # --- owned by the scheduler's thread --------------------------------
        self._dirs: dict[str, Node] = {}          # the directories of the heat sources, by path
        self._pins: dict[tuple[str, str], Node] = {}  # unit key -> the directory to re-read for it
        self._flying = 0
        self._flying_cc = 0                       # of them, the reads that go to Cloud Control (cfg.cc_width)
        self._sent = 0                            # reads started (coverage's count)
        # The ranking in use (see _step): made at most every `plan_every` seconds unless something
        # calls for a new one, and consumed a few units at a time in between.
        self._picker: Picker | None = None
        self._planned_at = 0.0                    # time.monotonic()
        self._planned_for: _Run | None = None
        self._next_due: float | None = None       # when a unit that was not due at the ranking will be
        self._stale = True                        # the agent moved or read: rank again now
        self._hungry = False                      # slots stood free with news waiting: rank again soon ...
        self._idle_gap = cfg.replan_idle          # ... this soon: longer while such rankings start nothing
        self._dirty = False                       # units were registered since the ranking
        self._cold: list[Unit] = []               # static directories the ranking gave that are too far to name yet
        self._weights: list[float] = []           # the heat sources' weights every unit's heat is cached under
        self._weights_at = (-1, 0.0)              # (Activity.version, time.monotonic()) they were taken at
        # --- shared -----------------------------------------------------------
        self._inbox: deque = deque()              # what happened, for the scheduler's thread
        self._signal = threading.Event()          # something is in the inbox, or the state changed
        self._quiet = threading.Event()           # nothing to do right now (see wait)
        self._quiet.set()
        self._news = threading.Lock()             # guards _ticket and _quiet together
        self._ticket = 0                          # bumped by whatever gives the scheduler something to look at
        self._gate = threading.Lock()             # starting a read and stopping the run exclude each other
        self._run: _Run | None = None             # None: paused
        self._closed = False
        self._thread: threading.Thread | None = None
        self._pool: Pool | None = None
        self._local = threading.local()           # .unit: the unit a pool worker is reading
        self._last_command = time.monotonic()
        self._state = "paused"
        self._was = "paused"                      # the state the command now running found it in (--debug)
        # --- the command now running (the command's thread only) --------------
        self._named: list[str] = []
        self._shown: list[Node] = []
        self._reads: dict[tuple[str, str], None] = {}  # what it read or asked the cache for (its pool workers too)
        self._collecting = False
        self._lock = threading.Lock()
        if self.enabled:
            ctx.guard.listeners.append(self)
            vfs.reader.on_demand = self._demand

    # --- what the shell calls -----------------------------------------------------
    def cancel(self) -> None:
        """A command starts (or the session ends): stop the reads in flight at
        their next request and start none until `resume`."""
        self._was = self._state
        with self._gate:
            run, self._run = self._run, None
        if run is not None:
            run.cancel.set()
            self._state = "paused"
            self._wake()

    def begin_command(self, command: str = "") -> None:
        self._command = command
        self._named, self._shown, self._reads, self._collecting = [], [], {}, True

    def _demand(self, kind: str, path: str) -> None:
        """ReadEngine.on_demand: a command asks for a listing or a record
        (answered from the cache or not). When the command ends the unit is
        looked at afresh: what the command read need not be read again, and
        what the scheduler had given up on for a while is worth another try."""
        if self._collecting and len(self._reads) < READS and self.vfs.ctx.guard.phase == "command":
            self._reads[(kind, path)] = None

    def named(self, path: str) -> None:
        """A path the command now running named (Shell.abs_path)."""
        if len(self._named) < NAMED and path not in self._named:
            self._named.append(path)

    def start(self, signal: Signal) -> None:
        """A command showed a directory. Counted when the command ends well
        (finish_command); outside a command, at once."""
        if signal.listing.status != Status.OK:
            return
        self._shown.append(signal.node)
        if not self._collecting:
            self.finish_command(True, cwd=signal.node.path)

    def finish_command(self, success: bool, clear: bool = False, *, cwd: str | None = None,
                       wrote: bool = False) -> None:
        """A command ended. `clear`: forget everything. After one that went
        well and wrote nothing, the directories it named and showed become
        heat and the scheduler goes on. One that failed changes nothing
        (the shell's `resume` carries on). After one that wrote, nothing is
        read until the next command: what would be read is what just changed."""
        named, shown, reads = self._named, self._shown, self._reads
        self._named, self._shown, self._reads, self._collecting = [], [], {}, False
        if not self.enabled:
            return
        if clear:
            if self.learned is not None:
                with self._lock:
                    self.learned = Learned()
            self._post(("clear",))
            return
        if reads:
            self._post(("read", reads))
        if not success or wrote:
            return
        if self.learned is not None:
            context = (self._command, shown[-1].path) if shown else None
            with self._lock:
                self.learned.observe(next(iter(reads), None), context)
        self._post(("activity", self._resolve(cwd) if cwd else None, self._directories(named), shown,
                    self.vfs.ctx.now()))
        self.resume()

    def resume(self) -> None:
        """Go on reading (after a command that ended without a write)."""
        if not self.enabled or self._closed:
            return
        self._last_command = time.monotonic()
        ctx = self.vfs.ctx
        with self._gate:
            if self._run is None:
                self._run = _Run(threading.Event(), ctx.index.epoch, ctx.guard.command_no)
                self._state = "running"
        self._ensure_thread()
        self._wake()

    def wait(self, timeout: float | None = None) -> bool:
        """Until the scheduler has nothing to do right now: nothing is due
        that it may read, and nothing is in flight. It is paused, idle, or
        waiting for something to expire. (It never finishes: there is always
        a next re-read.) False: `timeout` seconds passed first."""
        if self._thread is None:
            return True
        return self._quiet.wait(timeout)

    def close(self) -> None:
        """The session ends: stop the thread and the pool, without waiting."""
        self._closed = True
        self.cancel()
        self._signal.set()
        with self._gate:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown()
        guard = self.vfs.ctx.guard
        if self in guard.listeners:
            guard.listeners.remove(self)

    def state(self) -> dict | None:
        """Save navigation state and any learned read history."""
        state = {HEAT: self.activity.dump()}
        if self.learned is not None:
            with self._lock:
                state["learned"] = self.learned.dump()
        return state

    def restore_state(self, state: dict | None) -> None:
        """A session taken up again (a served session started over its
        session file): the heat sources as they were, and it goes on reading
        at once, without waiting for a first command."""
        if isinstance(state, dict) and HEAT in state:
            if self.learned is not None:
                with self._lock:
                    self.learned = Learned.load(state.get("learned"))
            self._post(("restore", state[HEAT]))
            self.resume()

    def snapshot(self) -> Snapshot:
        """Table size, how much of it was fetched, how fresh it is (see Snapshot)."""
        now, ttl = self.vfs.ctx.now(), self.cfg.ttl
        units = list(self.table.units.values())
        pins = self._pins
        readable = [u for u in units if u.kind != "static"]
        ages = [max(0.0, now - u.hint) for u in readable if u.hint is not None]
        return Snapshot(paths=len(readable), static=len(units) - len(readable),
                        fetched=len(ages), fresh=sum(1 for a in ages if a < ttl),
                        average_age=sum(ages) / len(ages) if ages else None,
                        in_flight=sum(1 for u in readable if u.in_flight),
                        due=sum(1 for u in readable if not u.in_flight and self.table.due(u, u.key in pins) <= now),
                        state=self._state, policy=self.policy)

    def debug_line(self) -> str | None:
        """--debug: one line after each command (Shell._debug_summary). Its
        last word is what the scheduler was doing when the command arrived:
        a command always pauses it, so "paused" would say nothing."""
        return replace(self.snapshot(), state=self._was).line() if self.enabled else None

    # --- the guard tells it of every request (Guard.listeners) ---------------------
    def started(self, rec, pending: bool) -> None:
        """A request one of this scheduler's reads sent: counted, taken from
        its service's bucket, and remembered as a service the unit uses."""
        unit = getattr(self._local, "unit", None)
        if unit is None or not rec.sent:
            return
        if self.learned is not None:
            self._local.calls += 1
        key = bucket_of(rec.service, getattr(rec, "region", None))
        with self._lock:
            self._bucket(key).take(time.monotonic())
            if key not in unit.clients:
                unit.clients = unit.clients | {key}

    def finished(self, rec) -> None:
        """How it went (real clients only): a throttle slows its service down."""
        if getattr(self._local, "unit", None) is None:
            return
        with self._lock:
            bucket = self._bucket(bucket_of(rec.service, getattr(rec, "region", None)))
            if rec.outcome in THROTTLES:
                bucket.throttled()
            elif rec.outcome == "ok":
                bucket.ok()

    def _bucket(self, key: str) -> Bucket:
        b = self.buckets.get(key)
        if b is None:
            cfg = self.cfg
            rate = min(cfg.rate, cfg.cc_rate) if key == CLOUD_CONTROL and cfg.cc_rate is not None else cfg.rate
            b = self.buckets[key] = Bucket(rate, min(cfg.burst, max(1.0, rate)))
        return b

    # --- resolving, on the command's thread ----------------------------------------
    def _index_only(self):
        return self.vfs.ctx.scope(Budget(0, label="prefetch ranks from the index only"), "display")

    def _resolve(self, path: str) -> Node | None:
        with self._index_only():
            try:
                return self.vfs.resolve(path, "dir")
            except (NodeError, GuardError):
                return None

    def _directories(self, named: list[str]) -> list[Node]:
        """The directories the paths a command named are in: a directory is
        itself, a file its directory; what does not resolve without a request
        is left out."""
        out: list[Node] = []
        with self._index_only():
            for logical in named:
                try:
                    node = self.vfs.resolve(logical, "any")
                    if node.kind == Kind.FILE:
                        node = self.vfs.resolve(paths.parent(node.path), "dir")
                except (NodeError, GuardError):
                    continue
                if node.kind in (Kind.DIR, Kind.RESOURCE):
                    out.append(node)
        return out

    def _post(self, event: tuple) -> None:
        self._inbox.append(event)
        self._wake()

    def _wake(self) -> None:
        """There is something for the scheduler's thread to look at."""
        with self._news:
            self._ticket += 1
            self._quiet.clear()
        self._signal.set()

    # --- the scheduler's thread ------------------------------------------------------
    def _ensure_thread(self) -> None:
        if self._thread is None and not self._closed:
            self._thread = threading.Thread(target=self._loop, name="cloudfs-prefetch", daemon=True)
            self._thread.start()

    def _loop(self) -> None:
        while not self._closed:
            self._signal.clear()
            ticket = self._ticket
            try:
                pause, settled = self._step()
            except Exception:  # noqa: BLE001 - best effort, like look-ahead: the session goes on without it
                pause, settled = 1.0, False
            if pause is not None and pause <= 0:
                continue
            if settled and self._flying == 0:
                with self._news:
                    if ticket == self._ticket:  # nothing new came in while it looked
                        self._quiet.set()
            self._signal.wait(pause)

    def _step(self) -> tuple[float | None, bool]:
        """Take in what happened, then start what may be started. Returns how
        long to sleep when nothing else wakes it (None: until something
        does), and whether nothing is left that it may do now (`wait`).

        The table is not ranked on every call: a ranking (`_replan`) is kept
        and consumed a few units at a time, and a unit whose service has no
        request to spare is passed over without being looked at (Picker). So
        a step costs about as much as what it starts, not as much as the
        table is long."""
        self._drain()
        run = self._run
        if run is None or self._closed:
            return None, True
        cfg, ctx = self.cfg, self.vfs.ctx
        left = None
        if cfg.idle_stop > 0:
            left = self._last_command + cfg.idle_stop - time.monotonic()
            if left <= 0:
                self._state = "idle"
                return None, True
        self._state = "running"
        now, mono = ctx.now(), time.monotonic()
        picker = self._picker
        if (picker is None or self._stale or self._planned_for is not run
                or mono - self._planned_at >= cfg.plan_every
                or (self._hungry and mono - self._planned_at >= self._idle_gap)
                or ((self._dirty or (self._next_due is not None and now >= self._next_due))
                    and not picker.waiting())):
            # Not on every expiry or registration: while this ranking still has units to offer,
            # what became due or known since waits for the next one (at most `plan_every`).
            ranked_idle = self._hungry
            picker = self._replan(now, mono, run)
        else:
            ranked_idle = False
        waits: dict[frozenset, float] = {}  # seconds each key's buckets ask for, looked up once a step

        def ready(key: frozenset) -> bool:
            if cfg.cc_width is not None and CLOUD_CONTROL in key and self._flying_cc >= cfg.cc_width:
                # Cloud Control's share of the slots is taken: one of those reads coming back wakes us.
                waits[key] = max(waits.get(key, 0.0), CC_BUSY)
                return False
            w = waits.get(key)
            if w is None:
                w = waits[key] = self._wait(key, mono)
            return w <= 0

        width = self._width()
        free_steps = started = 0
        while self._flying < width:
            if self._run is not run:
                return None, False  # a command arrived
            if free_steps >= cfg.batch:
                return 0.0, False   # come back at once: the thread's other duties first
            got = picker.next(ready)
            if got is None:
                break
            unit, turn = got
            if unit.kind == "static":
                if turn != "coverage" and self.activity.heat(unit, self._weights) < cfg.static_heat:
                    self._cold.append(unit)
                    continue
                self._expand_static(unit, now)
                free_steps += 1
                continue
            via = self._pins.get(unit.key)
            if self._fresh(unit, via, now):
                free_steps += 1
                continue
            if self._dispatch(unit, via, run):
                picker.sent()
                self._sent += 1
                started += 1
        else:
            return left, False  # no slot: a read coming back wakes us
        held = [waits[k] for k in picker.waiting() if waits.get(k, 0.0) > 0]
        if self._dirty and not held:
            return 0.0, False  # this ranking has nothing more to offer, and there are new units: rank again
        if self._cold and not started:
            # Slots stand free and nothing nearer may start now: coverage goes on, a few directories at
            # a time. What waits for a slow bucket (Cloud Control's, always) does not hold this back:
            # naming a directory costs no request, and its listings may well be another service's.
            self._cold.sort(key=lambda u: u.seq)
            for unit in self._cold[:cfg.cold_batch]:
                self._expand_static(unit, now)
            del self._cold[:cfg.cold_batch]
            return 0.0, False
        # Slots stand free, and there is news this ranking does not know (units registered, or due,
        # since it was made): rank again soon, not at `plan_every`. A listing that just came back
        # named resources whose records could be read now; with a wide pool, waiting two seconds for
        # each level of the tree is what the sweep of an account would spend its time on.
        news = self._dirty or (self._next_due is not None and now >= self._next_due)
        self._hungry = bool(news)
        if started:
            self._idle_gap = cfg.replan_idle
        elif ranked_idle:  # the news was nothing it may read now (Cloud Control's backlog, say): ask less often
            self._idle_gap = min(cfg.plan_every, 2 * self._idle_gap)
        pauses = [w for w in (min(held) if held else None,
                              self._next_due - now if self._next_due is not None and not news else None, left,
                              self._idle_gap - (mono - self._planned_at) if news else None) if w is not None]
        return (max(cfg.tick, min(pauses)) if pauses else None), not held and not self._cold and not self._dirty

    def _replan(self, now: float, mono: float, run: _Run) -> Picker:
        """Rank the table (Table.plan) and queue the result by what each unit waits for."""
        cfg = self.cfg
        self.activity.forget(now)
        self._repin(now)
        if self._weights_at[0] != self.activity.version or mono - self._weights_at[1] >= cfg.heat_every:
            self._weights = self.activity.weights(now)
            self._weights_at = (self.activity.version, mono)
        plan = self.table.plan(self.activity, now, list(self._pins), self._weights)
        if self.learned is not None:
            with self._lock:
                scores = self.learned.scores()
            plan.scored.sort(key=lambda unit: scores.get(unit.key, 1.0), reverse=True)
        self._picker = Picker(plan, cfg.coverage_every, self._sent, key=_waits_for)
        self._planned_at, self._planned_for, self._next_due = mono, run, plan.next_due
        self._stale = self._dirty = self._hungry = False
        self._cold = []
        return self._picker

    def _wait(self, key: frozenset, mono: float) -> float:
        """Seconds until every service in `key` has a request to spare (0: now)."""
        if not key:
            return 0.0
        with self._lock:
            return max(self._bucket(s).wait(mono) for s in key)

    def _width(self) -> int:
        return max(1, min(self.cfg.width, self.vfs.ctx.parallel))

    # --- taking in what happened -------------------------------------------------------
    def _drain(self) -> None:
        while self._inbox:
            event = self._inbox.popleft()
            what = event[0]
            if what == "done":
                self._done(*event[1:])
                continue
            self._stale = True  # the agent moved, read, cleared: the ranking in use is out of date
            if what == "activity":
                self._moved(*event[1:])
            elif what == "read":
                for key in event[1]:
                    unit = self.table.units.get(key)
                    if unit is not None and not unit.in_flight:
                        unit.hint, unit.ready_at, unit.failures = self._seen(unit), 0.0, 0
            elif what == "clear":
                self.table.clear()
                self.activity.clear()
                self._dirs, self._pins = {}, {}
            elif what == "restore":
                self.activity.load(event[1])
                if not self.table.units:
                    self._register(self.vfs.root)
                for path in self.activity.sources():
                    node = self._resolve(path)
                    if node is not None:
                        self._adopt(node)

    def _moved(self, cwd: Node | None, named: list[Node], shown: list[Node], now: float) -> None:
        """A command ended well: where the agent is now and what it named."""
        if not self.table.units:
            self._register(self.vfs.root)  # everything else is found from here, in its turn
        if cwd is not None:
            self.activity.move(cwd.path)
            self._adopt(cwd)
        for node in named:
            self.activity.touch(node.path, now)
            self._adopt(node)
        for node in shown:
            self._adopt(node)

    def _adopt(self, node: Node) -> None:
        """A directory the agent is in, named or was shown: its unit, what
        its cached listing names, and the directory above it (so what is
        beside it can be found)."""
        self._dirs[node.path] = node
        unit = self._register(node)
        if unit is not None and unit.kind != "static":
            self._expand(unit, node)
        if node.path != "/":
            parent = self._resolve(paths.parent(node.path))
            if parent is not None:
                self._register(parent)

    def _repin(self, now: float) -> None:
        """The units to keep fresh: those of the hottest directories that the
        keep-fresh rule allows (prefetch.refreshable), hottest first."""
        pins: dict[tuple[str, str], Node] = {}
        for path, _ in self.activity.hottest(now):
            node = self._dirs.get(path)
            if node is None or not refreshable(node):
                continue
            unit = self._register(node)
            if unit is not None and unit.kind != "static":
                pins.setdefault(unit.key, node)
        self._pins = pins

    # --- the table ------------------------------------------------------------------------
    def _unit_of(self, node: Node) -> tuple[str, Node] | None:
        """The unit that supplies `node`: a static directory is its own; a
        resource, or a listing made from a resource's record, is that record;
        any other directory look-ahead may scan is its listing, and so is
        the root. None: not the background's to read."""
        if node.static:
            return "static", node
        owner = node if isinstance(node, ResourceNode) else node.listed_from()
        if owner is not None:
            return "props", owner
        if scannable(node) or node.path == "/":  # the root: one request a session, and every region is under it
            return "scan", node
        return None

    def _register(self, node: Node) -> Unit | None:
        found = self._unit_of(node)
        if found is None:
            return None
        kind, owner = found
        unit, new = self.table.add(kind, owner.path, owner)
        if new:
            unit.hint = self._seen(unit)
            unit.guess = _guess(unit, self.vfs.ctx.reads)
            self._dirty = True
        return unit

    def _seen(self, unit: Unit) -> float | None:
        """When the index last had `unit` read, fresh or not (None: never)."""
        index = self.vfs.ctx.index
        if unit.kind == "props":
            rec = index.get_resource(unit.path)
            return rec.fetched_at if rec is not None else None
        if unit.kind == "scan":
            rec = index.get_scan(unit.path)
            return rec.scanned_at if rec is not None else None
        return unit.hint

    def _fresh(self, unit: Unit, via: Node | None, now: float) -> bool:
        """Ask the reader (the one freshness rule) whether `unit` needs no
        request now, and bring what the table knows of it up to date. A
        pinned unit (`via`: its directory) is due before it expires. A fresh
        answer that is not OK (denied, not found) is an answer too, looked at
        again only after `slow`."""
        cfg, reader = self.cfg, self.vfs.reader
        if unit.kind == "props":
            rec = reader.fresh_resource(unit.path)
            at = rec.fetched_at if rec is not None else None
        else:
            rec = reader.fresh_scan(unit.path, unit.node)
            at = rec.scanned_at if rec is not None else None
        if rec is None:
            unit.hint = self._seen(unit)
            return False
        unit.hint = at
        if rec.status != Status.OK:
            unit.ready_at = max(unit.ready_at, at + cfg.slow)
            return True
        if via is not None and now >= at + cfg.ttl * cfg.refresh_at:
            return False  # still fresh, and due its re-read
        self._expand(unit, via or unit.node)
        return True

    def _expand(self, unit: Unit, node: Node) -> None:
        """Register what the cached listing of `node` names, once per listing
        read (no request: the index only)."""
        lst = cached_listing(self.vfs.ctx, node)
        if lst is None or lst.scanned_at is None or lst.scanned_at == unit.expanded:
            return
        unit.expanded = lst.scanned_at
        self._children(node, lst.entries)

    def _expand_static(self, unit: Unit, now: float) -> None:
        """A static directory's "read": its fixed children, without a request.
        Once: they do not change. If they could not be named without a
        request, it is tried again after `static_ttl`."""
        with self._index_only():
            try:
                self._children(unit.node, unit.node.static_entries(self.vfs.ctx))
                unit.done = True
            except (NodeError, GuardError):
                pass
        unit.hint = now

    def _children(self, node: Node, entries: list) -> None:
        """Register the visible directories and resources in this listing."""
        ctx = self.vfs.ctx
        with self._index_only():
            for e in entries:
                if e.kind not in (Kind.DIR, Kind.RESOURCE) or e.hidden:
                    continue
                try:
                    child = node.child(ctx, paths.unescape(e.name), "dir")
                except (NodeError, GuardError):
                    continue
                self._register(child)

    # --- reading -------------------------------------------------------------------------------
    def _dispatch(self, unit: Unit, via: Node | None, run: _Run) -> bool:
        """Start the read of `unit` on the pool. False: left alone (a
        listing too long to re-read in the background, or a command arrived)."""
        cfg, ctx = self.cfg, self.vfs.ctx
        node = via or unit.node
        cost = 1
        if unit.kind == "scan" or via is not None:
            had = ctx.index.get_scan(node.path)
            pages = had.pages if had is not None and had.status == Status.OK else 1
            if via is None and pages > cfg.refresh_pages:
                unit.ready_at = ctx.now() + cfg.slow  # a command's to read; looked at again later
                return False
            cost = pages * max(1, node.scan_cost(ctx)) + (1 if unit.kind == "props" else 0)
        budget = Budget(max(cfg.job_calls, 2 * cost), label=self.policy, cancel=run.cancel, command=run.command,
                        session=False)
        phase = "lookahead" if unit.hint is None else "refresh"
        with self._gate:
            if self._run is not run or self._closed:
                return False
            if self._pool is None:
                self._pool = Pool(self._width(), "cloudfs-prefetch-read", ctx._worker)
            unit.in_flight = True
            self._flying += 1
            unit.cc_slot = CLOUD_CONTROL in _waits_for(unit)
            self._flying_cc += unit.cc_slot
            self._pool.submit(self._job, unit, via, budget, phase, run.epoch)
        return True

    def _job(self, unit: Unit, via: Node | None, budget: Budget, phase: str, epoch: int) -> None:
        """On a pool worker: one read, through the shared reader."""
        ctx = self.vfs.ctx
        stored_at, outcome = None, "failed"
        model = self.learned
        if model is not None:
            self._local.calls = 0
            start = time.monotonic()
        self._local.unit = unit
        try:
            with ctx.scope(budget, phase, epoch):
                stored_at = self._read(unit, via)
            outcome = "ok" if stored_at is not None else "failed"
        except Cancelled:
            outcome = "cancelled"
        except BudgetExceeded:
            outcome = "cut"
        except Exception:  # noqa: BLE001 - best effort: the unit is tried again later
            outcome = "failed"
        finally:
            self._local.unit = None
        if model is not None and outcome == "ok" and self._local.calls:
            seconds = (time.monotonic() - start) / self._local.calls
            if seconds > 0:
                with self._lock:
                    model.timings.append((unit.key, seconds))
        self._post(("done", unit, via, outcome, stored_at))

    def _read(self, unit: Unit, via: Node | None) -> float | None:
        """The reader's speculative reads: a resource's record; a first page
        for a directory never listed; else the whole listing again, replaced
        at once or not at all (ReadEngine.refresh), with the record it is
        made from."""
        reader, ctx = self.vfs.reader, self.vfs.ctx
        if unit.kind == "props" and via is None:
            return reader.prefetch(unit.node, "props")
        node = via or unit.node
        had = ctx.index.get_scan(node.path)
        if unit.kind == "props" or (had is not None and had.status == Status.OK):
            return reader.refresh(node)
        return reader.prefetch(node, "scan")

    def _done(self, unit: Unit, via: Node | None, outcome: str, stored_at: float | None) -> None:
        """A read came back (on the scheduler's thread)."""
        cfg, now = self.cfg, self.vfs.ctx.now()
        unit.in_flight = False
        self._flying -= 1
        self._flying_cc -= unit.cc_slot
        unit.cc_slot = False
        if self.table.units.get(unit.key) is not unit:
            return  # cleared meanwhile
        if outcome == "ok":
            unit.hint, unit.failures, unit.ready_at = stored_at, 0, 0.0
            self._expand(unit, via or unit.node)
        elif outcome == "cancelled":
            pass  # a command arrived: its turn comes again
        elif outcome == "cut":
            unit.failures += 1
            unit.ready_at = now + cfg.slow  # more requests than a background read may take
        else:
            unit.hint = self._seen(unit)
            unit.failures += 1
            unit.ready_at = now + min(cfg.slow, cfg.backoff * 2 ** (unit.failures - 1))


__all__ = ["HEAT", "CLOUD_CONTROL", "bucket_of",
           "Config", "Unit", "Activity", "Table", "Plan", "Picker", "Bucket", "Scheduler",
           "Snapshot",
           "distance", "segments"]
