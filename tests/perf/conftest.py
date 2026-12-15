"""Compare what the performance tests measure with their limits, and print it all at the end.

Every limit is in LIMITS, and every failure reads the same:

    Operation:  ls (20 of each type)
    Metric:     AWS requests
    Threshold:  at most 5 (baseline 5)
    Measured:   134
    AWS calls:  cloudcontrol:ListResources 0 -> 14, datasync:ListLocations 0 -> 11, and 97 more

    Look for a lost cache, or a read that is made twice.
    If this is intended, run with --update-baseline and review the diff.

    Test:       tests/perf/test_requests.py:55 (test_requests_per_command)
    Run it:     uv run pytest -q --perf tests/perf/test_requests.py::test_requests_per_command
"""

from __future__ import annotations

import json
import math
import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

import pytest

BASELINE = Path(__file__).resolve().parent / "baseline.json"
CALLS = "calls"  # in the baseline: which AWS calls each command made
CALLS_SHOWN = 3


@dataclass(frozen=True)
class Limit:
    """`allowed(baseline)` is the worst value that passes; a fixed limit has no baseline."""

    allowed: Callable[[float], float]
    advice: str
    higher_is_better: bool = False
    fixed: bool = False
    show: Callable[[float], str] = "{:g}".format  # a value, with its unit

    def broken(self, value: float, worst: float) -> bool:
        return value < worst if self.higher_is_better else value > worst


def fixed(worst: float, advice: str, **options) -> Limit:
    return Limit(lambda _: worst, advice, fixed=True, **options)


PERCENT, TIMES, TIMES_AS_LONG = "{:.1%}".format, "{:.2f} times".format, "{:.1f} times as long".format


LIMITS = {
    # --- against the baseline ---
    # Counts are the same on every run. Up to 19 requests any increase fails; above that, more than 5%.
    "AWS requests": Limit(
        lambda baseline: math.floor(baseline * 1.05),
        "Look for a lost cache, or a read that is made twice."),
    # Waiting is measured in real time, so a slow machine adds a little. Requests that no longer run
    # side by side add several times as much.
    "time waiting on AWS, in requests one after another": Limit(
        lambda baseline: baseline * 1.25 + 0.5,
        "If the command sends no more requests than before, some no longer run side by side."),
    # The same on every run: 2 points is more than a harmless change of order costs.
    "cache hit rate": Limit(
        lambda baseline: baseline - 0.02,
        "Look at what prefetch reads first, and at what makes the cache stale.",
        higher_is_better=True, show=PERCENT),
    # Counts of a whole simulated session: a small change of order moves them a little.
    "background requests per command": Limit(
        lambda baseline: baseline * 1.10,
        "Look at how often prefetch reads the same thing again, and at its rate limits."),
    # --- fixed ---
    "AWS requests when a command is repeated": fixed(
        0, "The cache should answer a repeated command. Look at what is not stored, or is called stale."),
    "extra AWS requests to read one resource in a large account": fixed(
        0, "Reading one resource should not depend on how many there are. Look for a listing on the way."),
    "hit rate added by prefetch": fixed(
        0.05, "Prefetch hardly helps. Look at whether it runs at all.", higher_is_better=True, show=PERCENT),
    "requests the user waits for, compared with no prefetch": fixed(
        0.95, "Prefetch hardly helps. Look at whether commands use what it read.", show=PERCENT),
    # Five times the entries take about five times as long; work that grows as their square, twenty-five.
    "own time, when a directory has 5 times the entries": fixed(
        10, "Look for work that compares every entry with every other.", show=TIMES_AS_LONG),
    "memory growth, from minute 15 to minute 60": fixed(
        1.5, "By minute 15 everything has been read once. Look for what is kept and never dropped.", show=TIMES),
    "cache growth, from minute 15 to minute 60": fixed(
        1.5, "By minute 15 everything has been read once. Look for rows that are never deleted.", show=TIMES),
}


