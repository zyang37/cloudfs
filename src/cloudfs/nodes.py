"""The tree: nodes, resource definitions, and the generic Cloud Control nodes.

A node is a cheap, I/O-free handle on one canonical path. Directories implement
`scan(ctx, token) -> Page` (one page of immediate children) and
`child(ctx, name, want) -> Node` (structural resolution of one child, usually
without I/O, so a deep jump scans only its destination). Files implement
`read(ctx, opts)`. Links carry `target`: a canonical path the resolver follows,
or a URI (s3://...) that ends the path.

Scans may include resource/document observations in Page; fetches may return
ResourceRead when they learned related records. The shared read engine stores
these values, not the provider. Services plug in through ServiceDef/ResourceDef.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from . import paths
from .model import Entry, IsADirectory, Kind, NodeError, NotADirectory, NotFound, Page, ResourceRead

if TYPE_CHECKING:
    from .native import Lister, Reader
    from .services.metrics import MetricTable
    from .vfs import Ctx


# --------------------------------------------------------------------------
# Base classes
# --------------------------------------------------------------------------
class Node:
    kind: Kind = Kind.DIR
    static: bool = False      # children are fixed: listing needs no scan and is never stored
    lookahead: bool = False   # a cheap first-page scan is worth doing in look-ahead
    target: str | None = None  # links only
    region: str | None = None
    # Service and resource-type directories are hidden entries of their parent
    # while they hold nothing (`ls -a` shows them, labeled "empty", or "not
    # indexed" when only a listing could say); their paths work regardless.
    absent_when_empty: bool = False
    # find and ls -R do not enter it unless the walk starts inside (metrics trees).
    walk_skip: bool = False
    # Paths whose cached records this node's content is derived from (a
    # resource's metadata.json, a link collection): refreshed and invalidated
    # together with it, and never stored as a copy.
    depends: list[str] | tuple[str, ...] = ()

    def __init__(self, path: str):
        self.path = path

    def valid_since(self, ctx: "Ctx") -> float | None:
        """A listing derived from another record is stale once that record is
        newer: the time it must have been scanned after, or None."""
        return None

    def listed_from(self) -> "ResourceNode | None":
        """The resource whose record this directory's listing is made from (a
        resource's own directory, a collection of its links): the listing is
        as old as that record, and reading it again means reading the record
        again. None: the listing is read with requests of its own."""
        return None

    def structural_entries(self, ctx: "Ctx", link_collections: bool = False) -> list[Entry] | None:
        """The children known without a request (a generic resource directory's
        files and custom directories, from its definition), so a walk can pass
        through without listing it; None when the directory must be listed.
        `link_collections`: include the link collections (not walked by find)."""
        return None

    def config_file(self, ctx: "Ctx") -> str | None:
        """The name of the file holding this directory's configuration (a
        resource's metadata.json), for `cat DIR` to point at; None if none."""
        return None

    def search(self, ctx: "Ctx", prefix: str) -> "Page | None":
        """The entries here whose name starts with `prefix`, asked of the
        service itself; None when this directory has no such search (most)."""
        return None

    @property
    def name(self) -> str:
        segs = paths.split(self.path)
        return paths.unescape(segs[-1]) if segs else ""

    def scan(self, ctx: "Ctx", token: str | None) -> Page:
        raise NotADirectory(f"not a directory: {self.path}")

    def scan_cost(self, ctx: "Ctx") -> int:
        """About how many requests one `scan` takes (to size parallel waves to
        the budget left; an estimate, not a limit)."""
        return 1

    def static_entries(self, ctx: "Ctx") -> list[Entry]:
        raise NotADirectory(f"not a directory: {self.path}")

    def presence_entries(self, ctx: "Ctx") -> list[Entry]:
        """The children whose contents decide whether an absent-when-empty
        static directory exists: all of them, unless some are there whenever
        the directory is but do not make it exist (a service's settings
        files, see ServiceDef.files)."""
        return self.static_entries(ctx)

    def child(self, ctx: "Ctx", name: str, want: str = "any") -> "Node":
        """`name` is unescaped. `want` is a hint for ambiguous containers
        (S3 prefix vs. object): "dir", "file", or "any"."""
        raise NotADirectory(f"not a directory: {self.path}")

    def read(self, ctx: "Ctx", opts: dict[str, Any]) -> Any:
        raise IsADirectory(f"is a directory: {self.path}")

    def describe(self, ctx: "Ctx") -> dict[str, Any]:
        """Identity facts for `stat`, from the node itself (no requests)."""
        return {}

    def child_path(self, name: str) -> str:
        return paths.child(self.path, paths.escape(name))

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.path}>"


