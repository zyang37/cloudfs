"""service-apis (cloudfs/service_apis): native listings and records in place of Cloud Control's.

The entries (the types' `native_list` and `native_read`, in services/) are checked against botocore's models offline and regional CloudFormation schemas online; reader behavior uses a fake account.
"""

from __future__ import annotations

import fnmatch
import json
import re

import botocore.session
import pytest

from cloudfs.service_apis import Reads, order
from cloudfs.service_apis import NATIVE
from cloudfs.service_apis.shape import Shape
from cloudfs.model import NodeError
from cloudfs.native import Lister, Reader, Unsure
from cloudfs.nodes import CategoryNode, ResourceDef, resource_page
from cloudfs.services import all_services, readers
from fakes import cc_schema, client_error, make_shell

BOTO = botocore.session.get_session()
# A member of a response that says "there is more".
TOKEN = re.compile(r"^(next)?_?(page)?_?(token|marker)$", re.I)
# IAM actions that name their operation differently (API Gateway's are HTTP verbs).
ACTION_ALIASES = {("apigateway", "GetRestApis"): "apigateway:GET", ("apigatewayv2", "GetApis"): "apigateway:GET"}


# Types whose module lists or reads with its own code, and asks Cloud Control inside it (through ctx.reads).
ASKED_INSIDE = {"AWS::EC2::Volume": ("list", "read"), "AWS::EC2::SecurityGroup": ("list", "read"),
                "AWS::IAM::Role": ("read",)}


def cloud_control_types() -> dict[str, ResourceDef]:
    """Every type CloudFS reads through Cloud Control, by name."""
    return {c.type_name: c for s in all_services() for c in s.categories
            if isinstance(c, ResourceDef) and (c.list_page is None or c.get is None or c.type_name in ASKED_INSIDE)}


def down(shape, path: str, what: str):
    """The shape at the end of a dotted path (native.each's: `[]` goes into each item of a list)."""
    for part in path.split("."):
        name = part.removesuffix("[]")
        assert shape is not None and shape.type_name == "structure" and name in shape.members, f"{what} has no {path}"
        shape = shape.members[name]
        if part.endswith("[]"):
            assert shape.type_name == "list", f"{what}: {name} is a {shape.type_name}, not a list to go into"
            shape = shape.member
    return shape


def output_list(lister: Lister):
    """The shape of the list `lister.items` names in its operation's output."""
    shape = down(BOTO.get_service_model(lister.service).operation_model(lister.operation).output_shape,
                 lister.items, f"{lister.service}:{lister.operation}'s response")
    assert shape.type_name == "list", f"{lister.items} is a {shape.type_name}, not a list"
    return shape


# The entries, by type: a type's native listing, which of them were confirmed, and its reader.
RDEFS = [c for s in all_services() for c in s.categories if isinstance(c, ResourceDef)]
LISTS = {c.type_name: c.native_list for c in RDEFS if c.native_list is not None}
CONFIRMED = {type_name for type_name, lister in LISTS.items() if lister.confirmed}
READS = {c.type_name: c.native_read for c in RDEFS if c.native_read is not None}
LISTERS = sorted(LISTS.items())


# --- the table against botocore's models -------------------------------------------------
@pytest.mark.parametrize("type_name,lister", LISTERS, ids=[t for t, _ in LISTERS])
def test_a_listing_names_a_real_operation_its_items_and_its_identifier(type_name, lister):
    model = BOTO.get_service_model(lister.service)  # a typo in the service name raises here
    assert lister.operation in model.operation_names, f"{lister.service} has no operation {lister.operation}"
    member = output_list(lister).member
    if isinstance(lister.id, str) and lister.id:
        assert member.type_name == "structure" and lister.id in member.members, \
            f"{lister.operation}: an item has no {lister.id}"
    elif lister.id == "":
        assert member.type_name == "string", f"{lister.operation}: items are {member.type_name}s, name the id field"
    for source in lister.also.values():
        down(member, source, f"{lister.operation}: an item")


@pytest.mark.parametrize("type_name,lister", LISTERS, ids=[t for t, _ in LISTERS])
def test_a_listing_gives_every_required_argument(type_name, lister):
    op = BOTO.get_service_model(lister.service).operation_model(lister.operation)
    required = set(op.input_shape.required_members) if op.input_shape is not None else set()
    if callable(lister.args):
        given = set(lister.args(type("Ctx", (), {"account": lambda self: "123456789012"})(), "us-east-1"))
    else:
        given = set(lister.args)
    assert required <= given, f"{lister.operation} requires {sorted(required - given)}"
    assert given <= set(op.input_shape.members), f"{lister.operation} takes no {sorted(given - set(op.input_shape.members))}"


@pytest.mark.parametrize("type_name,lister", LISTERS, ids=[t for t, _ in LISTERS])
def test_a_listing_pages_as_its_operation_does(type_name, lister):
    """A listing that stops at the first page of several would read as complete:
    an operation whose response can say "more" must have its tokens known."""
    op = BOTO.get_service_model(lister.service).operation_model(lister.operation)
    how = lister.how_it_pages()
    out = op.output_shape
    if how is None:
        hints = [m for m in (out.members if out is not None else {}) if TOKEN.match(m)]
        assert not hints, f"{lister.operation} answers with {hints} but no paging is known: give `tokens`"
        return
    assert isinstance(how["input_token"], str) and isinstance(how["output_token"], str), \
        f"{lister.operation} pages with several tokens: not a listing service-apis can page"
    assert how["input_token"] in op.input_shape.members
    shape = out
    for part in how["output_token"].split("."):
        assert part in shape.members, f"{lister.operation} returns no {how['output_token']}"
        shape = shape.members[part]


# --- the table against the regional registry ----------------------------------------------
@pytest.mark.online
@pytest.mark.parametrize("type_name,lister", LISTERS, ids=[t for t, _ in LISTERS])
def test_a_listing_is_the_one_cloud_controls_handler_declares(type_name, lister, registry_schema):
    """The line calls the operation the type's list handler says it calls, and
    names the property the schema says is the identifier. An identifier of
    several properties (an Elastic IP's address and allocation) is built by
    the line, which then gives each of them as Cloud Control's listing does."""
    s = registry_schema(type_name).raw
    parts = [p.rsplit("/", 1)[-1] for p in s["primaryIdentifier"]]
    if len(parts) > 1:
        assert callable(lister.id) and not lister.key and set(parts) <= set(lister.also), \
            f"{type_name} is identified by {parts}: the line builds the identifier and names each part in `also`"
    else:
        assert parts == [lister.id_property()], \
            f"{type_name} is identified by {s['primaryIdentifier']}, the line says {lister.id_property()!r}"
    declared = {p.lower() for p in s["handlers"]["list"]["permissions"]}
    actions = {p.split(":", 1)[1] for p in declared}  # some are patterns: autoscaling:Describe*
    alias = ACTION_ALIASES.get((lister.service, lister.operation))
    assert any(fnmatch.fnmatchcase(lister.operation.lower(), a) for a in actions) or (alias and alias.lower() in declared), \
        f"{type_name}'s list handler declares {sorted(s['handlers']['list']['permissions'])}, not {lister.operation}"


def test_every_listing_is_for_a_type_cloudfs_lists_through_cloud_control():
    types = cloud_control_types()
    for type_name in LISTS:
        assert type_name in types and (types[type_name].list_page is None or "list" in ASKED_INSIDE.get(type_name, ())), \
            f"{type_name}: nothing would use this line"
        assert not types[type_name].models("us-east-1"), f"{type_name} lists with an input: not a plain listing"


def test_every_entry_only_reads():
    """What service-apis adds to the allowlist are listings and reads, as every service's own operations are."""
    reads = re.compile(r"^(Describe|List|Get)[A-Z]")
    forbidden = re.compile(r"^(GetObject|GetSecretValue|GetParameter.*)$")  # what is stored, not what is configured
    used = {op for lister in LISTS.values() for op in lister.operations()}
    used |= {op for reader in READS.values() for op in reader.operations}
    for service, op in sorted(used):
        assert op in BOTO.get_service_model(service).operation_names, f"{service} has no operation {op}"
        assert reads.match(op) and not forbidden.match(op), f"{service}:{op} is not a read of configuration"


# --- the switch (service_apis.Reads, the session's read path) ----------------------------------------
def rdefs(sh) -> dict[tuple[str, str], ResourceDef]:
    return {(s.name, c.category): c for s in sh.ctx.services for c in s.categories if isinstance(c, ResourceDef)}


def test_off_asks_nothing_natively():
    sh, f, _ = make_shell(catalog=True)
    path = sh.ctx.reads
    assert path.mode == "off" and path.operations() == frozenset() and path.report.line() is None
    assert all(path.lister_of(c) is None and path.reader_of("us-east-1", c.type_name) is None for c in rdefs(sh).values())
    with pytest.raises(ValueError):
        Reads(sh.ctx, "everything")


def test_native_listings_use_cloud_control_for_unconfirmed_nonempty_results():
    everything = make_shell(catalog=True, service_apis="all")[0].ctx.reads
    cloud_control = make_shell(catalog=True)[0].ctx.reads
    for key, resource in rdefs(make_shell(catalog=True)[0]).items():
        listing = everything.lister_of(resource)
        assert listing is resource.native_list, key
        if listing is not None:
            cost = 1 if listing.confirmed else 1 + cloud_control.list_cost(resource, "us-east-1")
            assert everything.list_cost(resource, "us-east-1") == cost
    # A type listed with an input stays on Cloud Control (WAF's Scope, the log policies' PolicyType).
    waf = rdefs(make_shell(catalog=True)[0])[("wafv2", "web-acls")]
    assert waf.list_models and everything.lister_of(waf) is None


def test_the_guard_allows_what_the_entries_send_and_only_with_the_option():
    from cloudfs.guard import default_allowlist

    sh, f, _ = make_shell(catalog=True, service_apis="all")
    sent = sh.ctx.reads.operations()
    assert ("iam", "ListGroups") in sent and ("dynamodb", "ListTables") in sent
    assert ("dynamodb", "ListTables") not in default_allowlist()  # not without --service-apis
    assert sh.ctx.guard.allowlist == default_allowlist() | sent
    sh, f, _ = make_shell(catalog=True)
    assert ("dynamodb", "ListTables") not in sh.ctx.guard.allowlist


# --- a confirmed listing ------------------------------------------------------------------
GROUPS = ["admins", "devs", "ops"]


def iam_world(f, cloud_control=None):
    """Three IAM groups, two to a page, as ListGroups pages (Marker, IsTruncated)."""
    def list_groups(region, p):
        start = int(p.get("Marker") or 0)
        page = GROUPS[start:start + 2]
        more = start + 2 < len(GROUPS)
        return {"Groups": [{"GroupName": g, "Path": "/"} for g in page], "IsTruncated": more,
                **({"Marker": str(start + 2)} if more else {})}

    f.on("iam", "ListGroups", list_groups)
    f.on("cloudcontrol", "ListResources", cloud_control or (lambda r, p: {"ResourceDescriptions": []}))


def cc_listed(f) -> list[str]:
    return [p["TypeName"] for s, _, op, p in f.calls if (s, op) == ("cloudcontrol", "ListResources")]


def test_a_confirmed_listing_is_read_from_the_service_not_from_cloud_control():
    sh, f, _ = make_shell(iam_world, catalog=True, service_apis="all", start="/us-east-1", budget=50)
    res = sh.run("ls /global/iam/groups")
    assert res.ok and res.text == "admins/\ndevs/\nops/"  # both pages, as `ls` reads a short directory to its end
    assert [p for s, _, op, p in f.calls if (s, op) == ("iam", "ListGroups")] == [{}, {"Marker": "2"}]
    assert "AWS::IAM::Group" not in cc_listed(f)
    # Without the switch the same directory is Cloud Control's.
    sh, f, _ = make_shell(iam_world, catalog=True, start="/us-east-1", budget=50)
    sh.run("ls /global/iam/groups")
    assert "AWS::IAM::Group" in cc_listed(f) and not any(op == "ListGroups" for _, _, op, _ in f.calls)


def test_a_confirmed_listing_pages_with_the_services_own_tokens():
    sh, f, _ = make_shell(iam_world, catalog=True, service_apis="all")
    rdef = sh.ctx.services_by_name["iam"].category("groups")
    first = resource_page(sh.ctx, rdef, "us-east-1", None)
    assert [e.identifier for e in first.entries] == ["admins", "devs"]
    assert first.next_token.startswith(NATIVE)  # marked: never mistaken for a Cloud Control token
    second = resource_page(sh.ctx, rdef, "us-east-1", first.next_token)
    assert [e.identifier for e in second.entries] == ["ops"] and second.next_token is None
    assert [p for s, _, op, p in f.calls if op == "ListGroups"] == [{}, {"Marker": "2"}]



