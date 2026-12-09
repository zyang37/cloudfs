"""cloudwatch/: metric alarms with their state, and metric discovery/reads.

/<region>/cloudwatch/alarms/
    Listed with DescribeAlarms(AlarmTypes=["MetricAlarm"]): one call per page
    gives every metric alarm's name, ARN and current state, and composite alarms
    are excluded by the API itself. (Cloud Control's list would need a second
    call per page for state, and its identifiers are the same AlarmName.)
    <alarm>/metadata.json   Cloud Control property model (AWS::CloudWatch::Alarm)
    <alarm>/state.json      DescribeAlarms for that alarm: state, reason, timestamps

/<region>/cloudwatch/metrics/
    <namespace>/<metric-name>/<dimensions>.json
    Namespaces split on "/" into directories (metrics/AWS/SQS/). A file
    name encodes the dimension set, "Name=Value" pairs sorted by name and joined
    with ","; inside names and values "%", "," and "=" are percent-encoded. A
    metric without dimensions is "no-dimensions.json". The name decodes without
    any request, so a deep jump to a metric file needs no ListMetrics call.
    Listings come from ListMetrics (one page per scan) and carry a coverage note.
    Namespace facts accompany the Page and are stored by the read engine;
    resolution-triggered scans also use that engine, not direct index writes.
"""

from __future__ import annotations

import json
from typing import Any

from .. import paths
from ..model import Entry, Kind, NotFound, Page, UsageError
from ..nodes import CustomCategory, FileDef, FileNode, LinkDef, LinksDef, Node, ResourceDef, ServiceDef, metadata_file
from . import catalog, metrics
from .jsonable import iso

OPERATIONS = frozenset({("cloudwatch", "DescribeAlarms"), ("cloudwatch", "ListMetrics")}) | metrics.OPERATIONS
ALARMS_NOTE = "metric alarms only; composite alarms are not listed"
METRICS_NOTE = "metrics with data in the last ~2 weeks; some may belong to deleted resources"
NO_DIMENSIONS = "no-dimensions"


# --- alarms ------------------------------------------------------------------
def alarm_summary(a: dict[str, Any]) -> dict[str, Any]:
    reason = a.get("StateReason") or ""
    return {
        "StateValue": a.get("StateValue"),
        "StateReason": reason if len(reason) <= 160 else reason[:160] + "…",
        "StateUpdatedTimestamp": iso(a.get("StateUpdatedTimestamp")),
        "Namespace": a.get("Namespace"),
        "MetricName": a.get("MetricName"),
        "ActionsEnabled": a.get("ActionsEnabled"),
    }


def alarm_note(summary: dict[str, Any]) -> str:
    state = summary.get("StateValue") or "state unknown"
    updated = (summary.get("StateUpdatedTimestamp") or "")[:10]
    return f"{state}" + (f" since {updated}" if updated else "")


def list_alarms(ctx, region: str, token: str | None) -> Page:
    kwargs: dict[str, Any] = {"AlarmTypes": ["MetricAlarm"], "MaxRecords": 100}
    if token:
        kwargs["NextToken"] = token
    resp = ctx.call("cloudwatch", region, "describe_alarms", **kwargs)
    entries = []
    for a in resp.get("MetricAlarms") or []:
        s = alarm_summary(a)
        entries.append(Entry(name=paths.escape(a["AlarmName"]), kind=Kind.RESOURCE,
                             resource_type="AWS::CloudWatch::Alarm", identifier=a["AlarmName"],
                             arn=a.get("AlarmArn"), summary=s, note=alarm_note(s)))
    return Page(entries, resp.get("NextToken"), note=ALARMS_NOTE)


def get_alarm(ctx, region: str, identifier: str) -> dict[str, Any]:
    """Cloud Control read, refusing anything that is not a metric alarm."""
    props = ctx.reads.get(region, "AWS::CloudWatch::Alarm", identifier, check=True)
    if not props.get("MetricName") and not props.get("Metrics"):
        raise NotFound(f"no metric alarm named {identifier!r} in {region}")
    return props


