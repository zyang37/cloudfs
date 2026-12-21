"""s3/: the buckets homed in this region, each a directory of its files.

    /<region>/s3/                     general-purpose, directory and table buckets
    /<region>/s3/<bucket>/            the bucket's key tree, split on "/"
      <prefix>/                         a key prefix
      <name>                            an object (a file: `cat` = metadata)
      .metadata.json                    bucket configuration (Cloud Control)     hidden
      .policy.json                      the bucket policy (Cloud Control)        hidden
      .notifications/                   direct Lambda event configurations and target links (hidden)
      .versions/                        every version, as a key tree             hidden
        <prefix>/                         a key prefix
        <name>/                           one key: a directory of its versions
          <versionId>                       a version or a delete marker
      .uploads/                         in-progress multipart uploads            hidden
        <prefix>/                         a key prefix
        <name>                            an upload (several on one key: <name>~<id>)

Hidden entries show with `ls -a`. Names are single path segments escaped with
paths.escape: "/" inside a name reads "%2F", an empty segment reads "%". So key
"a//b" is a/%/b and the folder marker "folder/" is the file "%" inside folder/.
A real top-level key whose first segment is .metadata.json, .policy.json,
.versions or .uploads (or starts with NUL) is shown with a leading "%00" (e.g.
"%00.versions/"), so it never hides behind, or is hidden by, the bucket's own
entries. JSON entries keep the exact key in `target` (s3://bucket/key).

A name can be both a prefix and an object ("logs" and "logs/x"): cat wants the
object, cd/ls want the prefix; stat follows what the cached listing holds.

Opening .notifications/ costs one GetBucketNotificationConfiguration, cached as a
listing. Each child has relationship.json (events, filters, evidence, fetch time,
and unknown downstream effects) and a target link. Qualified/cross-account
targets remain exact ARN links. SNS/SQS and EventBridge routes are reported as
unfollowed. Ordinary bucket listings and walks do not fetch notifications.
Directory and table buckets have no .notifications/.

.policy.json is the bucket's resource policy (AWS::S3::BucketPolicy, one
Cloud Control read): `Bucket` and `PolicyDocument`, the document as JSON. A
bucket without a policy reads `"PolicyDocument": null` rather than failing,
so "no policy" is an answer. General-purpose buckets only.

Reads are metadata-only: `cat` on an object prints its listing record plus
HeadObject headers, never the body (GetObject is not allowlisted).

A bucket appears only under its home region. S3 answers for a bucket from any
regional endpoint, so every bucket path first checks the home region: from the
fresh cached bucket listing, else one HeadBucket, whose answer is kept in the
index.

Directory buckets (S3 Express One Zone, names ending "--x-s3") come from
ListDirectoryBuckets and are browsable like any bucket; botocore opens their
short-lived session with CreateSession by itself. They have no versioning, so
no .versions/. Their configuration is AWS::S3Express::DirectoryBucket.

Table buckets (S3 Tables) come from s3tables ListTableBuckets and hold tables,
not objects:

    /<region>/s3/<table-bucket>/      namespaces
      <namespace>/                      tables (files: `cat` = GetTable)
      .metadata.json                    GetTableBucket                           hidden

Table bucket names live apart from S3 bucket names, so one can equal a general
or directory bucket's name. Then (and only then) the listing shows the table
bucket as "<name>~table"; "~" is never part of an S3 bucket name, and a path
ending in "~table" always means the table bucket. A deep jump to a plain name
that is not cached tries a general bucket first (HeadBucket), then a table
bucket of that name (GetTableBucket); the answer is kept in the index.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
from typing import Any

from .. import paths
from ..guard import BudgetExceeded
from ..model import Denied, Entry, Kind, NodeError, NotFound, Page, Status, Unavailable
from ..nodes import (
    FileNode,
    LinkNode,
    Node,
    ResourceDef,
    ResourceNode,
    ServiceDef,
    StaticDir,
)
from .jsonable import iso
from .metrics import MetricTable

TYPE = "AWS::S3::Bucket"
OPERATIONS = frozenset({("s3", op) for op in (
    "ListBuckets", "ListObjectsV2", "ListObjectVersions", "ListMultipartUploads", "HeadObject", "HeadBucket",
    "GetBucketVersioning", "ListDirectoryBuckets", "GetBucketNotificationConfiguration",
    # S3 Express directory buckets: botocore calls CreateSession by itself
    # before any request to one. It issues short-lived credentials and
    # changes no resource; GetObject/PutObject stay blocked.
    "CreateSession",
)} | {("s3tables", op) for op in ("ListTableBuckets", "GetTableBucket", "ListNamespaces", "ListTables", "GetTable")})
S3_METRICS = MetricTable.units("AWS/S3", BucketSizeBytes="Bytes", NumberOfObjects="Count")
DIR_TYPE = "AWS::S3Express::DirectoryBucket"
TABLE_TYPE = "AWS::S3Tables::TableBucket"
TABLE_SUFFIX = "~table"
KIND_KEY = "s3-kind:"
DATA = "not shown: cloudfs reads metadata only"
PAGE = 1000  # S3's own maximum; look-ahead counts then read "1000+ entries"
HOME_KEY = "s3-home:"
POLICY_TYPE = "AWS::S3::BucketPolicy"
RESERVED = (".metadata.json", ".policy.json", ".versions", ".uploads", ".notifications")
BODY = "not shown: cloudfs reads metadata only"


def is_directory_bucket(name: str) -> bool:
    return name.endswith("--x-s3")


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
class DeleteMarkerHit(Exception):
    """HeadObject(VersionId) named a delete marker (S3 answers 405)."""


def _call(ctx, region: str, op: str, **kwargs) -> dict[str, Any]:
    """An S3 call; HeadObject(VersionId) on a delete marker raises DeleteMarkerHit."""
    try:
        return ctx.call("s3", region, op, **kwargs)
    except NodeError as err:
        if op == "head_object" and kwargs.get("VersionId") and (
                err.code in ("405", "MethodNotAllowed") or err.http_status == 405):
            raise DeleteMarkerHit() from err.__cause__
        raise


TABLE_NOT_FOUND = {"NotFoundException", "NotFound", "404"}
TABLE_DENIED = {"ForbiddenException", "AccessDeniedException", "AccessDenied", "403"}


def _tcall(ctx, region: str, op: str, missing: str | None = None, **kwargs) -> dict[str, Any]:
    """An s3tables call. Its NotFoundException / ForbiddenException become
    plain not found / denied (`missing` is the not-found message)."""
    try:
        return ctx.call("s3tables", region, op, **kwargs)
    except NodeError as err:
        if err.code in TABLE_NOT_FOUND:
            raise NotFound(missing or f"{err.operation}: not found: {err.message}") from None
        if err.code in TABLE_DENIED:
            raise Denied(f"{err.operation}: {err.code}: {err.message}") from None
        raise


def _date(value: Any) -> str:
    text = iso(value)
    return text[:10] if text else "?"


def _when(value: Any) -> str:
    """'2026-11-04 02:23' (UTC), for ls -l."""
    text = iso(value)
    return f"{text[:10]} {text[11:16]}" if text and len(text) >= 16 else (text or "?")


def _ts(value: Any) -> float:
    if isinstance(value, _dt.datetime):
        return value.timestamp()
    try:
        return _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def human_size(n: int | None) -> str:
    if n is None:
        return "? B"
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1000 or unit == "TB":
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1000
    return f"{size:.1f} TB"  # unreachable


def uri(bucket: str, key: str = "", **query: str) -> str:
    q = "&".join(f"{k}={v}" for k, v in query.items() if v)
    return f"s3://{bucket}/{key}" + (f"?{q}" if q else "")


def buckets_path(region: str) -> str:
    return paths.join(region, "s3")


def bucket_path(region: str, bucket: str) -> str:
    return paths.join(region, "s3", paths.escape(bucket))


def root_display(seg: str) -> str:
    """A bucket-root name: real segments that would collide with the bucket's
    own hidden entries (or start with NUL) get one leading NUL ("%00")."""
    return "\x00" + seg if seg in RESERVED or seg.startswith("\x00") else seg


def root_real(name: str) -> str:
    return name[1:] if name.startswith("\x00") else name


def bucket_home(ctx, region: str, bucket: str) -> str:
    """The bucket's home region; 0 calls when known, else one HeadBucket."""
    category = buckets_path(region)
    if ctx.reader.fresh_scan(category) is not None:
        hit = ctx.index.find_entry(category, paths.escape(bucket))
        if hit is not None:
            return (hit.summary or {}).get("BucketRegion") or region
    known = ctx.index.kv_get(HOME_KEY + bucket)
    if known and ctx.fresh(known.get("at")):
        if known.get("region") is None:
            raise NotFound(_no_such_bucket(region, bucket))
        return known["region"]
    try:
        resp = _call(ctx, region, "head_bucket", Bucket=bucket)
    except Denied:
        raise
    except NodeError as exc:
        # A directory bucket's HeadBucket goes through CreateSession; a missing
        # one (or one in another zone) fails there. Say it plainly.
        if isinstance(exc, NotFound) or is_directory_bucket(bucket):
            ctx.index.kv_set(HOME_KEY + bucket, {"region": None, "at": ctx.now()})
            raise NotFound(_no_such_bucket(region, bucket)) from None
        raise
    home = resp.get("BucketRegion") or region
    ctx.index.kv_set(HOME_KEY + bucket, {"region": home, "at": ctx.now()})
    return home