def test_an_entry_of_a_native_listing_is_the_entry_cloud_controls_listing_gives():
    """The same name, identifier and details: the listing's own summary and its Name tag."""
    zone = {"Id": "/hostedzone/Z123", "Name": "example.com.", "CallerReference": "x"}
    pair = {"KeyName": "deploy", "KeyPairId": "key-1", "Tags": [{"Key": "Name", "Value": "the deploy key"}]}

    def world(f):
        f.on("route53", "ListHostedZones", lambda r, p: {"HostedZones": [zone], "IsTruncated": False, "MaxItems": "100"})
        f.on("ec2", "DescribeKeyPairs", lambda r, p: {"KeyPairs": [pair]})

        def cc(r, p):
            if p["TypeName"] == "AWS::Route53::HostedZone":
                return {"ResourceDescriptions": [{"Identifier": "Z123", "Properties": json.dumps(
                    {"Id": "Z123", "Name": "example.com.", "NameServers": ["ns-1.example.net"]})}]}
            if p["TypeName"] == "AWS::EC2::KeyPair":
                return {"ResourceDescriptions": [{"Identifier": "deploy", "Properties": json.dumps(
                    {"KeyName": "deploy", "KeyPairId": "key-1", "KeyType": "rsa", "Tags": pair["Tags"]})}]}
            return {"ResourceDescriptions": []}

        f.on("cloudcontrol", "ListResources", cc)

    def entries(mode):
        sh, f, _ = make_shell(world, catalog=True, service_apis=mode)
        out = []
        for service, category, region in (("route53", "hosted-zones", "us-east-1"), ("ec2", "key-pairs", "us-east-1")):
            rdef = sh.ctx.services_by_name[service].category(category)
            node = CategoryNode(f"/x/{service}/{category}", region, rdef)
            out += [e.to_json() for e in node.scan(sh.ctx, None).entries]
        return out

    assert entries("all") == entries("off")
    assert [e["name"] for e in entries("all")] == ["Z123", "deploy"]
    assert entries("all")[0]["note"] == "example.com." and entries("all")[1]["note"] == "the deploy key"


# --- a listing that was not confirmed: believed only when empty ----------------------------------
def tables_world(native, cloud_control=("orders",)):
    def setup(f):
        if isinstance(native, Exception):
            def fail(r, p):
                raise native
            f.on("dynamodb", "ListTables", fail)
        else:
            f.on("dynamodb", "ListTables", lambda r, p: {"TableNames": list(native)})
        f.on("cloudcontrol", "ListResources", lambda r, p: {"ResourceDescriptions": [
            {"Identifier": t, "Properties": json.dumps({"TableName": t})}
            for t in (cloud_control if p["TypeName"] == "AWS::DynamoDB::Table" else ())], "NextToken": None})
    return setup


def tables(mode, native, **kw):
    sh, f, _ = make_shell(tables_world(native, **kw), catalog=True, service_apis=mode)
    rdef = sh.ctx.services_by_name["dynamodb"].category("tables")
    page = CategoryNode("/us-east-1/dynamodb/tables", "us-east-1", rdef).scan(sh.ctx, None)
    return [e.identifier for e in page.entries], [f"{s}:{op}" for s, _, op, _ in f.calls]


def test_an_unconfirmed_listing_is_left_alone_unless_asked_for():
    assert "AWS::DynamoDB::Table" in LISTS and "AWS::DynamoDB::Table" not in CONFIRMED
    assert tables("off", []) == (["orders"], ["cloudcontrol:ListResources"])


def test_an_unconfirmed_listing_that_is_empty_is_believed():
    assert tables("all", []) == ([], ["dynamodb:ListTables"])


def test_an_unconfirmed_listing_with_something_in_it_is_read_from_cloud_control():
    """Whatever the native listing named: what is shown is Cloud Control's answer."""
    assert tables("all", ["orders", "one-cloud-control-leaves-out"]) == (
        ["orders"], ["dynamodb:ListTables", "cloudcontrol:ListResources"])


def test_an_unconfirmed_listing_that_cannot_be_asked_is_read_from_cloud_control():
    denied = client_error("AccessDeniedException", "no dynamodb:ListTables for you", "ListTables")
    assert tables("all", denied) == (["orders"], ["dynamodb:ListTables", "cloudcontrol:ListResources"])


def test_a_later_page_of_an_unconfirmed_listing_is_cloud_controls():
    sh, f, _ = make_shell(tables_world(["orders"]), catalog=True, service_apis="all")
    rdef = sh.ctx.services_by_name["dynamodb"].category("tables")
    resource_page(sh.ctx, rdef, "us-east-1", "a-token-cloud-control-gave")
    assert [(s, op, p.get("NextToken")) for s, _, op, p in f.calls] == [
        ("cloudcontrol", "ListResources", "a-token-cloud-control-gave")]


# --- a session that trusts the services (AWS Emulator) ----------------
def test_a_session_that_trusts_the_services_shows_an_unconfirmed_listing_as_the_service_gives_it():
    """The emulator's Cloud Control lists a type it has not built as empty: asked again, it
    would hide what the service just listed."""
    assert tables("trust", ["orders", "one-cloud-control-leaves-out"], cloud_control=()) == (
        ["orders", "one-cloud-control-leaves-out"], ["dynamodb:ListTables"])
    assert tables("trust", []) == ([], ["dynamodb:ListTables"])
    assert tables("all", ["orders"], cloud_control=()) == ([], ["dynamodb:ListTables", "cloudcontrol:ListResources"])


def test_a_listing_several_types_share_is_shown_by_kind_only_where_listings_are_trusted():
    """AWS uses Cloud Control for nonempty shared listings. The emulator filters by URI scheme."""
    def world(f):
        f.on("datasync", "ListLocations", lambda r, p: {"Locations": [
            {"LocationArn": "arn:aws:datasync:::location/loc-1", "LocationUri": "s3://bucket/"},
            {"LocationArn": "arn:aws:datasync:::location/loc-2", "LocationUri": "efs://us-east-1.fs-1/"}]})
        f.on("cloudcontrol", "ListResources", lambda r, p: {"ResourceDescriptions": [], "NextToken": None})

    def listed(mode, category):
        sh, f, _ = make_shell(world, catalog=True, service_apis=mode)
        rdef = sh.ctx.services_by_name["datasync"].category(category)
        assert rdef.native_list.shared
        page = CategoryNode(f"/us-east-1/datasync/{category}", "us-east-1", rdef).scan(sh.ctx, None)
        return [e.identifier.rsplit("/", 1)[-1] for e in page.entries], [op for _, _, op, _ in f.calls]

    assert listed("all", "locations-efs") == ([], ["ListLocations", "ListResources"])
    assert listed("trust", "locations-efs") == (["loc-2"], ["ListLocations"])
    assert listed("trust", "locations-s3") == (["loc-1"], ["ListLocations"])
    assert listed("trust", "locations-nfs") == ([], ["ListLocations"])


def test_an_operation_that_lists_for_several_types_is_marked_shared():
    by_call: dict[tuple, list[Lister]] = {}
    for lister in (c.native_list for c in RDEFS if c.native_list is not None):
        args = lister.args if callable(lister.args) else json.dumps(dict(lister.args), sort_keys=True)
        by_call.setdefault((lister.service, lister.operation, lister.items, args), []).append(lister)
    for call, listers in by_call.items():
        types = {c.type_name for c in RDEFS if c.native_list in listers}
        assert len(types) == 1 or all(l.shared for l in listers), f"{call[:2]} lists {sorted(types)}: shared=True"
    shared = [c for c in RDEFS if c.native_list is not None and c.native_list.shared]
    assert len(shared) == 16 and all(c.native_list.kind is not None for c in shared)


def test_a_reader_that_is_unsure_is_not_made_to_guess_by_a_session_that_trusts_the_services():
    """A key pair with an unknown field falls back even on the emulator."""
    pair = {"KeyName": "deploy", "KeyType": "ed25519", "KeyPairId": "key-1", "KeyFingerprint": "aa:bb", "Tags": [],
            "Quantum": True}

    def world(f):
        serve_reader_schemas(f, {"AWS::EC2::KeyPair": KEY_PAIR_FIELDS})
        def cloud_control(r, p):
            raise client_error("ResourceNotFoundException", f"{p['Identifier']} not found", "GetResource")

        f.on("ec2", "DescribeKeyPairs", lambda r, p: {"KeyPairs": [pair]})
        f.on("cloudcontrol", "GetResource", cloud_control)

    sh, f, _ = make_shell(world, catalog=True, service_apis="trust", budget=50)
    res = sh.run("cat /us-east-1/ec2/key-pairs/deploy/metadata.json")
    assert res.ok, res.error
    assert json.loads(res.text) == pair


def test_a_record_nobody_has_is_what_the_services_listing_says_of_the_resource():
    """No reader's record (the group is one it will not vouch for) and none of Cloud Control's
    (the emulator's has not built the type): the listing's own item, in the service's words.
    What the listing does not name is still not found, in Cloud Control's words."""
    def world(f):
        serve_reader_schemas(f, {"AWS::IAM::Group": ("GroupName", {"GroupName": "string"})})
        def get_group(r, p):
            raise client_error("NoSuchEntity", f"The group with name {p['GroupName']} cannot be found.", "GetGroup", 404)

        def cloud_control(r, p):
            raise client_error("ResourceNotFoundException", f"{p['Identifier']} not found", "GetResource")

        f.on("iam", "GetGroup", get_group)
        f.on("iam", "ListGroups", lambda r, p: {"Groups": [{"GroupName": "admins", "Path": "/", "GroupId": "AGPA1"}],
                                                "IsTruncated": False})
        f.on("cloudcontrol", "GetResource", cloud_control)

    def cat(mode, name="admins"):
        sh, f, _ = make_shell(world, catalog=True, service_apis=mode, budget=50)
        return sh.run(f"cat /global/iam/groups/{name}/metadata.json"), sh

    res, sh = cat("trust")
    assert res.ok and json.loads(res.text) == {"GroupName": "admins", "Path": "/", "GroupId": "AGPA1"}
    res, sh = cat("all")
    assert not res.ok and "No such file" in res.error
    res, sh = cat("trust", "nobody")
    assert not res.ok and "No such file" in res.error


# --- records ------------------------------------------------------------------------------
QUEUE = "https://sqs.us-east-1.amazonaws.com/123456789012/orders"


def serve_reader_schemas(factory, schemas):
    """Answer DescribeType with just the readable fields each fake service exposes."""
    def describe(region, params):
        type_name = params["TypeName"]
        identifier, properties = schemas[type_name]
        return {"Schema": json.dumps({"typeName": type_name, "handlers": {"read": {}},
                "primaryIdentifier": [f"/properties/{identifier}"],
                "properties": {k: {"type": v} for k, v in properties.items()}})}
    factory.on("cloudformation", "DescribeType", describe)


KEY_PAIR_FIELDS = ("KeyName", {"KeyName": "string", "KeyType": "string", "KeyPairId": "string",
                               "KeyFingerprint": "string", "Tags": "array"})


def queue_schema():
    from schema_examples import QUEUE as schema
    return {"Schema": json.dumps(schema)}


def queue_shell(built, **kw):
    """A session where AWS::SQS::Queue has a reader that answers `built`
    (SQS lists with its own code and reads through Cloud Control: the read is what service-apis answers)."""
    def world(f):
        f.on("sqs", "ListQueues", lambda r, p: {"QueueUrls": [QUEUE]})
        f.on("cloudformation", "DescribeType", lambda r, p: queue_schema())
        f.on("cloudcontrol", "GetResource", lambda r, p: {"ResourceDescription": {
            "Identifier": p["Identifier"], "Properties": json.dumps({"QueueUrl": QUEUE, "QueueName": "orders",
                                                                    "VisibilityTimeout": 30})}})

    sh, f, look = make_shell(world, service_apis="all", start="/us-east-1", **kw)
    sh.ctx.reads.readers["AWS::SQS::Queue"] = Reader(lambda ctx, region, identifier: dict(built),
                                                     frozenset({("sqs", "GetQueueAttributes")}))
    return sh, f, look


def test_native_reads_retrieve_the_resources_regional_schema_and_isolate_the_emulator():
    type_name = "AWS::SQS::Queue"
    sh, factory, _ = queue_shell({"QueueUrl": QUEUE, "VisibilityTimeout": 45})

    def describe(region, params):
        assert params == {"Type": "RESOURCE", "TypeName": type_name}
        properties = {"QueueUrl": {"type": "string"}}
        if region == "us-east-1":
            properties["VisibilityTimeout"] = {"type": "integer"}
        return {"Schema": json.dumps({"typeName": type_name, "properties": properties})}

    factory.on("cloudformation", "DescribeType", describe)
    reads = sh.ctx.reads
    for _ in range(2):
        assert reads.get("us-east-1", type_name, QUEUE)["VisibilityTimeout"] == 45
    assert reads.get("us-west-2", type_name, QUEUE)["VisibilityTimeout"] == 30
    assert [r for _, r, op, _ in factory.calls if op == "DescribeType"] == ["us-east-1", "us-west-2"]

    emulator, local, _ = queue_shell({"QueueUrl": QUEUE, "VisibilityTimeout": 90})
    local.emulator = object()
    local.on("cloudformation", "DescribeType", lambda r, p: {"Schema": json.dumps({"typeName": type_name})})
    assert emulator.ctx.reads.get("us-east-1", type_name, QUEUE)["VisibilityTimeout"] == 30
    assert local.ops() == ["cloudformation:DescribeType", "cloudcontrol:GetResource"]
    assert reads.get("us-east-1", type_name, QUEUE)["VisibilityTimeout"] == 45


