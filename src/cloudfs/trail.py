"""Recorded cloud actions, from CloudTrail's event history (behind `history`).

Every account keeps 90 days of management events per region, readable with
`cloudtrail:LookupEvents` and nothing to set up. One call returns up to 50
events, newest first, and filters by one lookup attribute (a second is
accepted and silently ignored: only the first applies); the rate is two calls a second per account and region. So every
lookup sends the same one attribute, `ReadOnly=false` (WRITES: the region's
write stream), with the time window, and every other filter is applied here,
event by event, from the event's JSON: the path's service (`eventSource`),
resource (`Resources`) or type, success (`errorCode` absent), the action, who
did it and through what. One stream a region, so `history --user X` is always
a subset of `history`, and no flag changes what is read. (A server-side
Username lookup was tried and dropped: a CloudFS user's own stream is
thousands of reads deep, so `--user` found nothing that `history` showed.)
`Lookup` reads a fixed number of pages and keeps its place for `--next`.

What an event says about its actor and interface (seen on real accounts):

- `userIdentity.type` IAMUser: `userName`. AssumedRole: the role is
  `sessionContext.sessionIssuer.userName`, the session name the last part of
  the identity ARN; an SSO role (`AWSReservedSSO_*`) names the person in the
  session, so that is shown instead. Root, AWSService (`invokedBy`),
  AWSAccount and federated users are worded as such; a service's own
  housekeeping (EC2's `DeleteNetworkInterface` after a termination) has no
  type at all, only `accountId` and `invokedBy`, and reads as that service.
- `userAgent`: `aws-cli/2.25.5 ...`, `Boto3/1.43 ...`, `APN/1.0 HashiCorp/1.0
  Terraform/1.12 ... aws-sdk-go-v2/...` (Terraform before the SDK it embeds),
  a browser string or `console.amazonaws.com` for the console, and a service
  domain (`cloudformation.amazonaws.com`, `ec2fleet.amazonaws.com`) when a
  service acted for the user (`invokedBy`). S3 wraps the string in brackets.
  Cloud Control's resource handlers run inside CloudFormation, so a change
  made through Cloud Control is recorded as invoked by cloudformation.
- `Resources`: what the event touched, as (type, name) pairs; the name is an
  id (`vol-0123`), a plain name (a bucket, a function), an ARN (SNS, IAM,
  DynamoDB list the ARN and the name both) or a queue URL (SQS). A resource path
  keeps the events whose `Resources` name it by its Cloud Control identifier,
  its ARN or its directory name, exact matches all. Some calls list nothing; then the request's id, name, ARN and URL parameters stand in
  (`_from_request`).

Costs: one request per page of 50 events, PAGES (2) pages a read, so the
cost is flat whatever the filters: a cold `history` is the newest 100 events
of its stream in two requests, and so is every `history --next`, which reads
the next 100 and shows the next rows. A stream of failed retries (an EC2
Fleet with a dead launch template, seen on the lab account) shows an empty
table and says `100 failed not shown`, never silently.

The events come back raw and are kept (`Stream`) in the index's kv table
under `trail|<region>|<attribute>`, with the window they were asked for, the
continuation token and when the last page was read. The cache rule is time
alone: for TTL seconds (three minutes; CloudTrail itself delivers minutes
late) after its last page was read, a stream answers `history` with no
request, as long as the window asked lies within its own (a token is valid
only with its original Start/End, so a window reaching further back, or a
later `--until`, starts a new stream). Every filter is applied here, so `--action`, `--user`,
`--interface`, a path, `-l`, `--json` and a repeated command cost nothing
within that time: a region has one stream.
`history --next` never answers from the cache: it reads the stored stream's
next pages. `--refresh` starts a stream anew; `clear` drops them all with
the rest of the index.
"""

from __future__ import annotations

import datetime as dt
import fnmatch
import json
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .guard import BudgetExceeded
from .model import NodeError

if TYPE_CHECKING:
    from .vfs import Ctx