def _no_such_bucket(region: str, bucket: str) -> str:
    if is_directory_bucket(bucket):
        return f"no such directory bucket in {region}: {bucket}"
    return f"no such bucket: {bucket}"


def check_home(ctx, region: str, bucket: str) -> None:
    home = bucket_home(ctx, region, bucket)
    if home != region:
        raise NotFound(f"bucket {bucket} is homed in {home}, not {region}: see {bucket_path(home, bucket)}")


def _cached(ctx, dir_path: str, name: str) -> tuple[list[Entry], bool]:
    """Cached entries named `name` (escaped lookup) and whether the listing is complete."""
    scan = ctx.index.get_scan(dir_path)
    if scan is None:
        return [], False
    esc = paths.escape(name)
    hits = [e for e in ctx.index.get_entries(dir_path) if e.name == esc]
    return hits, scan.complete


def _pick(ctx, dir_path: str, name: str, want: str) -> tuple[str, Entry | None]:
    """Decide "prefix" or "leaf" for an ambiguous name, from intent and cache."""
    hits, complete = _cached(ctx, dir_path, name)
    kinds = {e.kind for e in hits}
    leaf = next((e for e in hits if e.kind == Kind.FILE), None)
    if want == "file":
        if complete and kinds == {Kind.DIR}:
            return "prefix", None
        return "leaf", leaf
    if want == "dir":
        if complete and kinds == {Kind.FILE}:
            return "leaf", leaf
        return "prefix", None
    if Kind.DIR in kinds or not kinds:
        return "prefix", None
    return "leaf", leaf


def _token(resp: dict[str, Any], *pairs: tuple[str, str], **extra: Any) -> str | None:
    if not resp.get("IsTruncated"):
        return None
    marker = {k: resp.get(src) for k, src in pairs if resp.get(src) is not None}
    return json.dumps({**extra, **marker}) if marker else None


def _untoken(token: str | None) -> dict[str, Any]:
    return json.loads(token) if token else {}


HEAD_FIELDS = (
    "ContentType", "ContentEncoding", "ContentLanguage", "ContentDisposition", "CacheControl", "Expires",
    "ExpiresString", "WebsiteRedirectLocation", "Metadata", "ServerSideEncryption", "SSEKMSKeyId",
    "BucketKeyEnabled", "SSECustomerAlgorithm", "ReplicationStatus", "ObjectLockMode", "ObjectLockRetainUntilDate",
    "ObjectLockLegalHoldStatus", "ArchiveStatus", "Restore", "Expiration", "PartsCount", "ChecksumCRC32",
    "ChecksumCRC32C", "ChecksumCRC64NVME", "ChecksumSHA1", "ChecksumSHA256", "ChecksumType", "TagCount",
    "MissingMeta",
)


def head_record(bucket: str, key: str, listing: dict[str, Any] | None, head: dict[str, Any],
                version: str | None = None) -> dict[str, Any]:
    """What `cat` prints for an object: its URI, listing record, HeadObject headers."""
    out: dict[str, Any] = {"URI": uri(bucket, key, versionId=version or ""), "Bucket": bucket, "Key": key}
    if version:
        out["VersionId"] = version
    rec = dict(listing or {})
    rec.pop("Key", None)
    out.update({k: v for k, v in rec.items() if v is not None})
    if head.get("ContentLength") is not None:
        out["Size"] = head["ContentLength"]
    if head.get("LastModified") is not None:
        out["LastModified"] = iso(head["LastModified"])
    if head.get("ETag") is not None:
        out["ETag"] = head["ETag"]
    if head.get("StorageClass"):
        out["StorageClass"] = head["StorageClass"]
    out.setdefault("StorageClass", "STANDARD")  # HeadObject omits it for STANDARD
    if head.get("VersionId") and not version:
        out["VersionId"] = head["VersionId"]
    for f in HEAD_FIELDS:
        v = head.get(f)
        if f == "Expiration" and v == "NotImplemented":  # what directory buckets answer
            continue
        if v not in (None, "", {}):
            out[f] = iso(v) if isinstance(v, _dt.datetime) else v
    out["Body"] = BODY
    return out