def test_parallel_native_reads_share_the_schema_lookup():
    from concurrent.futures import ThreadPoolExecutor

    sh, factory, _ = queue_shell({"QueueUrl": QUEUE, "VisibilityTimeout": 45})
    factory.delay = 0.02
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: sh.ctx.reads.get("us-east-1", "AWS::SQS::Queue", QUEUE), range(6)))
    assert [record["VisibilityTimeout"] for record in results] == [45] * 6
    assert factory.ops() == ["cloudformation:DescribeType"]


def test_native_reads_retry_after_a_registry_error():
    sh, factory, _ = queue_shell({"QueueUrl": QUEUE, "VisibilityTimeout": 45})
    factory.on("cloudformation", "DescribeType", gone("AccessDeniedException", "DescribeType"))
    assert sh.ctx.reads.get("us-east-1", "AWS::SQS::Queue", QUEUE)["VisibilityTimeout"] == 30
    factory.on("cloudformation", "DescribeType", lambda r, p: queue_schema())
    assert sh.ctx.reads.get("us-east-1", "AWS::SQS::Queue", QUEUE)["VisibilityTimeout"] == 45
    assert factory.ops() == ["cloudformation:DescribeType", "cloudcontrol:GetResource", "cloudformation:DescribeType"]


def test_a_record_that_fits_the_schema_is_the_one_shown():
    sh, f, _ = queue_shell({"QueueUrl": QUEUE, "QueueName": "orders", "VisibilityTimeout": 45})
    res = sh.run("cat /us-east-1/sqs/orders/metadata.json")
    assert res.ok and json.loads(res.text)["VisibilityTimeout"] == 45
    assert not any(s == "cloudcontrol" for s, _, _, _ in f.calls)
    assert sh.ctx.reads.report.line() is None


def test_a_record_that_does_not_fit_the_schema_is_read_from_cloud_control_and_said():
    sh, f, _ = queue_shell({"QueueUrl": QUEUE, "VisibilityTimeout": "45"})  # text where a number belongs
    res = sh.run("cat /us-east-1/sqs/orders/metadata.json")
    assert res.ok and json.loads(res.text)["VisibilityTimeout"] == 30  # Cloud Control's record
    assert [op for s, _, op, _ in f.calls if s == "cloudcontrol"] == ["GetResource"]
    line = sh.ctx.reads.report.line()
    assert "AWS::SQS::Queue" in line and "VisibilityTimeout is str, the schema says integer" in line


def test_the_write_engine_still_reads_through_cloud_control(tmp_path):
    """service-apis answers the read path (`ctx.reads`); `ctx.cc`, which the write engine reads with, is Cloud Control."""
    from cloudfs.cloudcontrol import CloudControl
    from fakes import make_write_shell

    props = {"QueueUrl": QUEUE, "QueueName": "orders", "VisibilityTimeout": 30}
    sh, cloud, _ = make_write_shell(tmp_path, {("us-east-1", "AWS::SQS::Queue", QUEUE): props}, service_apis="all")
    sh.ctx.reads.readers["AWS::SQS::Queue"] = Reader(lambda ctx, region, identifier: {"QueueUrl": QUEUE},
                                                     frozenset({("sqs", "GetQueueAttributes")}))
    assert type(sh.ctx.cc) is CloudControl and sh.ctx.reads.mode == "all"
    assert sh.ctx.reads.get("us-east-1", "AWS::SQS::Queue", QUEUE) == {"QueueUrl": QUEUE}  # the read path: the reader's
    target = type("Target", (), {"region": "us-east-1", "type_name": "AWS::SQS::Queue", "path": "/us-east-1/sqs/orders"})()
    assert sh.write.engine._read(target, QUEUE) == props  # not the reader's {"QueueUrl": ...}


# --- the schema check ---------------------------------------------------------------------
def test_the_shape_says_in_what_a_record_does_not_fit():
    shape = Shape(json.loads(queue_schema()["Schema"]))
    good = {"QueueUrl": QUEUE, "QueueName": "orders", "VisibilityTimeout": 30, "FifoQueue": False,
            "RedrivePolicy": {"deadLetterTargetArn": "arn:aws:sqs:us-east-1:1:dlq", "maxReceiveCount": 3},
            "Tags": [{"Key": "team", "Value": "x"}]}
    assert shape.problem(good) is None
    assert shape.problem([]) == "the record is not an object"
    assert shape.problem({"QueueName": "orders"}) == "no QueueUrl (the identifier)"
    assert shape.problem({**good, "ApproximateNumberOfMessages": 4}) == \
        "ApproximateNumberOfMessages is not a property of the type"
    assert shape.problem({**good, "VisibilityTimeout": "30"}) == "VisibilityTimeout is str, the schema says integer"
    assert shape.problem({**good, "FifoQueue": 1}) == "FifoQueue is int, the schema says boolean"
    assert shape.problem({**good, "VisibilityTimeout": True}) == "VisibilityTimeout is bool, the schema says integer"
    assert shape.problem({**good, "Tags": {"team": "x"}}) == "Tags is dict, the schema says array"
    assert shape.problem({**good, "Tags": [{"Key": "team", "Value": 1}]}) == \
        "Tags[0].Value is int, the schema says string"
    assert shape.problem({**good, "Tags": [{"Key": "team", "Value": "x", "Extra": "y"}]}) == \
        "Tags[0].Extra is not in the schema"


def test_a_write_only_property_never_belongs_in_a_record():
    name = "Secret"
    shape = Shape({"properties": {name: {"type": "object"}, "FunctionName": {"type": "string"}},
                   "writeOnlyProperties": ["/properties/Secret"]})
    assert shape.problem({"FunctionName": "f", name: {}}) == f"{name} is write-only: a read never returns it"


@pytest.mark.parametrize("answer", [
    {"Schema": "{"}, {"Schema": '{"typeName":"AWS::SQS::Queue"}'},
    {"Schema": '{"typeName":"AWS::Other::Type","properties":{"Name":{}}}'},
    {"Schema": '{"typeName":"AWS::SQS::Queue","properties":[]}'},
    {"Schema": '{"typeName":"AWS::SQS::Queue","properties":{"Name":{}},"primaryIdentifier":[3]}'},
])
def test_a_missing_or_unusable_registry_shape_defers_to_cloud_control(answer):
    sh, f, _ = queue_shell({"QueueUrl": QUEUE, "VisibilityTimeout": 99})
    f.on("cloudformation", "DescribeType", lambda r, p: answer)
    record = sh.ctx.reads.get("us-west-2", "AWS::SQS::Queue", QUEUE)
    assert record["VisibilityTimeout"] == 30
    assert [(s, r, op) for s, r, op, _ in f.calls] == [
        ("cloudformation", "us-west-2", "DescribeType"), ("cloudcontrol", "us-west-2", "GetResource")]


def test_shape_checks_by_hand():
    """The check itself, on a schema small enough to read."""
    shape = Shape({"primaryIdentifier": ["/properties/Name"], "writeOnlyProperties": ["/properties/Secret"],
                   "definitions": {"Rule": {"type": "object", "additionalProperties": False,
                                            "properties": {"Port": {"type": "integer"}}}},
                   "properties": {"Name": {"type": "string"}, "Secret": {"type": "string"},
                                  "Policy": {"type": ["object", "string"]},
                                  "Rules": {"type": "array", "items": {"$ref": "#/definitions/Rule"}},
                                  "Either": {"oneOf": [{"type": "string"}, {"type": "integer"}]}}})
    assert shape.problem({"Name": "a", "Policy": "{}", "Rules": [{"Port": 80}], "Either": 3.5}) is None
    assert shape.problem({"Name": "a", "Policy": {"Version": "2012-10-17"}}) is None
    assert shape.problem({"Name": "a", "Policy": 3}) == "Policy is int, the schema says object or string"
    assert shape.problem({"Name": "a", "Rules": [{"Port": 80}, {"Port": "81"}]}) == \
        "Rules[1].Port is str, the schema says integer"
    assert shape.problem({"Name": "a", "Rules": [{"Protocol": "tcp"}]}) == "Rules[0].Protocol is not in the schema"
    assert shape.problem({"Name": "a", "Secret": "s"}) == "Secret is write-only: a read never returns it"
    assert shape.problem({"Name": ""}) == "no Name (the identifier)"


# --- heat ---------------------------------------------------------------------------------
def test_the_heat_scheduler_takes_a_type_asked_natively_for_its_own_service():
    """Before a path was ever read, its rate bucket is guessed from its type:
    Cloud Control's, unless the read path asks the service's own API first."""
    from cloudfs.scheduler import Unit, _guess

    def guess(mode):
        sh, f, _ = make_shell(catalog=True, service_apis=mode)
        rdef = sh.ctx.services_by_name["iam"].category("groups")
        return _guess(Unit("scan", "/global/iam/groups", node=CategoryNode("/global/iam/groups", "us-east-1", rdef)),
                      sh.ctx.reads)

    assert guess("off") == frozenset({"cloudcontrol"})
    assert guess("all") == frozenset({"iam@us-east-1"})  # the service's own rate there, not Cloud Control's


# --- the order of a record's properties (order.py) --------------------------------------------
# Property names in the order Cloud Control returned them: the names are
# the types' own, the rule has to give exactly these orders back.
OBSERVED = {
    "AWS::EC2::KeyPair": ["KeyName", "KeyType", "KeyPairId", "KeyFingerprint", "PublicKeyMaterial", "Tags"],
    "AWS::SQS::Queue": ["ReceiveMessageWaitTimeSeconds", "FifoThroughputLimit", "FifoQueue", "MaximumMessageSize",
                        "VisibilityTimeout", "QueueUrl", "SqsManagedSseEnabled", "DelaySeconds",
                        "MessageRetentionPeriod", "DeduplicationScope", "ContentBasedDeduplication", "Arn",
                        "QueueName", "Tags"],
    "AWS::IAM::ManagedPolicy": ["ManagedPolicyName", "Path", "IsAttachable", "Description",
                                "PermissionsBoundaryUsageCount", "AttachmentCount", "DefaultVersionId", "Roles",
                                "Users", "CreateDate", "UpdateDate", "PolicyArn", "Groups", "PolicyDocument",
                                "PolicyId"],
    "AWS::Lambda::Function": ["MemorySize", "Description", "TracingConfig", "Timeout", "RuntimeManagementConfig",
                              "Handler", "SnapStartResponse", "Code", "Role", "FileSystemConfigs", "FunctionName",
                              "Runtime", "PackageType", "LoggingConfig", "RecursiveLoop", "Environment", "Arn",
                              "EphemeralStorage", "Tags", "Architectures"],
}


def test_java_hashes():
    assert [order.java_hash(s) for s in ("", "a", "Hello", "Aa", "BB")] == [0, 97, 69609650, 2112, 2112]
    assert order.java_hash("polygenelubricants") == 0x80000000  # Integer.MIN_VALUE: stays 32 bits
    assert [order.table_size(n) for n in (0, 12, 13, 24, 25)] == [16, 16, 32, 32, 64]
    assert order.value_hash(True) == 1231 and order.value_hash(False) == 1237 and order.value_hash(7) == 7
    assert order.value_hash(["a", "b"]) == 31 * (31 * 1 + 97) + 98  # List.hashCode
    assert order.value_hash({"Key": "a", "Value": "b"}, [("Key", order.value_hash), ("Value", order.value_hash)]) == \
        (1 * 59 + 97) * 59 + 98  # the hashCode Lombok generates
    assert order.value_hash({"Key": "a"}, [("Key", order.value_hash), ("Value", order.value_hash)]) == (59 + 97) * 59 + 43


@pytest.mark.online
@pytest.mark.parametrize("type_name", sorted(OBSERVED))
def test_properties_come_in_cloud_controls_order(type_name, registry_schema):
    """Whatever order a reader builds its record in: the order shown is the one Cloud Control gave."""
    observed = OBSERVED[type_name]
    shape = Shape(registry_schema(type_name).raw)
    for given in (sorted(observed), sorted(observed, reverse=True), list(shape.properties)):
        record = {k: 1 for k in given if k in observed}
        assert list(shape.ordered(record)) == observed


def test_an_array_the_schema_calls_a_set_comes_in_a_hash_sets_order():
    shape = Shape({"properties": {"Roles": {"type": "array", "uniqueItems": True}}})
    out = shape.ordered({"PolicyArn": "arn", "Roles": ["c", "b", "a", "q"], "Users": []})
    assert out["Roles"] == ["a", "q", "b", "c"]  # by bucket: a (97) and q (113) share bucket 1, as given; b 2; c 3
    queue = Shape(json.loads(queue_schema()["Schema"]))          # Tags: not uniqueItems, a list: the order the service gave
    tags = [{"Key": "z", "Value": "1"}, {"Key": "a", "Value": "2"}]
    assert [t["Key"] for t in queue.ordered({"QueueUrl": "u", "Tags": tags})["Tags"]] == ["z", "a"]