def read_state(ctx, node, opts: dict[str, Any]) -> dict[str, Any]:
    name = node.display_name  # unescaped
    resp = ctx.call("cloudwatch", node.region, "describe_alarms", AlarmNames=[name], AlarmTypes=["MetricAlarm"])
    found = [a for a in resp.get("MetricAlarms") or [] if a.get("AlarmName") == name]
    if not found:
        raise NotFound(f"no metric alarm named {name!r} in {node.region}")
    a = found[0]
    reason_data = a.get("StateReasonData")
    if isinstance(reason_data, str):
        try:
            reason_data = json.loads(reason_data)
        except ValueError:
            pass
    out = {
        "AlarmName": a.get("AlarmName"),
        "AlarmArn": a.get("AlarmArn"),
        "StateValue": a.get("StateValue"),
        "StateReason": a.get("StateReason"),
        "StateReasonData": reason_data,
        "StateUpdatedTimestamp": iso(a.get("StateUpdatedTimestamp")),
        "StateTransitionedTimestamp": iso(a.get("StateTransitionedTimestamp")),
        "ActionsEnabled": a.get("ActionsEnabled"),
    }
    return {k: v for k, v in out.items() if v is not None}


# Dimension name -> (service, category) of the resource it names, for the
# `watches` link (the first dimension CloudFS knows a directory for).
DIMENSION_PATHS: dict[str, tuple[str, str]] = {
    "QueueName": ("sqs", "queues"), "TopicName": ("sns", "topics"), "InstanceId": ("ec2", "instances"),
    "VolumeId": ("ec2", "volumes"), "FunctionName": ("lambda", "functions"), "TableName": ("dynamodb", "tables"),
    "DBInstanceIdentifier": ("rds", "db-instances"), "DBClusterIdentifier": ("rds", "db-clusters"),
    "BucketName": ("s3", "buckets"), "LogGroupName": ("logs", "log-groups"), "ClusterName": ("ecs", "clusters"),
    "StateMachineArn": ("stepfunctions", "state-machines"), "FileSystemId": ("efs", "file-systems"),
    "NatGatewayId": ("ec2", "nat-gateways"), "CacheClusterId": ("elasticache", "cache-clusters"),
}


def alarm_watches(ctx, node, props) -> str | None:
    """The resource the alarm's metric is about, when a dimension names one."""
    for d in props.get("Dimensions") or []:
        where = DIMENSION_PATHS.get(d.get("Name") or "")
        if where and d.get("Value"):
            return ctx.resource_path(node.region, where[0], where[1], d["Value"])
    return None


def _action_target(ctx, region: str, arn: str) -> tuple[str, str]:
    """(the link's target, what the action is): an SNS topic's path; another
    action (Auto Scaling, Systems Manager, Lambda) keeps its ARN as the target."""
    parts = arn.split(":", 5)
    if len(parts) == 6 and parts[2] == "sns":
        return ctx.resource_path(parts[3] or region, "sns", "topics", parts[5]), "SNS topic"
    return arn, {"autoscaling": "Auto Scaling policy", "ssm": "Systems Manager", "lambda": "Lambda function",
                 "ssm-incidents": "Incident Manager"}.get(parts[2] if len(parts) > 2 else "", "action")


def alarm_actions(ctx, node, props) -> list[tuple]:
    """Where the alarm's notifications go, by state: ALARM, OK, INSUFFICIENT_DATA."""
    rows = []
    for key, when in (("AlarmActions", "ALARM"), ("OKActions", "OK"), ("InsufficientDataActions", "INSUFFICIENT_DATA")):
        for arn in props.get(key) or []:
            target, what = _action_target(ctx, node.region, arn)
            rows.append((f"{when}:{arn.rsplit(':', 1)[-1].rsplit('/', 1)[-1]}", target, {"On": when, "Arn": arn},
                         f"on {when}; {what}"))
    return rows


ALARMS = ResourceDef(
    service="cloudwatch", category="alarms", type_name="AWS::CloudWatch::Alarm",
    children=[metadata_file(), FileDef("state.json", read_state), LinkDef("watches", alarm_watches),
              LinksDef("actions", alarm_actions)],
    list_page=list_alarms,
    get=get_alarm,
    arn_of=lambda ctx, region, name, props: f"arn:aws:cloudwatch:{region}:{ctx.account()}:alarm:{name}",
)