class StaticDir(Node):
    """A directory with fixed children (region, service, resource collections)."""

    static = True

    def __init__(self, path: str, children: dict[str, Callable[["Ctx", str], Node]], region: str | None = None,
                 entries: Callable[["Ctx"], list[Entry]] | None = None):
        super().__init__(path)
        self._children = children
        self._entries = entries
        self.region = region

    def static_entries(self, ctx: "Ctx") -> list[Entry]:
        if self._entries is not None:
            return self._entries(ctx)
        return [Entry(name=paths.escape(n), kind=Kind.DIR) for n in self._children]

    def child(self, ctx, name, want="any"):
        make = self._children.get(name)
        if make is None:
            raise NotFound(f"no such entry: {self.child_path(name)}")
        return make(ctx, self.child_path(name))


class LinkNode(Node):
    """A link to a canonical path; the resolver follows it."""

    kind = Kind.LINK

    def __init__(self, path: str, target: str, entry: Entry | None = None):
        super().__init__(path)
        self.target = target
        self.entry = entry

    def describe(self, ctx):
        return {"target": self.target}


class FileNode(Node):
    kind = Kind.FILE

    def __init__(self, path: str, reader: Callable[["Ctx", dict[str, Any]], Any], *,
                 cacheable: bool = True, region: str | None = None):
        super().__init__(path)
        self._reader = reader
        self.depends: list[str] = []  # paths whose records this file is derived from
        self.cacheable = cacheable  # documents table, short TTL; metric reads set False
        self.region = region

    def read(self, ctx, opts):
        return self._reader(ctx, opts)


# --------------------------------------------------------------------------
# Resource definitions
# --------------------------------------------------------------------------
@dataclass
class FileDef:
    """A virtual file under a resource. `read(ctx, resource_node, opts)`.
    `source="resource"` means the content is the resource record itself
    (metadata.json), so it is cached whenever the resource is."""

    name: str
    read: Callable[["Ctx", "ResourceNode", dict[str, Any]], Any]
    source: str | None = None
    cacheable: bool = True


@dataclass
class LinksDef:
    """A collection of links under a resource, derived from its properties.

    `targets(ctx, node, props)` returns `(name, target, summary)` tuples, or
    `(name, target, summary, note)` with the link's `ls -l` detail: `target`
    is a canonical path (use `ctx.resource_path(region, service, category, name)`)
    or a URI. Collections stay visible even when empty.

    `lazy`: the targets take requests of their own (a reverse lookup, such as
    `used-by/`: what carries this security group), so they are found only
    when the collection itself is listed, never when its resource is (`ls -l`
    of the resource says `not listed yet`), and walks do not enter it. The
    listing is cached like any directory's. `note`: a caveat under the
    listing, saying what the lookup covered (text, or `note(ctx, node)`)."""

    name: str
    targets: Callable[["Ctx", "ResourceNode", dict[str, Any]], list[tuple]]
    lazy: bool = False
    note: str | Callable[["Ctx", "ResourceNode"], str | None] | None = None


def link_rows(rows: list[tuple]) -> list[tuple[str, str, dict[str, Any], str | None]]:
    """LinksDef.targets' rows as (name, target, summary, note)."""
    return [(r[0], r[1], r[2] or {}, r[3] if len(r) > 3 else None) for r in rows]


@dataclass
class LinkDef:
    """One link under a resource (like a symlink), present only when
    `target(ctx, node, props)` returns a canonical path or URI."""

    name: str
    target: Callable[["Ctx", "ResourceNode", dict[str, Any]], str | None]


@dataclass
class DirDef:
    """A custom directory under a resource: `make(ctx, resource_node, path) -> Node`."""

    name: str
    make: Callable[["Ctx", "ResourceNode", str], Node]


ChildDef = FileDef | LinksDef | LinkDef | DirDef


