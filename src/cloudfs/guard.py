"""Read-only enforcement, request budgets, and request events.

Every AWS request passes `Guard.check` through a botocore hook before it is sent.
The check refuses any operation that is not on the allowlist (so `GetObject`,
`ReceiveMessage` and every write fail before any request leaves the process),
charges the current budget and notifies request listeners.

The allowlist is the core set below plus what each service declares
(`ServiceDef.operations`, see cloudfs/services/): a service names the reads
it makes, and nothing else gets through.

Writes are a second set, `writes` (empty unless the session was started with
--write, which declares the three Cloud Control writes). An operation in it
passes only while the calling thread is inside a *write scope*
(`Ctx.scope(..., writes=True)`), which the shell opens for a command marked
`mutates` and for nothing else. The flag is per thread and is never inherited.
Nested scopes, pool workers and background reads have no write permission.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from botocore.exceptions import BotoCoreError, ClientError

if TYPE_CHECKING:
    from .nodes import ServiceDef

# (service as passed to boto3.client, OperationName): what the session itself
# needs, whatever services are loaded.
CORE_OPERATIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("sts", "GetCallerIdentity"),       # the account
        ("ec2", "DescribeRegions"),         # the root directory
        ("cloudformation", "DescribeType"), # Cloud Control type schemas
        ("cloudcontrol", "ListResources"),
        ("cloudcontrol", "GetResource"),
        ("cloudtrail", "LookupEvents"),            # `history`: the actions recorded in a region (trail.py)
    }
)


def allowlist(services: Iterable[ServiceDef]) -> frozenset[tuple[str, str]]:
    """The operations a session over `services` may send."""
    return CORE_OPERATIONS.union(*(s.operations for s in services))


def default_allowlist() -> frozenset[tuple[str, str]]:
    """The allowlist for every service CloudFS knows."""
    from .services import all_services  # the services import this module

    return allowlist(all_services())


class GuardError(Exception):
    """A request refused before it was sent."""


class OperationNotAllowed(GuardError):
    def __init__(self, service: str, operation: str, write: bool = False):
        if write:
            text = f"{service}:{operation} is a write: only push may send it"
        else:
            text = f"{service}:{operation} is not allowed: CloudFS is read-only and metadata-only"
        super().__init__(text)
        self.service, self.operation = service, operation


class BudgetExceeded(GuardError):
    def __init__(self, budget: Budget):
        what = "no requests allowed here" if budget.limit == 0 else f"request budget of {budget.limit} used up"
        super().__init__(f"{what} ({budget.label})")
        self.budget = budget


class Cancelled(GuardError):
    """Look-ahead stopped because the user moved on."""


@dataclass
class Budget:
    """Requests one command (or look-ahead) may send. Pool workers of one
    command share its budget, so `spend` checks and counts under a lock: the
    limit holds exactly however many threads spend at once.

    `session`: its requests also count against the session's cap
    (Guard.session_budget). False for the prefetch scheduler (scheduler.py),
    which reads for as long as the session is used and has a cap of its own:
    it must not use up what the session's commands may send."""

    limit: int
    label: str = "command"
    used: int = 0
    deadline: float | None = None  # time.monotonic() value
    cancel: threading.Event | None = None
    command: int | None = None     # the command this budget belongs to (for debug output)
    session: bool = True           # counts against the session's cap too
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)

    def check_cancelled(self) -> None:
        if self.cancel is not None and self.cancel.is_set():
            raise Cancelled("look-ahead cancelled")

    def spend(self) -> None:
        self.check_cancelled()
        with self._lock:
            if self.used >= self.limit:
                raise BudgetExceeded(self)
            if self.deadline is not None and time.monotonic() > self.deadline:
                raise BudgetExceeded(self)
            self.used += 1

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)


@dataclass
class CallRecord:
    service: str
    region: str
    operation: str
    params: dict[str, Any]
    allowlisted: bool
    sent: bool
    phase: str
    command: int
    error: str | None = None
    outcome: str | None = None  # real clients: "ok" or the error code, once the call returns
    ms: float | None = None     # real clients: how long the call took


# Parameters that carry a resource's whole settings (a Cloud Control write's):
# logged as a length, never as text, because a password may be in them.
OPAQUE_PARAMS = frozenset({"DesiredState", "PatchDocument"})