OPERATIONS: frozenset[tuple[str, str]] = frozenset({("cloudtrail", "LookupEvents")})
PAGE = 50                                   # LookupEvents' maximum
PACE = 0.5                                  # seconds between pages: the API allows two a second per account
TTL = 180.0                                 # seconds a cached stream answers for (CloudTrail lags minutes anyway)
PAGES = 2                                   # requests a read makes: the newest 100 events of the stream
WRITES: tuple[str, str] = ("ReadOnly", "false")   # the one lookup attribute ever sent: the region's write stream
KV_PREFIX = "trail|"                        # the index kv keys the streams live under
RETENTION = dt.timedelta(days=90)           # how far back the event history goes
GLOBAL_EVENTS_REGION = "us-east-1"          # where IAM, STS and CloudFront events are recorded
SOURCE = "AWS CloudTrail"

# CloudFS service directory -> the eventSource domain's first label, where it
# is not the directory name itself (ec2 -> ec2.amazonaws.com needs no entry).
SOURCE_OF: dict[str, str] = {
    "cloudwatch": "monitoring", "elbv2": "elasticloadbalancing", "stepfunctions": "states",
    "emr": "elasticmapreduce", "efs": "elasticfilesystem", "kinesisanalyticsv2": "kinesisanalytics",
    "apigatewayv2": "apigateway", "neptune": "rds", "customer-profiles": "profile", "bedrock-agent": "bedrock",
}

# userAgent fragments -> the interface word, first match wins (Terraform's
# string embeds the Go SDK's; the console's embeds a browser's).
_INTERFACES: list[tuple[str, str]] = [
    ("terraform", "terraform"), ("pulumi", "pulumi"), ("aws-cdk", "cdk"), ("cloudfs/", "cloudfs"),
    ("aws-cli/", "aws-cli"), ("aws-sam-cli", "sam"), ("ansible", "ansible"), ("eksctl", "eksctl"),
    ("console.amazonaws.com", "console"), ("signin.amazonaws.com", "console"), ("aws internal", "console"),
    ("mozilla/", "console"), ("boto3/", "boto3"), ("botocore/", "boto3"),
]
_SDK = re.compile(r"aws-sdk-([a-z]+)")


@dataclass
class Action:
    """One recorded event, as `history` shows it."""

    time: dt.datetime            # aware
    action: str                  # eventName
    user: str                    # who, as worded by `actor`
    interface: str               # through what, as worded by `interface_of`
    source: str                  # eventSource's first label: ec2, iam, monitoring
    region: str
    event_id: str
    resources: list[tuple[str, str]] = field(default_factory=list)  # (ResourceType, ResourceName)
    error: str | None = None     # errorCode: the attempt failed
    read_only: bool = False
    identity_type: str | None = None
    identity_arn: str | None = None
    session: str | None = None   # an assumed role's session name
    user_agent: str | None = None
    names: tuple[str, ...] = ()  # every name the actor goes by, for --user

    @property
    def ok(self) -> bool:
        return self.error is None

    def resource(self, prefer_type: str | None = None) -> str:
        """The resource the action was about, short: the one whose type the
        action names (CreateSecurityGroup -> AWS::EC2::SecurityGroup, not the
        VPC it was made in), else the first; `+N` for the others."""
        if not self.resources:
            return ""
        chosen = self.resources
        for want in (prefer_type, self._noun_type()):
            picked = [r for r in self.resources if want and r[0] == want]
            if picked:
                chosen = picked
                break
        shown = short_name(min(chosen, key=lambda r: _readability(*r))[1])
        others = {short_name(n) for _, n in self.resources} - {shown}
        return shown + (f" +{len(others)}" if others else "")

    def _noun_type(self) -> str | None:
        low = self.action.lower()
        best = None
        for rtype, _ in self.resources:
            noun = rtype.rsplit("::", 1)[-1].lower()
            if noun and noun in low and (best is None or len(noun) > len(best.rsplit("::", 1)[-1])):
                best = rtype
        return best

    def to_json(self) -> dict[str, Any]:
        return {
            "time": self.time.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "action": self.action, "user": self.user, "interface": self.interface, "resource": self.resource(),
            "resources": [{"type": t, "name": n} for t, n in self.resources],
            "source": self.source, "region": self.region, "event_id": self.event_id, "error": self.error,
            "identity": {"type": self.identity_type, "arn": self.identity_arn, "session": self.session},
            "user_agent": self.user_agent,
        }