def _default_name(identifier: str, props: dict[str, Any] | None) -> str:
    return identifier


def name_tag(props: dict[str, Any] | None) -> str | None:
    """The resource's "Name" tag, from `props["Tags"]` as Cloud Control and the
    EC2 API give it (a list of {Key, Value}) or as a service's summary keeps it
    (a {key: value} dict); None when there is none."""
    tags = (props or {}).get("Tags")
    if isinstance(tags, dict):
        value = tags.get("Name")
    elif isinstance(tags, list):
        value = next((t.get("Value") for t in tags if isinstance(t, dict) and t.get("Key") == "Name"), None)
    else:
        return None
    return value if isinstance(value, str) and value.strip() else None


@dataclass
class ResourceDef:
    """One inventory directory, e.g. /<region>/ec2/instances -> AWS::EC2::Instance.

    Hooks (all optional):
    - name_of(identifier, props) -> display name (unescaped)
    - identifier_of(ctx, region, name) -> Cloud Control identifier, used when the
      category listing is not cached (deep jumps, link targets)
    - arn_of(ctx, region, name, props) -> ARN or None
    - summarize(props) -> small dict kept in the listing entry
    - note_of(summary) -> short text for the listing's details column (`ls -l`);
      without one, the resource's "Name" tag when the listing carries tags
    - record_note(props) -> the details column once the resource was read (its
      state, say), from its cached record; without one, the "Name" tag
    - list_page(ctx, region, token) -> Page   (replaces Cloud Control list_resources)
    - get(ctx, region, identifier) -> props or ResourceRead (replaces get_resource);
      ResourceRead carries related observations separately from the properties
    - search(ctx, region, prefix) -> Page of the resources whose name starts with
      `prefix`, filtered by the service itself (a next_token: there are more).
      For a directory that can be too large to list: a glob and `find -name`
      ask it when the listing stops short of the end, so a name is found
      wherever in the directory it is (see services/logs.py)

    `list_models`: for a type whose Cloud Control list handler requires an
    input (WAF's Scope, an account policy's PolicyType): the inputs to list
    it with, one listing each, shown together in the one directory. A tuple
    of ResourceModels, or `(region) -> list` of them where a region takes
    more (WAF's CLOUDFRONT scope exists in us-east-1 only).

    `native_list`, `native_read`: how the service's own API answers what
    Cloud Control answers of this type, its listing (a `native.Lister`) and
    a resource's record (a `native.Reader`). Unlike `list_page` and `get`,
    which are the module's own code and always run, these describe Cloud
    Control's answer and are used only with --service-apis, by the session's
    read path (cloudfs/service_apis).

    `scan_calls`: requests one listing page takes, besides reading the Cloud
    Control schema (one per list model, where there are several); `schema`: a list_page that reads the schema too (the
    default listing does, unless `type_check` is off). `type_check`: read the
    type's schema (DescribeType, once a day per region) before listing or
    reading, to say precisely when the type has no list or read handler here;
    the catalog turns it off for types whose committed schema already shows
    both, and a type a region does not offer then fails its first request as
    unavailable (the same outcome, one request cheaper).
    """

    service: str
    category: str
    type_name: str
    children: list[ChildDef] = field(default_factory=list)
    name_of: Callable[[str, dict[str, Any] | None], str] = _default_name
    identifier_of: Callable[["Ctx", str, str], str] | None = None
    arn_of: Callable[["Ctx", str, str, dict[str, Any] | None], str | None] | None = None
    summarize: Callable[[dict[str, Any] | None], dict[str, Any]] | None = None
    note_of: Callable[[dict[str, Any]], str | None] | None = None
    record_note: Callable[[dict[str, Any]], str | None] | None = None
    list_page: Callable[["Ctx", str, str | None], Page] | None = None
    get: Callable[["Ctx", str, str], dict[str, Any] | ResourceRead] | None = None
    search: Callable[["Ctx", str, str], Page] | None = None
    list_models: tuple[dict[str, Any], ...] | Callable[[str], list[dict[str, Any]]] = ()
    native_list: "Lister | None" = None
    native_read: "Reader | None" = None
    lookahead: bool = True
    scan_calls: int = 1
    schema: bool = False
    type_check: bool = True
    # A ResourceNode subclass (or factory with the same signature) for resources
    # whose directory is not the generic one, e.g. an S3 bucket = its key tree.
    node: Callable[[str, str, "ResourceDef", str], "Node"] | None = None

    def models(self, region: str) -> list[dict[str, Any]]:
        """The inputs this type is listed with in `region` ([] = none needed)."""
        return list(self.list_models(region) if callable(self.list_models) else self.list_models)

    def entry_for(self, ctx: "Ctx", region: str, identifier: str, props: dict[str, Any] | None) -> Entry:
        name = self.name_of(identifier, props)
        summary = self.summarize(props) if self.summarize else {}
        note = self.note_of(summary) if self.note_of else None
        if self.note_of is None:
            tag = name_tag(props)
            if tag:  # the Name tag is the entry's detail, and stays in the summary for stat
                note, summary = tag, {**summary, "Tags": {"Name": tag}}
        return Entry(
            name=paths.escape(name), kind=Kind.RESOURCE, resource_type=self.type_name, identifier=identifier,
            arn=self.arn_of(ctx, region, name, props) if self.arn_of else None, summary=summary, note=note,
        )