def _summarize(value: Any, depth: int = 0) -> Any:
    """Keep params small in the log: short strings, shallow structures."""
    if depth == 0 and isinstance(value, dict):
        return {k: f"<{len(v)} characters>" if k in OPAQUE_PARAMS and isinstance(v, str) else _summarize(v, 1)
                for k, v in value.items()}
    if isinstance(value, str):
        return value if len(value) <= 200 else value[:200] + "…"
    if isinstance(value, dict):
        if depth > 2:
            return "{…}"
        return {k: _summarize(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        if depth > 2:
            return "[…]"
        return [_summarize(v, depth + 1) for v in list(value)[:20]]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)


class Unit:
    """`unit = guard.unit()`, then `with unit:` around requests that together
    answer what one request would: only the first of them is counted against
    the budgets, in however many blocks. A record read from a service's own
    API takes up to four requests where Cloud Control's GetResource is one,
    and a command's budget must cut `grep` over a hundred of them where it
    cuts it over Cloud Control's, not sooner. Every request is still checked
    against the allowlist, stops when cancelled, and emits a request event."""

    def __init__(self, guard: Guard):
        self.guard, self.spent = guard, False

    def __enter__(self) -> Unit:
        self.guard._local.unit = self
        return self

    def __exit__(self, *exc) -> None:
        self.guard._local.unit = None


class Watch:
    """`w = guard.watch()` … `w.cut`: whether the budget has refused a request
    for the calling thread's work (its pool workers' included) since `w` was
    taken (used up, or cancelled because the user moved on), even where a
    node caught the refusal and carried on with what it had. What a cut step produced is not trusted: a listing that reads empty
    may just be unfinished."""

    def __init__(self, guard: Guard):
        self._guard = guard
        self._before = guard.refusals()

    @property
    def cut(self) -> bool:
        return self._guard.refusals() > self._before


class Guard:
    """Request guard shared by every client in a session.
    `allowlist`: None means every known service's operations. `writes`: the
    operations that change the cloud, sent only from a write scope; empty in
    a read-only session. `session_limit`: the requests the whole session may
    send; None: no cap of its own (a served session, serve.py, which runs an
    agent's commands for as long as the agent works: each command has its
    budget, as each `exec` process had)."""

    def __init__(self, allowlist: frozenset[tuple[str, str]] | None = None,
                 session_limit: int | None = 2000, writes: frozenset[tuple[str, str]] = frozenset()):
        self.allowlist = default_allowlist() if allowlist is None else allowlist
        self.writes = frozenset(writes)
        self.command_calls = 0
        self._lock = threading.Lock()
        self._local = threading.local()
        self.session_budget: Budget | None = \
            Budget(session_limit, label="session") if session_limit is not None else None
        self.command_no = 0
        # Objects with started(rec, pending) and finished(rec), e.g. debug.DebugLog.
        self.listeners: list[Any] = []

    def begin_command(self) -> None:
        with self._lock:
            self.command_no += 1
            self.command_calls = 0

    # --- per-thread budget and phase -------------------------------------
    def set_budget(self, budget: Budget | None, phase: str = "command", writes: bool = False) -> None:
        self._local.budget = budget
        self._local.phase = phase
        self._local.writes = bool(writes)

    @property
    def budget(self) -> Budget | None:
        return getattr(self._local, "budget", None)

    @property
    def phase(self) -> str:
        return getattr(self._local, "phase", "command")

    @property
    def writes_allowed(self) -> bool:
        """Whether the calling thread is inside a write scope."""
        return getattr(self._local, "writes", False)

    # --- requests the budget refused --------------------------------------
    def refusals(self) -> int:
        """How many requests the budget has refused for the calling thread's
        work so far, including work it handed to pool workers (Ctx.map adds
        theirs). Compare before and after a step to learn whether the budget
        cut it short, even when a node caught the refusal and carried on."""
        return getattr(self._local, "refused", 0)

    def add_refusals(self, n: int) -> None:
        if n:
            self._local.refused = self.refusals() + n

    def unit(self) -> Unit:
        """Requests to count as one against the budgets (see Unit)."""
        return Unit(self)

    def watch(self) -> Watch:
        """A marker to ask later whether the budget cut the work since short."""
        return Watch(self)

    # --- the check -------------------------------------------------------
    def check(self, service: str, region: str, operation: str, params: dict[str, Any] | None,
              pending: bool = False) -> CallRecord:
        """`pending`: the caller reports the result later with `finished`."""
        key = (service, operation)
        allowed = self.writes_allowed if key in self.writes else key in self.allowlist
        error = None
        try:
            if not allowed:
                raise OperationNotAllowed(service, operation, write=key in self.writes)
            unit = getattr(self._local, "unit", None)
            if unit is not None and unit.spent:  # counted already, with the unit's first request
                if self.budget is not None:
                    self.budget.check_cancelled()
            else:
                if self.budget is not None:
                    self.budget.spend()
                if self.session_budget is not None and (self.budget is None or self.budget.session):
                    with self._lock:
                        self.session_budget.spend()
                if unit is not None:
                    unit.spent = True

        except GuardError as exc:
            error = str(exc)
            if isinstance(exc, (BudgetExceeded, Cancelled)):  # a cancel cuts the work short too (Watch)
                self.add_refusals(1)
            self._notify(self._record(service, region, operation, params, allowed, False, error), False)
            raise
        rec = self._record(service, region, operation, params, True, True, None)
        self._notify(rec, pending)
        return rec

    def finished(self, rec: CallRecord, outcome: str, seconds: float, error: str | None = None) -> None:
        rec.outcome, rec.ms = outcome, round(seconds * 1000, 1)
        rec.error = error
        for listener in list(self.listeners):
            try:
                listener.finished(rec)
            except Exception:  # noqa: BLE001 - a listener never breaks a call
                pass

    def _notify(self, rec: CallRecord, pending: bool) -> None:
        for listener in list(self.listeners):
            try:
                listener.started(rec, pending)
            except Exception:  # noqa: BLE001
                pass

    def _record(self, service, region, operation, params, allowlisted, sent, error) -> CallRecord:
        with self._lock:
            budget = self.budget
            command = budget.command if budget is not None and budget.command is not None else self.command_no
            if sent and command == self.command_no:
                self.command_calls += 1
        return CallRecord(service=service, region=region, operation=operation, params=_summarize(dict(params or {})),
                          allowlisted=allowlisted, sent=sent, phase=self.phase, command=command, error=error)

    def attach(self, client, service: str, region: str) -> None:
        """Enforce on a real botocore client. `before-parameter-build` stashes the
        caller's params (for the log); `before-call` runs the check, so a refused
        operation raises before any request is signed or sent; `after-call` /
        `after-call-error` report the result and time (after retries)."""

        def stash(params, context=None, **_):
            if context is not None:
                context["cloudfs_params"] = dict(params)

        def check(model, context=None, **_):
            rec = self.check(service, region, model.name, (context or {}).get("cloudfs_params"), pending=True)
            if context is not None:
                context["cloudfs_call"] = (rec, time.monotonic())

        def done(http_response=None, parsed=None, context=None, **_):
            call = (context or {}).pop("cloudfs_call", None)
            if call is None:
                return
            err = (parsed.get("Error") or {}) if isinstance(parsed, dict) else {}
            status = getattr(http_response, "status_code", None)
            outcome = err.get("Code") or ("ok" if status is None or status < 300 else f"HTTP {status}")
            detail = str(ClientError(parsed, call[0].operation)) if err else None
            self.finished(call[0], str(outcome), time.monotonic() - call[1], error=detail)

        def failed(exception=None, context=None, **_):
            call = (context or {}).pop("cloudfs_call", None)
            if call is not None:
                detail = str(exception)
                if isinstance(exception, BotoCoreError) and exception.kwargs.get("error") is not None:
                    # Some botocore messages name the endpoint but omit the transport error.
                    cause = str(exception.kwargs["error"])
                    if cause not in detail:
                        detail += f" ({cause})"
                self.finished(call[0], type(exception).__name__, time.monotonic() - call[1], error=detail)

        client.meta.events.register("before-parameter-build.*.*", stash, unique_id="cloudfs-guard-stash")
        client.meta.events.register("before-call.*.*", check, unique_id="cloudfs-guard-check")
        client.meta.events.register("after-call.*.*", done, unique_id="cloudfs-guard-done")
        client.meta.events.register("after-call-error.*.*", failed, unique_id="cloudfs-guard-failed")
