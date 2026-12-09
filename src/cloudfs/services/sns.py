"""sns/: topics and their subscriptions (native SNS API; metadata only).

/<region>/sns/<topic>/
    attributes.json      GetTopicAttributes, JSON-string policies parsed
    subscriptions/       one file per subscription, named <protocol>-<endpoint>.json
        sqs-orders-queue.json      cat: GetSubscriptionAttributes (FilterPolicy,
                                   RawMessageDelivery, ...) plus "Queue": /<region>/sqs/<name>

Topics are listed with sns.list_topics rather than Cloud Control: Cloud Control
listings lag behind newly created resources by tens of seconds. A topic
directory's visit is one GetTopicAttributes, which also serves attributes.json.
Nothing is published or received: Publish and every write are off the allowlist.
Subscription attribute documents obtained during enrichment accompany the Page;
the shared read engine caches them atomically with its listing.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit

from .. import paths
from ..guard import BudgetExceeded, Cancelled
from ..model import Entry, Kind, NodeError, NotFound, Page
from ..nodes import DirDef, FileDef, FileNode, Node, ResourceDef, ServiceDef

TYPE = "AWS::SNS::Topic"
OPERATIONS = frozenset({("sns", "ListTopics"), ("sns", "GetTopicAttributes"), ("sns", "ListSubscriptionsByTopic"),
                        ("sns", "GetSubscriptionAttributes")})
POLICY_FIELDS = ("Policy", "DeliveryPolicy", "EffectiveDeliveryPolicy", "DataProtectionPolicy",
                 "FilterPolicy", "RedrivePolicy", "ArchivePolicy", "ReplayPolicy")
BOOL_FIELDS = ("RawMessageDelivery", "PendingConfirmation", "ConfirmationWasAuthenticated", "FifoTopic",
               "ContentBasedDeduplication")
COUNT_FIELDS = ("SubscriptionsConfirmed", "SubscriptionsPending", "SubscriptionsDeleted")
# Subscriptions whose attributes the listing reads up front, so `ls -l` can say
# "raw" / "filter" (and cat is then served from the cache). Larger lists skip it.
ENRICH_MAX = 5
PENDING_NOTE = "A subscription pending confirmation has no attributes to read until it is confirmed."
DELETED_NOTE = "SNS still lists this subscription, but it was deleted: it has no attributes to read."


def _call(ctx, region: str, op: str, **kwargs) -> dict[str, Any]:
    """An SNS call; a missing topic or subscription (NotFoundException, or
    InvalidParameter on an ARN) is not found."""
    try:
        return ctx.call("sns", region, op, **kwargs)
    except NodeError as err:
        code = err.code or ""
        if code in ("NotFound", "NotFoundException") or (code == "InvalidParameter" and "Arn" in (err.message or "")):
            raise NotFound(str(err)) from err.__cause__
        raise


def _clean(attrs: dict[str, Any]) -> dict[str, Any]:
    """Parse JSON-string policies, turn "true"/"false" and counts into values."""
    out = dict(attrs)
    for k in POLICY_FIELDS:
        if isinstance(out.get(k), str) and out[k]:
            try:
                out[k] = json.loads(out[k])
            except ValueError:
                pass
    for k in BOOL_FIELDS:
        if out.get(k) in ("true", "false"):
            out[k] = out[k] == "true"
    for k in COUNT_FIELDS:
        if isinstance(out.get(k), str) and out[k].isdigit():
            out[k] = int(out[k])
    return out


# --- topics ------------------------------------------------------------------------
def topic_name(identifier: str, props: dict[str, Any] | None = None) -> str:
    return identifier.rsplit(":", 1)[-1]


def topic_arn(ctx, region: str, name: str) -> str:
    return f"arn:aws:sns:{region}:{ctx.account()}:{name}"


def list_topics(ctx, region: str, token: str | None) -> Page:
    kwargs: dict[str, Any] = {"NextToken": token} if token else {}
    resp = _call(ctx, region, "list_topics", **kwargs)
    entries = []
    for t in resp.get("Topics", []):
        arn = t["TopicArn"]
        name = topic_name(arn)
        entries.append(Entry(name=paths.escape(name), kind=Kind.RESOURCE, resource_type=TYPE, identifier=arn,
                             arn=arn, note="fifo" if name.endswith(".fifo") else None))
    return Page(entries, resp.get("NextToken"))


def get_topic(ctx, region: str, identifier: str) -> dict[str, Any]:
    """The topic's attributes: its existence check and attributes.json in one call."""
    try:
        resp = _call(ctx, region, "get_topic_attributes", TopicArn=identifier)
    except NotFound:
        raise NotFound(f"no such topic in {region}: {topic_name(identifier)}") from None
    attrs = _clean(resp.get("Attributes") or {})
    attrs.setdefault("TopicArn", identifier)
    attrs["Arn"] = attrs["TopicArn"]
    return attrs