@dataclass
class CustomCategory:
    """A category that is not a Cloud Control inventory (cloudwatch/metrics):
    `make(ctx, region, path) -> Node`."""

    name: str
    make: Callable[["Ctx", str, str], Node]


@dataclass
class ServiceDef:
    """One service directory under each region.

    `flat`: the service has one inventory and its resources sit directly in
    the service directory (/<region>/s3/<bucket>, /<region>/sqs/<queue>).
    `files`: files in the service directory itself, for settings that belong
    to the service in a region rather than to one resource
    (backup/region-settings.json); `read(ctx, service_node, opts)`. They do
    not make the directory exist: it is shown when a category has something,
    and then they are in it.
    `absent_when_empty`: the service directory is a hidden entry of its
    region (`ls -a` shows it) while every category lists as empty (False
    shows it regardless, like a mount point). `operations`: every (boto3 service, OperationName) the service's nodes may
    call; the guard's allowlist is the union over the services, so an
    undeclared operation is refused before it is sent. `metric_tables`: the
    CloudWatch metrics it knows (their units and defaults), see
    services.metrics."""

    name: str
    categories: list[ResourceDef | CustomCategory]
    flat: bool = False
    absent_when_empty: bool = True
    operations: frozenset[tuple[str, str]] = frozenset()
    metric_tables: list["MetricTable"] = field(default_factory=list)
    files: list[FileDef] = field(default_factory=list)

    def category(self, name: str) -> ResourceDef | CustomCategory | None:
        for c in self.categories:
            if (c.category if isinstance(c, ResourceDef) else c.name) == name:
                return c
        return None


# --------------------------------------------------------------------------
# Generic tree nodes
# --------------------------------------------------------------------------
# Services whose resources are not regional (IAM, CloudFront, Route 53): they live once,
# under /global/, not under every region. Their API calls go
# to the session's home region.
GLOBAL = "global"
GLOBAL_SERVICES = frozenset({"iam", "cloudfront", "route53"})


class RootNode(Node):
    """/ : `global/` (when a global service is loaded), then the regions
    enabled for the account (ec2.describe_regions, once per session)."""

    def __init__(self, services: list[ServiceDef]):
        super().__init__("/")
        self.services = [s for s in services if s.name not in GLOBAL_SERVICES]
        self.global_services = [s for s in services if s.name in GLOBAL_SERVICES]

    def scan(self, ctx, token):
        head = [Entry(name=GLOBAL, kind=Kind.DIR)] if self.global_services else []
        return Page(head + [Entry(name=r, kind=Kind.DIR) for r in ctx.regions()])

    def child(self, ctx, name, want="any"):
        if name == GLOBAL and self.global_services:
            return RegionNode(ctx.aws.home_region, self.global_services, name=GLOBAL)
        if not ctx.is_region(name):
            raise NotFound(f"no such region: /{paths.escape(name)}")
        return RegionNode(name, self.services)


