"""Entry kinds, cloud observations, listing pages and node errors.

Providers return Page or ResourceRead values with optional observations learned
along the way. The read engine persists those observations; adapters do not
write generic resource or document records into the store themselves.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Kind(str, Enum):
    DIR = "dir"            # a plain directory: region, service, category, S3 prefix, collection
    RESOURCE = "resource"  # a directory standing for one cloud resource
    LINK = "link"          # a reference to a canonical path or a URI (s3://...)
    FILE = "file"          # a virtual file; content comes from an API read on `cat`


class Status(str, Enum):
    OK = "ok"
    DENIED = "denied"            # the API refused us (AccessDenied, UnauthorizedOperation, ...)
    UNAVAILABLE = "unavailable"  # no handler / type or service not offered in this region
    NOT_FOUND = "not_found"      # the destination does not exist
    ERROR = "error"              # anything else (throttled after retries, budget, network)

    @property
    def text(self) -> str:
        """The status as a message says it: "not found", "unavailable"."""
        return self.value.replace("_", " ")


@dataclass
class Entry:
    """One item of a directory listing: a reference plus a little metadata.

    `name` is the *escaped* display name (see paths.escape). `target` is set for
    links: a canonical path ("/us-east-1/ec2/volumes/vol-a") or a URI
    ("s3://bucket/key"). `summary` holds the few fields the listing returned.
    `count`/`count_exact`/`note` let a node state a child's count itself when it
    knows it without a scan (static directories, link collections from a
    resource's properties); otherwise the display derives it from the index.
    """

    name: str
    kind: Kind
    target: str | None = None
    resource_type: str | None = None
    identifier: str | None = None
    arn: str | None = None
    summary: dict[str, Any] = field(default_factory=dict)
    count: int | None = None
    count_exact: bool = True
    count_unit: str | None = None  # "directories", "links", "entries", ...
    note: str | None = None        # short status text, e.g. "object; 1.2 MB; 2026-11-03"
    hidden: bool = False           # shown only with `ls --all`

    @property
    def count_unit_singular(self) -> str | None:
        """The unit `count_unit` was built from ("links" -> "link"), for a
        count worded afresh ("at least 3 links")."""
        u = self.count_unit
        if not u:
            return None
        if u.endswith("ies"):
            return u[:-3] + "y"
        return u[:-1] if u.endswith("s") else u

    def to_json(self) -> dict[str, Any]:
        d = {
            "name": self.name, "kind": self.kind.value, "target": self.target,
            "resource_type": self.resource_type, "identifier": self.identifier, "arn": self.arn,
            "summary": self.summary, "count": self.count, "count_exact": self.count_exact,
            "count_unit": self.count_unit, "note": self.note, "hidden": self.hidden,
        }
        # Drop only absent values and defaults; `0 in (False,)` is true in Python,
        # so test identity: a count of 0 and count_exact=False must survive.
        defaults = {"count_exact": True, "hidden": False}
        return {k: v for k, v in d.items()
                if k in ("name", "kind") or not (v is None or v == {} or (k in defaults and v is defaults[k]))}

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> "Entry":
        return cls(
            name=d["name"], kind=Kind(d["kind"]), target=d.get("target"),
            resource_type=d.get("resource_type"), identifier=d.get("identifier"), arn=d.get("arn"),
            summary=d.get("summary") or {}, count=d.get("count"), count_exact=d.get("count_exact", True),
            count_unit=d.get("count_unit"), note=d.get("note"), hidden=d.get("hidden", False),
        )


@dataclass
class ResourceRecord:
    path: str
    resource_type: str | None
    identifier: str | None
    region: str | None
    arn: str | None
    properties: dict[str, Any] | None
    fetched_at: float
    status: Status
    error: str | None


@dataclass
class ResourceRead:
    """A resource's properties and other resource records learned by its read."""

    properties: dict[str, Any]
    resources: list[ResourceRecord] = field(default_factory=list)


@dataclass
class Page:
    """One page of children plus observations to commit with that page."""

    entries: list[Entry]
    next_token: str | None = None
    status: Status = Status.OK
    error: str | None = None
    # A node may say how many children exist in total when an API reports it
    # without enumerating (rare); usually None.
    total: int | None = None
    # A caveat shown under the listing, e.g. "ListMetrics only returns metrics
    # with data in the last two weeks". Stored with the scan.
    note: str | None = None
    resources: list[ResourceRecord] = field(default_factory=list)
    documents: dict[str, Any] = field(default_factory=dict)
    facts: dict[str, Any] = field(default_factory=dict)  # derived provider facts, e.g. metric namespaces


@dataclass
class Listing:
    """A directory as the display sees it: every page loaded so far."""

    path: str                 # canonical path
    entries: list[Entry]
    scanned: bool             # any scan on record
    complete: bool            # every page enumerated
    status: Status = Status.OK
    error: str | None = None
    scanned_at: float | None = None
    stale: bool = False
    pages: int = 0
    static: bool = False      # children are fixed; no scan needed
    note: str | None = None   # the scan's caveat (Page.note)

    @property
    def count(self) -> int:
        return len(self.entries)

    @property
    def short(self) -> bool:
        """Listed, but not to its end: the directory has more entries than
        were loaded (thousands of them, a few pages listed)."""
        return self.scanned and self.status == Status.OK and not self.complete and not self.static


class NodeError(Exception):
    status = Status.ERROR
    # Set by cloudcontrol.classify on an error that came from the API, for the
    # few services that read the code or message back (s3, s3tables, sns).
    api: bool = False
    operation: str | None = None   # botocore operation name, e.g. "HeadObject"
    code: str | None = None        # the error code, or the exception class name
    message: str | None = None     # the API's message
    http_status: int | None = None


class NotFound(NodeError):
    status = Status.NOT_FOUND


class Denied(NodeError):
    status = Status.DENIED


class Unavailable(NodeError):
    status = Status.UNAVAILABLE


class NotADirectory(NodeError):
    pass


class IsADirectory(NodeError):
    pass


class UsageError(Exception):
    """Bad command line inside the shell."""
