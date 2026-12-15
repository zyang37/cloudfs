"""CloudWatch metrics for services: what a service knows about its metrics,
a `metrics/` directory under a resource, and the bounded GetMetricData read
shared with cloudwatch/metrics/.

A service declares the metrics of a namespace in a `MetricTable` (default
statistic and period, the unit, whether it is an estimate) and lists it in
its ServiceDef.metric_tables: that is where `ls -l` and `cat` learn units,
since GetMetricData does not report them. `metrics_dir(table, dimensions_of)`
is a resource child: one file per metric in the table, read for that
resource's dimensions.

One `cat` makes exactly one GetMetricData call. The result keeps the metric's
identity (namespace, name, dimensions, region), the time window, statistic and
period, the unit when it is known, completeness, and the datapoints exactly as
returned: periods without data are absent, never zero-filled. Results are not
persisted (metric files are cacheable=False).
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .. import paths
from ..model import Entry, Kind, UsageError
from ..nodes import DirDef, FileNode, StaticDir
from .jsonable import iso

DEFAULT_SINCE = "1h"
DEFAULT_PERIOD = 300
DEFAULT_STAT = "Average"
MAX_POINTS = 1440                      # per read; the period is raised to stay under it
MAX_WINDOW = dt.timedelta(days=63)     # 5-minute data is kept 63 days
HIGH_RES_PERIODS = (1, 5, 10, 20, 30)

STANDARD_STATS = {s.lower(): s for s in ("Average", "Sum", "Minimum", "Maximum", "SampleCount")}
EXTENDED_STAT = re.compile(r"^(p|tm|tc|ts|wm|pr|iqm)(\d+(\.\d+)?)?(\(.*\))?$", re.IGNORECASE)

_UNITS_S = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}

# What a service that reads metrics must declare (ServiceDef.operations).
OPERATIONS: frozenset[tuple[str, str]] = frozenset({("cloudwatch", "GetMetricData")})

COVERAGE_NOTE = ("Periods without data are omitted, not zero. An empty window does not show that the metric "
                 "never existed.")


# --------------------------------------------------------------------------
# What a service knows about its metrics
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Metric:
    """One metric's defaults: the statistic and period `cat` uses unless told
    otherwise, its unit, and a note when the value is an estimate."""

    stat: str = DEFAULT_STAT
    period: int = DEFAULT_PERIOD
    unit: str | None = None
    estimate: str | None = None


@dataclass(frozen=True)
class MetricTable:
    """The metrics of one namespace a service knows (`unit` may be all it knows)."""

    namespace: str
    metrics: dict[str, Metric] = field(default_factory=dict)

    @staticmethod
    def units(namespace: str, **units: str) -> MetricTable:
        """A table that only names units: MetricTable.units("AWS/EC2", CPUUtilization="Percent")."""
        return MetricTable(namespace, {name: Metric(unit=u) for name, u in units.items()})


Dimensions = list[dict[str, str]]


def metrics_dir(table: MetricTable, dimensions_of: Callable[[Any], Dimensions], name: str = "metrics") -> DirDef:
    """A `metrics/` directory under a resource: one `<Metric>.json` per metric
    in `table`, read with GetMetricData for `dimensions_of(resource_node)`
    (e.g. [{"Name": "QueueName", "Value": node.display_name}]). Static: no
    request to list; find and ls -R do not enter it unless started inside."""

    def make(ctx, node, path: str) -> StaticDir:
        dims, region = dimensions_of(node), node.region

        def entries(ctx) -> list[Entry]:
            return [Entry(name=paths.escape(m + ".json"), kind=Kind.FILE,
                          note=(spec.unit or "") + (", estimate" if spec.estimate else ""),
                          summary={"Namespace": table.namespace, "MetricName": m, "Dimensions": dims})
                    for m, spec in table.metrics.items()]

        def reader(m: str, spec: Metric):
            def read(ctx, opts):
                return read_metric(ctx, region, table.namespace, m, dims, opts, default_stat=spec.stat,
                                   default_period=spec.period, estimate=spec.estimate, unit=spec.unit)
            return read

        children = {m + ".json": (lambda ctx, p, m=m, spec=spec: FileNode(p, reader(m, spec), cacheable=False,
                                                                           region=region))
                    for m, spec in table.metrics.items()}
        d = StaticDir(path, children, region=region, entries=entries)
        d.walk_skip = True
        return d

    return DirDef(name, make)


# --------------------------------------------------------------------------
# Options and the read
# --------------------------------------------------------------------------
def parse_duration(text: str | None, default: str = DEFAULT_SINCE) -> dt.timedelta:
    """"15m", "1h", "2d", "1w", "90s", or a bare number of seconds."""
    raw = (text or default).strip().lower()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhdw]?)", raw)
    if not m:
        raise UsageError(f"bad duration {text!r}: use e.g. 15m, 1h, 2d")
    seconds = float(m.group(1)) * _UNITS_S[m.group(2) or "s"]
    if seconds <= 0:
        raise UsageError(f"bad duration {text!r}: must be positive")
    return dt.timedelta(seconds=seconds)


def parse_period(text: Any, default: int = DEFAULT_PERIOD) -> int:
    if text in (None, ""):
        return default
    try:
        period = int(str(text).strip())
    except ValueError:
        raise UsageError(f"bad --period {text!r}: seconds, e.g. 60") from None
    if period <= 0 or (period < 60 and period not in HIGH_RES_PERIODS) or (period >= 60 and period % 60):
        raise UsageError(f"bad --period {period}: use 1, 5, 10, 20, 30 or a multiple of 60")
    return period


def parse_stat(text: str | None, default: str = DEFAULT_STAT) -> str:
    raw = (text or default).strip()
    if raw.lower() in STANDARD_STATS:
        return STANDARD_STATS[raw.lower()]
    if EXTENDED_STAT.match(raw):
        return raw
    raise UsageError(f"bad --stat {text!r}: Average, Sum, Minimum, Maximum, SampleCount, or e.g. p99")


def parse_time(text: str) -> dt.datetime:
    try:
        t = dt.datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        raise UsageError(f"bad time {text!r}: use ISO 8601, e.g. 2026-11-04T10:00:00Z") from None
    return t if t.tzinfo else t.replace(tzinfo=dt.UTC)


def window(opts: dict[str, Any], now: dt.datetime | None = None) -> tuple[dt.datetime, dt.datetime, str | None]:
    """(start, end, since text) from --since or --start/--end."""
    now = now or dt.datetime.now(dt.UTC)
    end = parse_time(opts["end"]) if opts.get("end") else now.replace(second=0, microsecond=0)
    if opts.get("start"):
        start = parse_time(opts["start"])
        since = None
    else:
        since = opts.get("since") or DEFAULT_SINCE
        start = end - parse_duration(since)
    if start >= end:
        raise UsageError("the window is empty: start must be before end")
    if end - start > MAX_WINDOW:
        raise UsageError(f"window too long: at most {MAX_WINDOW.days} days per read")
    return start, end, since


def read_metric(ctx, region: str, namespace: str, metric_name: str, dimensions: list[dict[str, str]],
                opts: dict[str, Any] | None = None, *, default_stat: str = DEFAULT_STAT,
                default_period: int = DEFAULT_PERIOD, estimate: str | None = None, unit: str | None = None,
                now: dt.datetime | None = None) -> dict[str, Any]:
    """One GetMetricData query for one metric; see the module docstring.
    `unit`: the metric's unit when the caller knows it, else what a service
    declared for it (ctx.unit), else none."""
    opts = dict(opts or {})
    stat = parse_stat(opts.get("stat"), default_stat)
    period = parse_period(opts.get("period"), default_period)
    start, end, since = window(opts, now)
    notes: list[str] = []
    span = (end - start).total_seconds()
    if span / period > MAX_POINTS:
        raised = period
        while span / raised > MAX_POINTS:
            raised = raised * 2 if raised < 60 else ((raised * 2 + 59) // 60) * 60
        if raised < 60 and raised not in HIGH_RES_PERIODS:
            raised = 60
        notes.append(f"period raised from {period}s to {raised}s to stay within {MAX_POINTS} datapoints")
        period = raised
    query = {
        "Id": "m0",
        "MetricStat": {
            "Metric": {"Namespace": namespace, "MetricName": metric_name,
                       "Dimensions": [{"Name": d["Name"], "Value": d["Value"]} for d in dimensions]},
            "Period": period,
            "Stat": stat,
        },
        "ReturnData": True,
    }
    resp = ctx.call("cloudwatch", region, "get_metric_data", MetricDataQueries=[query], StartTime=start,
                    EndTime=end, ScanBy="TimestampAscending", MaxDatapoints=MAX_POINTS)
    results = resp.get("MetricDataResults") or []
    r = results[0] if results else {}
    timestamps = r.get("Timestamps") or []
    values = r.get("Values") or []
    points = sorted(({"Timestamp": iso(t), "Value": v} for t, v in zip(timestamps, values)),
                    key=lambda p: p["Timestamp"])
    status = r.get("StatusCode") or ("Complete" if results else None)
    messages = [m.get("Value") or m.get("Code") for m in (r.get("Messages") or []) + (resp.get("Messages") or [])]
    complete = status == "Complete" and not resp.get("NextToken")
    if resp.get("NextToken"):
        notes.append("more datapoints than one read returns; narrow the window or raise the period")
    if unit is None:
        unit = ctx.unit(namespace, metric_name)
    out: dict[str, Any] = {
        "Namespace": namespace,
        "MetricName": metric_name,
        "Dimensions": [{"Name": d["Name"], "Value": d["Value"]} for d in dimensions],
        "Region": region,
        "Window": {"Start": iso(start), "End": iso(end), **({"Since": since} if since else {})},
        "Statistic": stat,
        "Period": period,
        "Unit": unit,
    }
    if unit is None:
        out["UnitNote"] = "GetMetricData does not report units, and CloudFS has no mapping for this metric"
    out.update({
        "StatusCode": status,
        "Complete": complete,
        "Messages": [m for m in messages if m],
        "DatapointCount": len(points),
        "Datapoints": points,
        "Note": COVERAGE_NOTE,
    })
    if estimate:
        out["Estimate"] = True
        out["EstimateNote"] = estimate
    if notes:
        out["Notes"] = notes
    return out