class RegionNode(StaticDir):
    """/<region>: the regional services; /global: the global ones, whose
    requests go to `region` (the home region)."""

    def __init__(self, region: str, services: list[ServiceDef], name: str | None = None):
        path = paths.join(name or region)
        self.services = {s.name: s for s in services}
        super().__init__(path, {s.name: (lambda ctx, p, s=s: service_node(p, region, s)) for s in services},
                         region=region, entries=self._entries_)

    def _entries_(self, ctx):
        return [Entry(name=s.name, kind=Kind.DIR) for s in self.services.values()]


def service_node(path: str, region: str, service: "ServiceDef") -> Node:
    if service.flat:
        rdef = service.categories[0]
        assert isinstance(rdef, ResourceDef)
        return CategoryNode(path, region, rdef)
    return ServiceNode(path, region, service)


class ServiceNode(StaticDir):
    absent_when_empty = True

    def __init__(self, path: str, region: str, service: ServiceDef):
        self.service = service
        self.absent_when_empty = service.absent_when_empty
        children: dict[str, Callable[["Ctx", str], Node]] = {}
        for c in service.categories:
            if isinstance(c, ResourceDef):
                children[c.category] = lambda ctx, p, c=c: CategoryNode(p, region, c)
            else:
                children[c.name] = lambda ctx, p, c=c: c.make(ctx, region, p)
        for f in service.files:
            children[f.name] = lambda ctx, p, f=f: FileNode(p, lambda ctx, opts: f.read(ctx, self, opts),
                                                            cacheable=f.cacheable, region=region)
        super().__init__(path, children, region=region, entries=self._entries_)

    def _entries_(self, ctx) -> list[Entry]:
        return self.presence_entries(ctx) + [Entry(name=paths.escape(f.name), kind=Kind.FILE)
                                             for f in self.service.files]

    def presence_entries(self, ctx) -> list[Entry]:
        return [Entry(name=paths.escape(c.category if isinstance(c, ResourceDef) else c.name), kind=Kind.DIR)
                for c in self.service.categories]


def resource_page(ctx: "Ctx", rdef: ResourceDef, region: str, token: str | None) -> Page:
    """One page of what Cloud Control lists of a type (ListResources), as the
    entries of `rdef`'s directory. Read through the session's read path
    (`ctx.reads`): Cloud Control itself, or with --service-apis the service's own
    listing where that was found to give the same entries."""
    items, next_token = ctx.reads.list_page(rdef, region, token)
    return Page([rdef.entry_for(ctx, region, ident, props) for ident, props in items], next_token)


class CategoryNode(Node):
    """/<region>/<service>/<category>: one page of resource identifiers."""

    lookahead = True
    absent_when_empty = True

    def __init__(self, path: str, region: str, rdef: ResourceDef):
        super().__init__(path)
        self.region = region
        self.rdef = rdef
        self.lookahead = rdef.lookahead

    def scan(self, ctx, token):
        r = self.rdef
        if r.list_page is not None:
            return r.list_page(ctx, self.region, token)
        models = r.models(self.region)
        if not models:
            return resource_page(ctx, r, self.region, token)
        if r.type_check:
            ctx.cc.ensure(self.region, r.type_name, "list")
        return self._scan_models(ctx, models, token)

    def _scan_models(self, ctx, models: list[dict[str, Any]], token: str | None) -> Page:
        """One page of each list model's listing, together. The token names
        the models that have more and where each one continues."""
        r = self.rdef
        try:
            pending = {int(i): t for i, t in json.loads(token).items()} if token else dict.fromkeys(range(len(models)))
        except (ValueError, AttributeError):
            raise NodeError(f"{self.path}: not a token of this listing") from None
        entries, more = [], {}
        for i, model in enumerate(models):
            if i not in pending:
                continue
            items, next_token = ctx.cc.list_page(self.region, r.type_name, pending[i], model=model)
            entries += [r.entry_for(ctx, self.region, ident, props) for ident, props in items]
            if next_token:
                more[str(i)] = next_token
        return Page(entries, json.dumps(more) if more else None)

    def scan_cost(self, ctx):
        r = self.rdef
        if r.list_page is None and not r.models(self.region):
            return ctx.reads.list_cost(r, self.region)
        schema = r.type_check and (r.list_page is None or r.schema) and not ctx.cc.cached(self.region, r.type_name)
        calls = r.scan_calls if r.list_page is not None else max(r.scan_calls, len(r.models(self.region)))
        return calls + (1 if schema else 0)

    def child(self, ctx, name, want="any"):
        make = self.rdef.node or ResourceNode
        return make(self.child_path(name), self.region, self.rdef, name)

    def search(self, ctx, prefix):
        """ResourceDef.search, when the type has one and there is a prefix to ask with."""
        if self.rdef.search is None or not prefix:
            return None
        return self.rdef.search(ctx, self.region, prefix)

    def describe(self, ctx):
        return {"resource_type": self.rdef.type_name, "region": self.region}