# requestParameters keys that name a resource, and the structures whose names are not resources.
# A camelCase key ending in a naming word (`instanceId`, `FleetId`, `roleArn`, `dBInstanceIdentifier`)
# or one that is that word alone; not `valid` or `hostname`.
_NAMING_KEY = re.compile(r"^(?:(.*[a-z0-9])(?:Ids?|IDs?|Arns?|ARNs?|Names?|Urls?|URLs?|Identifiers?)"
                         r"|(?:id|ids|arn|arns|name|names|url|urls|identifier))$")
_NOT_RESOURCES = {"filter", "filters", "filterset", "tag", "tags", "tagset", "tagspecification",
                  "tagspecificationset", "tagspecifications"}
_REQUEST_MAX = 50
# eventSource first label -> the service word of a CloudFormation type name, where it is not the label.
_TYPE_SERVICE = {
    "ec2": "EC2", "s3": "S3", "sqs": "SQS", "sns": "SNS", "iam": "IAM", "kms": "KMS", "ecs": "ECS", "ecr": "ECR",
    "efs": "EFS", "rds": "RDS", "ssm": "SSM", "sts": "STS", "lambda": "Lambda", "dynamodb": "DynamoDB",
    "logs": "Logs", "monitoring": "CloudWatch", "events": "Events", "states": "StepFunctions",
    "cloudformation": "CloudFormation", "secretsmanager": "SecretsManager",
    "elasticloadbalancing": "ElasticLoadBalancingV2",
}


def _from_request(source: str, params: Any) -> list[tuple[str, str]]:
    """The resources a request names, for an event whose `Resources` is
    empty: every string under a key ending in Id(s), Arn(s), Name(s) or
    Url(s) (`FleetId`, `instanceId`, `functionName`, `queueUrl`), typed from
    the key (`AWS::EC2::Fleet`). Filters and tags are left out: their names
    are not resources."""
    service = _TYPE_SERVICE.get(source) or (source.upper() if len(source) <= 3 else source.capitalize())
    out: list[tuple[str, str]] = []

    def walk(v: Any, key: str | None, depth: int) -> None:
        if depth > 8 or len(out) >= _REQUEST_MAX:
            return
        if isinstance(v, dict):
            for k, sub in v.items():
                if str(k).lower() in _NOT_RESOURCES:
                    continue
                walk(sub, k if _NAMING_KEY.match(str(k)) else key, depth + 1)
        elif isinstance(v, list):
            for sub in v:
                walk(sub, key, depth + 1)
        elif isinstance(v, str) and key and v and len(v) <= 256 and "\n" not in v:
            stem = _NAMING_KEY.match(key).group(1) or ""  # type: ignore[union-attr]
            noun = (stem[:1].upper() + stem[1:]) if stem else "Resource"
            item = (f"AWS::{service}::{noun}", v)
            if item not in out:
                out.append(item)

    walk(params, None, 0)
    return out


_EC2_ID = re.compile(r"^[a-z]+(?:-[a-z]+)*-[0-9a-f]{8,17}$")
_OPAQUE = re.compile(r"^(?:A[A-Z]{3}[A-Z0-9]{12,}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")


def _readability(rtype: str, name: str) -> int:
    """Which of a resource's recorded names to show: an EC2 resource by its
    id (what its directory is called), anything else by its plain name, then
    its ARN; an opaque id (an IAM role's AROA…, a table's UUID) last."""
    if _OPAQUE.match(name):
        return 3
    if name.startswith("arn:") or "://" in name:
        return 2
    if rtype.startswith("AWS::EC2::"):
        return 0 if _EC2_ID.match(name) else 1
    return 0


