"""Path resolution and the entry points commands use (look-ahead: prefetch.py).

`Ctx` is what nodes see: the AWS session, the Cloud Control backend, the
index, the reader (`ctx.reader`) and a few cached session facts. `VFS` turns
paths into nodes and nodes into listings and views:

- `resolve` walks a path structurally, following links, without listing the
  directories it passes through.
- `listing` lists a directory: static ones (regions, services, metrics/)
  through Discovery (discovery.py: which children are hidden as empty or not
  indexed), the rest through the ReadEngine (reader.py: freshness, pages,
  state updates). Its modes: visit (cd / ls) scans unless a fresh scan
  exists; cached never scans; refresh scans again; next appends pages.
- `directory_view`/`file_view` project known state into detached views
  (projection.py) that render.py formats; file reads go to `vfs.reader`.

Independent reads run at the same time on a session-wide thread pool
(`Ctx.map`): the emptiness checks of a static listing, the
directories of one wave of a walk, and look-ahead's tasks.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_EXCEPTION, wait
from contextlib import contextmanager
from typing import Any, TypeVar

from . import paths
from .cloudcontrol import CloudControl
from .discovery import PRESENT, Discovery
from .errors import classify
from .explorer import DISCOVERY, Explorer
from .guard import Budget, BudgetExceeded, Cancelled, Guard, GuardError
from .index import Index
from .model import Kind, Listing, NodeError, NotADirectory, Status, UsageError
from .nodes import GLOBAL, GLOBAL_SERVICES, Node, ResourceNode, RootNode, ServiceDef
from .pool import Pool
from .projection import Projection
from .reader import ReadEngine
from .relations import RESOURCE, TYPE, Relations
from .service_apis import Reads
from .views import DirectoryView, FileView, RelView

REGION_RE = re.compile(r"^[a-z]{2}(-gov|-iso[a-z]*)?-[a-z]+-\d+$")


T = TypeVar("T")
R = TypeVar("R")


class Ctx:
    def __init__(self, aws, index: Index, guard: Guard, services: list[ServiceDef], *, ttl: float = 60.0,
                 doc_ttl: float = 60.0, parallel: int = 1, service_apis: str = "off",
                 cache_namespace: str | None = None, explorer: bool = False):
        self.aws = aws
        self.index = index
        self.cache_namespace = cache_namespace
        self.guard = guard
        self.services = services  # in display order
        self.services_by_name = {s.name: s for s in services}
        # (namespace, metric name) -> unit, from the services' metric tables
        # (GetMetricData does not report units).
        self.units: dict[tuple[str, str], str] = {
            (t.namespace, name): spec.unit
            for s in services for t in s.metric_tables for name, spec in t.metrics.items() if spec.unit
        }
        self.ttl = ttl
        self.doc_ttl = doc_ttl
        self.cc = CloudControl(aws, index)
        # A type's listing and a resource's record are read through here: from Cloud Control, or with
        # --service-apis from the services' own APIs first (cloudfs/service_apis), whose operations the
        # guard then allows. Write mode uses `cc`, the client itself.
        self.reads = Reads(self, service_apis)
        guard.allowlist = guard.allowlist | self.reads.operations()
        self.explorer = Explorer(self) if explorer else None
        if self.explorer is not None:
            guard.allowlist = guard.allowlist | DISCOVERY.operations
        self.reader = ReadEngine(self)
        self._regions: list[str] | None = None
        self._known_regions: frozenset[str] | None = None
        self._service_regions: dict[str, frozenset[str] | None] = {}
        self._lock = threading.Lock()
        # When the cached results a command used were read from the cloud
        # (for --debug's "answered from the cache, read 12s ago").
        self.cache_reads: list[float] = []
        # Directories whose emptiness check the request budget cut short in
        # this command, with why: (path, "request budget of 30 used up").
        # They are shown (a failure never reads as "none"), and the command
        # says it could not check everything.
        self.unchecked: list[tuple[str, str]] = []
        # Directories a pattern of this command was matched in only in part,
        # because their listing stopped short of the end (a directory of
        # thousands): (path, how many entries it was matched against). The
        # command says so after its output: what it printed is not all there is.
        self.partial: list[tuple[str, int]] = []
        # The session's thread pool: at most `parallel` AWS reads at once.
        self.parallel = max(1, int(parallel))
        self._pool: Pool | None = None
        self._pool_lock = threading.Lock()
        self._closed = False
        self._worker = threading.local()  # set in the pool's own threads

    def used_cache(self, ts: float | None) -> None:
        """A command was answered (in part) from a cached result read at `ts`."""
        if ts is not None and self.guard.phase == "command":
            self.cache_reads.append(ts)

    def note_unchecked(self, path: str) -> None:
        b = self.guard.budget
        self.unchecked.append((path, f"request budget of {b.limit} used up" if b is not None
                               else "request budget used up"))

    @contextmanager
    def scope(self, budget: Budget | None, phase: str = "command", epoch: int | None = None,
              writes: bool = False) -> Iterator[None]:
        """Run the block as `phase` under `budget` (the guard's per-thread
        state), this thread's index writes pinned to `epoch` (None: pinned as
        they are), and put back what was there. Pool workers, look-ahead, the
        and `stat` all enter their work this way.

        `writes`: the block may send the session's declared writes
        (guard.py). Only the shell passes True, for a command marked
        `mutates`. It is never inherited: a scope opened inside a write scope
        (a pool worker's, look-ahead's, `stat`'s) is read-only again."""
        guard, index = self.guard, self.index
        prev = guard.budget, guard.phase, guard.writes_allowed
        guard.set_budget(budget, phase, writes)
        prev_epoch = index.pin(epoch if epoch is not None else index.pinned())
        try:
            yield
        finally:
            index.pin(prev_epoch)
            guard.set_budget(*prev)

    # --- the thread pool ---------------------------------------------------
    def in_worker(self) -> bool:
        """Whether the calling thread is one of this session's pool workers."""
        return getattr(self._worker, "active", False)

    def concurrent(self) -> bool:
        """Whether `map` called from this thread would run items at the same
        time: not with one worker, not once the session is closed, and not
        inside a pool worker (a nested map runs inline: a worker that waited
        on its own pool could deadlock it)."""
        return self.parallel > 1 and not self._closed and not self.in_worker()

    def _executor(self) -> Pool | None:
        with self._pool_lock:
            if self._pool is None and not self._closed:
                self._pool = Pool(self.parallel, "cloudfs-aws", self._worker)
            return self._pool

    def map(self, fn: Callable[[T], R], items: Iterable[T]) -> list[R]:
        """`[fn(x) for x in items]`, with the items run on the session pool.

        Results come back in input order. Each worker runs under the caller's
        request budget and phase, so the budget counts requests and
        --debug attributes them to the caller's command; the
        requests the budget refused them count as the caller's
        (Guard.refusals), and so does the caller's index epoch (Index.pin). A
        failure stops what has not started yet (as a loop would stop there);
        once the started items finish, the first failure in input order is
        raised. With one worker, fewer than two items, or from inside a
        worker, this is a plain loop."""
        items = list(items)
        pool = self._executor() if len(items) >= 2 and self.concurrent() else None
        if pool is None:
            return [fn(x) for x in items]
        guard, index = self.guard, self.index
        budget, phase, epoch = guard.budget, guard.phase, index.pinned()
        refused = [0] * len(items)

        def run(i: int, x: T) -> R:
            before = guard.refusals()
            try:
                with self.scope(budget, phase, epoch):
                    return fn(x)
            finally:
                refused[i] = guard.refusals() - before

        futures = [pool.submit(run, i, x) for i, x in enumerate(items)]
        try:
            _, not_done = wait(futures, return_when=FIRST_EXCEPTION)
            if not_done:  # one failed: the rest that have not started never do
                for f in not_done:
                    f.cancel()
                wait(futures)
        except BaseException:  # interrupted while waiting (^C): start nothing more
            for f in futures:
                f.cancel()
            raise
        finally:
            guard.add_refusals(sum(refused))
        for f in futures:
            if not f.cancelled() and f.exception() is not None:
                raise f.exception()  # type: ignore[misc]
        if any(f.cancelled() for f in futures):  # by close(), not by a failure
            raise Cancelled("stopped: the session is closing")
        return [f.result() for f in futures]

    def close(self) -> None:
        """Shut the pool down (at the end of a session) without waiting:
        queued items are dropped, running ones finish on their own (daemon
        threads, so exiting never waits for them). Later maps run inline."""
        with self._pool_lock:
            pool, self._pool, self._closed = self._pool, None, True
        if pool is not None:
            pool.shutdown()

    # --- session facts ---------------------------------------------------
    def client(self, service: str, region: str):
        return self.aws.client(service, region)

    def call(self, service: str, region: str, op: str, **kwargs) -> Any:
        """One AWS request: `ctx.call("sqs", region, "list_queues", MaxResults=1000)`.

        A botocore error becomes the NodeError the display understands
        (denied / unavailable / not found / error, see cloudcontrol.classify),
        with the API's operation, code and message kept on it; a guard
        refusal passes through as it is."""
        try:
            return getattr(self.client(service, region), op)(**kwargs)
        except GuardError:
            raise
        except Exception as exc:  # noqa: BLE001 - classified
            raise classify(exc, service) from exc

    def account(self) -> str:
        return self.aws.account()

    def regions(self) -> list[str]:
        """Enabled regions, from ec2.describe_regions once per session."""
        with self._lock:
            if self._regions is None:
                try:
                    resp = self.client("ec2", self.aws.home_region).describe_regions()
                except GuardError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    raise classify(exc, "ec2") from exc
                self._regions = sorted(r["RegionName"] for r in resp.get("Regions", [])
                                       if r.get("OptInStatus") in (None, "opt-in-not-required", "opted-in"))
            return list(self._regions)

    def _botocore_regions(self, service: str) -> frozenset[str]:
        """The regions botocore's bundled endpoint data offers `service` in,
        every partition, without a request; empty when the session has no
        boto3 session behind it."""
        get = getattr(getattr(getattr(self.aws, "factory", None), "session", None), "get_available_regions", None)
        names: set[str] = set()
        if get is not None:
            for partition in ("aws", "aws-cn", "aws-us-gov"):
                try:
                    names.update(get(service, partition_name=partition))
                except Exception:  # noqa: BLE001 - endpoint data is best effort
                    pass
        return frozenset(names)

    def known_regions(self) -> frozenset[str] | None:
        """Every region name botocore knows, enabled for this account or not;
        None when the session offers no such list."""
        with self._lock:
            if self._known_regions is None:
                self._known_regions = self._botocore_regions("ec2")
            return self._known_regions or None

    def service_regions(self, service: str) -> frozenset[str] | None:
        """The regions botocore's endpoint data offers `service` in; None when
        the session offers no such list."""
        with self._lock:
            if service not in self._service_regions:
                self._service_regions[service] = self._botocore_regions(service) or None
            return self._service_regions[service]

    def changed(self, path: str, created: bool = False) -> None:
        """Something changed the cloud at `path` (a resource was created,
        updated or removed there): forget what was cached for it and below
        it, and its parent's listing, so the next command reads them again.

        A recent create keeps its parent visible while AWS listings catch up."""
        self.reader.invalidate_tree(path)
        self.index.invalidate(paths.parent(path))
        if created:
            self.index.kv_set(PRESENT + paths.parent(path), {"at": self.now()})

    def forget(self) -> int:
        """`clear`: forget everything read from the cloud, so the next command
        reads it again."""
        with self._lock:
            self._regions = None
        return self.index.forget()

    def is_region(self, name: str) -> bool:
        """Whether `name` is a region, without a request: the account's list
        once `ls /` has read it; before that botocore's list of every region
        there is (so `cd /us-west-9` is No such file or directory, while a
        real region this account has not enabled is entered and its listings
        say so); the home region as given (configured, not typed). Without endpoint
        data, only the region name format is checked."""
        if not REGION_RE.match(name):
            return False
        if name == self.aws.home_region:
            return True
        if self._regions is not None:
            return name in self._regions
        known = self.known_regions()
        return name in known if known else True

    def resource_path(self, region: str, service: str, category: str, name: str) -> str:
        """The canonical path of a resource: under its region, or under
        /global/ for a global service (IAM, CloudFront, Route 53), whatever `region`."""
        s = self.services_by_name.get(service)
        if service in GLOBAL_SERVICES:
            region = GLOBAL
        if s is not None and s.flat:
            return paths.join(region, service, paths.escape(name))
        return paths.join(region, service, category, paths.escape(name))

    def unit(self, namespace: str, metric_name: str) -> str | None:
        """A metric's unit, when a service declared it."""
        return self.units.get((namespace, metric_name))

    def now(self) -> float:
        return time.time()

    def fresh(self, ts: float | None, ttl: float | None = None) -> bool:
        return ts is not None and self.now() - ts < (self.ttl if ttl is None else ttl)


class VFS:
    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        self.root = RootNode(ctx.services)
        self.reader = ctx.reader
        self.projection = Projection(ctx)
        self.relations = Relations(ctx)
        self.discovery = Discovery(self)

    def directory_view(self, node: Node | None, listing: Listing, logical: str | None = None) -> DirectoryView:
        """Prepare one detached view for both text and JSON, without AWS reads."""
        return self.projection.directory(logical or listing.path, node.kind if node else Kind.DIR, listing)

    def file_view(self, logical: str, node: Node, shown: str | None = None) -> FileView:
        return self.projection.file(logical, node.path, shown)

    def rel_view(self, logical: str, node: Node) -> RelView:
        """The known relationships of a resource or of a resource type
        directory (`rel`), from the index alone: no node is resolved and no
        request is made (relations.py)."""
        kind = RESOURCE if isinstance(node, ResourceNode) else TYPE
        return self.relations.view(logical, node.path, node.rdef, kind)

    # --- resolution -------------------------------------------------------
    def resolve(self, logical: str, want: str = "any", follow_last: bool = True) -> Node:
        """Resolve a normalized path without listing intermediate directories.

        Pass "dir" to child() for each intermediate segment so the walk can
        continue. For the final segment, pass the caller's `want` value instead.
        Follow links to absolute paths along the way. If the final segment is
        such a link, return its target when `follow_last` is true or the link
        itself when false.
        """

        node: Node = self.root
        segs = paths.split(logical)
        for i, seg in enumerate(segs):
            last = i == len(segs) - 1
            if node.kind == Kind.FILE:
                raise NotADirectory(f"not a directory: {node.path}")
            if node.kind == Kind.LINK:
                raise NotADirectory(f"not a directory: {node.path} -> {node.target}")
            node = node.child(self.ctx, paths.unescape(seg), want if last else "dir")
            if node.kind == Kind.LINK and node.target and node.target.startswith("/") and (follow_last or not last):
                node = self.resolve(node.target, want if last else "dir")
        return node

    # --- listings ------------------------------------------------------------
    def listing(self, node: Node, mode: str = "visit", pages: int = 1, prune: bool = True,
                settle: bool = False) -> Listing:
        """With settle, check unindexed types directly when pruning."""
        if node.kind not in (Kind.DIR, Kind.RESOURCE):
            raise NotADirectory(f"not a directory: {node.path}")
        if node.static:
            return self.discovery.static_listings([node], mode, prune, settle)[0]
        return self.reader.listing(node, mode, pages)

    # --- what a listing will cost ----------------------------------------------
    def listing_cost(self, node: Node, prune: bool = True, pages: int = 1) -> int:
        """At most how many requests listing `node` (up to `pages` pages)
        would take now: 0 when it is answered from the cache; the pages still
        to load of a cached incomplete listing; else every page it may load.
        Static directories: Discovery.cost."""
        if node.static:
            return self.discovery.cost(node, prune)
        return self.reader.listing_cost(node, pages)

    # --- stat / readlink -------------------------------------------------------
    def stat(self, logical: str) -> dict[str, Any]:
        """Kind, identity, link target and scan status, from the index only."""
        with self.ctx.scope(Budget(0, label="stat reads the index only"), "stat"):
            try:
                link = self.resolve(logical, "any", follow_last=False)
            except BudgetExceeded:
                return {"path": logical, "known": False,
                        "note": "not in the index: a containing directory has not been scanned"}
            node = link
            if link.kind == Kind.LINK and link.target and link.target.startswith("/"):
                try:
                    node = self.resolve(link.target, "any")
                except BudgetExceeded:
                    node = link
            out: dict[str, Any] = {"path": logical, "canonical": node.path, "kind": link.kind.value}
            if link.kind == Kind.LINK:
                out["target"] = link.target
            try:
                out.update(node.describe(self.ctx))
            except (BudgetExceeded, NodeError):
                pass
            rec = self.ctx.index.get_scan(node.path)
            if rec is not None:
                out["scan"] = {
                    "status": rec.status.value, "complete": rec.complete, "count": rec.count,
                    "pages": rec.pages, "age_seconds": round(self.ctx.now() - rec.scanned_at, 1),
                    "stale": not self.reader.is_fresh(rec), "error": rec.error,
                    "more": bool(rec.next_token),
                }
            elif node.static:
                out["scan"] = {"status": "static"}
            elif node.kind in (Kind.DIR, Kind.RESOURCE):
                out["scan"] = {"status": "not scanned"}
            res = self.ctx.index.get_resource(node.path)
            if res is not None:
                out["resource_record"] = {"status": res.status.value,
                                          "age_seconds": round(self.ctx.now() - res.fetched_at, 1)}
            if node.kind == Kind.FILE:
                deps = node.depends
                if deps:  # content is a resource record (metadata.json)
                    rec = self.ctx.index.get_resource(deps[0])
                    out["cached"] = rec is not None and rec.status == Status.OK
                else:
                    hit = self.ctx.index.get_doc(node.path)
                    out["cached"] = hit is not None and self.ctx.fresh(hit[1], self.ctx.doc_ttl)
            return out

    def readlink(self, logical: str) -> str:
        node = self.resolve(logical, "file", follow_last=False)
        if node.kind != Kind.LINK or not node.target:
            raise UsageError(f"not a link: {logical}")
        return node.target