def test_a_tag_is_hashed_key_first_whichever_way_the_schema_lists_the_two():
    def with_tags(properties):
        return Shape({"primaryIdentifier": ["/properties/Name"], "definitions": {"Tag": {
            "type": "object", "properties": {k: {"type": "string"} for k in properties}}},
            "properties": {"Name": {"type": "string"},
                           "Tags": {"type": "array", "uniqueItems": True, "items": {"$ref": "#/definitions/Tag"}}}})

    tags = [{"Key": k, "Value": v} for k, v in (("team", "x"), ("env", "prod"), ("Name", "db"), ("owner", "me"))]
    a = with_tags(["Key", "Value"]).ordered({"Name": "n", "Tags": tags})["Tags"]
    b = with_tags(["Value", "Key"]).ordered({"Name": "n", "Tags": tags})["Tags"]
    assert [t["Key"] for t in a] == [t["Key"] for t in b] and sorted(t["Key"] for t in a) == ["Name", "env", "owner", "team"]


# --- the readers (services/readers.py), on fake services ---------------------------------------------------
def test_times_and_tags_as_cloud_control_writes_them():
    import datetime as dt

    utc = dt.timezone.utc
    assert readers.instant(dt.datetime(2026, 1, 13, 19, 6, 35, tzinfo=utc)) == "2026-01-13T19:06:35Z"
    assert readers.instant(dt.datetime(2024, 2, 8, 2, 58, 59, 97000, tzinfo=utc)) == "2024-02-08T02:58:59.097Z"
    assert readers.instant(dt.datetime(2024, 2, 8, 2, 58, 59, 97123, tzinfo=utc)) == "2024-02-08T02:58:59.097123Z"
    assert readers.instant(dt.datetime(2024, 2, 8, 4, 58, 59, tzinfo=dt.timezone(dt.timedelta(hours=2)))) == \
        "2024-02-08T02:58:59Z"
    assert readers.instant(None) is None
    assert readers.tags({"a": "1"}) == readers.tags([{"Key": "a", "Value": "1"}]) == readers.tags([{"key": "a", "value": "1"}])
    assert readers.tags(None) == []


@pytest.mark.online
@pytest.mark.parametrize("type_name", sorted(READS))
def test_every_reader_has_a_usable_regional_schema(type_name, registry_schema):
    assert type_name in cloud_control_types()
    schema = registry_schema(type_name)
    assert schema.has("read") and schema.properties
    assert Shape(schema.raw).identifier


@pytest.fixture(params=["offline", pytest.param("registry", marks=pytest.mark.online)])
def native_registry(request):
    return request.getfixturevalue("registry_schema") if request.param == "registry" else None


@pytest.fixture
def built(native_registry):
    """Exercise conversion offline and validate the same records with the AWS registry online."""
    from cloudfs.service_apis import build

    def run(type_name: str, identifier: str, world, region: str = "us-east-1"):
        sh, f, _ = make_shell(world, catalog=True, service_apis="all")
        reader = READS[type_name]
        if native_registry is None:
            record = reader.read(sh.ctx, region, identifier)
        else:
            shape = Shape(native_registry(type_name).raw)
            record = build(reader, shape, sh.ctx, region, identifier)
            assert shape.problem(record, reader.beyond) is None
        return record, f.ops()

    return run


def test_a_queue_record_is_the_attributes_converted_as_cloud_control_converts_them(built, native_registry):
    url = "https://sqs.us-east-1.amazonaws.com/123456789012/orders.fifo"
    attributes = {"QueueArn": "arn:aws:sqs:us-east-1:123456789012:orders.fifo", "VisibilityTimeout": "30",
                  "DelaySeconds": "0", "MaximumMessageSize": "262144", "MessageRetentionPeriod": "345600",
                  "ReceiveMessageWaitTimeSeconds": "0", "FifoQueue": "true", "ContentBasedDeduplication": "false",
                  "SqsManagedSseEnabled": "true", "DeduplicationScope": "queue", "FifoThroughputLimit": "perQueue",
                  "ApproximateNumberOfMessages": "4", "CreatedTimestamp": "1700000000"}

    def world(f):
        f.on("sqs", "GetQueueAttributes", lambda r, p: {"Attributes": attributes})
        f.on("sqs", "ListQueueTags", lambda r, p: {"Tags": {"team": "x"}})

    record, calls = built("AWS::SQS::Queue", url, world)
    assert calls == ["sqs:GetQueueAttributes", "sqs:ListQueueTags"]
    assert record == {
        "ReceiveMessageWaitTimeSeconds": 0, "FifoThroughputLimit": "perQueue", "FifoQueue": True,
        "MaximumMessageSize": 262144, "VisibilityTimeout": 30, "QueueUrl": url, "SqsManagedSseEnabled": True,
        "DelaySeconds": 0, "MessageRetentionPeriod": 345600, "DeduplicationScope": "queue",
        "ContentBasedDeduplication": False, "Arn": "arn:aws:sqs:us-east-1:123456789012:orders.fifo",
        "QueueName": "orders.fifo", "Tags": [{"Value": "x", "Key": "team"}]}
    if native_registry:
        assert list(record) == OBSERVED["AWS::SQS::Queue"]
        assert list(record["Tags"][0]) == ["Value", "Key"]
    attributes["Policy"] = "{}"  # Queue policies are separate resources.
    assert built("AWS::SQS::Queue", url, world)[0] == record
    attributes["KmsMasterKeyId"] = "alias/mine"
    with pytest.raises(Unsure, match="KmsMasterKeyId"):
        built("AWS::SQS::Queue", url, world)


def test_queue_with_redrive_policy_reads_metadata_from_cloud_control(built):
    url = "https://sqs.us-east-1.amazonaws.com/123456789012/orders"
    redrive = json.dumps({"deadLetterTargetArn": "arn:aws:sqs:us-east-1:123456789012:dlq", "maxReceiveCount": 3})

    def world(f):
        f.on("sqs", "ListQueues", lambda r, p: {"QueueUrls": [url]})
        f.on("sqs", "GetQueueAttributes", lambda r, p: {"Attributes": {"QueueArn": "arn", "RedrivePolicy": redrive}})
        f.on("cloudformation", "DescribeType", lambda r, p: queue_schema())
        f.on("cloudcontrol", "GetResource", lambda r, p: {"ResourceDescription": {
            "Identifier": url, "Properties": json.dumps({"QueueUrl": url, "RedrivePolicy": json.loads(redrive)})}})

    with pytest.raises(Unsure):
        built("AWS::SQS::Queue", url, world)
    sh, f, _ = make_shell(world, service_apis="all")
    res = sh.run("cat /us-east-1/sqs/orders/metadata.json")
    assert res.ok and json.loads(res.text)["RedrivePolicy"]["maxReceiveCount"] == 3
    # ... read as a session without the option reads it: the type's schema first, then the record
    assert [f"{s}:{op}" for s, _, op, _ in f.calls][-3:] == ["sqs:GetQueueAttributes", "cloudformation:DescribeType",
                                                             "cloudcontrol:GetResource"]
    assert sh.ctx.reads.report.line() is None


def test_a_managed_policy_record_has_cloud_controls_dates_and_its_set_order(built, native_registry):
    import datetime as dt

    arn = "arn:aws:iam::123456789012:policy/deploy"
    when = dt.datetime(2026, 1, 13, 19, 6, 35, tzinfo=dt.timezone.utc)
    document = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": ["s3:ListBucket"], "Resource": "*"}]}

    def world(f):
        f.on("iam", "GetPolicy", lambda r, p: {"Policy": {
            "PolicyName": "deploy", "PolicyId": "ANPA1", "Arn": arn, "Path": "/", "DefaultVersionId": "v3",
            "AttachmentCount": 2, "PermissionsBoundaryUsageCount": 0, "IsAttachable": True, "CreateDate": when,
            "UpdateDate": when}})
        f.on("iam", "GetPolicyVersion", lambda r, p: {"PolicyVersion": {"Document": document, "VersionId": p["VersionId"]}})
        f.on("iam", "ListEntitiesForPolicy", lambda r, p: {
            "PolicyGroups": [], "PolicyUsers": [], "IsTruncated": False,
            "PolicyRoles": [{"RoleName": "c", "RoleId": "1"}, {"RoleName": "a", "RoleId": "2"}]})

    record, calls = built("AWS::IAM::ManagedPolicy", arn, world)
    assert calls == ["iam:GetPolicy", "iam:GetPolicyVersion", "iam:ListEntitiesForPolicy"]
    if native_registry:
        assert list(record) == OBSERVED["AWS::IAM::ManagedPolicy"] and record["Roles"] == ["a", "c"]
    assert record["CreateDate"] == record["UpdateDate"] == "Optional[2026-01-13T19:06:35Z]"  # as its handler prints them
    assert record["Description"] == "" and record["ManagedPolicyName"] == "deploy" and record["PolicyArn"] == arn
    assert sorted(record["Roles"]) == ["a", "c"] and record["Groups"] == [] and record["PolicyDocument"] == document


def test_a_lambda_record_renames_what_cloud_control_renames_and_stops_at_what_it_does_not_know(built, native_registry):
    configuration = {
        "FunctionName": "orders", "FunctionArn": "arn:aws:lambda:us-east-1:123456789012:function:orders",
        "Runtime": "python3.13", "Role": "arn:aws:iam::123456789012:role/orders", "Handler": "app.handler",
        "CodeSize": 1024, "Description": "", "Timeout": 30, "MemorySize": 128, "LastModified": "2026-01-01T00:00:00.000+0000",
        "CodeSha256": "abc", "Version": "$LATEST", "Environment": {"Variables": {"STAGE": "prod"}},
        "TracingConfig": {"Mode": "PassThrough"}, "RevisionId": "r", "State": "Active", "LastUpdateStatus": "Successful",
        "PackageType": "Zip", "Architectures": ["x86_64"], "EphemeralStorage": {"Size": 512},
        "SnapStart": {"ApplyOn": "None", "OptimizationStatus": "Off"},
        "RuntimeVersionConfig": {"RuntimeVersionArn": "arn:aws:lambda:us-east-1::runtime:1"},
        "LoggingConfig": {"LogFormat": "Text", "LogGroup": "/aws/lambda/orders"}}

    def world(extra=None):
        def setup(f):
            f.on("lambda", "GetFunction", lambda r, p: {"Configuration": {**configuration, **(extra or {})},
                                                         "Code": {"RepositoryType": "S3", "Location": "https://signed"},
                                                         "Tags": {"team": "x"}})
            f.on("lambda", "GetFunctionCodeSigningConfig", lambda r, p: {"FunctionName": "orders"})
            f.on("lambda", "GetRuntimeManagementConfig", lambda r, p: {"UpdateRuntimeOn": "Auto"})
            f.on("lambda", "GetFunctionRecursionConfig", lambda r, p: {"RecursiveLoop": "Terminate"})
        return setup

    record, calls = built("AWS::Lambda::Function", "orders", world())
    assert sorted(calls) == ["lambda:GetFunction", "lambda:GetFunctionCodeSigningConfig",
                             "lambda:GetFunctionRecursionConfig", "lambda:GetRuntimeManagementConfig"]
    if native_registry:
        assert list(record) == OBSERVED["AWS::Lambda::Function"]
    assert record["Arn"] == configuration["FunctionArn"] and "FunctionArn" not in record
    assert record["SnapStartResponse"] == {"OptimizationStatus": "Off", "ApplyOn": "None"}
    assert record["Code"] == {} and record["Environment"] == {"Variables": {"STAGE": "prod"}}
    assert record["Tags"] == [{"Value": "x", "Key": "team"}] and record["RecursiveLoop"] == "Terminate"
    assert not {"CodeSize", "CodeSha256", "State", "Version"} & set(record)  # what the record never has
    with pytest.raises(Unsure, match="Layers"):
        built("AWS::Lambda::Function", "orders", world({"Layers": [{"Arn": "arn:aws:lambda:us-east-1:1:layer:x:1"}]}))


def test_a_resource_that_is_not_there_is_not_found(built):
    from cloudfs.model import NotFound

    def world(f):
        f.on("ec2", "DescribeKeyPairs", lambda r, p: {"KeyPairs": []})
        f.on("kms", "ListAliases", lambda r, p: {"Aliases": [{"AliasName": "alias/other", "TargetKeyId": "k"}],
                                                  "Truncated": False})

    with pytest.raises(NotFound):
        built("AWS::EC2::KeyPair", "gone", world)
    with pytest.raises(NotFound):
        built("AWS::KMS::Alias", "alias/gone", world)
    assert built("AWS::KMS::Alias", "alias/other", world)[0] == {"TargetKeyId": "k", "AliasName": "alias/other"}