def short_name(name: str) -> str:
    """An ARN or URL down to its last segment; ids and names as they are."""
    if name.startswith("arn:"):
        tail = name.split(":", 5)[-1]
        return tail.rsplit("/", 1)[-1] if "/" in tail else tail
    if "://" in name:
        return name.rstrip("/").rsplit("/", 1)[-1]
    return name


def service_label(domain: str | None) -> str:
    """`cloudformation.amazonaws.com` -> `cloudformation`."""
    return (domain or "").split(".")[0] or "?"


def interface_of(user_agent: str | None, identity: dict[str, Any], from_console: bool = False) -> str:
    """How the call was made: one word for a tool (aws-cli, terraform,
    boto3, aws-sdk-go, console), or the full domain of the AWS service that
    made it for the user (cloudformation.amazonaws.com, ec2fleet.amazonaws.com),
    so a service is never read as a tool."""
    invoked = identity.get("invokedBy")
    ua = (user_agent or "").strip().strip("[]").strip()
    low = ua.lower()
    if invoked and str(invoked).endswith(".amazonaws.com") and (not ua or ua == invoked or low.endswith(".amazonaws.com")):
        return str(invoked).lower()
    for fragment, word in _INTERFACES:
        if fragment in low:
            return word
    m = _SDK.search(low)
    if m:
        return f"aws-sdk-{m.group(1)}"
    if low.endswith(".amazonaws.com"):
        return low
    if from_console:
        return "console"
    if not ua:
        return "?"
    return re.split(r"[/ (]", ua, maxsplit=1)[0].lower()[:16] or "?"


def actor(identity: dict[str, Any], username: str | None) -> tuple[str, str | None, tuple[str, ...]]:
    """(who, session name, every name they go by) from `userIdentity`."""
    kind = identity.get("type")
    arn = identity.get("arn") or ""
    issuer = ((identity.get("sessionContext") or {}).get("sessionIssuer") or {})
    role = issuer.get("userName")
    session = arn.rsplit("/", 1)[-1] if kind == "AssumedRole" and "/" in arn else None
    if kind == "IAMUser":
        who = identity.get("userName") or username or "?"
    elif kind == "AssumedRole":
        who = session if role and role.startswith("AWSReservedSSO_") and session else (role or session or username or "?")
    elif kind == "Root":
        who = "root"
    elif kind == "AWSService":
        who = service_label(identity.get("invokedBy"))
    elif kind == "AWSAccount":
        who = f"account {identity.get('accountId') or '?'}"
    elif kind == "FederatedUser":
        who = issuer.get("userName") or (arn.rsplit("/", 1)[-1] if arn else None) or username or "?"
    elif not kind and identity.get("invokedBy"):
        # A service's own housekeeping (EC2 deleting a terminated instance's
        # interface): no type, just the account and the service that acted.
        who = service_label(identity.get("invokedBy"))
    else:
        who = identity.get("userName") or username or (kind or "?")
    names = tuple(n for n in {who, role, session, username, identity.get("userName"), arn} if n)
    return who, session, names