# --------------------------------------------------------------------------
# /<region>/s3: buckets homed in this region
# --------------------------------------------------------------------------
def bucket_entry(b: dict[str, Any], region: str, directory: bool = False) -> Entry:
    created = b.get("CreationDate")
    when = f"created {_date(created)}" if created else None
    note = "; ".join(x for x in ("directory bucket" if directory else None, when) if x) or None
    summary = {"CreationDate": iso(created), "BucketRegion": b.get("BucketRegion") or region}
    if directory:
        summary["BucketType"] = "Directory"
    return Entry(
        name=paths.escape(b["Name"]), kind=Kind.RESOURCE, resource_type=DIR_TYPE if directory else TYPE,
        identifier=b["Name"], arn=b.get("BucketArn") or (None if directory else f"arn:aws:s3:::{b['Name']}"),
        summary=summary, note=note,
    )


def table_bucket_arn(ctx, region: str, name: str) -> str:
    return f"arn:aws:s3tables:{region}:{ctx.account()}:bucket/{name}"


def table_bucket_entry(b: dict[str, Any], region: str, display: str) -> Entry:
    created = b.get("createdAt")
    note = "table bucket" + (f"; created {_date(created)}" if created else "")
    return Entry(
        name=paths.escape(display), kind=Kind.RESOURCE, resource_type=TABLE_TYPE, identifier=b["arn"],
        arn=b["arn"], note=note,
        summary={"CreationDate": iso(created), "BucketRegion": region, "BucketType": "Table",
                 "TableBucketName": b["name"], "TableBucketARN": b["arn"]},
    )


def list_buckets(ctx, region: str, token: str | None) -> Page:
    """Buckets whose home is `region`, from three listings, each paged by its
    own token: general-purpose buckets (ListBuckets filtered by BucketRegion,
    through that region's endpoint), directory buckets (ListDirectoryBuckets),
    table buckets (s3tables ListTableBuckets). The page token says which
    listing comes next. A failure of the last two is a page note, not an error."""
    t = _untoken(token) if token and token.startswith("{") else ({"gp": token} if token else {})
    phase = "gp" if not t or "gp" in t else ("dir" if "dir" in t else "tb")
    entries: list[Entry] = []
    notes: list[str] = []

    def page(nxt: dict[str, Any] | None) -> Page:
        return Page(entries, json.dumps(nxt) if nxt else None, note="; ".join(notes) or None)

    if phase == "gp":
        kwargs: dict[str, Any] = {"BucketRegion": region, "MaxBuckets": 1000}
        if t.get("gp"):
            kwargs["ContinuationToken"] = t["gp"]
        resp = _call(ctx, region, "list_buckets", **kwargs)
        entries += [bucket_entry(b, region) for b in resp.get("Buckets", [])]
        if resp.get("ContinuationToken"):
            return page({"gp": resp["ContinuationToken"]})
        phase = "dir"
    if phase == "dir":
        kwargs = {"ContinuationToken": t["dir"]} if t.get("dir") else {}
        try:
            resp = _call(ctx, region, "list_directory_buckets", **kwargs)
        except Unavailable:
            resp = {}  # no S3 Express here
        except (NodeError, BudgetExceeded) as exc:
            resp = {}
            notes.append(f"directory buckets not listed: {exc}")
        entries += [bucket_entry(b, region, directory=True) for b in resp.get("Buckets", [])
                    if (b.get("BucketRegion") or region) == region]
        if resp.get("ContinuationToken"):
            return page({"dir": resp["ContinuationToken"]})
        t = {}
    kwargs = {"continuationToken": t["tb"]} if t.get("tb") else {}
    try:
        resp = _tcall(ctx, region, "list_table_buckets", **kwargs)
    except Unavailable:
        return page(None)  # no S3 Tables here
    except (NodeError, BudgetExceeded) as exc:
        notes.append(f"table buckets not listed: {exc}")
        return page(None)
    # A table bucket named like a bucket on this or an earlier page gets "~table".
    taken = {e.identifier for e in entries}
    taken |= {e.identifier for e in ctx.index.get_entries(buckets_path(region))
              if (e.summary or {}).get("BucketType") != "Table"}
    for b in resp.get("tableBuckets", []):
        display = b["name"] + TABLE_SUFFIX if b["name"] in taken else b["name"]
        entries.append(table_bucket_entry(b, region, display))
    nxt = resp.get("continuationToken")
    return page({"tb": nxt} if nxt else None)


def bucket_kind(ctx, region: str, name: str) -> tuple[str, str]:
    """("general" | "directory" | "table", real bucket name) for a name under
    /<region>/s3. 0 calls when the listing or an earlier answer is cached;
    else HeadBucket, then (if that finds no bucket of ours) GetTableBucket."""
    if name.endswith(TABLE_SUFFIX) and len(name) > len(TABLE_SUFFIX):
        return "table", name[: -len(TABLE_SUFFIX)]
    if is_directory_bucket(name):
        return "directory", name
    category = buckets_path(region)
    if ctx.reader.fresh_scan(category) is not None:
        hit = ctx.index.find_entry(category, paths.escape(name))
        if hit is not None:
            return ("table" if (hit.summary or {}).get("BucketType") == "Table" else "general"), name
    key = f"{KIND_KEY}{region}:{name}"
    known = ctx.index.kv_get(key)
    if known and ctx.fresh(known.get("at")):
        if known["kind"] == "none":
            raise NotFound(_no_such_bucket(region, name))
        return known["kind"], name
    try:
        bucket_home(ctx, region, name)
        kind = "general"
    except (NotFound, Denied) as first:
        # No general bucket of ours by that name (or it is someone else's):
        # a table bucket? If not, the first answer stands.
        try:
            _tcall(ctx, region, "get_table_bucket", tableBucketARN=table_bucket_arn(ctx, region, name))
        except NotFound:
            if isinstance(first, NotFound):
                ctx.index.kv_set(key, {"kind": "none", "at": ctx.now()})
            raise first from None
        except (Denied, Unavailable):
            raise first from None
        kind = "table"
    ctx.index.kv_set(key, {"kind": kind, "at": ctx.now()})
    return kind, name


def get_bucket(ctx, region: str, identifier: str) -> dict[str, Any]:
    """Bucket configuration from Cloud Control, after the home-region check."""
    check_home(ctx, region, identifier)
    type_name = DIR_TYPE if is_directory_bucket(identifier) else TYPE
    return ctx.reads.get(region, type_name, identifier, check=True)


def get_bucket_policy(ctx, region: str, bucket: str) -> dict[str, Any]:
    """The bucket's policy from Cloud Control, after the home-region check.
    No policy is `"PolicyDocument": null`."""
    check_home(ctx, region, bucket)
    try:
        props = ctx.reads.get(region, POLICY_TYPE, bucket)
    except NotFound:
        return {"Bucket": bucket, "PolicyDocument": None}
    doc = props.get("PolicyDocument")
    if isinstance(doc, str):  # the document as JSON, so grep matches its fields
        try:
            props = {**props, "PolicyDocument": json.loads(doc)}
        except ValueError:
            pass
    return props


