"""Offline fake AWS for core tests: handlers keyed by (service, OperationName).

A handler is `fn(region, params) -> response dict` and may raise ClientError
(use `client_error`). Every call passes the session guard first, exactly like a
real client's before-call hook. `FakeFactory.delay` makes every call take that
long (to exercise concurrent reads).
"""

from __future__ import annotations

import io
import json
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import botocore.session
from botocore import xform_name
from botocore.exceptions import ClientError

from cloudfs import render
from cloudfs.aws import AwsSession
from cloudfs.guard import Budget, CallRecord, Guard
from cloudfs.index import Index
from cloudfs.nodes import ResourceDef, ServiceDef
from cloudfs.prefetch import Lookahead
from cloudfs.services import all_services, catalog as service_catalog
from cloudfs.shell import Shell
from cloudfs.vfs import VFS, Ctx

_BOTO = botocore.session.get_session()
_OPS: dict[str, dict[str, str]] = {}

ACCOUNT = "123456789012"


def op_map(service: str) -> dict[str, str]:
    if service not in _OPS:
        model = _BOTO.get_service_model(service)
        _OPS[service] = {xform_name(op): op for op in model.operation_names}
    return _OPS[service]


def client_error(code: str, message: str = "", op: str = "Op", status: int = 400) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message or code},
                        "ResponseMetadata": {"HTTPStatusCode": status}}, op)


class FakeClient:
    def __init__(self, factory: FakeFactory, service: str, region: str):
        self._f, self._service, self._region = factory, service, region
        self.meta = type("Meta", (), {"region_name": region})()

    def __getattr__(self, name: str):
        ops = op_map(self._service)
        if name not in ops:
            raise AttributeError(name)
        op = ops[name]

        def call(**params):
            self._f.guard.check(self._service, self._region, op, params)
            self._f.calls.append((self._service, self._region, op, params))
            if self._f.delay:
                time.sleep(self._f.delay)
            fn = self._f.handlers.get((self._service, op))
            if fn is None:
                raise client_error("UnknownOperationException", f"no fake for {self._service}:{op}", op)
            return fn(self._region, params)

        return call


class RequestLog(list[CallRecord]):
    """Capture guard events for assertions, including refused requests."""

    def __init__(self, guard: Guard):
        super().__init__()
        guard.listeners.append(self)

    def started(self, record: CallRecord, pending: bool) -> None:
        self.append(record)

    def finished(self, record: CallRecord) -> None:
        pass