def read_topic_attributes(ctx, node, opts: dict[str, Any]) -> dict[str, Any]:
    attrs = dict(node.props(ctx))
    attrs.pop("Arn", None)
    return {"TopicArn": attrs.get("TopicArn"), "Attributes": attrs}


# --- subscriptions/ ------------------------------------------------------------------
def _endpoint_label(protocol: str, endpoint: str) -> str:
    """A readable file-name stem for an endpoint."""
    if not endpoint:
        return protocol
    if endpoint.startswith("arn:"):
        rest = endpoint.split(":", 5)[-1]          # e.g. "queue-name" or "function:name:alias"
        if protocol == "lambda" and rest.startswith("function:"):
            rest = rest.split(":", 2)[1]
        else:
            rest = rest.rsplit("/", 1)[-1].rsplit(":", 1)[-1]
        return f"{protocol}-{rest}"
    if protocol in ("http", "https"):
        host = urlsplit(endpoint).hostname or endpoint
        return f"{protocol}-{host}"
    return f"{protocol}-{endpoint}"


def _queue_path(ctx, endpoint: str) -> str | None:
    parts = endpoint.split(":", 5)  # arn:partition:sqs:region:account:name
    if len(parts) == 6 and parts[2] == "sqs":
        return ctx.resource_path(parts[3], "sqs", "queues", parts[5])
    return None


def _status(sub: dict[str, Any], attrs: dict[str, Any] | None) -> str | None:
    """A subscription that is not (or no longer) confirmed: how `ls -l` and
    `cat` both word it (SNS lists one being deleted as "Deleted")."""
    if sub.get("SubscriptionArn") == "Deleted":
        return "deleted"
    if sub.get("SubscriptionArn") == "PendingConfirmation" or (attrs or {}).get("PendingConfirmation") is True:
        return "pending confirmation"
    return None


def _note(sub: dict[str, Any], attrs: dict[str, Any] | None) -> str:
    status = _status(sub, attrs)
    if status:
        return status
    facts = ["confirmed"]
    if attrs is not None:
        if attrs.get("RawMessageDelivery") is True:
            facts.append("raw")
        if attrs.get("FilterPolicy"):
            scope = attrs.get("FilterPolicyScope")
            facts.append("filter" + (" on body" if scope == "MessageBody" else ""))
        if attrs.get("RedrivePolicy"):
            facts.append("dlq")
    return "  ".join(facts)


def subscription_doc(ctx, region: str, sub: dict[str, Any], attrs: dict[str, Any] | None) -> dict[str, Any]:
    doc: dict[str, Any] = {"Protocol": sub.get("Protocol"), "Endpoint": sub.get("Endpoint"),
                           "SubscriptionArn": sub.get("SubscriptionArn"), "TopicArn": sub.get("TopicArn")}
    queue = _queue_path(ctx, sub.get("Endpoint") or "") if sub.get("Protocol") == "sqs" else None
    if queue:
        doc["Queue"] = queue
    if attrs is None:
        doc["Status"] = _status(sub, None) or "pending confirmation"
        doc["Note"] = DELETED_NOTE if doc["Status"] == "deleted" else PENDING_NOTE
    else:
        # The top-level fields already say who and where; keep Attributes to the rest.
        doc["Attributes"] = {k: v for k, v in attrs.items()
                             if k not in ("Protocol", "Endpoint", "SubscriptionArn", "TopicArn")}
    return doc