# --------------------------------------------------------------------------
# the key tree
# --------------------------------------------------------------------------
class _InBucket(Node):
    """Common to every node below a bucket."""

    def __init__(self, path: str, region: str, bucket: str):
        super().__init__(path)
        self.region = region
        self.bucket = bucket


def list_level(ctx, region: str, bucket: str, prefix: str, token: str | None, root: bool = False) -> Page:
    """One page of one level of the key tree (ListObjectsV2, Delimiter "/")."""
    check_home(ctx, region, bucket)
    kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix, "Delimiter": "/", "MaxKeys": PAGE}
    if token:
        kwargs["ContinuationToken"] = token
    resp = _call(ctx, region, "list_objects_v2", **kwargs)
    cps = resp.get("CommonPrefixes") or []
    objs = resp.get("Contents") or []
    if not token and prefix and not cps and not objs:
        raise NotFound(f"no keys with this prefix: {uri(bucket, prefix)}")
    name = root_display if root else (lambda s: s)
    n = len(prefix)
    items: list[tuple[str, int, Entry]] = []
    for cp in cps:
        p = cp["Prefix"]
        items.append((p, 0, Entry(name=paths.escape(name(p[n:-1])), kind=Kind.DIR, summary={"Prefix": p})))
    for o in objs:
        items.append((o["Key"], 1, object_entry(bucket, o, name(o["Key"][n:]))))
    items.sort(key=lambda t: (t[0], t[1]))
    return Page([e for _, _, e in items], resp.get("NextContinuationToken") if resp.get("IsTruncated") else None)


def object_entry(bucket: str, o: dict[str, Any], rel: str) -> Entry:
    key = o["Key"]
    size = o.get("Size")
    parts = [human_size(size), _when(o.get("LastModified"))]
    if o.get("StorageClass") and o["StorageClass"] != "STANDARD":
        parts.append(o["StorageClass"])
    if rel in ("", "\x00") or key.endswith("/"):
        parts.append("folder marker")
    return Entry(
        name=paths.escape(rel), kind=Kind.FILE, target=uri(bucket, key), note="  ".join(parts),
        summary={"Key": key, "Size": size, "LastModified": iso(o.get("LastModified")), "ETag": o.get("ETag"),
                 "StorageClass": o.get("StorageClass")},
    )


class PrefixNode(_InBucket):
    """<bucket>/<prefix...>: one level of keys and sub-prefixes per scan."""

    lookahead = True

    def __init__(self, path: str, region: str, bucket: str, prefix: str):
        super().__init__(path, region, bucket)
        self.prefix = prefix  # exact key prefix, ends with "/"

    def scan(self, ctx, token):
        return list_level(ctx, self.region, self.bucket, self.prefix, token)

    def child(self, ctx, name, want="any"):
        return _key_child(ctx, self, self.prefix, name, name, want)

    def describe(self, ctx):
        return {"bucket": self.bucket, "prefix": self.prefix, "uri": uri(self.bucket, self.prefix),
                "region": self.region}


def _key_child(ctx, parent: Node, prefix: str, name: str, seg: str, want: str) -> Node:
    """Child `name` (as listed) of a key-tree level; `seg` is the real key segment."""
    p = parent.child_path(name)
    kind, entry = _pick(ctx, parent.path, name, want)
    if kind == "prefix":
        return PrefixNode(p, parent.region, parent.bucket, prefix + seg + "/")
    return ObjectNode(p, parent.region, parent.bucket, prefix + seg, entry)


class ObjectNode(_InBucket):
    """An object: a file whose `cat` is its record plus HeadObject headers."""

    kind = Kind.FILE

    def __init__(self, path: str, region: str, bucket: str, key: str, entry: Entry | None = None):
        super().__init__(path, region, bucket)
        self.key = key
        self.entry = entry
        self.uri = uri(bucket, key)

    def read(self, ctx, opts):
        check_home(ctx, self.region, self.bucket)
        try:
            head = _call(ctx, self.region, "head_object", Bucket=self.bucket, Key=self.key)
        except NotFound:
            raise NotFound(f"no such object: {self.uri}") from None
        return head_record(self.bucket, self.key, self.entry.summary if self.entry else None, head)

    def describe(self, ctx):
        out = {"bucket": self.bucket, "key": self.key, "uri": self.uri, "region": self.region}
        if self.entry is not None:
            out["record"] = self.entry.summary
        return out


# --------------------------------------------------------------------------
# the bucket directory
# --------------------------------------------------------------------------
class NotificationsNode(Node):
    """Lazy, cached direct Lambda notifications; never entered by ordinary walks."""

    walk_skip = True

    def __init__(self, path, owner):
        super().__init__(path)
        self.owner = owner
        self.region = owner.region

    def scan(self, ctx, token):
        check_home(ctx, self.region, self.owner.bucket)
        response = _call(ctx, self.region, "get_bucket_notification_configuration", Bucket=self.owner.bucket)
        entries = []

        for config in response.get("LambdaFunctionConfigurations", []):

            # AWS assigns unique IDs; hash only when an older response omits one.
            digest = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
            name = paths.escape(str(config.get("Id") or digest))
            entries.append(Entry(name=name, kind=Kind.DIR, summary=config,
                                 note="configured invocation; downstream changes unknown"))

        other = len(response.get("QueueConfigurations", [])) + len(response.get("TopicConfigurations", []))
        bridge = "EventBridgeConfiguration" in response
        note = ("Direct S3-to-Lambda configuration only; delivery and Lambda effects are not verified. "
                f"Not followed: {other} SNS/SQS notifications; EventBridge enabled: {str(bridge).lower()}. "
                "Downstream changes unknown.")

        return Page(entries, note=note)

    def child(self, ctx, name, want="any"):
        listing = ctx.reader.listing(self)

        if listing.status != Status.OK:

            # Preserve permission/unavailability status when resolving a deep path.
            error_type = {Status.DENIED: Denied, Status.UNAVAILABLE: Unavailable}.get(listing.status, NodeError)

            raise error_type(listing.error or "notification configuration unavailable")

        entry = next((e for e in listing.entries if paths.unescape(e.name) == name), None)

        if entry is None:

            raise NotFound(f"no such notification: {self.child_path(name)}")

        config = entry.summary
        arn = config.get("LambdaFunctionArn", "")
        parts = arn.split(":")
        target = arn

        # Only unqualified functions in this account can be represented by a local path.
        if (len(parts) == 7 and parts[0] == "arn" and parts[2] == "lambda"
                and parts[5] == "function" and parts[4] == ctx.aws.account()):
            target = ctx.resource_path(parts[3], "lambda", "functions", parts[6])

        document = {"relation": "configured-invocation", "source": self.owner.path,
                    "configuration": config, "targetArn": arn,
                    "evidence": "s3:GetBucketNotificationConfiguration",
                    "downstreamChanges": "unknown", "deliveryVerified": False,
                    "fetchedAt": listing.scanned_at}
        children = {"relationship.json": lambda c, p: FileNode(p, lambda c, o: document, cacheable=False)}

        if target:
            children["target"] = lambda c, p: LinkNode(p, target)

        entries = [Entry(name="relationship.json", kind=Kind.FILE)]

        if target:
            entries.append(Entry(name="target", kind=Kind.LINK, target=target))

        return StaticDir(self.child_path(name), children, region=self.region, entries=lambda c: entries)