class FakeFactory:
    def __init__(self, guard: Guard):
        self.guard = guard
        self.requests = RequestLog(guard)
        self.handlers: dict[tuple[str, str], Callable[[str, dict[str, Any]], Any]] = {}
        self.calls: list[tuple[str, str, str, dict[str, Any]]] = []
        self.delay = 0.0  # seconds each call takes
        self.on("sts", "GetCallerIdentity", lambda r, p: {"Account": ACCOUNT, "Arn": f"arn:aws:iam::{ACCOUNT}:user/test", "UserId": "AIDATEST"})
        self.on("ec2", "DescribeRegions", lambda r, p: {"Regions": [
            {"RegionName": "us-east-1", "OptInStatus": "opt-in-not-required"},
            {"RegionName": "us-west-2", "OptInStatus": "opt-in-not-required"}]})
        # The native listings of the services Cloud Control cannot cover
        # (backup, rbin, serverlessrepo): nothing, unless a test says otherwise.
        self.on("rbin", "ListRules", lambda r, p: {"Rules": []})
        for op, key in (("ListImagesInRecycleBin", "Images"), ("ListSnapshotsInRecycleBin", "Snapshots"),
                        ("ListVolumesInRecycleBin", "Volumes")):
            self.on("ec2", op, lambda r, p, key=key: {key: []})
        self.on("serverlessrepo", "ListApplications", lambda r, p: {"Applications": []})
        # kms/keys lists natively; iam/roles reads GetRole and iam/*/used-by looks around.
        self.on("batch", "DescribeJobDefinitions", lambda r, p: {"jobDefinitions": []})
        self.on("kms", "ListKeys", lambda r, p: {"Keys": []})
        self.on("kms", "ListAliases", lambda r, p: {"Aliases": []})
        self.on("iam", "GetRole", lambda r, p: {"Role": {"RoleName": p["RoleName"], "RoleLastUsed": {}}})
        self.on("iam", "ListInstanceProfilesForRole", lambda r, p: {"InstanceProfiles": []})
        # The EC2 networking describes behind ec2/internet-gateways, nat-gateways,
        # network-acls, network-interfaces and vpc-endpoints: nothing, unless a test says.
        for op, key in (("DescribeInternetGateways", "InternetGateways"), ("DescribeNatGateways", "NatGateways"),
                        ("DescribeNetworkAcls", "NetworkAcls"), ("DescribeNetworkInterfaces", "NetworkInterfaces"),
                        ("DescribeVpcEndpoints", "VpcEndpoints")):
            self.on("ec2", op, lambda r, p, key=key: {key: []})

    def on(self, service: str, op: str, fn: Callable[[str, dict[str, Any]], Any]) -> None:
        self.handlers[(service, op)] = fn

    def client(self, service: str, region: str) -> FakeClient:
        return FakeClient(self, service, region)

    def ops(self, phase: str | None = None) -> list[str]:
        return [f"{s}:{o}" for s, _, o, _ in self.calls]


def cc_schema(primary: str, handlers=("read", "list")) -> dict[str, Any]:
    return {"Schema": json.dumps({"primaryIdentifier": [f"/properties/{primary}"],
                                  "handlers": {h: {} for h in handlers}}), "DefaultVersionId": "00000001"}


def fixture_services() -> list[ServiceDef]:
    """The six services and resource types covered by the small offline fixtures."""

    names = {"ec2", "s3", "sqs", "sns", "cloudwatch", "acm"}
    catalog_types = service_catalog.types()
    return [
        replace(service, categories=[
            category for category in service.categories
            if not (isinstance(category, ResourceDef) and category.type_name in catalog_types)
        ])
        for service in all_services() if service.name in names
    ]


def make_shell(factory_setup: Callable[[FakeFactory], None] | None = None, *, start: str = "/",
               lookahead: int = 0, budget: int = 10, ttl: float = 300.0, parallel: int = 1,
               catalog: bool = False, explorer: bool = False,
               index: Index | None = None, write: bool = False, action_state=None, interactive: bool = False,
               service_apis: str = "off"):
    """A session over a fake account. `catalog`: include the catalog's services
    (services/catalog.py) as a real session does; off by default so a test's
    world is the six service modules (ec2, s3, sqs, sns, cloudwatch, acm) and a region's listing is short.
    `index`: share one
    (a file-backed one, say) between two shells, as two `exec --session`
    processes do; default: a fresh in-memory one. `write`: a write session
    as `cli.build` wires one (cloudfs/write/): the guard knows the Cloud
    Control writes and the shell has the write commands, their plan kept in
    the directory `action_state`. `service_apis`: the session's read path asks the
    services' own APIs first, as `cli.build` wires it for --service-apis (cloudfs/service_apis)."""
    if write:
        from cloudfs import write as write_mode

        guard = write_mode.guard()
    else:
        guard = Guard()
    f = FakeFactory(guard)
    if factory_setup:
        factory_setup(f)
    aws = AwsSession(f, guard, profile="test", home_region="us-east-1")
    services = all_services() if catalog else fixture_services()
    ctx = Ctx(aws, index if index is not None else Index(":memory:"), guard, services, ttl=ttl,
              parallel=parallel, service_apis=service_apis, explorer=explorer)
    vfs = VFS(ctx)
    out = io.StringIO()
    commands, session = None, None
    if write:
        from cloudfs.commands import COMMANDS

        if action_state is None:  # never the current directory's, in a test
            import tempfile

            action_state = tempfile.mkdtemp(prefix="cloudfs-actions-")
        session = write_mode.Session(vfs, action_state, interactive=interactive)
        commands = COMMANDS + session.commands
    sh = Shell(vfs, start=start, lookahead=Lookahead(vfs, lookahead),
               command_budget=budget, out=out, commands=commands, writable=write)
    sh.write = session
    return sh, f, out