# --- a service that is not in a region ------------------------------------------------------------
def test_where_a_service_is_not_offered_cloud_control_is_asked_and_the_service_is_not():
    """Not every service is in every region, and a missing endpoint takes seconds to say so."""
    for category in (("iam", "groups"), ("dynamodb", "tables")):
        sh, f, _ = make_shell(lambda f: (iam_world(f), tables_world([])(f)), catalog=True, service_apis="all")
        sh.ctx.service_regions = lambda service: frozenset({"us-west-2"})  # botocore: not in us-east-1
        rdef = sh.ctx.services_by_name[category[0]].category(category[1])
        resource_page(sh.ctx, rdef, "us-east-1", None)
        assert [f"{s}:{op}" for s, _, op, _ in f.calls] == ["cloudcontrol:ListResources"], category
        resource_page(sh.ctx, rdef, "us-east-1", "a-token-cloud-control-gave")  # its later pages are Cloud Control's too
        assert [p.get("NextToken") for _, _, _, p in f.calls] == [None, "a-token-cloud-control-gave"]


def test_an_endpoint_that_does_not_answer_is_asked_once_a_session():
    from botocore.exceptions import EndpointConnectionError

    def world(f):
        def unreachable(r, p):
            raise EndpointConnectionError(endpoint_url=f"https://dynamodb.{r}.amazonaws.com/")
        f.on("dynamodb", "ListTables", unreachable)
        f.on("cloudcontrol", "ListResources", lambda r, p: {"ResourceDescriptions": []})

    sh, f, _ = make_shell(world, catalog=True, service_apis="all")
    rdef = sh.ctx.services_by_name["dynamodb"].category("tables")
    for _ in range(3):
        assert resource_page(sh.ctx, rdef, "us-east-1", None).entries == []
    assert [f"{s}:{op}" for s, _, op, _ in f.calls] == ["dynamodb:ListTables"] + ["cloudcontrol:ListResources"] * 3
    assert sh.ctx.reads.report.unreachable == {("dynamodb", "us-east-1")}
    resource_page(sh.ctx, rdef, "us-west-2", None)  # another region is another endpoint
    assert f.calls[-2][2] == "ListTables" and f.calls[-2][1] == "us-west-2"


# --- a failure is never the answer --------------------------------------------------------------
def test_a_record_the_reader_cannot_read_is_cloud_controls_to_answer():
    """The services word a missing resource each in their own way (IAM: NoSuchEntity).
    What is shown is what Cloud Control says, as without --service-apis."""
    def world(f, there=True):
        serve_reader_schemas(f, {"AWS::IAM::Group": ("GroupName", {"GroupName": "string"})})
        def get_group(r, p):
            raise client_error("NoSuchEntity", f"The group with name {p['GroupName']} cannot be found.", "GetGroup", 404)

        def cloud_control(r, p):
            if not there:
                raise client_error("ResourceNotFoundException", f"{p['Identifier']} not found", "GetResource")
            return {"ResourceDescription": {"Identifier": p["Identifier"], "Properties": json.dumps(
                {"GroupName": p["Identifier"], "Path": "/"})}}

        f.on("iam", "GetGroup", get_group)
        f.on("iam", "ListGroups", lambda r, p: {"Groups": [{"GroupName": "admins"}], "IsTruncated": False})
        f.on("cloudcontrol", "GetResource", cloud_control)

    def cat(mode, **kw):
        sh, f, _ = make_shell(lambda f: world(f, **kw), catalog=True, service_apis=mode, budget=50)
        res = sh.run("cat /global/iam/groups/admins/metadata.json")
        return (res.ok, res.text, res.error), [f"{s}:{op}" for s, _, op, _ in f.calls], sh

    shown, calls, sh = cat("all")
    assert shown[0] and json.loads(shown[1]) == {"GroupName": "admins", "Path": "/"}
    assert calls[-2:] == ["iam:GetGroup", "cloudcontrol:GetResource"]
    gone, _, _ = cat("all", there=False)
    assert gone == cat("off", there=False)[0] and not gone[0] and "No such file" in gone[2]


def test_a_listing_that_cannot_be_read_natively_is_cloud_controls_to_answer():
    denied = client_error("AccessDenied", "no iam:ListGroups for you", "ListGroups", 403)

    def world(f):
        def refuse(r, p):
            raise denied
        f.on("iam", "ListGroups", refuse)
        f.on("cloudcontrol", "ListResources", lambda r, p: {"ResourceDescriptions": [
            {"Identifier": "admins", "Properties": json.dumps({"GroupName": "admins"})}], "NextToken": "cc-2"})

    sh, f, _ = make_shell(world, catalog=True, service_apis="all")
    rdef = sh.ctx.services_by_name["iam"].category("groups")
    page = resource_page(sh.ctx, rdef, "us-east-1", None)
    assert [e.identifier for e in page.entries] == ["admins"] and page.next_token == "cc-2"  # Cloud Control's page and token
    assert [f"{s}:{op}" for s, _, op, _ in f.calls] == ["iam:ListGroups", "cloudcontrol:ListResources"]
    resource_page(sh.ctx, rdef, "us-east-1", page.next_token)  # ... and the listing is Cloud Control's to carry on
    assert [(s, op, p.get("NextToken")) for s, _, op, p in f.calls][2:] == [("cloudcontrol", "ListResources", "cc-2")]
    with pytest.raises(NodeError):   # a later page of a native listing has nowhere else to go
        resource_page(sh.ctx, rdef, "us-east-1", NATIVE + json.dumps("2"))


def test_cloud_control_is_never_sent_a_native_token():
    """A listing half read with --service-apis, carried on in a session without it."""
    sh, f, _ = make_shell(iam_world, catalog=True)
    rdef = sh.ctx.services_by_name["iam"].category("groups")
    with pytest.raises(NodeError, match="not a token of this listing"):
        resource_page(sh.ctx, rdef, "us-east-1", NATIVE + json.dumps("2"))
    assert f.calls == []


def test_stacks_are_filtered_by_the_service_so_a_page_is_not_emptied_afterwards():
    lister = LISTS["AWS::CloudFormation::Stack"]
    wanted = lister.args(None, "us-east-1")["StackStatusFilter"]
    assert "DELETE_COMPLETE" not in wanted and {"CREATE_COMPLETE", "ROLLBACK_COMPLETE", "DELETE_FAILED"} <= set(wanted)


def test_a_listing_with_more_and_no_token_to_follow_is_not_read_natively():
    """Firehose says "there are more" and gives nothing to carry on with: never a first page shown as all there is."""
    def world(more):
        def setup(f):
            f.on("firehose", "ListDeliveryStreams", lambda r, p: {"DeliveryStreamNames": [], "HasMoreDeliveryStreams": more})
            f.on("cloudcontrol", "ListResources", lambda r, p: {"ResourceDescriptions": [
                {"Identifier": "clicks", "Properties": json.dumps({"DeliveryStreamName": "clicks"})}]})
        return setup

    def listed(more):
        sh, f, _ = make_shell(world(more), catalog=True, service_apis="all")
        rdef = sh.ctx.services_by_name["firehose"].category("delivery-streams")
        page = resource_page(sh.ctx, rdef, "us-east-1", None)
        return [e.identifier for e in page.entries], [f"{s}:{op}" for s, _, op, _ in f.calls]

    assert listed(False) == ([], ["firehose:ListDeliveryStreams"])
    assert listed(True) == (["clicks"], ["firehose:ListDeliveryStreams", "cloudcontrol:ListResources"])


# --- the reads a module makes of Cloud Control itself -------------------------------------------
def test_a_module_that_reads_cloud_control_itself_goes_through_the_read_path():
    """ec2, s3, iam and cloudwatch read some records from Cloud Control inside
    their own code. Those are the read path's too: a reader for the type answers them."""
    from cloudfs.services import cloudwatch

    alarm = {"AlarmName": "cpu-high", "MetricName": "CPUUtilization", "Namespace": "AWS/EC2",
             "ComparisonOperator": "GreaterThanThreshold", "EvaluationPeriods": 1}

    def world(f):
        f.on("cloudformation", "DescribeType", lambda r, p: cc_schema("AlarmName"))
        f.on("cloudcontrol", "GetResource", lambda r, p: {"ResourceDescription": {
            "Identifier": p["Identifier"], "Properties": json.dumps({**alarm, "EvaluationPeriods": 5})}})

    sh, f, _ = make_shell(world)
    assert cloudwatch.get_alarm(sh.ctx, "us-east-1", "cpu-high")["EvaluationPeriods"] == 5  # Cloud Control's
    assert [f"{s}:{op}" for s, _, op, _ in f.calls] == ["cloudformation:DescribeType", "cloudcontrol:GetResource"]

    sh, f, _ = make_shell(world, service_apis="all")
    sh.ctx.reads.readers["AWS::CloudWatch::Alarm"] = Reader(lambda ctx, region, name: dict(alarm),
                                                            frozenset({("cloudwatch", "DescribeAlarms")}))
    schema = {"typeName": "AWS::CloudWatch::Alarm", "primaryIdentifier": ["/properties/AlarmName"],
              "properties": {k: {"type": "integer" if isinstance(v, int) else "string"} for k, v in alarm.items()}}
    f.on("cloudformation", "DescribeType", lambda r, p: {"Schema": json.dumps(schema)})
    assert cloudwatch.get_alarm(sh.ctx, "us-east-1", "cpu-high")["EvaluationPeriods"] == 1  # the reader's
    assert f.ops() == ["cloudformation:DescribeType"] and sh.ctx.reads.report.line() is None


def test_a_listing_read_for_more_than_its_directory_stays_cloud_controls():
    """IAM's "used by" reads each Lambda function's Role off Cloud Control's
    listing. A native listing carries the identifier and what the directory
    shows, no more, so that read asks Cloud Control itself, whatever the mode."""
    import inspect

    from cloudfs.services import iam

    assert "ctx.cc.list_page(region, LAMBDA_TYPE, token)" in inspect.getsource(iam)
    assert LISTS["AWS::Lambda::Function"].also == {}  # no Role: the day it has one, this read can move


# --- a field the reader was not told about (readers.take, readers.check) ----------------------
def test_take_copies_what_it_is_told_and_refuses_what_it_is_not():
    import datetime as dt

    item = {"KeyName": "deploy", "PublicKey": "ssh-ed25519 AAAA", "CreateTime": dt.datetime(2026, 1, 13, 19, 6, 35),
            "KeyPairId": None, "ResponseMetadata": {"RequestId": "1"}}
    assert readers.take(item, "KeyName KeyPairId", rename={"PublicKey": "PublicKeyMaterial"}, skip="CreateTime") == {
        "KeyName": "deploy", "PublicKeyMaterial": "ssh-ed25519 AAAA"}  # no value: no property; the SDK's own: ignored
    assert readers.take(item, "CreateTime", skip="KeyName PublicKey KeyPairId") == {"CreateTime": "2026-01-13T19:06:35Z"}
    with pytest.raises(Unsure, match="PublicKey in the service's answer"):
        readers.take(item, "KeyName", skip="CreateTime KeyPairId")
    with pytest.raises(Unsure):  # An unsupported field can have an empty value.
        readers.check({"KeyName": "deploy", "Layers": []}, "KeyName")
    readers.check({"KeyName": "deploy"}, ["KeyName"], "Other Names")


def test_a_field_no_reader_names_sends_the_record_to_cloud_control():
    """EC2 gains a field of key pairs tomorrow: until someone compares it, the record is Cloud Control's."""
    pair = {"KeyName": "deploy", "KeyType": "ed25519", "KeyPairId": "key-1", "KeyFingerprint": "aa:bb", "Tags": []}

    def world(extra):
        def setup(f):
            serve_reader_schemas(f, {"AWS::EC2::KeyPair": KEY_PAIR_FIELDS})
            f.on("ec2", "DescribeKeyPairs", lambda r, p: {"KeyPairs": [{**pair, **extra}]})
            f.on("cloudcontrol", "GetResource", lambda r, p: {"ResourceDescription": {
                "Identifier": p["Identifier"], "Properties": json.dumps({"KeyName": "deploy", "KeyType": "rsa"})}})
        return setup

    def cat(extra):
        sh, f, _ = make_shell(world(extra), catalog=True, service_apis="all", budget=50)
        res = sh.run("cat /us-east-1/ec2/key-pairs/deploy/metadata.json")
        assert res.ok, res.error
        return json.loads(res.text)["KeyType"], [f"{s}:{op}" for s, _, op, _ in f.calls if op != "DescribeType"], sh

    kind, calls, sh = cat({})
    assert kind == "ed25519" and "cloudcontrol:GetResource" not in calls
    kind, calls, sh = cat({"Quantum": True})
    assert kind == "rsa" and calls[-2:] == ["ec2:DescribeKeyPairs", "cloudcontrol:GetResource"]