# --- metric file names ----------------------------------------------------------
# Inside one dimension name or value, "%", "," and "=" are percent-encoded so the
# pairs split unambiguously. (Not backslashes: the shell's shlex parsing eats
# them.) paths.escape then encodes "%" once more for display, so these rare
# characters show double-encoded ("," -> %252C) but round-trip exactly.
def _esc(s: str) -> str:
    return s.replace("%", "%25").replace(",", "%2C").replace("=", "%3D")


def _unesc(s: str) -> str:
    return s.replace("%2C", ",").replace("%3D", "=").replace("%25", "%")


def dims_filename(dimensions: list[dict[str, str]]) -> str:
    """Unescaped file name for one dimension set (paths.escape is applied on top)."""
    if not dimensions:
        return NO_DIMENSIONS + ".json"
    pairs = sorted((d["Name"], d["Value"]) for d in dimensions)
    return ",".join(f"{_esc(k)}={_esc(v)}" for k, v in pairs) + ".json"


def parse_dims_filename(name: str) -> list[dict[str, str]]:
    if not name.endswith(".json"):
        raise NotFound(f"not a metric file: {name!r} (metric files end in .json)")
    stem = name[: -len(".json")]
    if stem == NO_DIMENSIONS:
        return []
    dims = []
    for pair in stem.split(","):
        kv = pair.split("=")
        if len(kv) != 2 or not kv[0]:
            raise NotFound(f"not a metric file name: {name!r} (expected Name=Value[,Name=Value...].json)")
        dims.append({"Name": _unesc(kv[0]), "Value": _unesc(kv[1])})
    return sorted(dims, key=lambda d: d["Name"])


# --- metrics tree ----------------------------------------------------------------
def _list_metrics(ctx, region: str, token: str | None, **filters) -> tuple[list[dict[str, Any]], str | None]:
    kwargs = dict(filters)
    if token:
        kwargs["NextToken"] = token
    resp = ctx.call("cloudwatch", region, "list_metrics", **kwargs)
    return resp.get("Metrics") or [], resp.get("NextToken")


def _new_names(ctx, path: str, token: str | None) -> set[str]:
    """Names already stored for this directory (for `ls --next` de-duplication)."""
    return {e.name for e in ctx.index.get_entries(path)} if token else set()


class NamespaceDir(Node):
    """metrics/, metrics/AWS/, metrics/AWS/SQS/ …: namespaces split on "/" like
    a path, so AWS/SQS reads as metrics/AWS/SQS/ (round-1/2 users found the
    escaped AWS%2FSQS hard to type).

    A directory holds the next namespace segments seen in the region's
    ListMetrics page (kept with the metrics/ scan) and, when its prefix is
    itself a namespace, that namespace's metric names (ListMetrics(Namespace))."""

    lookahead = False  # the root is a page of every metric: scan only on visit
    walk_skip = True   # find/ls -R don't descend into metrics unless asked

    def __init__(self, path: str, region: str, prefix: str, root: str):
        super().__init__(path)
        self.region = region
        self.prefix = prefix  # "" at metrics/, "AWS" at metrics/AWS/, "AWS/SQS" …
        self.root = root      # the metrics/ path
        self.absent_when_empty = not prefix  # metrics/ is a resource-type directory

    # --- the namespaces this region has (from the root's ListMetrics page) ---
    def _namespaces(self, ctx) -> tuple[list[str], bool]:
        if not self.prefix:
            return [], True
        rec = ctx.reader.ensure(NamespaceDir(self.root, self.region, "", self.root))
        return sorted(ctx.index.kv_get(f"namespaces:{self.root}") or []), rec.complete

    def scan(self, ctx, token):
        if not self.prefix:  # metrics/: the first segments of every namespace seen
            items, nxt = _list_metrics(ctx, self.region, token)
            key = f"namespaces:{self.path}"
            known = set(ctx.index.kv_get(key) or []) if token else set()
            seen = _new_names(ctx, self.path, token)
            entries = []
            for m in items:
                ns = m["Namespace"]
                known.add(ns)
                seg = paths.escape(ns.split("/")[0])
                if seg not in seen:
                    seen.add(seg)
                    entries.append(Entry(name=seg, kind=Kind.DIR))
            return Page(entries, nxt, note=METRICS_NOTE, facts={key: sorted(known)})
        known, complete = self._namespaces(ctx)
        entries, seen = [], set()
        below = self.prefix + "/"
        for ns in known:
            if ns.startswith(below):
                seg = ns[len(below):].split("/")[0]
                if seg and seg not in seen:
                    seen.add(seg)
                    entries.append(Entry(name=paths.escape(seg), kind=Kind.DIR,
                                         summary={"prefix": below + seg}))
        nxt = None
        if self.prefix in known or not complete:
            items, nxt = _list_metrics(ctx, self.region, token, Namespace=self.prefix)
            names = _new_names(ctx, self.path, token)
            for m in items:
                name = paths.escape(m["MetricName"])
                if name not in names and name not in seen:
                    names.add(name)
                    entries.append(Entry(name=name, kind=Kind.DIR,
                                         summary={"Namespace": self.prefix, "MetricName": m["MetricName"]}))
        if not entries and not token:
            # Nothing under this name: say so, like any missing path.
            raise NotFound(f"no metrics in namespace {self.prefix} in the last ~2 weeks")
        return Page(entries, nxt, note=METRICS_NOTE)

    def child(self, ctx, name, want="any"):
        if not name:
            raise NotFound(f"no such entry: {self.child_path(name)}")
        sub = f"{self.prefix}/{name}" if self.prefix else name
        if self.prefix:
            e = ctx.index.find_entry(self.path, paths.escape(name))
            if e is None and ctx.index.get_scan(self.path) is None:
                ctx.reader.load(self, None, first=True)
                e = ctx.index.find_entry(self.path, paths.escape(name))
            if e is not None and e.summary.get("MetricName"):
                return MetricNameNode(self.child_path(name), self.region, self.prefix, name)
        return NamespaceDir(self.child_path(name), self.region, sub, self.root)

    def describe(self, ctx):
        return {"region": self.region, "Namespace": self.prefix or None, "source": "ListMetrics"}