def parse_event(e: dict[str, Any]) -> Action:
    """One LookupEvents item (its summary fields plus the CloudTrailEvent JSON)."""
    raw = e.get("CloudTrailEvent")
    try:
        j = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    except ValueError:
        j = {}
    identity = j.get("userIdentity") or {}
    who, session, names = actor(identity, e.get("Username"))
    time = e.get("EventTime")
    if isinstance(time, str):
        time = dt.datetime.fromisoformat(time.replace("Z", "+00:00"))
    elif not isinstance(time, dt.datetime):
        t = j.get("eventTime")
        time = dt.datetime.fromisoformat(str(t).replace("Z", "+00:00")) if t else dt.datetime.now(dt.timezone.utc)
    if time.tzinfo is None:
        time = time.replace(tzinfo=dt.timezone.utc)
    ro = e.get("ReadOnly", j.get("readOnly"))
    resources = [(r.get("ResourceType") or "", r.get("ResourceName") or "") for r in (e.get("Resources") or [])]
    resources = [(t, n) for t, n in resources if n]
    if not resources and j.get("requestParameters"):
        resources = _from_request(service_label(e.get("EventSource") or j.get("eventSource")), j["requestParameters"])
    return Action(
        time=time, action=e.get("EventName") or j.get("eventName") or "?", user=who,
        interface=interface_of(j.get("userAgent"), identity, str(j.get("sessionCredentialFromConsole")) == "true"),
        source=service_label(e.get("EventSource") or j.get("eventSource")), region=j.get("awsRegion") or "",
        event_id=e.get("EventId") or j.get("eventID") or "", resources=resources, error=j.get("errorCode"),
        read_only=str(ro).lower() == "true" if ro is not None else False, identity_type=identity.get("type"),
        identity_arn=identity.get("arn"), session=session, user_agent=j.get("userAgent"), names=names,
    )


def _glob(pattern: str | None, *values: str | None) -> bool:
    if not pattern:
        return True
    return any(fnmatch.fnmatchcase(v.lower(), pattern.lower()) for v in values if v)


@dataclass
class Query:
    """What to look up and how to filter it. `attribute` is the one
    server-side lookup attribute (WRITES); `sources` (eventSource first
    labels), `resources`, `types`, the action, user and interface patterns
    are applied here."""

    region: str
    start: dt.datetime
    end: dt.datetime
    attribute: tuple[str, str] | None = None     # (AttributeKey, AttributeValue)
    sources: frozenset[str] = frozenset()        # empty: any service
    action: str | None = None                    # glob
    user: str | None = None                      # glob over every name the actor goes by (ARNs: see keeps)
    interface: str | None = None                 # glob
    failed: bool = False                         # include failed attempts
    resources: frozenset[str] = frozenset()      # keep only events touching one of these names (exact)
    types: frozenset[str] = frozenset()          # keep only events touching a resource of these types

    def keeps(self, a: Action) -> str | None:
        """None when the action is shown; else why it is left out."""
        if a.read_only:
            return "read"
        if a.error and not self.failed:
            return "failed"
        if self.sources and a.source not in self.sources:
            return "scope"
        if self.resources and not any(n in self.resources for _, n in a.resources):
            return "scope"
        if self.types and not any(t in self.types for t, _ in a.resources):
            return "scope"
        # --interface cloudformation matches cloudformation.amazonaws.com: a service's first label too
        label = service_label(a.interface) if a.interface.endswith(".amazonaws.com") else None
        # An ARN is matched only by a pattern with a colon (`--user '*:user/bob'`): no
        # name has one, and every ARN starts with "arn:", so `--user 'a*'` would match anyone.
        names = a.names if ":" in (self.user or "") else tuple(n for n in a.names if ":" not in n)
        if not _glob(self.action, a.action) or not _glob(self.user, *names) \
                or not _glob(self.interface, a.interface, label):
            return "filter"
        return None


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S%z")


def _when(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))


def stream_key(region: str, attribute: tuple[str, str] | None) -> str:
    return f"{KV_PREFIX}{region}|{attribute[0]}={attribute[1]}" if attribute else f"{KV_PREFIX}{region}|all"