# --- native resource readers ---
def test_a_security_group_record_has_one_rule_for_each_source_and_no_property_for_nothing(built):
    group = {"GroupId": "sg-1", "GroupName": "web", "Description": "web tier", "VpcId": "vpc-1", "OwnerId": "123456789012",
             "IpPermissions": [
                 {"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443, "IpRanges": [{"CidrIp": "10.0.0.0/8", "Description": "vpn"},
                                                                                   {"CidrIp": "192.168.0.0/16"}],
                  "Ipv6Ranges": [], "PrefixListIds": [], "UserIdGroupPairs": [{"GroupId": "sg-2", "UserId": "123456789012"}]},
                 {"IpProtocol": "-1", "IpRanges": [], "Ipv6Ranges": [], "PrefixListIds": [],
                  "UserIdGroupPairs": [{"GroupId": "sg-1", "UserId": "123456789012"}]}],
             "IpPermissionsEgress": []}
    record, calls = built("AWS::EC2::SecurityGroup", "sg-1",
                          lambda f: f.on("ec2", "DescribeSecurityGroups", lambda r, p: {"SecurityGroups": [group]}))
    assert calls == ["ec2:DescribeSecurityGroups"]
    assert record["Id"] == record["GroupId"] == "sg-1" and record["GroupDescription"] == "web tier"
    assert "SecurityGroupEgress" not in record and "Tags" not in record  # none: no property, as Cloud Control has none
    rules = record["SecurityGroupIngress"]
    assert [(r["IpProtocol"], r["FromPort"], r["ToPort"]) for r in rules] == [("tcp", 443, 443)] * 3 + [("-1", -1, -1)]
    assert [r.get("CidrIp") or r["SourceSecurityGroupId"] for r in rules] == ["10.0.0.0/8", "192.168.0.0/16", "sg-2", "sg-1"]
    assert rules[0]["Description"] == "vpn" and rules[2]["SourceSecurityGroupOwnerId"] == "123456789012"
    v6 = {**group, "IpPermissions": [{"IpProtocol": "tcp", "FromPort": 80, "ToPort": 80, "Ipv6Ranges": [{"CidrIpv6": "::/0"}]}]}
    with pytest.raises(Unsure, match="IPv6"):
        built("AWS::EC2::SecurityGroup", "sg-1",
              lambda f: f.on("ec2", "DescribeSecurityGroups", lambda r, p: {"SecurityGroups": [v6]}))


def test_a_role_record_has_its_policies_and_tags_only_when_it_has_any(built):
    trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "ec2.amazonaws.com"},
                                                      "Action": "sts:AssumeRole"}]}

    def world(inline=(), attached=()):
        def setup(f):
            f.on("iam", "GetRole", lambda r, p: {"Role": {
                "RoleName": "app", "RoleId": "AROA1", "Arn": "arn:aws:iam::123456789012:role/app", "Path": "/",
                "MaxSessionDuration": 3600, "AssumeRolePolicyDocument": trust, "RoleLastUsed": {}}})
            f.on("iam", "ListRolePolicies", lambda r, p: {"PolicyNames": list(inline), "IsTruncated": False})
            f.on("iam", "GetRolePolicy", lambda r, p: {"PolicyName": p["PolicyName"], "PolicyDocument": {"Version": "2012-10-17"}})
            f.on("iam", "ListAttachedRolePolicies", lambda r, p: {
                "AttachedPolicies": [{"PolicyArn": a} for a in attached], "IsTruncated": False})
        return setup

    bare, calls = built("AWS::IAM::Role", "app", world())
    assert set(bare) == {"RoleName", "RoleId", "Arn", "Path", "MaxSessionDuration", "AssumeRolePolicyDocument"}
    assert calls == ["iam:GetRole", "iam:ListRolePolicies", "iam:ListAttachedRolePolicies"]
    full, _ = built("AWS::IAM::Role", "app", world(inline=["logs"], attached=["arn:aws:iam::aws:policy/ReadOnlyAccess"]))
    assert full["Policies"] == [{"PolicyName": "logs", "PolicyDocument": {"Version": "2012-10-17"}}]
    assert full["ManagedPolicyArns"] == ["arn:aws:iam::aws:policy/ReadOnlyAccess"]


def test_log_group_reader_defers_policy_and_key_settings(built):
    group = {"logGroupName": "/app", "arn": "arn:aws:logs:us-east-1:123456789012:log-group:/app:*",
             "logGroupArn": "arn:aws:logs:us-east-1:123456789012:log-group:/app", "logGroupClass": "STANDARD",
             "retentionInDays": 14, "creationTime": 1, "metricFilterCount": 0, "storedBytes": 0,
             "deletionProtectionEnabled": False, "bearerTokenAuthenticationEnabled": False}

    def world(extra=None, index=()):
        def setup(f):
            f.on("logs", "DescribeLogGroups", lambda r, p: {"logGroups": [{**group, **(extra or {})}]})
            f.on("logs", "ListTagsForResource", lambda r, p: {"tags": {"team": "core"}})
            f.on("logs", "DescribeIndexPolicies", lambda r, p: {"indexPolicies": list(index)})
            f.on("logs", "DescribeResourcePolicies", lambda r, p: {"resourcePolicies": []})
        return setup

    record, calls = built("AWS::Logs::LogGroup", "/app", world())
    assert record["RetentionInDays"] == 14 and record["Tags"] == [{"Key": "team", "Value": "core"}]
    assert record["DataProtectionPolicy"] == {} and record["FieldIndexPolicies"] == []
    assert calls == ["logs:DescribeLogGroups", "logs:ListTagsForResource", "logs:DescribeIndexPolicies",
                     "logs:DescribeResourcePolicies"]
    for unknown in ({"kmsKeyId": "arn:aws:kms:us-east-1:123456789012:key/1"}, {"dataProtectionStatus": "ACTIVATED"}):
        with pytest.raises(Unsure):
            built("AWS::Logs::LogGroup", "/app", world(extra=unknown))
    with pytest.raises(Unsure, match="field index"):
        built("AWS::Logs::LogGroup", "/app", world(index=[{"policyDocument": "{}"}]))


def test_a_rule_record_names_the_rule_three_times_and_passes_the_schema_check_with_its_id(built, native_registry):
    arn = "arn:aws:events:us-east-1:123456789012:rule/nightly"

    def world(f):
        f.on("events", "DescribeRule", lambda r, p: {"Name": "nightly", "Arn": arn, "State": "ENABLED", "EventBusName": "default",
                                                     "EventPattern": json.dumps({"source": ["aws.ec2"]}), "CreatedBy": "123456789012"})
        f.on("events", "ListTargetsByRule", lambda r, p: {"Targets": [{"Id": "t1", "Arn": "arn:aws:sqs:us-east-1:123456789012:q"}]})
        f.on("events", "ListTagsForResource", lambda r, p: {"Tags": []})

    record, _ = built("AWS::Events::Rule", arn, world)
    assert record["Name"] == record["RuleName"] == record["Id"] == "nightly" and record["EventPattern"] == {"source": ["aws.ec2"]}
    assert "Id" in READS["AWS::Events::Rule"].beyond
    if native_registry:
        assert "Id is not a property" in Shape(native_registry("AWS::Events::Rule").raw).problem(record)


def test_a_reader_that_breaks_on_an_answer_it_did_not_expect_is_not_the_answer():
    """Not only a failed request: any failure of a reader leaves the record to Cloud Control."""
    def world(f):
        f.on("cloudformation", "DescribeType", lambda r, p: queue_schema())
        f.on("cloudcontrol", "GetResource", lambda r, p: {"ResourceDescription": {
            "Identifier": p["Identifier"], "Properties": json.dumps({"QueueUrl": QUEUE, "VisibilityTimeout": 30})}})

    def broken(ctx, region, identifier):
        return {"QueueUrl": identifier}["no such key"]

    sh, f, _ = make_shell(world, service_apis="all")
    sh.ctx.reads.readers["AWS::SQS::Queue"] = Reader(broken, frozenset({("sqs", "GetQueueAttributes")}))
    assert sh.ctx.reads.get("us-east-1", "AWS::SQS::Queue", QUEUE, check=True)["VisibilityTimeout"] == 30


def test_a_record_costs_a_command_one_request_of_its_budget_whichever_api_answers():
    """A reader takes several requests where Cloud Control takes one. The budget counts the record as
    one either way, so `grep` over a long directory is cut where it is cut without the option."""
    from cloudfs.guard import Budget, GuardError

    def world(f):
        f.on("cloudformation", "DescribeType", lambda r, p: queue_schema())
        f.on("sqs", "GetQueueAttributes", lambda r, p: {"Attributes": {"VisibilityTimeout": "30"}})
        f.on("cloudcontrol", "GetResource", lambda r, p: {"ResourceDescription": {
            "Identifier": p["Identifier"], "Properties": json.dumps({"QueueUrl": QUEUE, "VisibilityTimeout": 30})}})

    def three_requests(ctx, region, identifier):
        for _ in range(3):
            ctx.call("sqs", region, "get_queue_attributes", QueueUrl=identifier, AttributeNames=["All"])
        return {"QueueUrl": identifier, "VisibilityTimeout": 30}

    def unsure_after_two(ctx, region, identifier):
        three_requests(ctx, region, identifier)
        raise Unsure("unsupported resource setting")

    for read, sent in ((three_requests, 4), (unsure_after_two, 5)):
        sh, f, _ = make_shell(world, service_apis="all")
        sh.ctx.reads.readers["AWS::SQS::Queue"] = Reader(read, frozenset({("sqs", "GetQueueAttributes")}))
        f.emulator = object()  # each scenario asks its own registry
        budget = Budget(10)
        sh.guard.set_budget(budget)
        sh.ctx.reads.get("us-east-1", "AWS::SQS::Queue", QUEUE)
        assert len(f.calls) == sent and budget.used == 1
        sh.ctx.call("sqs", "us-east-1", "get_queue_attributes", QueueUrl=QUEUE, AttributeNames=["All"])
        assert budget.used == 2  # a request outside a record counts as before

    sh, f, _ = make_shell(world, service_apis="all")  # and a budget that is used up still stops the first request
    sh.ctx.reads.readers["AWS::SQS::Queue"] = Reader(three_requests, frozenset({("sqs", "GetQueueAttributes")}))
    sh.guard.set_budget(Budget(0))
    with pytest.raises(GuardError):
        sh.ctx.reads.get("us-east-1", "AWS::SQS::Queue", QUEUE)
    assert f.calls == []


def test_the_records_ec2_and_iam_read_inside_their_own_code_are_the_readers_with_the_option():
    """get_volume and get_role ask the read path, then add what Cloud Control's record lacks."""
    from cloudfs.services import ec2, iam

    volume = {"VolumeId": "vol-1", "VolumeType": "gp2", "Size": 8, "Encrypted": False, "State": "in-use",
              "Attachments": [{"InstanceId": "i-1", "Device": "/dev/xvda", "State": "attached"}]}
    trust = {"Version": "2012-10-17", "Statement": []}

    def world(f):
        serve_reader_schemas(f, {
            "AWS::EC2::Volume": ("VolumeId", {"VolumeId": "string", "VolumeType": "string", "Size": "integer",
                                             "Encrypted": "boolean", "AutoEnableIO": "boolean", "Tags": "array"}),
            "AWS::IAM::Role": ("RoleName", {"RoleName": "string", "RoleId": "string", "Path": "string",
                                           "Arn": "string", "MaxSessionDuration": "integer", "AssumeRolePolicyDocument": "object"})})
        f.on("ec2", "DescribeVolumes", lambda r, p: {"Volumes": [volume]})
        f.on("ec2", "DescribeVolumeAttribute", lambda r, p: {"AutoEnableIO": {"Value": False}})
        f.on("iam", "GetRole", lambda r, p: {"Role": {"RoleName": "app", "RoleId": "AROA1", "Path": "/",
                                                      "Arn": "arn:aws:iam::123456789012:role/app",
                                                      "MaxSessionDuration": 3600, "AssumeRolePolicyDocument": trust,
                                                      "RoleLastUsed": {"Region": "us-east-1"}}})
        f.on("iam", "ListRolePolicies", lambda r, p: {"PolicyNames": [], "IsTruncated": False})
        f.on("iam", "ListAttachedRolePolicies", lambda r, p: {"AttachedPolicies": [], "IsTruncated": False})

    sh, f, _ = make_shell(world, catalog=True, service_apis="all")
    got = ec2.get_volume(sh.ctx, "us-east-1", "vol-1")
    assert got["VolumeType"] == "gp2" and got["AutoEnableIO"] is False and got["Tags"] == []
    assert got[ec2.OBSERVED]["Attachments"][0]["InstanceId"] == "i-1"  # the module's own addition, as before
    role = iam.get_role(sh.ctx, "us-east-1", "app")
    assert role["RoleId"] == "AROA1" and role["RoleLastUsed"] == {"Region": "us-east-1"}
    assert "cloudcontrol" not in {s for s, _, _, _ in f.calls}
    assert [p["TypeName"] for s, _, _, p in f.calls if s == "cloudformation"] == ["AWS::EC2::Volume", "AWS::IAM::Role"]
    assert sh.ctx.reads.report.line() is None


def test_public_native_read_switch_selects_the_account_appropriate_mode():
    from typer import BadParameter

    from cloudfs.cli import _read_mode

    assert _read_mode("on", emulator=False) == "all"
    assert _read_mode("on", emulator=True) == "trust"
    for emulator in (False, True):
        assert _read_mode("off", emulator) == "off"
    for invalid in ("invalid", "trust", "all"):
        with pytest.raises(BadParameter, match="on or off"):
            _read_mode(invalid, emulator=False)


