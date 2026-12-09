"""sqs/: queues (Cloud Control AWS::SQS::Queue; identifier is the queue URL).

/<region>/sqs/<name>/
    metadata.json        Cloud Control property model
    attributes.json      GetQueueAttributes(All), policies parsed (ApproximateNumberOf* are SQS's estimates)
    dead-letter-queue    a link to the redrive target, present only when one is configured
    metrics/             one file per mapped AWS/SQS metric (QueueName=<name>, this region)

Never receives messages: ReceiveMessage is not on the allowlist.
"""

from __future__ import annotations

import json
from typing import Any

from ..model import Page
from ..nodes import FileDef, LinkDef, ResourceDef, ServiceDef, metadata_file
from . import metrics, readers
from .metrics import Metric, MetricTable

OPERATIONS = frozenset({("sqs", "ListQueues"), ("sqs", "GetQueueAttributes")}) | metrics.OPERATIONS

# AWS/SQS metrics, dimension QueueName=<queue name>; the Approximate* ones are
# SQS's own estimates.
APPROX = "SQS reports this count as an approximation"
SQS_METRICS = MetricTable("AWS/SQS", {
    "ApproximateAgeOfOldestMessage": Metric("Maximum", 60, "Seconds", APPROX),
    "ApproximateNumberOfMessagesDelayed": Metric("Average", 60, "Count", APPROX),
    "ApproximateNumberOfMessagesNotVisible": Metric("Average", 60, "Count", APPROX),
    "ApproximateNumberOfMessagesVisible": Metric("Average", 60, "Count", APPROX),
    "NumberOfEmptyReceives": Metric("Sum", 60, "Count"),
    "NumberOfMessagesDeleted": Metric("Sum", 60, "Count"),
    "NumberOfMessagesReceived": Metric("Sum", 60, "Count"),
    "NumberOfMessagesSent": Metric("Sum", 60, "Count"),
    "SentMessageSize": Metric("Average", 60, "Bytes"),
})


# --- identity ----------------------------------------------------------------
def queue_name(identifier: str, props: dict[str, Any] | None) -> str:
    return identifier.rstrip("/").rsplit("/", 1)[-1]


def queue_url(ctx, region: str, name: str) -> str:
    """The Cloud Control identifier when the listing is not cached. SQS returns
    URLs of this form (sqs.<region>.amazonaws.com) and accepts them everywhere."""
    return f"https://sqs.{region}.amazonaws.com/{ctx.account()}/{name}"


def queue_arn(ctx, region: str, name: str, props: dict[str, Any] | None) -> str:
    if props and isinstance(props.get("Arn"), str):
        return props["Arn"]
    return f"arn:aws:sqs:{region}:{ctx.account()}:{name}"


def _url_of(ctx, node) -> str:
    """The queue URL: from the resource record or listing, else derived."""
    rec = ctx.index.get_resource(node.path)
    if rec is not None and rec.identifier:
        return rec.identifier
    return node.identifier(ctx)


# --- attributes.json -----------------------------------------------------------
def read_attributes(ctx, node, opts: dict[str, Any]) -> dict[str, Any]:
    url = _url_of(ctx, node)
    resp = ctx.call("sqs", node.region, "get_queue_attributes", QueueUrl=url, AttributeNames=["All"])
    attrs = dict(resp.get("Attributes") or {})
    for k in sorted(attrs):
        if k.startswith("ApproximateNumberOf"):
            try:
                attrs[k] = int(attrs[k])
            except (TypeError, ValueError):
                pass
    for k in ("RedrivePolicy", "RedriveAllowPolicy", "Policy"):
        if isinstance(attrs.get(k), str):
            try:
                attrs[k] = json.loads(attrs[k])
            except ValueError:
                pass
    return {"QueueUrl": url, **attrs}


# --- dead-letter-queues/ --------------------------------------------------------
def _redrive(props: dict[str, Any]) -> dict[str, Any] | None:
    rp = props.get("RedrivePolicy")
    if isinstance(rp, str):
        try:
            rp = json.loads(rp)
        except ValueError:
            return None
    return rp if isinstance(rp, dict) else None


def dead_letter_target(ctx, node, props: dict[str, Any]) -> str | None:
    """The redrive target's path, or None when no dead-letter queue is set."""
    rp = _redrive(props)
    arn = (rp or {}).get("deadLetterTargetArn")
    if not isinstance(arn, str) or not arn.startswith("arn:"):
        return None
    parts = arn.split(":", 5)  # arn:partition:sqs:region:account:name
    if len(parts) != 6:
        return None
    return ctx.resource_path(parts[3] or node.region, "sqs", "queues", parts[5])


def list_queues(ctx, region: str, token: str | None) -> Page:
    """SQS's own ListQueues: new queues show up here before Cloud Control's
    listing."""
    kwargs: dict[str, Any] = {"MaxResults": 1000}
    if token:
        kwargs["NextToken"] = token
    resp = ctx.call("sqs", region, "list_queues", **kwargs)
    entries = [QUEUES.entry_for(ctx, region, url, {"QueueUrl": url}) for url in resp.get("QueueUrls", [])]
    return Page(entries, resp.get("NextToken"))


# --- listing summary --------------------------------------------------------------
def summarize(props: dict[str, Any] | None) -> dict[str, Any]:
    if not props:
        return {}
    keep = ("QueueName", "FifoQueue", "VisibilityTimeout", "MessageRetentionPeriod")
    out = {k: props[k] for k in keep if k in props}
    url = props.get("QueueUrl") or props.get("QueueName") or ""
    if "FifoQueue" not in out and isinstance(url, str) and url.endswith(".fifo"):
        out["FifoQueue"] = True
    return out


def note_of(summary: dict[str, Any]) -> str:
    fifo = summary.get("FifoQueue") in (True, "true")
    return "fifo" if fifo else ""


QUEUES = ResourceDef(
    service="sqs", category="queues", type_name="AWS::SQS::Queue",
    native_read=readers.sqs_queue,
    children=[
        metadata_file(),
        FileDef("attributes.json", read_attributes),
        LinkDef("dead-letter-queue", dead_letter_target),
        metrics.metrics_dir(SQS_METRICS, lambda node: [{"Name": "QueueName", "Value": node.display_name}]),
    ],
    name_of=queue_name,
    identifier_of=queue_url,
    arn_of=queue_arn,
    summarize=summarize,
    note_of=note_of,
    list_page=lambda ctx, region, token: list_queues(ctx, region, token),
)

SERVICE = ServiceDef("sqs", [QUEUES], flat=True, operations=OPERATIONS, metric_tables=[SQS_METRICS])