class Stream:
    """The raw events one lookup (region, attribute, window) has returned so
    far, newest first, kept in the index for TTL seconds and paged further
    on demand. `events` are LookupEvents items as JSON keeps them (EventTime
    as ISO 8601 text); `frontier` is the time of the oldest one."""

    def __init__(self, region: str, attribute: tuple[str, str] | None, start: dt.datetime, end: dt.datetime):
        self.region, self.attribute, self.start, self.end = region, attribute, start, end
        self.events: list[dict[str, Any]] = []
        self.token: str | None = None
        self.started = False
        self.pages = 0
        self.fetched_at: float | None = None   # time.time() of the last page read
        self.cached = False                    # came from the index, not read by this command
        self._last: float | None = None        # time.monotonic() of the last request (pacing)

    @property
    def key(self) -> str:
        return stream_key(self.region, self.attribute)

    @property
    def exhausted(self) -> bool:
        return self.started and self.token is None

    @property
    def frontier(self) -> dt.datetime | None:
        return _when(self.events[-1]["EventTime"]) if self.events else None

    def done(self, start: dt.datetime) -> bool:
        """Whether every event back to `start` is here: the stream ran out,
        or its oldest event is already older than `start`."""
        return self.exhausted or (self.frontier is not None and self.frontier < start)

    def spans(self, start: dt.datetime, end: dt.datetime) -> bool:
        """Whether the window [start, end] lies within the stream's own, with
        TTL of slack at the end (what arrived after the stream's end is
        accepted as not there yet: CloudTrail delivers minutes late). A window
        reaching further back, or a later `--until`, needs a new stream: a
        token is valid only with its original Start/End."""
        return start >= self.start and end <= self.end + dt.timedelta(seconds=TTL)

    def reaches(self, end: dt.datetime) -> bool:
        """Whether the pages read so far reach back to `end`: the stream ran
        out, or its oldest event is no newer than `end`. A stream that read
        only the last hours says nothing about a window that ended days ago."""
        return self.exhausted or (self.frontier is not None and self.frontier <= end)

    def covers(self, start: dt.datetime, end: dt.datetime, now: float) -> bool:
        """Whether `history` over [start, end] is answered from this stream:
        its last page read within TTL, the window within its own (`spans`),
        and its pages reaching into the window (`reaches`)."""
        return (self.fetched_at is not None and now - self.fetched_at <= TTL and self.spans(start, end)
                and self.reaches(end))

    # --- the index ---------------------------------------------------------
    @classmethod
    def load(cls, ctx: "Ctx", region: str, attribute: tuple[str, str] | None) -> "Stream | None":
        d = ctx.index.kv_get(stream_key(region, attribute))
        if not d:
            return None
        st = cls(region, tuple(d["attribute"]) if d.get("attribute") else None, _when(d["start"]), _when(d["end"]))
        st.events, st.token, st.started = d.get("events", []), d.get("token"), bool(d.get("started"))
        st.pages, st.fetched_at = d.get("pages", 0), d.get("fetched_at")
        return st

    def save(self, ctx: "Ctx") -> None:
        """Store the stream; streams past their TTL go (a page is ~100 KB of
        raw JSON, and a stream is kept whole until it is asked for again or
        swept here, so the index does not grow with every lookup made)."""
        expired = ctx.index.kv_expired(KV_PREFIX, "fetched_at", time.time() - TTL)
        if expired:
            ctx.index.kv_delete(k for k in expired if k != self.key)
        ctx.index.kv_set(self.key, {
            "region": self.region, "attribute": list(self.attribute) if self.attribute else None,
            "start": _iso(self.start), "end": _iso(self.end), "events": self.events, "token": self.token,
            "started": self.started, "pages": self.pages, "fetched_at": self.fetched_at,
        })

    @classmethod
    def get(cls, ctx: "Ctx", region: str, attribute: tuple[str, str] | None, start: dt.datetime,
            end: dt.datetime, *, refresh: bool = False) -> "Stream":
        """The cached stream when it covers the window and is fresh, else a
        new one (stored once it has read a page)."""
        now = time.time()
        if not refresh:
            cached = cls.load(ctx, region, attribute)
            if cached is not None and cached.covers(start, end, now):
                cached.cached = True
                return cached
        return cls(region, attribute, start, end)

    # --- reading -------------------------------------------------------------
    def params(self, token: str | None) -> dict[str, Any]:
        kw: dict[str, Any] = {"StartTime": self.start, "EndTime": self.end, "MaxResults": PAGE}
        if self.attribute:
            kw["LookupAttributes"] = [{"AttributeKey": self.attribute[0], "AttributeValue": self.attribute[1]}]
        if token:
            kw["NextToken"] = token
        return kw

    def page(self, ctx: "Ctx") -> int:
        """One request, no sooner than PACE after the last; a throttled one waits a
        second and is tried once more. Returns how many events it added."""
        if self._last is not None:
            wait = PACE - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
        self._last = time.monotonic()
        try:
            resp = ctx.call("cloudtrail", self.region, "lookup_events", **self.params(self.token))
        except NodeError as exc:
            if exc.code != "ThrottlingException":
                raise
            time.sleep(2 * PACE)
            self._last = time.monotonic()
            resp = ctx.call("cloudtrail", self.region, "lookup_events", **self.params(self.token))
        self.started = True
        self.pages += 1
        self.fetched_at = time.time()
        items = resp.get("Events") or []
        for e in items:
            e = dict(e)
            t = e.get("EventTime")
            if isinstance(t, dt.datetime):
                e["EventTime"] = _iso(t)
            self.events.append(e)
        self.token = resp.get("NextToken") or None
        self.save(ctx)
        return len(items)


