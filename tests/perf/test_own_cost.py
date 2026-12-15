"""What CloudFS itself costs, AWS aside: its processor time, its start, and its memory in a long session.

Seconds and megabytes depend on the machine, so they are only printed. What can fail is how they grow.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import tracemalloc
from pathlib import Path

import pytest
from fake_account import Account
from simulation import THINK, SteppedScheduler, browse, close_session, open_session, run, session, simulated_time

SMALL, LARGE = 1000, 5000  # entries of a directory


def processor_seconds(account: Account, command: str) -> float:
    """The best of three, with the listing in the cache."""
    with session(account) as (sh, _):
        run(sh, command)
        times = []
        for _ in range(3):
            started = time.process_time()
            run(sh, command)
            times.append(time.process_time() - started)
    return min(times)


@pytest.mark.parametrize("command", [
    "ls sqs",
    "ls -l sqs",
    "ls --json sqs",
    "find sqs -name '*9'",
    "tree -L 1 --limit 0 sqs",
])
def test_time_grows_with_the_directory_and_not_faster(command, measurements):
    small, large = (processor_seconds(Account(size), command) for size in (SMALL, LARGE))
    measurements.check("own time, when a directory has 5 times the entries", {command: large / small}, shown={
        command: f"{large / small:.1f} times as long  ({small:.3f} s for {SMALL} entries, {large:.3f} s for {LARGE})"})


def test_start(measurements, tmp_path):
    """Printed only. The second runs `exec pwd` on the regression suite's made-up account."""
    run_cli = Path(__file__).resolve().parents[1] / "regression" / "run_cli.py"
    env = {key: value for key, value in os.environ.items() if not key.startswith("AWS_")}
    found = {}
    for name, arguments in {
        "importing the command line": ["-c", "import cloudfs.cli"],
        "cloudfs exec pwd": [str(run_cli), "exec", "--region", "us-east-1", "pwd"],
    }.items():
        times = []
        for _ in range(5):
            started = time.perf_counter()
            subprocess.run([sys.executable, *arguments], env=env, cwd=tmp_path, check=True, capture_output=True)
            times.append(time.perf_counter() - started)
        found[name] = f"{min(times):.2f} s"
    measurements.report("start", found)


def test_a_long_session_does_not_keep_growing(measurements):
    """An hour of browsing with prefetch. By a quarter of it everything has been read once; what grows
    after that is kept for no reason."""
    account = Account(20)
    commands = browse(account, seed=1, steps=360)
    memory, cache = [], []
    tracemalloc.start()
    try:
        with simulated_time() as clock:
            sh, factory = open_session(account, parallel=1)
            sh.ctx.explorer.warm_in_background = lambda **_: None
            sh.lookahead = SteppedScheduler(sh.vfs, clock, policy="heat", rate=50.0, burst=50.0)
            try:
                assert sh.startup().ok
                for number, command in enumerate(commands, 1):
                    run(sh, command)
                    sh.lookahead.advance(THINK)
                    for kept_by_the_test in (factory.requests, factory.calls, factory.spans):
                        kept_by_the_test.clear()
                    sh.out.seek(0)
                    sh.out.truncate()
                    if number in (len(commands) // 4, len(commands)):
                        held = tracemalloc.take_snapshot().filter_traces([tracemalloc.Filter(True, "*/cloudfs/*")])
                        memory.append(sum(x.size for x in held.statistics("filename")) / 1e6)
                        pages, size = (sh.ctx.index._x(f"PRAGMA {x}").fetchone()[0] for x in ("page_count", "page_size"))
                        cache.append(pages * size / 1e6)
            finally:
                close_session(sh)
    finally:
        tracemalloc.stop()
    for metric, (early, late) in {"memory growth, from minute 15 to minute 60": memory,
                                  "cache growth, from minute 15 to minute 60": cache}.items():
        measurements.check(metric, {"browse for an hour": late / early}, shown={
            "browse for an hour": f"{late / early:.2f} times  ({early:.2f} MB, then {late:.2f} MB)"})