def _read_subscription(ctx, region: str, sub: dict[str, Any]) -> dict[str, Any]:
    if sub.get("SubscriptionArn") in (None, "", "PendingConfirmation", "Deleted"):
        return subscription_doc(ctx, region, sub, None)
    try:
        resp = _call(ctx, region, "get_subscription_attributes", SubscriptionArn=sub["SubscriptionArn"])
    except NotFound:
        raise NotFound(f"subscription no longer exists: {sub['SubscriptionArn']}") from None
    return subscription_doc(ctx, region, sub, _clean(resp.get("Attributes") or {}))


class SubscriptionsNode(Node):
    """subscriptions/ of one topic: one file per subscription."""

    lookahead = True

    def __init__(self, path: str, owner):
        super().__init__(path)
        self.owner = owner
        self.region = owner.region

    def _topic_arn(self, ctx) -> str:
        rec = ctx.index.get_resource(self.owner.path)
        if rec is not None and rec.identifier:
            return rec.identifier
        return self.owner.identifier(ctx)

    def scan(self, ctx, token, enrich: bool = True):
        arn = self._topic_arn(ctx)
        kwargs: dict[str, Any] = {"TopicArn": arn}
        if token:
            kwargs["NextToken"] = token
        try:
            resp = _call(ctx, self.region, "list_subscriptions_by_topic", **kwargs)
        except NotFound:
            raise NotFound(f"no such topic in {self.region}: {topic_name(arn)}") from None
        subs = resp.get("Subscriptions", [])
        taken = {e.name for e in ctx.index.get_entries(self.path)} if token else set()
        entries, documents = [], {}
        enrich = enrich and len(subs) <= ENRICH_MAX
        for sub in subs:
            stem = paths.escape(_endpoint_label(sub.get("Protocol") or "", sub.get("Endpoint") or ""))
            name, n = f"{stem}.json", 2
            while name in taken:
                name, n = f"{stem}-{n}.json", n + 1
            taken.add(name)
            summary = {k: sub.get(k) for k in ("Protocol", "Endpoint", "SubscriptionArn", "TopicArn", "Owner")}
            attrs = None
            if enrich and summary["SubscriptionArn"] not in (None, "", "PendingConfirmation", "Deleted"):
                try:
                    doc = _read_subscription(ctx, self.region, summary)
                    attrs = doc.get("Attributes")
                    documents[paths.child(self.path, name)] = doc  # the engine makes later cat free
                except (BudgetExceeded, Cancelled):
                    enrich = False                   # keep the listing; notes say less
                except NodeError:
                    pass
            entries.append(Entry(name=name, kind=Kind.FILE, identifier=summary["SubscriptionArn"],
                                 summary=summary, note=_note(summary, attrs)))
        return Page(entries, resp.get("NextToken"), documents=documents)

    def child(self, ctx, name, want="any"):
        p = self.child_path(name)
        e = ctx.index.find_entry(self.path, paths.escape(name))
        if e is None:
            # A deep jump: one listing to find the subscription (not stored, so a
            # later `ls -l` still reads the attributes for its notes).
            page = self.scan(ctx, None, enrich=False)
            e = next((x for x in page.entries if x.name == paths.escape(name)), None)
            while e is None and page.next_token:
                page = self.scan(ctx, page.next_token, enrich=False)
                e = next((x for x in page.entries if x.name == paths.escape(name)), None)
        if e is None:
            raise NotFound(f"no such subscription: {p}")
        sub = dict(e.summary)
        return FileNode(p, lambda ctx, opts: _read_subscription(ctx, self.region, sub), region=self.region)

    def describe(self, ctx):
        return {"topic": self.owner.display_name, "region": self.region}


TOPICS = ResourceDef(
    service="sns", category="topics", type_name=TYPE,
    children=[
        FileDef("attributes.json", read_topic_attributes, source="resource"),
        DirDef("subscriptions", lambda ctx, node, path: SubscriptionsNode(path, node)),
    ],
    name_of=topic_name,
    identifier_of=topic_arn,
    arn_of=lambda ctx, region, name, props: (props or {}).get("TopicArn") or topic_arn(ctx, region, name),
    list_page=list_topics,
    get=get_topic,
)

SERVICE = ServiceDef("sns", [TOPICS], flat=True, operations=OPERATIONS)