class MetricNameNode(Node):
    """metrics/<namespace>/<metric>/: one file per dimension set."""

    lookahead = True

    def __init__(self, path: str, region: str, namespace: str, metric_name: str):
        super().__init__(path)
        self.region = region
        self.namespace = namespace
        self.metric_name = metric_name

    def scan(self, ctx, token):
        items, nxt = _list_metrics(ctx, self.region, token, Namespace=self.namespace, MetricName=self.metric_name)
        seen = _new_names(ctx, self.path, token)
        entries = []
        note = ctx.unit(self.namespace, self.metric_name) or ""
        for m in items:
            dims = sorted(m.get("Dimensions") or [], key=lambda d: d["Name"])
            name = paths.escape(dims_filename(dims))
            if name not in seen:
                seen.add(name)
                entries.append(Entry(name=name, kind=Kind.FILE, note=note,
                                     summary={"Namespace": self.namespace, "MetricName": self.metric_name,
                                              "Dimensions": dims}))
        return Page(entries, nxt, note=METRICS_NOTE)

    def child(self, ctx, name, want="any"):
        dims = parse_dims_filename(name)
        region, ns, metric = self.region, self.namespace, self.metric_name

        def read(ctx, opts):
            return metrics.read_metric(ctx, region, ns, metric, dims, opts)

        return MetricFileNode(self.child_path(name), read, region, ns, metric, dims)

    def describe(self, ctx):
        return {"region": self.region, "Namespace": self.namespace, "MetricName": self.metric_name}


class MetricFileNode(FileNode):
    def __init__(self, path, reader, region, namespace, metric_name, dims):
        super().__init__(path, reader, cacheable=False, region=region)
        self.namespace, self.metric_name, self.dimensions = namespace, metric_name, dims

    def describe(self, ctx):
        return {"region": self.region, "Namespace": self.namespace, "MetricName": self.metric_name,
                "Dimensions": self.dimensions, "persisted": False}


METRICS = CustomCategory("metrics", lambda ctx, region, path: NamespaceDir(path, region, "", path))

SERVICE = ServiceDef("cloudwatch", [ALARMS, *catalog.categories("cloudwatch"), METRICS], operations=OPERATIONS)

__all__ = ["SERVICE", "ALARMS", "METRICS", "dims_filename", "parse_dims_filename", "UsageError"]