class Lookup:
    """One command's reading of a stream: `pages` more pages first (none for
    a cached `history`), then every event in the window with the query's
    filters applied, `offset` matches skipped (what earlier runs showed) and
    up to `limit` returned; what was left out is counted. The pages are read
    whatever the command's own filters and limit, so one read answers every
    later question about the same stream (a service, an action, a user, a
    tool) and the failed count in the footer is the same however many rows
    are shown."""

    def __init__(self, query: Query, stream: Stream, offset: int = 0):
        self.query = query
        self.stream = stream
        self.offset = offset
        self.scanned = 0                       # events of the window looked at
        self.skipped: dict[str, int] = {"read": 0, "failed": 0, "scope": 0, "filter": 0}
        self.failed_actions: dict[str, int] = {}
        self.note: str | None = None           # why fewer pages were read: the request budget
        self.pages = 0                         # pages this command read
        self.more = False                      # matches may remain beyond what was returned
        self.from_cache = False                # answered without a request

    @property
    def exhausted(self) -> bool:
        return self.stream.done(self.query.start)

    def take(self, ctx: "Ctx", limit: int, pages: int) -> list[Action]:
        """Read `pages` pages (fewer when the window ends, or the request
        budget does, with `note` set), then up to `limit` matches after
        `offset`, newest first."""
        q, st = self.query, self.stream
        self.scanned, self.pages, self.note = 0, 0, None
        self.skipped = {k: 0 for k in self.skipped}
        self.failed_actions = {}
        for _ in range(pages):
            if st.done(q.start):
                break
            try:
                st.page(ctx)
            except BudgetExceeded as exc:
                self.note = str(exc)
                break
            self.pages += 1
        matches: list[Action] = []
        for e in st.events:
            a = parse_event(e)
            if a.time < q.start or a.time > q.end:
                continue
            self.scanned += 1
            why = q.keeps(a)
            if why is not None:
                self.skipped[why] = self.skipped.get(why, 0) + 1
                if why == "failed":
                    key = f"{a.action} by {a.user} via {a.interface}"
                    self.failed_actions[key] = self.failed_actions.get(key, 0) + 1
                continue
            matches.append(a)
        out = matches[self.offset:self.offset + limit]
        self.more = len(matches) > self.offset + len(out) or not st.done(q.start)
        self.from_cache = self.pages == 0 and st.fetched_at is not None
        if self.from_cache:
            ctx.used_cache(st.fetched_at)
        return out

__all__ = [
    "GLOBAL_EVENTS_REGION",
    "OPERATIONS",
    "PACE",
    "PAGE",
    "PAGES",
    "RETENTION",
    "SOURCE",
    "SOURCE_OF",
    "TTL",
    "WRITES",
    "Action",
    "Lookup",
    "Query",
    "Stream",
    "actor",
    "interface_of",
    "parse_event",
    "service_label",
    "short_name",
    "stream_key",
]