class ResourceNode(Node):
    """/<region>/<service>/<category>/<name>: properties via get_resource, children
    from the definition (virtual files, link collections, custom directories)."""

    kind = Kind.RESOURCE

    def __init__(self, path: str, region: str, rdef: ResourceDef, name: str):
        super().__init__(path)
        self.region = region
        self.rdef = rdef
        self.display_name = name

    # identity -------------------------------------------------------------
    def identifier(self, ctx: "Ctx") -> str:
        """The Cloud Control identifier: from the cached category listing when
        there is one, else derived from the name by the definition."""
        cached = ctx.index.entry_at(self.path)
        if cached is not None and cached.identifier:
            return cached.identifier
        if self.rdef.identifier_of is not None:
            return self.rdef.identifier_of(ctx, self.region, self.display_name)
        return self.display_name

    def props(self, ctx: "Ctx") -> dict[str, Any]:
        """Current properties, from the index when fresh, else one read."""
        return ctx.reader.resource_props(self)

    def listed_from(self):
        return self

    def fetch(self, ctx: "Ctx", identifier: str) -> dict[str, Any] | ResourceRead:
        r = self.rdef
        if r.get is not None:
            return r.get(ctx, self.region, identifier)
        return ctx.reads.get(self.region, r.type_name, identifier, check=r.type_check)

    # directory API --------------------------------------------------------
    def structural_entries(self, ctx, link_collections=False):
        kinds = (FileDef, DirDef, LinksDef) if link_collections else (FileDef, DirDef)
        return [Entry(name=paths.escape(c.name), kind=Kind.FILE if isinstance(c, FileDef) else Kind.DIR)
                for c in self.rdef.children if isinstance(c, kinds)]

    def config_file(self, ctx):
        """The file served from the resource record itself, else the first file."""
        files = [c for c in self.rdef.children if isinstance(c, FileDef)]
        own = [c for c in files if c.source == "resource"]
        return (own or files)[0].name if files else None

    def scan(self, ctx, token):
        props = self.props(ctx)
        entries: list[Entry] = []
        for c in self.rdef.children:
            if isinstance(c, FileDef):
                entries.append(Entry(name=paths.escape(c.name), kind=Kind.FILE,
                                     summary={"source": c.source} if c.source else {}))
            elif isinstance(c, LinksDef):
                if c.lazy:  # found when listed, not now: no requests on the resource's behalf
                    entries.append(Entry(name=paths.escape(c.name), kind=Kind.DIR, summary={"lazy": True}))
                    continue
                n = len(link_rows(list(c.targets(ctx, self, props))))
                entries.append(Entry(name=paths.escape(c.name), kind=Kind.DIR, count=n,
                                     count_unit=plural(n, "link")))
            elif isinstance(c, LinkDef):
                t = c.target(ctx, self, props)
                if t:
                    entries.append(Entry(name=paths.escape(c.name), kind=Kind.LINK, target=t))
            else:
                sub = c.make(ctx, self, self.child_path(c.name))
                if sub.static:  # fixed children: the count is known without a scan
                    n = len(sub.static_entries(ctx))
                    entries.append(Entry(name=paths.escape(c.name), kind=Kind.DIR, count=n,
                                         count_unit=plural(n, "entry")))
                else:
                    entries.append(Entry(name=paths.escape(c.name), kind=Kind.DIR))
        return Page(entries)

    def child(self, ctx, name, want="any"):
        for c in self.rdef.children:
            if c.name != name:
                continue
            p = self.child_path(name)
            if isinstance(c, FileDef):
                f = FileNode(p, lambda ctx, opts, c=c: c.read(ctx, self, opts), cacheable=c.cacheable,
                             region=self.region)
                if c.source == "resource":
                    f.depends = [self.path]  # content is the resource record; never copied
                return f
            if isinstance(c, LinksDef):
                return LinksNode(p, self, c)
            if isinstance(c, LinkDef):
                t = c.target(ctx, self, self.props(ctx))
                if not t:
                    raise NotFound(f"no such entry: {p}")
                return LinkNode(p, t, Entry(name=paths.escape(c.name), kind=Kind.LINK, target=t))
            return c.make(ctx, self, p)
        raise NotFound(f"no such entry: {self.child_path(name)}")

    def describe(self, ctx):
        rec = ctx.index.get_resource(self.path)
        out = {"resource_type": self.rdef.type_name, "region": self.region, "name": self.display_name}
        cached = ctx.index.entry_at(self.path)
        if cached is not None:
            out["identifier"] = cached.identifier
            out["arn"] = cached.arn
        if rec is not None:
            out["identifier"] = rec.identifier
            out["arn"] = rec.arn or out.get("arn")
        return {k: v for k, v in out.items() if v is not None}