class BucketNode(ResourceNode):
    """/<region>/s3/<bucket>: the root of the key tree, plus hidden entries.
    A visit is one ListObjectsV2 (plus the home-region check when uncached)."""

    def __init__(self, path: str, region: str, rdef: ResourceDef, name: str):
        super().__init__(path, region, rdef, name)
        self.bucket = name

    def listed_from(self):
        return None  # its listing is its keys, read with requests of its own; the record is metadata.json's

    @property
    def directory(self) -> bool:
        return is_directory_bucket(self.bucket)

    # --- table buckets ------------------------------------------------------
    def table(self, ctx) -> str | None:
        """The table bucket's ARN if this name is a table bucket, else None."""
        if self.directory:
            return None
        kind, real = bucket_kind(ctx, self.region, self.display_name)
        if kind != "table":
            return None
        cached = ctx.index.find_entry(buckets_path(self.region), paths.escape(self.display_name))
        if cached is not None and (cached.summary or {}).get("BucketType") == "Table" and cached.identifier:
            return cached.identifier
        return table_bucket_arn(ctx, self.region, real)

    def identifier(self, ctx) -> str:
        arn = self.table(ctx)
        return arn if arn is not None else super().identifier(ctx)

    def fetch(self, ctx, identifier: str) -> dict[str, Any]:
        if identifier.startswith("arn:aws:s3tables:"):
            resp = _tcall(ctx, self.region, "get_table_bucket", missing=_no_such_bucket(self.region, self.bucket),
                          tableBucketARN=identifier)
            return {k: (iso(v) if isinstance(v, _dt.datetime) else v) for k, v in resp.items()
                    if k != "ResponseMetadata"}
        return super().fetch(ctx, identifier)

    def structural_entries(self, ctx, link_collections=False):
        return None  # a bucket's children are its keys: always listed

    def config_file(self, ctx):
        return ".metadata.json"  # hidden: "metadata.json" would be an object key

    def hidden_entries(self) -> list[Entry]:
        out = [Entry(name=".metadata.json", kind=Kind.FILE, summary={"source": "resource"}, hidden=True)]
        if not self.directory:
            out.append(Entry(name=".policy.json", kind=Kind.FILE, hidden=True))
            out.append(Entry(name=".versions", kind=Kind.DIR, hidden=True))
        out.append(Entry(name=".uploads", kind=Kind.DIR, hidden=True))
        if not self.directory:
            out.append(Entry(name=".notifications", kind=Kind.DIR, hidden=True))
        return out

    def scan(self, ctx, token):
        arn = self.table(ctx)
        if arn is not None:
            page = list_namespaces(ctx, self.region, arn, self.bucket, token)
            if not token:
                page.entries = [Entry(name=".metadata.json", kind=Kind.FILE, summary={"source": "resource"},
                                      hidden=True)] + page.entries
            return page
        page = list_level(ctx, self.region, self.bucket, "", token, root=True)
        if not token:
            hidden = self.hidden_entries()
            n = self._uploads_in_progress(ctx)
            if n:
                # Include hidden multipart uploads in the long listing.
                for e in hidden:
                    if e.name == ".uploads":
                        e.count, e.count_exact = n, n < PAGE
                s_ = "" if n == 1 else "s"
                page.note = _join_notes(page.note, f"{n}{'+' if n >= PAGE else ''} in-progress upload{s_} "
                                        f"(not objects yet): see .uploads/")
            page.entries = hidden + page.entries
        return page

    def _uploads_in_progress(self, ctx) -> int:
        """How many multipart uploads are in progress (one call; 0 on failure)."""
        try:
            resp = _call(ctx, self.region, "list_multipart_uploads", Bucket=self.bucket, MaxUploads=PAGE)
        except Exception:  # noqa: BLE001 - a hint only; the listing stands without it
            return 0
        return len(resp.get("Uploads") or [])

    def child(self, ctx, name, want="any"):
        p = self.child_path(name)
        if name == ".metadata.json":
            f = FileNode(p, lambda ctx, opts: _quiet_config(self.props(ctx)), region=self.region)
            f.depends = [self.path]  # the resource record itself; never copied
            return f
        arn = self.table(ctx)
        if arn is not None:
            if name in (".policy.json", ".versions", ".uploads", ".notifications"):
                raise NotFound(f"table buckets hold tables, not objects: {p}")
            return NamespaceNode(p, self.region, arn, name)
        if name == ".policy.json":
            if self.directory:
                raise NotFound(f"not shown for directory buckets: {p}")
            return FileNode(p, lambda ctx, opts: get_bucket_policy(ctx, self.region, self.bucket), region=self.region)
        if name == ".notifications":
            if self.directory:
                raise NotFound(f"directory buckets do not support notifications: {p}")
            return NotificationsNode(p, self)
        if name == ".versions":
            if self.directory:
                raise NotFound(f"directory buckets have no versions: {p}")
            return VersionsLevelNode(p, self.region, self.bucket, "", root=True)
        if name == ".uploads":
            return UploadsLevelNode(p, self.region, self.bucket, "", root=True)
        return _key_child(ctx, self, "", name, root_real(name), want)

    def describe(self, ctx):
        out = super().describe(ctx)
        cached = ctx.index.find_entry(buckets_path(self.region), paths.escape(self.display_name))
        if cached is not None and (cached.summary or {}).get("BucketType") == "Table":
            out["resource_type"] = TABLE_TYPE
            out["arn"] = cached.arn
            return out
        out["resource_type"] = DIR_TYPE if self.directory else TYPE
        out["uri"] = uri(self.bucket)
        return out