# --- EC2 instances (2026-11-27) ------------------------------------------------------------------
def test_each_goes_into_every_item_of_a_list_on_the_way():
    from cloudfs.native import each

    resp = {"Reservations": [{"Instances": [{"InstanceId": "i-1"}, {"InstanceId": "i-2"}]}, {"Instances": []},
                             {"Instances": [{"InstanceId": "i-3"}]}, {}]}
    assert [i["InstanceId"] for i in each(resp, "Reservations[].Instances")] == ["i-1", "i-2", "i-3"]
    assert each({"Volumes": [1, 2]}, "Volumes") == [1, 2] and each({"A": {"B": [3]}}, "A.B") == [3]
    assert each({}, "Reservations[].Instances") == [] and each({"A": None}, "A.B") == []


def instance(**extra) -> dict:
    """A stopped instance as DescribeInstances answers, with synthetic property values."""
    return {
        "InstanceId": "i-1", "ImageId": "ami-1", "InstanceType": "t3.medium", "KeyName": "k", "SubnetId": "subnet-1",
        "VpcId": "vpc-1", "PrivateDnsName": "ip-10-0-0-5.ec2.internal", "PublicDnsName": "", "PrivateIpAddress": "10.0.0.5",
        "EbsOptimized": False, "SourceDestCheck": True, "Architecture": "x86_64", "ClientToken": "", "EnaSupport": True,
        "Hypervisor": "xen", "RootDeviceName": "/dev/xvda", "RootDeviceType": "ebs", "VirtualizationType": "hvm",
        "AmiLaunchIndex": 0, "ProductCodes": [], "LaunchTime": "2026-01-01T00:00:00Z", "StateTransitionReason": "",
        "State": {"Code": 80, "Name": "stopped"}, "Monitoring": {"State": "disabled"},
        "Placement": {"AvailabilityZone": "us-east-1a", "AvailabilityZoneId": "use1-az1", "GroupName": "", "Tenancy": "default"},
        "SecurityGroups": [{"GroupId": "sg-1", "GroupName": "web"}], "Tags": [{"Key": "Name", "Value": "box"}],
        "CpuOptions": {"CoreCount": 1, "ThreadsPerCore": 2}, "HibernationOptions": {"Configured": False},
        "EnclaveOptions": {"Enabled": False}, "SecondaryInterfaces": [],
        "MetadataOptions": {"State": "applied", "HttpTokens": "required", "HttpPutResponseHopLimit": 2,
                            "HttpEndpoint": "enabled", "HttpProtocolIpv6": "disabled", "InstanceMetadataTags": "disabled"},
        "PrivateDnsNameOptions": {"HostnameType": "ip-name", "EnableResourceNameDnsARecord": True,
                                  "EnableResourceNameDnsAAAARecord": False},
        "BlockDeviceMappings": [{"DeviceName": "/dev/xvda", "Ebs": {"VolumeId": "vol-1", "DeleteOnTermination": True,
                                                                  "Status": "attached", "AttachTime": "2026-01-01T00:00:00Z"}}],
        "NetworkInterfaces": [{
            "NetworkInterfaceId": "eni-1", "SubnetId": "subnet-1", "VpcId": "vpc-1", "Description": "", "OwnerId": "123456789012",
            "MacAddress": "02:00:00:00:00:01", "Status": "in-use", "InterfaceType": "interface", "SourceDestCheck": True,
            "PrivateDnsName": "ip-10-0-0-5.ec2.internal", "PrivateIpAddress": "10.0.0.5", "Ipv6Addresses": [],
            "Groups": [{"GroupId": "sg-1", "GroupName": "web"}],
            "Attachment": {"AttachmentId": "eni-attach-1", "DeviceIndex": 0, "DeleteOnTermination": True, "Status": "attached"},
            "PrivateIpAddresses": [{"Primary": True, "PrivateIpAddress": "10.0.0.5", "PrivateDnsName": "ip-10-0-0-5.ec2.internal"}]}],
        **extra}


def instance_world(answer: dict, user_data: bool = False, associations=(), volume: dict | None = None):
    def setup(f):
        f.on("ec2", "DescribeInstances", lambda r, p: {"Reservations": [{"Instances": [answer]}]})
        f.on("ec2", "DescribeVolumes", lambda r, p: {"Volumes": [volume or {
            "VolumeId": "vol-1", "VolumeType": "gp3", "Size": 8, "Iops": 3000, "Throughput": 125, "Encrypted": False,
            "SnapshotId": "snap-1", "State": "in-use", "AvailabilityZone": "us-east-1a", "MultiAttachEnabled": False,
            "Attachments": []}]})
        values = {"userData": ({"Value": "IyEvYmluL3No"} if user_data else {}), "disableApiTermination": {"Value": True},
                  "instanceInitiatedShutdownBehavior": {"Value": "stop"}}
        keys = {"userData": "UserData", "disableApiTermination": "DisableApiTermination",
                "instanceInitiatedShutdownBehavior": "InstanceInitiatedShutdownBehavior"}
        f.on("ec2", "DescribeInstanceAttribute", lambda r, p: {"InstanceId": p["InstanceId"],
                                                                keys[p["Attribute"]]: values[p["Attribute"]]})
        f.on("ec2", "DescribeInstanceCreditSpecifications", lambda r, p: {
            "InstanceCreditSpecifications": [{"InstanceId": "i-1", "CpuCredits": "unlimited"}]})
        f.on("ssm", "ListAssociations", lambda r, p: {"Associations": list(associations)})
    return setup


def test_an_instance_record_is_the_description_with_what_cloud_control_adds_in_its_order(built, native_registry):
    record, calls = built("AWS::EC2::Instance", "i-1", instance_world(instance()))
    assert calls == ["ec2:DescribeInstances", "ec2:DescribeInstanceAttribute", "ssm:ListAssociations", "ec2:DescribeVolumes",
                     "ec2:DescribeInstanceAttribute", "ec2:DescribeInstanceAttribute",
                     "ec2:DescribeInstanceCreditSpecifications"]
    assert record["State"] == {"Code": "80", "Name": "stopped"} and record["Monitoring"] is False
    assert record["PlacementGroupName"] == "" and record["PrivateIp"] == "10.0.0.5" and "PublicIp" not in record
    assert record["SecurityGroups"] == ["web"] and record["SecurityGroupIds"] == ["sg-1"]
    assert record["BlockDeviceMappings"] == [{"Ebs": {"SnapshotId": "snap-1", "VolumeType": "gp3", "Encrypted": False,
                                                      "Iops": 3000, "VolumeSize": 8, "DeleteOnTermination": True},
                                              "DeviceName": "/dev/xvda"}]  # no Throughput, as in Cloud Control's
    assert record["Volumes"] == [{"VolumeId": "vol-1", "Device": "/dev/xvda"}]
    eni = record["NetworkInterfaces"][0]
    assert eni["DeviceIndex"] == "0" and eni["AssociatePublicIpAddress"] is False and eni["GroupSet"] == ["sg-1"]
    assert record["DisableApiTermination"] is True and record["CreditSpecification"] == {"CPUCredits": "unlimited"}
    if native_registry:
        assert list(record).index("Monitoring") < list(record).index("Tags")
        assert list(eni).index("AssociateCarrierIpAddress") < list(eni).index("PrivateIpAddress")
    running = instance(State={"Code": 16, "Name": "running"}, PublicIpAddress="3.3.3.3", NetworkInterfaces=[{
        **instance()["NetworkInterfaces"][0],
        "Association": {"IpOwnerId": "amazon", "PublicIp": "3.3.3.3", "PublicDnsName": "ec2-3-3-3-3.compute-1.amazonaws.com"}}])
    record, _ = built("AWS::EC2::Instance", "i-1", instance_world(running))
    assert record["PublicIp"] == "3.3.3.3" and record["NetworkInterfaces"][0]["AssociatePublicIpAddress"] is True


@pytest.mark.parametrize("why,world", [
    ("an IAM instance profile", instance_world(instance(IamInstanceProfile={"Arn": "arn:aws:iam::1:instance-profile/p"}))),
    ("user data", instance_world(instance(), user_data=True)),
    ("an SSM association", instance_world(instance(), associations=[{"Name": "AWS-RunPatchBaseline"}])),
    ("two volumes", instance_world(instance(BlockDeviceMappings=instance()["BlockDeviceMappings"] * 2))),
    ("an encrypted volume", instance_world(instance(), volume={
        "VolumeId": "vol-1", "VolumeType": "gp3", "Size": 8, "Encrypted": True, "SnapshotId": "snap-1"})),
    ("an Elastic IP", instance_world(instance(NetworkInterfaces=[{**instance()["NetworkInterfaces"][0], "Association": {
        "IpOwnerId": "123456789012", "PublicIp": "3.3.3.3", "PublicDnsName": ""}}]))),
    ("a terminated instance", instance_world(instance(State={"Code": 48, "Name": "terminated"}))),
])
def test_unsupported_instance_settings_fall_back_to_cloud_control(why, world, built):
    with pytest.raises(Unsure):
        built("AWS::EC2::Instance", "i-1", world)


def test_the_instances_listing_is_every_instance_of_every_reservation_with_what_its_entry_shows():
    def world(f):
        f.on("ec2", "DescribeInstances", lambda r, p: {"Reservations": [
            {"Instances": [instance()]},
            {"Instances": [instance(InstanceId="i-2", Tags=None, State={"Code": 16, "Name": "running"},
                                    Placement={"AvailabilityZone": "us-east-1b"})]}]})

    sh, f, _ = make_shell(world, service_apis="all")
    rdef = sh.ctx.services_by_name["ec2"].category("instances")
    page = resource_page(sh.ctx, rdef, "us-east-1", None)
    assert [(e.identifier, e.note) for e in page.entries] == [("i-1", "stopped; t3.medium; box"), ("i-2", "running; t3.medium")]
    assert page.entries[1].summary["AvailabilityZone"] == "us-east-1b" and page.next_token is None
    calls = [f"{s}:{op}" for s, _, op, _ in f.calls]
    assert calls.count("ec2:DescribeInstances") == 1 and not any(c.startswith("cloudcontrol:") for c in calls)


# --- the readers of 2026-11-27, and what the older ones learned from resources made to compare ----
A = "arn:aws"


def gone(code: str, op: str):
    """A read that fails as its service says "there is none"."""
    def answer(r, p):
        raise client_error(code, "none", op, 404)
    return answer


def test_file_system_reader_handles_backup_and_defers_resource_policies(built):
    fs = {"FileSystemId": "fs-1", "FileSystemArn": f"{A}:elasticfilesystem:us-east-1:1:file-system/fs-1", "OwnerId": "1",
          "CreationToken": "t", "LifeCycleState": "available", "NumberOfMountTargets": 0, "SizeInBytes": {"Value": 6144},
          "PerformanceMode": "generalPurpose", "Encrypted": True, "KmsKeyId": f"{A}:kms:us-east-1:1:key/k",
          "ThroughputMode": "bursting", "Name": "data", "Tags": [{"Key": "Name", "Value": "data"}],
          "FileSystemProtection": {"ReplicationOverwriteProtection": "ENABLED"}}

    def world(backup, policy=None):
        def setup(f):
            f.on("efs", "DescribeFileSystems", lambda r, p: {"FileSystems": [fs]})
            f.on("efs", "DescribeLifecycleConfiguration", lambda r, p: {"LifecyclePolicies": [{"TransitionToIA": "AFTER_30_DAYS"}]})
            f.on("efs", "DescribeBackupPolicy", backup)
            f.on("efs", "DescribeFileSystemPolicy", policy or gone("PolicyNotFound", "DescribeFileSystemPolicy"))
            f.on("efs", "DescribeReplicationConfigurations", gone("ReplicationNotFound", "DescribeReplicationConfigurations"))
        return setup

    record, calls = built("AWS::EFS::FileSystem", "fs-1", world(lambda r, p: {"BackupPolicy": {"Status": "ENABLED"}}))
    assert record == {
        "FileSystemId": "fs-1", "Arn": fs["FileSystemArn"], "Encrypted": True, "KmsKeyId": fs["KmsKeyId"],
        "PerformanceMode": "generalPurpose", "ThroughputMode": "bursting",
        "FileSystemProtection": {"ReplicationOverwriteProtection": "ENABLED"},
        "FileSystemTags": [{"Key": "Name", "Value": "data"}], "LifecyclePolicies": [{"TransitionToIA": "AFTER_30_DAYS"}],
        "BackupPolicy": {"Status": "ENABLED"}}
    assert len(calls) == 5
    record, _ = built("AWS::EFS::FileSystem", "fs-1", world(gone("PolicyNotFound", "DescribeBackupPolicy")))
    assert record["BackupPolicy"] == {"Status": "DISABLED"}  # no backup policy is backups off
    with pytest.raises(Unsure, match="a file system with a policy"):
        built("AWS::EFS::FileSystem", "fs-1", world(gone("PolicyNotFound", "DescribeBackupPolicy"), lambda r, p: {"Policy": "{}"}))