def cached_view(sh: Shell) -> dict[str, Any]:
    """Inspect the current listing without allowing another AWS request."""
    with sh.ctx.scope(Budget(0), "display"):
        listing = sh.vfs.listing(sh.cwd_node, "cached")
        view = sh.vfs.directory_view(sh.cwd_node, listing, sh.cwd)
        return render.display_json(view)


def cached_count(sh: Shell, table: str) -> int:
    """Count stored rows when testing cache growth and invalidation."""
    assert table in {"entries", "documents", "scans"}
    return sh.ctx.index._x(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def names(sh: Shell, hidden: bool = False) -> list[str]:
    """The entries `ls` would show in the working directory, as the index has
    them without fetching, for tests that check what a command left
    in the cache; `hidden` includes the hidden ones (`ls -a`)."""
    return [e["name"] for e in cached_view(sh)["entries"] if hidden or not e["hidden"]]


def status(sh: Shell, name: str) -> str:
    """What the view says about one entry of the working directory (`ls
    --json`'s `status`: a count, "file; cached", a note, ...)."""
    for e in cached_view(sh)["entries"]:
        if e["name"] == name:
            return e["status"]
    raise AssertionError(f"{name!r} not in the working directory: {names(sh)}")


def explorer_fixture(f: FakeFactory, indexes: dict[str, str], resources: dict[str, dict[str, int]],
                     page: int | None = None) -> None:
    """Fake Resource Explorer: `indexes` is region -> "LOCAL" | "AGGREGATOR";
    `resources` is region (or "global") -> {Resource Explorer type: how many}.
    ListResources honors the `region:` filter (none: everything the calling
    region's index holds, which for the aggregator is every region's) and a
    comma-joined `resourcetype:` filter, and with `page` pages its answer
    that many at a time, as the real one does at 1000."""
    f.on("resource-explorer-2", "ListIndexes", lambda r, p: {"Indexes": [
        {"Region": region, "Type": kind, "Arn": f"arn:aws:resource-explorer-2:{region}:{ACCOUNT}:index/x"}
        for region, kind in indexes.items()]})

    def list_resources(region, params):
        words = (params.get("Filters") or {}).get("FilterString", "").split()
        wanted = [w.split(":", 1)[1] for w in words if w.startswith("region:")]
        types = {t for w in words if w.startswith("resourcetype:") for t in w.split(":", 1)[1].split(",")}
        items = []
        if not wanted:
            wanted = sorted(resources) if indexes.get(region) == "AGGREGATOR" else [region]
        for reg in wanted:
            if reg != "global" and indexes.get(region) != "AGGREGATOR" and reg != region:
                continue  # a local index knows its own region only
            if reg == "global" and indexes.get(region) != "AGGREGATOR":
                continue  # global resources are indexed only in the aggregator region
            for rtype, n in resources.get(reg, {}).items():
                if types and rtype not in types:
                    continue
                svc = rtype.split(":")[0]
                items += [{"Arn": f"arn:aws:{svc}:{'' if reg == 'global' else reg}:{ACCOUNT}:{rtype.split(':')[1]}/{i}",
                           "Region": reg, "ResourceType": rtype, "Service": svc} for i in range(n)]
        start = int(params.get("NextToken") or 0)
        size = page or params.get("MaxResults") or 1000
        out = {"Resources": items[start:start + size], "ViewArn": f"arn:aws:resource-explorer-2:{region}:{ACCOUNT}:view/v"}
        if start + size < len(items):
            out["NextToken"] = str(start + size)
        return out

    f.on("resource-explorer-2", "ListResources", list_resources)


class FakeCloudControl:
    """A small Cloud Control for write mode's tests: resources in a dict, and
    writes that run as requests do (accepted with a token, polled, ended).

        cloud = FakeCloudControl(f, {("us-east-1", "AWS::SQS::Queue", URL): {...properties...}})
        cloud.script += ["ok", ("refuse", "ValidationException", "bad"), ("fail", "InvalidRequest", "no"), "hang"]

    `script`: what happens to the next writes, in order (default "ok"):
    "ok" ends SUCCESS and takes effect; ("refuse", code, message) raises at
    once, so no request exists; ("fail", code, message) is accepted and ends
    FAILED, changing nothing; ("fail-after", code, message) is a create that
    made its resource and then FAILED; "hang" is accepted and never ends;
    "lost" is accepted, but the answer never arrives (the call raises a 500);
    ("error", code, message, status) raises with that HTTP status and no
    request exists. A request ends at its `polls`-th GetResourceRequestStatus.
    The same ClientToken with the same arguments is the same request, and with
    other arguments a ClientTokenConflictException that names the request, as
    with the real one. `sent` keeps every write's parameters. DescribeType
    serves synthetic CloudFormation responses for the test types.

    Two switches for tests of what depends on what (undo), both off by
    default. `shaped`: a new resource gets an id shaped as AWS shapes one
    (`vpc-0000000a`), never the same twice, so a resource made again has
    another id. `strict`: references are held to, as the services hold them:
    a create or an update that names an id this cloud once gave and no
    longer has FAILS, and so does a delete of a resource another one still
    names (`DependencyViolation`). Either way nothing is changed."""

    def __init__(self, f: FakeFactory, resources: dict[tuple[str, str, str], dict[str, Any]] | None = None,
                 polls: int = 1):
        self.f = f
        self.resources: dict[tuple[str, str, str], dict[str, Any]] = dict(resources or {})
        self.script: list[Any] = []
        self.polls = polls
        self.requests: dict[str, dict[str, Any]] = {}
        self.by_client_token: dict[str, str] = {}
        self.sent: list[dict[str, Any]] = []
        self.shaped = self.strict = False
        self.issued: set[str] = {i for (_, _, i) in self.resources}   # every identifier it ever had
        f.on("cloudformation", "DescribeType", self.describe_type)
        f.on("cloudcontrol", "GetResource", self.get)
        f.on("cloudcontrol", "ListResources", self.list)
        f.on("cloudcontrol", "CreateResource", lambda r, p: self.write("CREATE", r, p))
        f.on("cloudcontrol", "UpdateResource", lambda r, p: self.write("UPDATE", r, p))
        f.on("cloudcontrol", "DeleteResource", lambda r, p: self.write("DELETE", r, p))
        f.on("cloudcontrol", "GetResourceRequestStatus", self.status)

    # --- reads ---------------------------------------------------------------
    def describe_type(self, region, p):
        from schema_examples import EXAMPLES

        schema = EXAMPLES.get(p["TypeName"])
        if schema is None:
            raise client_error("TypeNotFoundException", f"The type '{p['TypeName']}' cannot be found.", "DescribeType")
        return {"Schema": json.dumps(schema), "DefaultVersionId": "00000001"}

    def get(self, region, p):
        key = (region, p["TypeName"], p["Identifier"])
        if key not in self.resources:
            raise client_error("ResourceNotFoundException", f"{p['Identifier']} not found", "GetResource")
        return {"TypeName": p["TypeName"], "ResourceDescription": {
            "Identifier": p["Identifier"], "Properties": json.dumps(self.resources[key])}}

    def list(self, region, p):
        return {"ResourceDescriptions": [{"Identifier": i, "Properties": json.dumps(props)}
                                         for (r, t, i), props in self.resources.items()
                                         if (r, t) == (region, p["TypeName"])]}

    # --- writes --------------------------------------------------------------
    def identify(self, region: str, type_name: str, desired: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """A new resource's identifier and the properties AWS adds to it."""
        if type_name == "AWS::SQS::Queue":
            name = desired.get("QueueName") or f"generated-{len(self.requests)}"
            url = f"https://sqs.{region}.amazonaws.com/{ACCOUNT}/{name}"
            return url, {"QueueName": name, "QueueUrl": url, "Arn": f"arn:aws:sqs:{region}:{ACCOUNT}:{name}"}
        from schema_examples import example

        s = example(type_name)
        first = s.primary_identifier[0][0]
        if first in desired:
            return str(desired[first]), {}
        made = f"{type_name.split('::')[2].lower()}-{len(self.requests):0{8 if self.shaped else 4}x}"
        return made, {first: made}

    def _named(self, doc: Any) -> set[str]:
        """The identifiers this cloud ever gave that a document names."""
        if isinstance(doc, dict):   # a tag is a label: no service holds a resource to what its tags say
            return {x for k, v in doc.items() if k != "Tags" for x in self._named(v)}
        if isinstance(doc, list):
            return {x for v in doc for x in self._named(v)}
        return {doc} & self.issued if isinstance(doc, str) else set()

    def _dangling(self, props: dict[str, Any], own: str | None = None) -> str | None:
        """An identifier `props` names that no resource has any more (strict)."""
        here = {i for (_, _, i) in self.resources}
        return next(iter(sorted(self._named(props) - here - {own})), None) if self.strict else None

    def write(self, operation: str, region: str, p: dict[str, Any]):
        self.sent.append({"Operation": operation, "region": region, **p})
        name = {"CREATE": "CreateResource", "UPDATE": "UpdateResource", "DELETE": "DeleteResource"}[operation]
        token = p.get("ClientToken")
        if token and token in self.by_client_token:  # a retry: the same request, if it says the same
            req = self.requests[self.by_client_token[token]]
            if req["params"] != p:
                raise client_error("ClientTokenConflictException", f"ClientToken {token} is already associated with "
                                   f"an existing operation with RequestToken {req['RequestToken']}", name)
            return {"ProgressEvent": self._event(req)}
        outcome = self.script.pop(0) if self.script else "ok"
        if isinstance(outcome, tuple) and outcome[0] == "refuse":
            raise client_error(outcome[1], outcome[2], name)
        if isinstance(outcome, tuple) and outcome[0] == "error":
            raise client_error(outcome[1], outcome[2], name, status=outcome[3])
        lost, outcome = outcome == "lost", "ok" if outcome == "lost" else outcome
        identifier = p.get("Identifier")
        if operation != "CREATE" and (region, p["TypeName"], identifier) not in self.resources:
            raise client_error("ResourceNotFoundException", f"{identifier} not found", "UpdateResource")
        req = {"RequestToken": f"req-{len(self.requests) + 1}", "Operation": operation, "region": region,
               "TypeName": p["TypeName"], "Identifier": identifier, "params": p, "outcome": outcome, "asked": 0,
               "OperationStatus": "IN_PROGRESS"}
        self.requests[req["RequestToken"]] = req
        if token:
            self.by_client_token[token] = req["RequestToken"]
        if lost:
            raise client_error("InternalFailure", "the answer was lost", name, status=500)
        return {"ProgressEvent": self._event(req)}

    def status(self, region, p):
        req = self.requests.get(p["RequestToken"])
        if req is None:
            raise client_error("RequestTokenNotFoundException", "no such request", "GetResourceRequestStatus")
        req["asked"] += 1
        if req["OperationStatus"] == "IN_PROGRESS" and req["outcome"] != "hang" and req["asked"] >= self.polls:
            self._end(req)
        return {"ProgressEvent": self._event(req)}

    def _end(self, req: dict[str, Any]) -> None:
        outcome, p = req["outcome"], req["params"]
        if isinstance(outcome, tuple):  # ("fail", code, message) | ("fail-after", code, message)
            req.update(OperationStatus="FAILED", ErrorCode=outcome[1], StatusMessage=outcome[2])
            if outcome[0] == "fail-after" and req["Operation"] == "CREATE":  # the resource was made, then it failed
                desired = json.loads(p["DesiredState"])
                identifier, extra = self.identify(req["region"], req["TypeName"], desired)
                self.resources[(req["region"], req["TypeName"], identifier)] = {**desired, **extra}
                req["Identifier"] = identifier
            return
        region, type_name = req["region"], req["TypeName"]

        def missing(props: dict[str, Any], own: str | None = None) -> bool:
            gone = self._dangling(props, own)
            if gone is not None:
                req.update(OperationStatus="FAILED", ErrorCode="InvalidRequest",
                           StatusMessage=f"The resource '{gone}' does not exist")
            return gone is not None

        if req["Operation"] == "CREATE":
            desired = json.loads(p["DesiredState"])
            identifier, extra = self.identify(region, type_name, desired)
            if (region, type_name, identifier) in self.resources:
                req.update(OperationStatus="FAILED", ErrorCode="AlreadyExists", Identifier=identifier,
                           StatusMessage=f"Resource of type '{type_name}' with identifier '{identifier}' already exists.")
                return
            if missing(desired, identifier):
                return
            self.resources[(region, type_name, identifier)] = {**desired, **extra}
            self.issued.add(identifier)
            req["Identifier"] = identifier
        elif req["Operation"] == "UPDATE":
            import jsonpatch

            key = (region, type_name, req["Identifier"])
            after = jsonpatch.apply_patch(self.resources[key], json.loads(p["PatchDocument"]))
            if missing(after, req["Identifier"]):
                return
            self.resources[key] = after
        else:
            key = (region, type_name, req["Identifier"])
            holder = next((i for k, props in self.resources.items() if k != key
                           for i in [k[2]] if req["Identifier"] in self._named(props)), None) if self.strict else None
            if holder is not None:
                req.update(OperationStatus="FAILED", ErrorCode="GeneralServiceException",
                           StatusMessage=f"DependencyViolation: {req['Identifier']} has a dependent object ({holder})")
                return
            self.resources.pop(key, None)
        req["OperationStatus"] = "SUCCESS"

    @staticmethod
    def _event(req: dict[str, Any]) -> dict[str, Any]:
        keep = ("RequestToken", "Operation", "OperationStatus", "TypeName", "Identifier", "ErrorCode", "StatusMessage")
        return {k: req[k] for k in keep if req.get(k) is not None}

    def writes(self) -> list[str]:
        return [s["Operation"] for s in self.sent]


def make_write_shell(tmp_path, resources: dict[tuple[str, str, str], dict[str, Any]] | None = None, *,
                     polls: int = 1, start: str = "/us-east-1", budget: int = 60, interactive: bool = False, **kw):
    """A write session over a FakeCloudControl, its plan in tmp_path/actions.
    Returns (shell, cloud, out); the engine does not sleep between polls."""
    box: dict[str, FakeCloudControl] = {}

    def setup(f: FakeFactory) -> None:
        box["cloud"] = FakeCloudControl(f, resources, polls)

    sh, f, out = make_shell(setup, write=True, action_state=tmp_path / "actions", start=start, budget=budget,
                            interactive=interactive, **kw)
    sh.walk_budget = max(sh.walk_budget, budget)
    sh.restore(start)  # stand in the home region without scanning it
    sh.write.engine.poll = 0
    return sh, box["cloud"], out