# --------------------------------------------------------------------------
# table buckets: namespaces and tables
# --------------------------------------------------------------------------
def list_namespaces(ctx, region: str, arn: str, bucket: str, token: str | None) -> Page:
    kwargs: dict[str, Any] = {"tableBucketARN": arn}
    if token:
        kwargs["continuationToken"] = token
    resp = _tcall(ctx, region, "list_namespaces", missing=_no_such_bucket(region, bucket), **kwargs)
    entries = []
    for n in resp.get("namespaces", []):
        ns = ".".join(n.get("namespace") or [])
        created = n.get("createdAt")
        entries.append(Entry(name=paths.escape(ns), kind=Kind.DIR,
                             note=f"created {_date(created)}" if created else None,
                             summary={"Namespace": ns, "NamespaceId": n.get("namespaceId"),
                                      "CreatedAt": iso(created)}))
    return Page(entries, resp.get("continuationToken"))


def table_entry(t: dict[str, Any]) -> Entry:
    parts = []
    if t.get("type") and t["type"] != "customer":
        parts.append(f"{t['type']} table")
    if t.get("modifiedAt"):
        parts.append(f"modified {_when(t['modifiedAt'])}")
    elif t.get("createdAt"):
        parts.append(f"created {_when(t['createdAt'])}")
    return Entry(name=paths.escape(t["name"]), kind=Kind.FILE, arn=t.get("tableARN"), target=t.get("tableARN"),
                 note="  ".join(parts) or None,
                 summary={"Name": t["name"], "Type": t.get("type"), "TableARN": t.get("tableARN"),
                          "CreatedAt": iso(t.get("createdAt")), "ModifiedAt": iso(t.get("modifiedAt"))})


class NamespaceNode(Node):
    """<table-bucket>/<namespace>/: its tables (one ListTables per scan)."""

    lookahead = True

    def __init__(self, path: str, region: str, arn: str, namespace: str):
        super().__init__(path)
        self.region, self.arn, self.namespace = region, arn, namespace

    def scan(self, ctx, token):
        kwargs: dict[str, Any] = {"tableBucketARN": self.arn, "namespace": self.namespace}
        if token:
            kwargs["continuationToken"] = token
        missing = f"no such namespace: {self.path}"
        resp = _tcall(ctx, self.region, "list_tables", missing=missing, **kwargs)
        tables = resp.get("tables", [])
        if not token and not tables and not self._listed(ctx):
            # An empty answer may mean "no such namespace": look it up once.
            found = _tcall(ctx, self.region, "list_namespaces", tableBucketARN=self.arn, prefix=self.namespace)
            if not any(".".join(n.get("namespace") or []) == self.namespace for n in found.get("namespaces", [])):
                raise NotFound(missing)
        return Page([table_entry(t) for t in tables], resp.get("continuationToken"))

    def _listed(self, ctx) -> bool:
        return ctx.index.entry_at(self.path) is not None

    def child(self, ctx, name, want="any"):
        hit = ctx.index.find_entry(self.path, paths.escape(name))
        return TableNode(self.child_path(name), self.region, self.arn, self.namespace, name, hit)

    def describe(self, ctx):
        return {"table_bucket_arn": self.arn, "namespace": self.namespace, "region": self.region}


class TableNode(Node):
    """A table: a file whose `cat` is GetTable (format, type, locations, owner)."""

    kind = Kind.FILE

    def __init__(self, path: str, region: str, arn: str, namespace: str, name: str, entry: Entry | None = None):
        super().__init__(path)
        self.region, self.arn, self.namespace, self.table, self.entry = region, arn, namespace, name, entry

    def read(self, ctx, opts):
        t = _tcall(ctx, self.region, "get_table", missing=f"no such table: {self.path}",
                   tableBucketARN=self.arn, namespace=self.namespace, name=self.table)
        fields = (("TableARN", "tableARN"), ("Name", "name"), ("Namespace", "namespace"), ("Format", "format"),
                  ("Type", "type"), ("MetadataLocation", "metadataLocation"),
                  ("WarehouseLocation", "warehouseLocation"), ("CreatedAt", "createdAt"),
                  ("CreatedBy", "createdBy"), ("ModifiedAt", "modifiedAt"), ("ModifiedBy", "modifiedBy"),
                  ("OwnerAccountId", "ownerAccountId"), ("ManagedByService", "managedByService"),
                  ("VersionToken", "versionToken"), ("TableBucketId", "tableBucketId"))
        out: dict[str, Any] = {"TableBucketARN": self.arn}
        for k, src in fields:
            v = t.get(src)
            if isinstance(v, list) and src == "namespace":
                v = ".".join(v)
            if v not in (None, "", [], {}):
                out[k] = iso(v) if isinstance(v, _dt.datetime) else v
        out["Data"] = DATA
        return out

    def describe(self, ctx):
        out = {"table_bucket_arn": self.arn, "namespace": self.namespace, "table": self.table,
               "region": self.region}
        if self.entry is not None:
            out["record"] = self.entry.summary
        return out


# --------------------------------------------------------------------------
# .versions/
# --------------------------------------------------------------------------
def _versions_note(versions: list[dict[str, Any]], partial: bool) -> str:
    n = len(versions)
    latest = next((v for v in versions if v.get("IsLatest")), None)
    words = f"{n}{'+' if partial else ''} version{'s' if n != 1 or partial else ''}"
    if latest is not None and latest["DeleteMarker"]:
        return f"{words}; deleted {_when(latest.get('LastModified'))}"
    if latest is not None:
        return f"{words}; latest {_when(latest.get('LastModified'))}"
    return words


def _level_entries(prefix: str, resp: dict[str, Any]) -> list[Entry]:
    """One ListObjectVersions level: prefixes and keys, both as directories
    (a key is a directory of its versions); a name that is both is one entry."""
    n = len(prefix)
    by_name: dict[str, dict[str, Any]] = {}
    for cp in resp.get("CommonPrefixes") or []:
        seg = cp["Prefix"][n:-1]
        by_name.setdefault(seg, {"seg": seg})["Prefix"] = cp["Prefix"]
    vers = [dict(v, DeleteMarker=False) for v in resp.get("Versions") or []]
    vers += [dict(v, DeleteMarker=True) for v in resp.get("DeleteMarkers") or []]
    for v in vers:
        seg = v["Key"][n:]
        d = by_name.setdefault(seg, {"seg": seg})
        d["Key"] = v["Key"]
        d.setdefault("versions", []).append(v)
    last_key = None
    if resp.get("IsTruncated"):
        last_key = resp.get("NextKeyMarker")
    out = []
    for seg in sorted(by_name):
        d = by_name[seg]
        summary = {k: d[k] for k in ("Prefix", "Key") if k in d}
        note = None
        if "versions" in d:
            note = _versions_note(d["versions"], partial=d.get("Key") == last_key)
        out.append(Entry(name=paths.escape(seg), kind=Kind.DIR, summary=summary, note=note))
    return out