def test_a_vault_record_has_its_tags_in_a_hash_maps_order(built):
    vault = {"BackupVaultName": "v", "BackupVaultArn": f"{A}:backup:us-east-1:1:backup-vault:v", "VaultType": "BACKUP_VAULT",
             "EncryptionKeyArn": f"{A}:kms:us-east-1:1:key/k", "CreatorRequestId": "c", "NumberOfRecoveryPoints": 0,
             "Locked": False}

    def world(policy=None):
        def setup(f):
            f.on("backup", "DescribeBackupVault", lambda r, p: dict(vault))
            f.on("backup", "ListTags", lambda r, p: {"Tags": {"Name": "v", "purpose": "check"}})
            f.on("backup", "GetBackupVaultAccessPolicy", policy or gone("ResourceNotFoundException", "GetBackupVaultAccessPolicy"))
            f.on("backup", "GetBackupVaultNotifications", gone("ResourceNotFoundException", "GetBackupVaultNotifications"))
        return setup

    record, _ = built("AWS::Backup::BackupVault", "v", world())
    assert json.dumps(record["BackupVaultTags"]) == '{"purpose": "check", "Name": "v"}'  # as Cloud Control gave them
    assert {k: v for k, v in record.items() if k != "BackupVaultTags"} == {
        "BackupVaultName": "v", "BackupVaultArn": vault["BackupVaultArn"], "EncryptionKeyArn": vault["EncryptionKeyArn"]}
    with pytest.raises(Unsure, match="an access policy"):
        built("AWS::Backup::BackupVault", "v", world(lambda r, p: {"Policy": "{}"}))


def test_a_repository_record_has_its_lifecycle_policy_as_text_and_stops_at_a_repository_policy(built):
    repo = {"repositoryArn": f"{A}:ecr:us-east-1:1:repository/app", "registryId": "1", "repositoryName": "app",
            "repositoryUri": "1.dkr.ecr.us-east-1.amazonaws.com/app", "imageTagMutability": "IMMUTABLE",
            "imageScanningConfiguration": {"scanOnPush": True}, "encryptionConfiguration": {"encryptionType": "AES256"}}

    def world(lifecycle, policy=None, **more):
        def setup(f):
            f.on("ecr", "DescribeRepositories", lambda r, p: {"repositories": [{**repo, **more}]})
            f.on("ecr", "GetLifecyclePolicy", lifecycle)
            f.on("ecr", "GetRepositoryPolicy", policy or gone("RepositoryPolicyNotFoundException", "GetRepositoryPolicy"))
            f.on("ecr", "ListTagsForResource", lambda r, p: {"tags": []})
        return setup

    none = gone("LifecyclePolicyNotFoundException", "GetLifecyclePolicy")
    record, _ = built("AWS::ECR::Repository", "app", world(lambda r, p: {
        "registryId": "1", "repositoryName": "app", "lifecyclePolicyText": '{"rules":[]}'}))
    assert record == {
        "RepositoryName": "app", "RepositoryUri": repo["repositoryUri"], "Arn": repo["repositoryArn"],
        "ImageTagMutability": "IMMUTABLE", "ImageScanningConfiguration": {"ScanOnPush": True},
        "EncryptionConfiguration": {"EncryptionType": "AES256"},
        "LifecyclePolicy": {"LifecyclePolicyText": '{"rules":[]}', "RegistryId": "1"}, "Tags": []}
    assert "LifecyclePolicy" not in built("AWS::ECR::Repository", "app", world(none))[0]
    with pytest.raises(Unsure, match="a repository with a policy"):
        built("AWS::ECR::Repository", "app", world(none, lambda r, p: {"policyText": "{}"}))
    with pytest.raises(Unsure, match="kmsKey"):
        built("AWS::ECR::Repository", "app", world(none, encryptionConfiguration={"encryptionType": "KMS", "kmsKey": "k"}))


def test_a_secret_record_describes_the_secret_and_never_reads_its_value(built):
    arn = f"{A}:secretsmanager:us-east-1:1:secret:db-AbCdEf"
    described = {"ARN": arn, "Name": "db", "VersionIdsToStages": {"v": ["AWSCURRENT"]}}

    def world(**more):
        return lambda f: f.on("secretsmanager", "DescribeSecret", lambda r, p: {**described, **more})

    record, calls = built("AWS::SecretsManager::Secret", arn, world())
    assert record == {"Name": "db", "Id": arn, "ReplicaRegions": [], "Tags": []} and calls == ["secretsmanager:DescribeSecret"]
    record, _ = built("AWS::SecretsManager::Secret", arn, world(Description="d", Tags=[{"Key": "k", "Value": "v"}]))
    assert record["Description"] == "d" and record["Tags"] == [{"Key": "k", "Value": "v"}]
    with pytest.raises(Unsure, match="RotationEnabled"):
        built("AWS::SecretsManager::Secret", arn, world(RotationEnabled=True))
    assert ("secretsmanager", "GetSecretValue") not in READS["AWS::SecretsManager::Secret"].operations


def test_an_elastic_ip_is_named_by_its_address_and_allocation_and_one_in_use_is_left_to_cloud_control(built):
    address = {"AllocationId": "eipalloc-1", "Domain": "vpc", "PublicIpv4Pool": "amazon", "NetworkBorderGroup": "us-east-1",
               "PublicIp": "198.51.100.7"}

    def world(**more):
        return lambda f: f.on("ec2", "DescribeAddresses", lambda r, p: {"Addresses": [{**address, **more}]})

    record, _ = built("AWS::EC2::EIP", "198.51.100.7|eipalloc-1", world())
    assert record == {**address, "Tags": []}
    with pytest.raises(Unsure, match="AssociationId"):
        built("AWS::EC2::EIP", "198.51.100.7|eipalloc-1", world(AssociationId="eipassoc-1", InstanceId="i-1"))
    sh, f, _ = make_shell(world(), catalog=True, service_apis="all")
    page = CategoryNode("/us-east-1/ec2/elastic-ips", "us-east-1", sh.ctx.services_by_name["ec2"].category("elastic-ips")
                        ).scan(sh.ctx, None)
    assert [e.identifier for e in page.entries] == ["198.51.100.7|eipalloc-1"]
    assert "cloudcontrol" not in {s for s, _, _, _ in f.calls}


def test_a_hosted_zone_record_is_only_for_a_session_that_trusts_the_services(built):
    """Cloud Control's record of a zone holds what GetHostedZone does not return: on an account
    the reader will not vouch for any zone."""
    from cloudfs.native import trusting

    def world(f):
        f.on("route53", "GetHostedZone", lambda r, p: {
            "HostedZone": {"Id": "/hostedzone/Z1", "Name": "example.com.", "Config": {"Comment": "mine", "PrivateZone": False}},
            "DelegationSet": {"NameServers": ["ns-1.example.net"]}})
        f.on("route53", "ListTagsForResource", lambda r, p: {"ResourceTagSet": {"Tags": []}})

    with pytest.raises(Unsure, match="features"):
        built("AWS::Route53::HostedZone", "Z1", world)
    with trusting():
        record, _ = built("AWS::Route53::HostedZone", "Z1", world)
    assert record == {"Id": "Z1", "Name": "example.com.", "HostedZoneConfig": {"Comment": "mine"},
                      "NameServers": ["ns-1.example.net"], "HostedZoneTags": []}


def test_what_cloud_control_gave_for_the_resources_made_to_compare(built):
    """A volume with tags and no snapshot, a snapshot with tags, a rule with a
    schedule and no target, a user and a group with no managed policy, an instance profile with
    no role, a subnet group with tags, a queue with no tags."""
    tagged = [{"Key": "Name", "Value": "check"}]

    def ec2(f):
        f.on("ec2", "DescribeVolumes", lambda r, p: {"Volumes": [{
            "VolumeId": "vol-1", "VolumeType": "gp3", "Size": 1, "Iops": 3000, "Throughput": 125, "Encrypted": False,
            "MultiAttachEnabled": False, "AvailabilityZone": "us-east-1a", "AvailabilityZoneId": "use1-az1",
            "SnapshotId": "", "State": "available", "Attachments": [], "Tags": tagged, "FastRestored": False}]})
        f.on("ec2", "DescribeVolumeAttribute", lambda r, p: {"AutoEnableIO": {"Value": False}})
        f.on("ec2", "DescribeSnapshots", lambda r, p: {"Snapshots": [{
            "SnapshotId": "snap-1", "VolumeId": "vol-1", "VolumeSize": 1, "State": "completed", "Progress": "100%",
            "Encrypted": False, "OwnerId": "1", "StorageTier": "standard", "Tags": tagged}]})

    volume, _ = built("AWS::EC2::Volume", "vol-1", ec2)
    assert volume["Tags"] == tagged and "SnapshotId" not in volume and "FastRestored" not in volume
    assert built("AWS::EC2::Snapshot", f"{A}:ec2:us-east-1:1:snapshot/snap-1", ec2)[0]["Tags"] == tagged

    def events(f):
        f.on("events", "DescribeRule", lambda r, p: {
            "Name": "nightly", "Arn": f"{A}:events:us-east-1:1:rule/nightly", "ScheduleExpression": "rate(12 hours)",
            "State": "DISABLED", "EventBusName": "default", "CreatedBy": "1"})
        f.on("events", "ListTargetsByRule", lambda r, p: {"Targets": []})
        f.on("events", "ListTagsForResource", lambda r, p: {"Tags": []})

    rule, _ = built("AWS::Events::Rule", f"{A}:events:us-east-1:1:rule/nightly", events)
    assert rule["ScheduleExpression"] == "rate(12 hours)" and rule["Targets"] == [] and rule["Tags"] == []

    def iam(f):
        f.on("iam", "GetUser", lambda r, p: {"User": {"UserName": "u", "Path": "/", "Arn": f"{A}:iam::1:user/u", "UserId": "A"}})
        f.on("iam", "GetGroup", lambda r, p: {"Group": {"GroupName": "g", "Path": "/", "Arn": f"{A}:iam::1:group/g", "GroupId": "G"}})
        f.on("iam", "GetInstanceProfile", lambda r, p: {"InstanceProfile": {
            "InstanceProfileName": "p", "Path": "/", "Arn": f"{A}:iam::1:instance-profile/p", "InstanceProfileId": "I",
            "Roles": [], "Tags": []}})
        for op, key in (("ListUserPolicies", "PolicyNames"), ("ListGroupsForUser", "Groups"), ("ListGroupPolicies", "PolicyNames"),
                        ("ListAttachedUserPolicies", "AttachedPolicies"), ("ListAttachedGroupPolicies", "AttachedPolicies")):
            f.on("iam", op, lambda r, p, key=key: {key: [], "IsTruncated": False})
        f.on("iam", "GetLoginProfile", gone("NoSuchEntity", "GetLoginProfile"))

    assert built("AWS::IAM::User", "u", iam)[0] == {"UserName": "u", "Path": "/", "Arn": f"{A}:iam::1:user/u"}
    assert built("AWS::IAM::Group", "g", iam)[0] == {"GroupName": "g", "Path": "/", "Arn": f"{A}:iam::1:group/g"}
    assert built("AWS::IAM::InstanceProfile", "p", iam)[0]["Roles"] == []

    def rds(f):
        f.on("rds", "DescribeDBSubnetGroups", lambda r, p: {"DBSubnetGroups": [{
            "DBSubnetGroupName": "g", "DBSubnetGroupDescription": "d", "DBSubnetGroupArn": f"{A}:rds:us-east-1:1:subgrp:g",
            "Subnets": [{"SubnetIdentifier": "subnet-1"}]}]})
        f.on("rds", "ListTagsForResource", lambda r, p: {"TagList": tagged})

    assert built("AWS::RDS::DBSubnetGroup", "g", rds)[0]["Tags"] == tagged

    def sqs(f):
        f.on("sqs", "GetQueueAttributes", lambda r, p: {"Attributes": {"QueueArn": f"{A}:sqs:us-east-1:1:q", "DelaySeconds": "0"}})
        f.on("sqs", "ListQueueTags", lambda r, p: {})

    assert "Tags" not in built("AWS::SQS::Queue", "https://sqs.us-east-1.amazonaws.com/1/q", sqs)[0]


def test_a_schema_that_declares_no_handlers_does_not_refuse_the_read():
    """The AWS Emulator's registry serves schemas without handlers for types its Cloud Control
    reads. Only a schema that declares handlers, and not this one, says the type has none."""
    from cloudfs.model import Unavailable

    def world(handlers):
        def setup(f):
            f.on("cloudformation", "DescribeType", lambda r, p: cc_schema("AlarmName", handlers))
        return setup

    sh, _, _ = make_shell(world(()))
    sh.ctx.cc.ensure("us-east-1", "AWS::CloudWatch::Alarm", "read")
    sh, _, _ = make_shell(world(("create", "list")))
    with pytest.raises(Unavailable, match="has no read handler"):
        sh.ctx.cc.ensure("us-east-1", "AWS::CloudWatch::Alarm", "read")