class LinksNode(Node):
    """A link collection under a resource, e.g. instances/<id>/volumes/."""

    def __init__(self, path: str, owner: ResourceNode, ldef: LinksDef):
        super().__init__(path)
        self.owner = owner
        self.ldef = ldef
        self.region = owner.region
        self.depends = [owner.path]
        if ldef.lazy:  # its own requests: not for find, ls -R, grep -R or look-ahead to make
            self.walk_skip = True

    def _targets(self, ctx) -> list[tuple]:
        rows, _ = self._lookup(ctx)
        return rows

    def _lookup(self, ctx) -> tuple[list[tuple], str | None]:
        """The rows and, when `targets` returned `(rows, note)`, what it
        says about how far the lookup went (a lazy collection's note)."""
        out = self.ldef.targets(ctx, self.owner, self.owner.props(ctx))
        if isinstance(out, tuple) and len(out) == 2 and isinstance(out[1], (str, type(None))):
            return link_rows(list(out[0])), out[1]
        return link_rows(list(out)), None

    def valid_since(self, ctx) -> float | None:
        """Links are derived from the owner's record: a scan older than it is stale."""
        rec = ctx.index.get_resource(self.owner.path)
        return rec.fetched_at if rec is not None else None

    def listed_from(self):
        return self.owner

    def scan_cost(self, ctx):
        return 3 if self.ldef.lazy else 1

    def scan(self, ctx, token):
        rows, found = self._lookup(ctx)
        note = found or (self.ldef.note(ctx, self.owner) if callable(self.ldef.note) else self.ldef.note)
        return Page([Entry(name=paths.escape(n), kind=Kind.LINK, target=t, summary=s, note=d)
                     for n, t, s, d in rows], note=note)

    def child(self, ctx, name, want="any"):
        # From the cached listing when it is fresh (a lazy collection's
        # targets cost requests; a path through it must not pay them again).
        e = ctx.index.find_entry(self.path, paths.escape(name))
        if e is not None and e.kind == Kind.LINK and e.target and ctx.reader.fresh_scan(self.path, self):
            return LinkNode(self.child_path(name), e.target, e)
        for n, t, s, d in self._targets(ctx):
            if n == name:
                return LinkNode(self.child_path(name), t,
                                Entry(name=paths.escape(n), kind=Kind.LINK, target=t, summary=s, note=d))
        raise NotFound(f"no such link: {self.child_path(name)}")


def metadata_file(name: str = "metadata.json") -> FileDef:
    """The resource's current property model, from the resource record."""
    return FileDef(name, lambda ctx, node, opts: node.props(ctx), source="resource")


def plural(n: int, word: str) -> str:
    if n == 1:
        return word
    if word.endswith("y"):
        return word[:-1] + "ies"
    return word + "s"


__all__ = [
    "Node", "StaticDir", "LinkNode", "FileNode", "FileDef", "LinksDef", "LinkDef", "DirDef", "ResourceDef",
    "resource_page",
    "CustomCategory", "ServiceDef", "RootNode", "RegionNode", "ServiceNode", "CategoryNode",
    "ResourceNode", "LinksNode", "metadata_file", "name_tag", "plural", "NodeError", "GLOBAL", "GLOBAL_SERVICES",
    "link_rows",
]