class VersionsLevelNode(_InBucket):
    """.versions/<prefix...>: one level of ListObjectVersions per scan."""

    def __init__(self, path: str, region: str, bucket: str, prefix: str, root: bool = False):
        super().__init__(path, region, bucket)
        self.prefix = prefix
        self.root = root

    def scan(self, ctx, token):
        check_home(ctx, self.region, self.bucket)
        note = None
        if self.root and not token:
            status = _call(ctx, self.region, "get_bucket_versioning", Bucket=self.bucket).get("Status")
            note = f"versioning: {status or 'never enabled'}"
        kwargs: dict[str, Any] = {"Bucket": self.bucket, "Prefix": self.prefix, "Delimiter": "/", "MaxKeys": PAGE}
        kwargs.update(_untoken(token))
        resp = _call(ctx, self.region, "list_object_versions", **kwargs)
        entries = _level_entries(self.prefix, resp)
        if not token and self.prefix and not entries:
            raise NotFound(f"no versions with this prefix: {uri(self.bucket, self.prefix)}")
        return Page(entries, _token(resp, ("KeyMarker", "NextKeyMarker"),
                                    ("VersionIdMarker", "NextVersionIdMarker")), note=note)

    def child(self, ctx, name, want="any"):
        hits, _ = _cached(ctx, self.path, name)
        s = hits[0].summary if hits else {}
        return VersionKeyNode(self.child_path(name), self.region, self.bucket, self.prefix + name,
                              has_key=("Key" in s) if hits else None, has_prefix=("Prefix" in s) if hits else None)

    def describe(self, ctx):
        return {"bucket": self.bucket, "prefix": self.prefix, "region": self.region}


def version_entry(bucket: str, v: dict[str, Any]) -> Entry:
    key, vid = v["Key"], v.get("VersionId") or "null"
    parts = []
    if v.get("IsLatest"):
        parts.append("latest")
    if v["DeleteMarker"]:
        parts.append("delete marker")
    else:
        parts.append(human_size(v.get("Size")))
    parts.append(_when(v.get("LastModified")))
    summary = {"Key": key, "VersionId": vid, "IsLatest": bool(v.get("IsLatest")),
               "DeleteMarker": v["DeleteMarker"], "LastModified": iso(v.get("LastModified"))}
    if not v["DeleteMarker"]:
        summary.update({"Size": v.get("Size"), "ETag": v.get("ETag"), "StorageClass": v.get("StorageClass")})
    return Entry(name=paths.escape(vid), kind=Kind.FILE, target=uri(bucket, key, versionId=vid),
                 note="  ".join(parts), summary=summary)


class VersionKeyNode(_InBucket):
    """.versions/.../<name>/: the versions of key <...name> (files, newest
    first), followed by what lies under the prefix <...name>/ if that exists.

    `has_key`/`has_prefix` come from the parent's cached listing; None means
    unknown (a deep jump), and both are looked up. Token phases: "A" pages the
    key's versions, "B" pages the prefix level."""

    def __init__(self, path: str, region: str, bucket: str, key: str,
                 has_key: bool | None = None, has_prefix: bool | None = None):
        super().__init__(path, region, bucket)
        self.key = key
        self.sub = key + "/"
        self.has_key = has_key
        self.has_prefix = has_prefix

    def scan(self, ctx, token):
        check_home(ctx, self.region, self.bucket)
        t = _untoken(token)
        phase = t.pop("phase", None) or ("A" if self.has_key is not False else "B")
        entries: list[Entry] = []
        if phase == "A":
            kwargs: dict[str, Any] = {"Bucket": self.bucket, "Prefix": self.key, "Delimiter": "/", "MaxKeys": PAGE}
            kwargs.update(t)
            resp = _call(ctx, self.region, "list_object_versions", **kwargs)
            vers = [dict(v, DeleteMarker=False) for v in resp.get("Versions") or [] if v["Key"] == self.key]
            vers += [dict(v, DeleteMarker=True) for v in resp.get("DeleteMarkers") or [] if v["Key"] == self.key]
            vers.sort(key=lambda v: -_ts(v.get("LastModified")))
            entries = [version_entry(self.bucket, v) for v in vers]
            more = resp.get("IsTruncated") and resp.get("NextKeyMarker") == self.key
            if more:
                return Page(entries, _token(resp, ("KeyMarker", "NextKeyMarker"),
                                            ("VersionIdMarker", "NextVersionIdMarker"), phase="A"))
            if self.has_prefix is False:
                if not token and not entries:
                    raise NotFound(f"no versions of {uri(self.bucket, self.key)}")
                return Page(entries)
            t = {}
        kwargs = {"Bucket": self.bucket, "Prefix": self.sub, "Delimiter": "/", "MaxKeys": PAGE}
        kwargs.update(t)
        resp = _call(ctx, self.region, "list_object_versions", **kwargs)
        entries += _level_entries(self.sub, resp)
        if not token and not entries:
            raise NotFound(f"no versions of {uri(self.bucket, self.key)} or under {uri(self.bucket, self.sub)}")
        return Page(entries, _token(resp, ("KeyMarker", "NextKeyMarker"),
                                    ("VersionIdMarker", "NextVersionIdMarker"), phase="B"))

    def child(self, ctx, name, want="any"):
        p = self.child_path(name)
        hits, _ = _cached(ctx, self.path, name)
        f = next((e for e in hits if e.kind == Kind.FILE), None)
        d = next((e for e in hits if e.kind == Kind.DIR), None)
        if f is not None and (want != "dir" or d is None):
            return VersionNode(p, self.region, self.bucket, self.key, f.summary.get("VersionId", name), f)
        if d is not None:
            s = d.summary
            return VersionKeyNode(p, self.region, self.bucket, self.sub + name, "Key" in s, "Prefix" in s)
        if want == "file":
            return VersionNode(p, self.region, self.bucket, self.key, name)
        return VersionKeyNode(p, self.region, self.bucket, self.sub + name)

    def describe(self, ctx):
        return {"bucket": self.bucket, "key": self.key, "uri": uri(self.bucket, self.key), "region": self.region}


class VersionNode(_InBucket):
    """A version. `cat` = record + HeadObject(VersionId); a delete marker has
    no headers, so it prints its record only."""

    kind = Kind.FILE

    def __init__(self, path: str, region: str, bucket: str, key: str, version: str, entry: Entry | None = None):
        super().__init__(path, region, bucket)
        self.key, self.version, self.entry = key, version, entry
        self.uri = uri(bucket, key, versionId=version)

    def read(self, ctx, opts):
        record = self.entry.summary if self.entry else None
        if record and record.get("DeleteMarker"):
            out = {"URI": self.uri, "Bucket": self.bucket}
            out.update({k: v for k, v in record.items() if v is not None})
            out["Note"] = "a delete marker has no body or headers"
            return out
        check_home(ctx, self.region, self.bucket)
        try:
            head = _call(ctx, self.region, "head_object", Bucket=self.bucket, Key=self.key, VersionId=self.version)
        except NotFound:
            raise NotFound(f"no such version: {self.uri}") from None
        except DeleteMarkerHit:
            return {"URI": self.uri, "Bucket": self.bucket, "Key": self.key, "VersionId": self.version,
                    "DeleteMarker": True, "Note": "a delete marker has no body or headers"}
        return head_record(self.bucket, self.key, record, head, version=self.version)

    def describe(self, ctx):
        out = {"bucket": self.bucket, "key": self.key, "version_id": self.version, "uri": self.uri,
               "region": self.region}
        if self.entry is not None:
            out["record"] = self.entry.summary
        return out