class Measurements:
    def __init__(self, update: bool):
        self.update = update
        self.baseline = json.loads(BASELINE.read_text()) if BASELINE.is_file() else {}
        self.groups: dict[str, dict[str, str]] = {}
        self.test: pytest.Item | None = None  # the one running

    def check(self, metric: str, values: Mapping[str, float], *, shown: Mapping[str, str] | None = None,
              calls: Mapping[str, Mapping[str, int]] | None = None) -> None:
        """Fail when a value is past LIMITS[metric]. `values`: by operation. `shown`: what to print at the
        end instead of the bare value. `calls`: the AWS calls behind each value, to say which changed."""
        limit = LIMITS[metric]
        values = {operation: round(value, 3) for operation, value in values.items()}
        if self.update and not limit.fixed:
            self.baseline[metric] = values
            if calls is not None:
                self.baseline[CALLS] = {operation: dict(sorted(made.items())) for operation, made in calls.items()}
        saved = {} if limit.fixed else self.baseline.get(metric, {})
        self._print(metric, limit, values, saved, shown or {})

        failures: list[str] = []
        for operation in [*values, *(saved.keys() - values.keys())]:
            value, baseline = values.get(operation), saved.get(operation)
            if limit.fixed or baseline is not None:
                worst = limit.allowed(baseline or 0)
                if value is not None and not limit.broken(value, worst):
                    continue
                threshold = f"at {'least' if limit.higher_is_better else 'most'} {limit.show(worst)}"
                threshold += "" if limit.fixed else f" (baseline {limit.show(baseline)})"
            else:
                threshold = "none, it is not in the baseline"
            lines = [f"Operation:  {operation}", f"Metric:     {metric}", f"Threshold:  {threshold}",
                     f"Measured:   {'nothing, no test runs it' if value is None else limit.show(value)}"]
            if calls is not None and operation in calls:
                lines += self._changed(calls[operation], {} if limit.fixed else self.baseline.get(CALLS, {}).get(operation, {}))
            failures.append("\n".join(lines))
        if failures:
            advice = limit.advice + ("" if limit.fixed else "\nIf this is intended, run with --update-baseline and review the diff.")
            pytest.fail("\n\n".join([*failures, advice, self._where()]), pytrace=False)

    def _where(self) -> str:
        file, line, name = self.test.location
        return (f"Test:       {file}:{line + 1} ({name})\n"
                f"Run it:     uv run pytest -q --perf {shlex.quote(self.test.nodeid)}")

    @staticmethod
    def _changed(now: Mapping[str, int], before: Mapping[str, int]) -> list[str]:
        """The line that says which AWS calls changed, the largest increase first."""
        changes = [(now.get(call, 0) - before.get(call, 0), call) for call in now.keys() | before.keys()]
        changes = sorted((x for x in changes if x[0]), key=lambda x: (-x[0], x[1]))
        if not changes:
            return []
        first = ", ".join(f"{call} {before.get(call, 0)} -> {now.get(call, 0)}" for _, call in changes[:CALLS_SHOWN])
        more = f", and {len(changes) - CALLS_SHOWN} more" if len(changes) > CALLS_SHOWN else ""
        return [f"AWS calls:  {first}{more}"]

    def _print(self, metric: str, limit: Limit, values: Mapping[str, float], saved: Mapping[str, float],
               shown: Mapping[str, str]) -> None:
        if limit.fixed and not any(values.values()):
            self.report(metric, {f"all {len(values)} commands": "0"})
            return
        self.report(metric, {operation: shown.get(operation, limit.show(value)) + (
            f"  (baseline {limit.show(saved[operation])})" if saved.get(operation, value) != value else "")
            for operation, value in values.items()})

    def report(self, metric: str, values: Mapping[str, str]) -> None:
        """Print `values` under `metric` at the end of the run."""
        self.groups.setdefault(metric, {}).update(values)

    def save(self) -> None:
        """One line a name, so that a diff shows what changed."""
        groups = [f"  {json.dumps(group)}: {{\n" + ",\n".join(
            f"    {json.dumps(name)}: {json.dumps(value)}" for name, value in values.items()) + "\n  }"
            for group, values in sorted(self.baseline.items())]
        BASELINE.write_text("{\n" + ",\n".join(groups) + "\n}\n")


KEY = pytest.StashKey[Measurements]()


def pytest_configure(config):
    config.stash[KEY] = Measurements(config.getoption("--update-baseline"))


@pytest.fixture
def measurements(request) -> Measurements:
    found = request.config.stash[KEY]
    found.test = request.node
    return found


def pytest_terminal_summary(terminalreporter, config):
    found = config.stash[KEY]
    if found.groups:
        terminalreporter.section("performance")
        for group, values in found.groups.items():
            width = max(map(len, values))
            terminalreporter.write_line("\n".join([group, *(f"  {name:{width}}  {value}" for name, value in values.items()), ""]))
    if found.update and found.groups:
        found.save()
