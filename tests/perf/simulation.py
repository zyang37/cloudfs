"""Sessions on the made-up account, and browsing replayed on a simulated clock.

The clock moves only between commands, where the background scheduler does its reads one at a time on
this thread. So a run does not depend on the machine, and the same session gives the same numbers. The
method and the definition of a hit are those of cloudfs-dev's bench/prefetch.
"""

from __future__ import annotations

import random
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from types import SimpleNamespace

import fakes
import pytest
from fake_account import EAST, WEST, Account, Factory

from cloudfs import scheduler
from cloudfs.model import Status
from cloudfs.scheduler import Bucket, Scheduler

TTL = 60.0
THINK = 10.0       # seconds between two commands
UNLIMITED = 1_000_000
BACKGROUND = ("lookahead", "refresh")


def open_session(account: Account, *, parallel: int = 16, start: str = f"/{EAST}"):
    """A session with an empty cache, as `cloudfs exec` opens one, without a request limit."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(fakes, "FakeFactory", Factory)
        sh, factory, _ = fakes.make_shell(account.setup, start=start, catalog=True, explorer=True, service_apis="all",
                                          parallel=parallel, budget=UNLIMITED, ttl=TTL)
    sh.walk_budget = UNLIMITED
    sh.guard.session_budget = None
    return sh, factory


def close_session(sh) -> None:
    sh.lookahead.cancel()
    if isinstance(sh.lookahead, Scheduler):
        sh.lookahead.close()
    sh.ctx.explorer.close()
    sh.ctx.close()
    sh.ctx.index.close()


@contextmanager
def session(account: Account, **options):
    sh, factory = open_session(account, **options)
    try:
        started = sh.startup()
        assert started.ok, started.error
        yield sh, factory
    finally:
        close_session(sh)


def run(sh, command: str):
    result = sh.run(command)
    assert result.ok, f"{command}: {result.error}"
    return result


# --- simulated time ------------------------------------------------------------------------
class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def read(self) -> float:
        return self.now


@contextmanager
def simulated_time():
    """CloudFS reads its time from the Clock this gives."""
    clock = Clock()
    stand_in = SimpleNamespace(**{name: getattr(time, name) for name in dir(time) if not name.startswith("_")})
    stand_in.time = stand_in.monotonic = clock.read
    with pytest.MonkeyPatch.context() as patch:
        for name, module in list(sys.modules.items()):
            if name.startswith("cloudfs") and getattr(module, "time", None) is time:
                patch.setattr(module, "time", stand_in)
        patch.setattr(scheduler, "Pool", InlinePool)
        yield clock


class InlinePool:
    """Runs each read at once, on the calling thread."""

    def __init__(self, *_):
        pass

    def submit(self, read, *args) -> None:
        read(*args)

    def shutdown(self) -> None:
        pass


class SteppedScheduler(Scheduler):
    """The real background scheduler, without its thread: it works only during `advance`.
    `total_rate` limits its requests a second, every service and region together."""

    def __init__(self, vfs, clock: Clock, total_rate: float | None = None, **options):
        self.clock = clock
        self.total = Bucket(total_rate, max(1.0, total_rate)) if total_rate else None
        super().__init__(vfs, **options)

    def _ensure_thread(self) -> None:
        pass

    def started(self, rec, pending: bool) -> None:
        super().started(rec, pending)
        if self.total is not None and rec.sent and getattr(self._local, "unit", None) is not None:
            self.total.take(self.clock.now)

    def _wait(self, key: frozenset, mono: float) -> float:
        own = super()._wait(key, mono)
        return own if self.total is None else max(own, self.total.wait(mono))

    def advance(self, seconds: float) -> None:
        end = self.clock.now + seconds
        while True:
            pause, _ = self._step()
            if self._inbox or (pause is not None and pause <= 0):
                continue
            if pause is None or self.clock.now + pause >= end:
                break
            self.clock.now += pause
        self.clock.now = end
        self._drain()


# --- a browsing session ----------------------------------------------------------------------
DIRECTORIES = {
    "sqs": ("AWS::SQS::Queue", "QueueName"), "lambda/functions": ("AWS::Lambda::Function", "FunctionName"),
    "logs/log-groups": ("AWS::Logs::LogGroup", "LogGroupName"), "ec2/volumes": ("AWS::EC2::Volume", "VolumeId"),
    "dynamodb/tables": ("AWS::DynamoDB::Table", "TableName"),
}


def browse(account: Account, seed: int, steps: int) -> list[str]:
    """The commands of someone looking around: mostly near where they are, now and then elsewhere."""
    rng = random.Random(seed)
    region, directory = EAST, rng.choice(list(DIRECTORIES))
    commands = [f"cd /{region}/{directory}"]
    seen: list[str] = []
    while len(commands) < steps:
        move = rng.choices(("read", "again", "directory", "up", "role", "region"), (50, 10, 20, 8, 7, 5))[0]
        kind, name = DIRECTORIES[directory]
        if move == "read":
            record = rng.choice(account.records(region, kind))
            seen.append(f"/{region}/{directory}/{record[name]}/metadata.json")
            commands.append(f"cat {seen[-1]}")
        elif move == "again" and seen:
            commands.append(f"cat {rng.choice(seen[-5:])}")
        elif move == "directory":
            directory = rng.choice(list(DIRECTORIES))
            commands.append(f"cd /{region}/{directory}")
        elif move == "up":
            commands.append(f"cd /{region}")
        elif move == "role":
            commands.append(f"cat /global/iam/roles/{rng.choice(account.records(EAST, 'AWS::IAM::Role'))['RoleName']}"
                            "/metadata.json")
        elif move == "region":
            region = WEST if region == EAST else EAST
            commands.append(f"cd /{region}/{directory}")
    return commands


@dataclass
class Replay:
    commands: int = 0
    demands: int = 0       # listings and records the commands asked for
    hits: int = 0          # of them, already in the cache and fresh
    foreground: int = 0    # requests the commands sent, while the user waited
    background: int = 0    # requests prefetch sent

    def __add__(self, other: Replay) -> Replay:
        return Replay(*(getattr(self, k) + getattr(other, k) for k in self.__dataclass_fields__))

    @property
    def hit_rate(self) -> float:
        return self.hits / self.demands


def count_demands(sh, seen: dict[tuple[str, str], bool]) -> None:
    """Note in `seen` each distinct thing a command asks the reader for, and whether the cache answers it."""
    reader, before = sh.vfs.reader, sh.vfs.reader.on_demand

    def demand(kind: str, path: str) -> None:
        if before is not None:
            before(kind, path)
        if sh.guard.phase != "command" or (kind, path) in seen:
            return
        if kind == "doc":
            record = sh.ctx.index.get_doc(path)
            seen[kind, path] = record is not None and sh.ctx.fresh(record[1], sh.ctx.doc_ttl)
        else:
            record = reader.fresh_scan(path) if kind == "scan" else reader.fresh_resource(path)
            seen[kind, path] = record is not None and record.status == Status.OK

    reader.on_demand = demand


def replay(account: Account, commands: list[str], prefetch: dict | None) -> Replay:
    """Run `commands`, THINK simulated seconds apart. `prefetch`: the scheduler's options, None for none."""
    with simulated_time() as clock:
        sh, factory = open_session(account, parallel=1)
        sh.ctx.explorer.warm_in_background = lambda **_: None  # a thread of its own, on real time
        if prefetch is not None:
            sh.lookahead = SteppedScheduler(sh.vfs, clock, **prefetch)

        def think() -> None:
            if prefetch is not None:
                sh.lookahead.advance(THINK)
            else:
                clock.now += THINK

        try:
            assert sh.startup().ok
            think()
            seen: dict[tuple[str, str], bool] = {}
            count_demands(sh, seen)
            out, first = Replay(commands=len(commands)), len(factory.requests)
            for command in commands:
                seen.clear()
                run(sh, command)
                out.demands += len(seen)
                out.hits += sum(seen.values())
                think()
            sent = [r for r in factory.requests[first:] if r.sent]
            out.foreground = sum(r.phase == "command" for r in sent)
            out.background = sum(r.phase in BACKGROUND for r in factory.requests if r.sent)
            return out
        finally:
            close_session(sh)