# --------------------------------------------------------------------------
# .uploads/
# --------------------------------------------------------------------------
SHORT = 8


def _short_ids(ids: list[str]) -> dict[str, str]:
    """The shortest prefixes (at least SHORT chars) that tell `ids` apart."""
    out = {}
    for uid in ids:
        n = SHORT
        while n < len(uid) and any(o != uid and o[:n] == uid[:n] for o in ids):
            n += 1
        out[uid] = uid[:n]
    return out


def upload_entries(bucket: str, prefix: str, uploads: list[dict[str, Any]]) -> list[Entry]:
    n = len(prefix)
    by_key: dict[str, list[dict[str, Any]]] = {}
    for u in uploads:
        by_key.setdefault(u["Key"], []).append(u)
    out = []
    for key, ups in by_key.items():
        seg = key[n:]
        shorts = _short_ids([u["UploadId"] for u in ups])
        for u in ups:
            uid = u["UploadId"]
            name = seg if len(ups) == 1 else f"{seg}~{shorts[uid]}"
            out.append(Entry(
                name=paths.escape(name), kind=Kind.FILE, target=uri(bucket, key, uploadId=uid),
                note=f"initiated {_when(u.get('Initiated'))}  id {uid}",
                summary={"Key": key, "UploadId": uid, "Initiated": iso(u.get("Initiated")),
                         "StorageClass": u.get("StorageClass")},
            ))
    return out


class UploadsLevelNode(_InBucket):
    """.uploads/<prefix...>: in-progress uploads one level at a time
    (ListMultipartUploads, Delimiter "/"). The object listing hides them."""

    def __init__(self, path: str, region: str, bucket: str, prefix: str, root: bool = False):
        super().__init__(path, region, bucket)
        self.prefix = prefix
        self.root = root

    def scan(self, ctx, token):
        check_home(ctx, self.region, self.bucket)
        kwargs: dict[str, Any] = {"Bucket": self.bucket, "Prefix": self.prefix, "Delimiter": "/",
                                  "MaxUploads": PAGE}
        kwargs.update(_untoken(token))
        resp = _call(ctx, self.region, "list_multipart_uploads", **kwargs)
        n = len(self.prefix)
        cps = [Entry(name=paths.escape(cp["Prefix"][n:-1]), kind=Kind.DIR, summary={"Prefix": cp["Prefix"]})
               for cp in resp.get("CommonPrefixes") or []]
        ups = upload_entries(self.bucket, self.prefix, resp.get("Uploads") or [])
        if not token and self.prefix and not cps and not ups:
            raise NotFound(f"no uploads with this prefix: {uri(self.bucket, self.prefix)}")
        entries = sorted(cps + ups, key=lambda e: (paths.unescape(e.name), e.kind != Kind.DIR))
        note = "in-progress multipart uploads: not objects until completed" if self.root and not token else None
        return Page(entries, _token(resp, ("KeyMarker", "NextKeyMarker"), ("UploadIdMarker", "NextUploadIdMarker")),
                    note=note)

    def child(self, ctx, name, want="any"):
        p = self.child_path(name)
        kind, entry = _pick(ctx, self.path, name, want)
        if kind == "prefix":
            return UploadsLevelNode(p, self.region, self.bucket, self.prefix + name + "/")
        return UploadNode(p, self.region, self.bucket, self.prefix, name, entry)

    def describe(self, ctx):
        return {"bucket": self.bucket, "prefix": self.prefix, "region": self.region}


class UploadNode(_InBucket):
    """An in-progress upload. `cat` prints its record (there is no object yet)."""

    kind = Kind.FILE

    def __init__(self, path: str, region: str, bucket: str, prefix: str, name: str, entry: Entry | None = None):
        super().__init__(path, region, bucket)
        self.prefix, self.name_, self.entry = prefix, name, entry

    def _record(self, ctx) -> dict[str, Any]:
        if self.entry is not None:
            return self.entry.summary
        # Uncached: the exact key first, else "<seg>~<id prefix>".
        seg, sep, short = self.name_.rpartition("~")
        candidates = [(self.prefix + self.name_, None)]
        if sep and seg:
            candidates.append((self.prefix + seg, short))
        check_home(ctx, self.region, self.bucket)
        for key, short_id in candidates:
            resp = _call(ctx, self.region, "list_multipart_uploads", Bucket=self.bucket, Prefix=key,
                         MaxUploads=PAGE)
            ups = [u for u in resp.get("Uploads") or [] if u["Key"] == key]
            if short_id is not None:
                ups = [u for u in ups if u["UploadId"].startswith(short_id)]
            if len(ups) == 1:
                return upload_entries(self.bucket, "", ups)[0].summary
        raise NotFound(f"no such upload: {self.path}")

    def read(self, ctx, opts):
        record = self._record(ctx)
        out = {"URI": uri(self.bucket, record["Key"], uploadId=record["UploadId"]), "Bucket": self.bucket}
        out.update({k: v for k, v in record.items() if v is not None})
        out["Note"] = "an in-progress upload: no object exists until it is completed"
        return out

    def describe(self, ctx):
        out = {"bucket": self.bucket, "region": self.region}
        if self.entry is not None:
            out["record"] = self.entry.summary
        return out


# --------------------------------------------------------------------------
# definitions
# --------------------------------------------------------------------------
BUCKETS = ResourceDef(
    scan_calls=3,  # ListBuckets, ListDirectoryBuckets, ListTableBuckets
    service="s3", category="buckets", type_name=TYPE,
    list_page=list_buckets,
    get=get_bucket,
    node=BucketNode,
    arn_of=lambda ctx, region, name, props: None if is_directory_bucket(name) else f"arn:aws:s3:::{name}",
)

SERVICE = ServiceDef("s3", [BUCKETS], flat=True, operations=OPERATIONS, metric_tables=[S3_METRICS])


def _join_notes(*notes: str | None) -> str | None:
    parts = [n for n in notes if n]
    return "; ".join(parts) if parts else None


# Endpoint names derived from the bucket name: three users in three rounds read
# them as noise in .metadata.json.
DERIVED = ("DomainName", "RegionalDomainName", "DualStackDomainName", "WebsiteURL")


def _quiet_config(props: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in props.items() if k not in DERIVED}
