"""rel: known relationships, found in the cached metadata when it runs (offline).

ID matching and type matching over the records the index
holds, every link under the resource, and what its used-by/ has listed.
Nothing is stored; the one request is reading the resource named.
"""

from __future__ import annotations

import json
import time

import pytest

from cloudfs import relations, render
from cloudfs.views import RelRow, RelView
from fakes import ACCOUNT, FakeCloudControl, make_shell
from test_ec2 import NetWorld, World, ops_since, shell as ec2_shell
from test_rbin import RULE, world as rbin_world

NOTE = "(known relationships only)"
VPC = "vpc-0a1b2c3d4e5f67890"
FLOW = "fl-0123456789abcdef0"
VOL = "vol-0123456789abcdef0"
TABLE_ARN = f"arn:aws:dynamodb:us-east-1:{ACCOUNT}:table/orders"


def rows(sh, path="", flags=""):
    """`rel PATH` as (from, to, source) triples, in the order printed."""
    res = sh.run(f"rel --json {flags} {path}".strip())
    assert res.ok, res.error
    return [(r["from"], r["to"], r["source"]) for r in res.output["relationships"]]


def pairs(sh, path=""):
    return {(a, b) for a, b, _ in rows(sh, path)}


def links_under(sh, path):
    """The targets of every link `ls` shows under a resource: its links, and
    the entries of its link collections (not the ones looked up on request)."""
    out = set()
    view = sh.run(f"ls --json {path}").output
    for e in view["entries"]:
        if e["kind"] == "link" and e["target"].startswith("/"):
            out.add(e["target"])
        elif e["kind"] == "dir" and not (e.get("summary") or {}).get("lazy"):
            sub = sh.run(f"ls --json {path}/{e['name']}").output
            out |= {x["target"] for x in sub["entries"] if x["kind"] == "link" and x["target"].startswith("/")}
    return out


# --- the shape of an id ---------------------------------------------------------------
@pytest.mark.parametrize("value", [
    "vol-0123456789abcdef0", "i-1a2b3c4d", "subnet-0a1b2c3d4e5f67890", "tgw-attach-0123456789abcdef0",
    "1234abcd-12ab-34cd-56ef-1234567890ab", f"arn:aws:sqs:us-east-1:{ACCOUNT}:orders",
])
def test_an_arn_a_generated_id_and_a_uuid_have_the_shape_of_an_id(value):
    assert relations.is_id(value)


@pytest.mark.parametrize("value", ["default", "orders", "sina-sleek", "test-launch-template-small", "10.0.0.0/16",
                                   "us-east-1", ACCOUNT, "", None, 7])
def test_a_plain_name_is_not_an_id(value):
    assert not relations.is_id(value)


# --- links: every one is a row ---------------------------------------------------------
def test_an_instance_shows_what_it_refers_to_and_what_refers_to_it():
    sh, f = ec2_shell(World())
    inst, root = "/us-east-1/ec2/instances/i-0aaa", "/us-east-1/ec2/volumes/vol-0root"
    res = sh.run("rel instances/i-0aaa")
    assert res.ok, res.error
    assert res.text.splitlines() == [
        f"{'FROM'.ljust(34)}{'REFERENCE TO'.ljust(41)}SOURCE",
        f"{inst}   /us-east-1/ec2/security-groups/sg-0web   {inst}/metadata.json",
        f"{inst}   /us-east-1/ec2/volumes/vol-0data         {inst}/metadata.json",
        f"{inst}   /us-east-1/ec2/volumes/vol-0root         {inst}/metadata.json",
        NOTE]
    before = rows(sh, "instances/i-0aaa")
    assert sh.run("cat volumes/vol-0root/metadata.json").ok  # now the volume's side is known too
    # The volume names the instance back (its attachment), but that is the same relationship:
    # one row, the one written in a metadata.json, whichever end is asked.
    assert rows(sh, "instances/i-0aaa") == before
    assert rows(sh, "volumes/vol-0root") == [(inst, root, f"{inst}/metadata.json")]


def test_rel_reads_the_resource_it_names_and_nothing_else():
    sh, f = ec2_shell(World())
    n = len(f.calls)
    assert sh.run("rel volumes/vol-0data").ok
    assert ops_since(f, n) == ["DescribeType", "GetResource", "DescribeVolumes"]  # what `ls` of it reads
    n = len(f.calls)
    assert sh.run("rel volumes/vol-0data").ok and sh.run("rel /us-east-1/ec2/volumes").ok
    assert ops_since(f, n) == []  # cached; and a type directory is never read
    res = sh.run("rel instances/i-nope")
    assert not res.ok and res.error == "/us-east-1/ec2/instances/i-nope: No such file or directory"


def test_every_link_ls_shows_under_a_resource_is_a_relationship():
    """As the resource's own row, or as the other end's when that end's
    metadata names it (the two are one row then)."""
    net = NetWorld()
    sh, f = ec2_shell(net, budget=400)
    checked = 0
    for category in ("vpcs", "subnets", "route-tables", "internet-gateways", "nat-gateways", "network-acls",
                     "network-interfaces", "vpc-endpoints", "peering-connections"):
        listing = sh.run(f"ls --json /us-east-1/ec2/{category}").output
        for e in listing["entries"]:
            path = f"/us-east-1/ec2/{category}/{e['name']}"
            links = links_under(sh, path)
            found = {to if frm == path else frm for frm, to in pairs(sh, path)}
            assert links <= found, (path, links - found)
            checked += len(links)
    assert checked > 30  # the VPCs alone link eleven things each


def test_a_path_under_a_resource_asks_about_the_resource_and_a_link_is_followed():
    sh, f = ec2_shell(World())
    about_instance = rows(sh, "instances/i-0aaa")
    assert rows(sh, "instances/i-0aaa/metadata.json") == about_instance
    assert rows(sh, "instances/i-0aaa/volumes") == about_instance
    sh.run("cd instances/i-0aaa")
    assert rows(sh) == about_instance  # no PATH: where you are
    via_link = rows(sh, "/us-east-1/ec2/instances/i-0aaa/volumes/vol-0root")
    assert via_link and via_link == rows(sh, "/us-east-1/ec2/volumes/vol-0root")


def test_only_a_resource_or_a_type_directory_has_relationships():
    sh, f = ec2_shell(World())
    for path in ("/", "/us-east-1", "/us-east-1/ec2"):
        res = sh.run(f"rel {path}")
        assert not res.ok and res.error == f"{path}: not a resource or a resource type directory"
    assert "usage: rel" in sh.run("rel a b").error


def test_the_source_of_every_row_shows_the_reference():
    """`cat SOURCE` holds the id that matched, or SOURCE is a link to the
    resource. (A VPC's row for its instance once named the VPC's
    metadata.json, which does not print what was observed in the VPC.)"""
    sh, f = ec2_shell(NetWorld(), budget=400)
    vpc = "/us-east-1/ec2/vpcs/vpc-prod"
    out = sh.run(f"rel --json {vpc}").output["relationships"]
    assert (vpc, "/us-east-1/ec2/instances/i-0aaa", f"{vpc}/instances/i-0aaa") in {
        (r["from"], r["to"], r["source"]) for r in out}
    assert "i-0aaa" not in sh.run(f"cat {vpc}/metadata.json").text
    in_metadata = as_link = 0
    for r in out:
        if r["source"].endswith("/metadata.json"):  # FROM's file: it holds the id that matched, or the target's name
            assert r["source"] == f"{r['from']}/metadata.json", r
            assert (r["matched"] or r["to"].rsplit("/", 1)[-1]) in sh.run(f"cat {r['source']}").text, r
            in_metadata += 1
        else:  # a link to it
            assert sh.run(f"readlink {r['source']}").text == r["to"], r
            as_link += 1
    assert in_metadata > 3 and as_link > 5


# --- used-by: what it has listed ------------------------------------------------------
def test_used_by_entries_are_rows_once_it_was_listed_and_rel_never_runs_the_lookup():
    sh, f = ec2_shell(NetWorld())
    group = "/us-east-1/ec2/security-groups/sg-prod"
    n = len(f.calls)
    before = pairs(sh, group)
    assert "DescribeNetworkInterfaces" not in ops_since(f, n)  # the lookup is used-by's own
    assert not any(to == group for _, to in before)
    listed = sh.run(f"ls --json {group}/used-by").output
    targets = {e["target"] for e in listed["entries"]}
    assert len(targets) == 4
    n = len(f.calls)
    after = rows(sh, group)
    assert ops_since(f, n) == []
    assert {(t, group, f"{group}/used-by") for t in targets} <= set(after)


# --- id matching -------------------------------------------------------------------------
def catalog_world(f):
    """Types that are metadata.json only, naming each other by id and by ARN."""
    cloud = FakeCloudControl(f, {
        ("us-east-1", "AWS::EC2::FlowLog", FLOW): {
            "Id": FLOW, "ResourceId": VPC, "ResourceType": "VPC", "LogGroupName": "default",
            "DeliverLogsPermissionArn": f"arn:aws:iam::{ACCOUNT}:role/flow-logs"},
        ("us-east-1", "AWS::DynamoDB::Table", "orders"): {"TableName": "orders", "Arn": TABLE_ARN},
        ("us-east-1", "AWS::Events::Rule", "nightly"): {
            "Name": "nightly", "Arn": f"arn:aws:events:us-east-1:{ACCOUNT}:rule/nightly", "EventBusName": "default",
            "Targets": [{"Id": "t1", "Arn": TABLE_ARN}]},
        ("us-east-1", "AWS::Events::Rule", "audit"): {
            "Name": "audit", "Arn": f"arn:aws:events:us-east-1:{ACCOUNT}:rule/audit",
            "Scope": {"ComplianceResourceTypes": ["AWS::DynamoDB::Table"]}},
        ("us-east-1", "AWS::Events::Rule", "tagging"): {
            "Name": "tagging", "Arn": f"arn:aws:events:us-east-1:{ACCOUNT}:rule/tagging",
            "EnforcedFor": ["dynamodb:table"]},
        ("us-west-2", "AWS::Events::Rule", "elsewhere"): {
            "Name": "elsewhere", "Scope": {"ComplianceResourceTypes": ["AWS::DynamoDB::Table"]}},
        ("us-east-1", "AWS::Events::EventBus", "default"): {
            "Name": "default", "Arn": f"arn:aws:events:us-east-1:{ACCOUNT}:event-bus/default"},
    })
    f.on("ec2", "DescribeVpcs", lambda r, p: {"Vpcs": [{"VpcId": VPC, "CidrBlock": "10.0.0.0/16",
                                                         "State": "available"}] if r == "us-east-1" else []})
    for op, key in (("DescribeSubnets", "Subnets"), ("DescribeRouteTables", "RouteTables"),
                    ("DescribeSecurityGroups", "SecurityGroups"), ("DescribeInstances", "Reservations"),
                    ("DescribeVpcPeeringConnections", "VpcPeeringConnections"), ("DescribeVolumes", "Volumes")):
        f.on("ec2", op, lambda r, p, key=key: {key: []})
    return cloud


def catalog_shell(setup=catalog_world, **kw):
    sh, f, _ = make_shell(setup, start="/us-east-1", budget=400, catalog=True, **kw)
    sh.startup()
    return sh, f


def test_an_id_in_the_metadata_is_matched_to_a_resource_the_index_knows():
    sh, f = catalog_shell()
    flow, vpc = f"/us-east-1/ec2/flow-logs/{FLOW}", f"/us-east-1/ec2/vpcs/{VPC}"
    assert rows(sh, flow) == []  # the VPC it names has not been seen: no row
    assert sh.run("ls /us-east-1/ec2/vpcs").ok  # listed, not read: enough to know the id
    assert rows(sh, flow) == [(flow, vpc, f"{flow}/metadata.json")]
    assert (flow, vpc) in pairs(sh, vpc)  # and from the other end


def test_an_arn_is_matched_once_the_resource_with_that_arn_was_read():
    sh, f = catalog_shell()
    rule, table = "/us-east-1/events/rules/nightly", "/us-east-1/dynamodb/tables/orders"
    assert rows(sh, rule) == []
    assert (rule, table, f"{rule}/metadata.json") in rows(sh, table)  # reading the table told its ARN
    assert rows(sh, rule) == [(rule, table, f"{rule}/metadata.json")]
    matched = sh.run(f"rel --json {rule}").output["relationships"][0]
    assert (matched["via"], matched["matched"]) == ("id", TABLE_ARN)


def test_a_name_is_not_matched():
    """Both the flow log and the rule hold the value `default`, and an event
    bus is called `default`: that is not a reference to it."""
    sh, f = catalog_shell()
    for path in (f"ec2/flow-logs/{FLOW}", "events/rules/nightly"):
        assert sh.run(f"cat {path}/metadata.json").ok
    res = sh.run("rel events/event-buses/default")
    assert res.ok and res.text == f"no known relationships\n{NOTE}"


def test_matching_finds_what_the_metadata_prints_and_links_add_what_was_observed():
    """With ids of the real shape, matching finds every reference the
    instance's metadata.json holds, without the link definitions. A volume's
    attachment is not in its metadata.json (EC2 reported it beside the
    property model), so the volume's own row is its link, until the instance
    is read and the two become one row."""
    ids = {"i-0aaa": "i-0aaa1111bbbb2222c", "vol-0root": "vol-0aaa1111bbbb2222c",
           "vol-0data": "vol-0ddd1111bbbb2222c", "vol-0loose": "vol-0eee1111bbbb2222c",
           "sg-0web": "sg-0aaa1111bbbb2222c"}
    world = World()
    for name in ("instances", "volumes", "attachments", "groups"):
        text = json.dumps(getattr(world, name))
        for old, new in ids.items():
            text = text.replace(old, new)
        value = json.loads(text)
        setattr(world, name, {k: tuple(v) for k, v in value.items()} if name == "attachments" else value)
    sh, f = ec2_shell(world)
    inst = f"/us-east-1/ec2/instances/{ids['i-0aaa']}"
    root, data = (f"/us-east-1/ec2/volumes/{ids[v]}" for v in ("vol-0root", "vol-0data"))
    assert rows(sh, root) == [(root, inst, f"{root}/attachments/{ids['i-0aaa']}")]  # only the volume was read
    for path in (inst, data):
        assert sh.run(f"cat {path}/metadata.json").ok
    assert sh.run("ls /us-east-1/ec2/security-groups").ok
    found = rows(sh, inst)
    assert found == [
        (inst, f"/us-east-1/ec2/security-groups/{ids['sg-0web']}", f"{inst}/metadata.json"),
        (inst, root, f"{inst}/metadata.json"),
        (inst, data, f"{inst}/metadata.json")]
    assert rows(sh, root) == [(inst, root, f"{inst}/metadata.json")]  # one row now: the one in a metadata.json
    sh.vfs.relations.links = lambda rec, rdef: []
    assert rows(sh, inst) == found


# --- two resources that name each other are one relationship ------------------------------
def test_two_metadata_files_that_name_each_other_keep_both_rows():
    a, b = (f"arn:aws:events:us-east-1:{ACCOUNT}:rule/{n}" for n in ("a", "b"))

    def setup(f):
        FakeCloudControl(f, {("us-east-1", "AWS::Events::Rule", "a"): {"Name": "a", "Arn": a, "Targets": [{"Arn": b}]},
                             ("us-east-1", "AWS::Events::Rule", "b"): {"Name": "b", "Arn": b, "Targets": [{"Arn": a}]}})

    sh, f = catalog_shell(setup)
    pa, pb = "/us-east-1/events/rules/a", "/us-east-1/events/rules/b"
    assert sh.run(f"cat {pb}/metadata.json").ok
    assert rows(sh, pa) == [(pa, pb, f"{pa}/metadata.json"), (pb, pa, f"{pb}/metadata.json")]


def test_merge_keeps_the_row_written_in_a_metadata_file():
    sh, f = ec2_shell(World())
    rel = sh.vfs.relations
    vol, inst = "/us-east-1/ec2/volumes/vol-1", "/us-east-1/ec2/instances/i-1"

    def table(vol_source, inst_source):
        return {(vol, inst): RelRow(vol, inst, vol_source, "link", None, 0.0),
                (inst, vol): RelRow(inst, vol, inst_source, "link", None, 0.0)}

    one = table(f"{vol}/attachments/i-1", f"{inst}/metadata.json")
    rel.merge(one, vol)
    assert list(one) == [(inst, vol)]  # whichever end is asked
    both = table(f"{vol}/metadata.json", f"{inst}/metadata.json")
    rel.merge(both, vol)
    assert len(both) == 2
    neither = table(f"{vol}/attachments/i-1", f"{inst}/volumes/vol-1")  # two links: the row of the one asked about
    rel.merge(neither, vol)
    assert list(neither) == [(vol, inst)]
    alone = {(vol, inst): RelRow(vol, inst, f"{vol}/attachments/i-1", "link", None, 0.0)}
    rel.merge(alone, vol)
    assert len(alone) == 1  # nothing names it back: it stays


# --- type matching ----------------------------------------------------------------------
def test_a_record_that_names_a_type_is_one_row_to_the_type_directory():
    sh, f = catalog_shell()
    for name in ("audit", "tagging", "elsewhere"):
        region = "us-west-2" if name == "elsewhere" else "us-east-1"
        assert sh.run(f"cat /{region}/events/rules/{name}/metadata.json").ok
    tables = "/us-east-1/dynamodb/tables"
    n = len(f.calls)
    expected = [(f"/us-east-1/events/rules/{name}", f"{tables}/", f"/us-east-1/events/rules/{name}/metadata.json")
                for name in ("audit", "tagging")]  # by its CloudFormation name, and by its service-qualified alias
    assert rows(sh, tables) == expected
    assert ops_since(f, n) == []  # a type directory is asked of the cache alone
    assert rows(sh, "/us-west-2/dynamodb/tables") == [  # a rule is about its own region
        ("/us-west-2/events/rules/elsewhere", "/us-west-2/dynamodb/tables/",
         "/us-west-2/events/rules/elsewhere/metadata.json")]
    assert rows(sh, f"{tables}/orders")[-2:] == expected  # and one resource of the type shows the rules, last


def rbin_and_a_volume(f):
    rbin_world(f)
    FakeCloudControl(f, {("us-east-1", "AWS::EC2::Volume", VOL): {"VolumeId": VOL, "Size": 8}})
    f.on("ec2", "DescribeVolumes", lambda r, p: {"Volumes": [
        {"VolumeId": VOL, "Size": 8, "VolumeType": "gp3", "State": "available", "Attachments": []}]
        if r == "us-east-1" else []})


def test_the_recycle_bin_rule_shows_for_its_type_once_the_rule_was_read():
    sh, f = catalog_shell(rbin_and_a_volume)
    rule, volumes = f"/us-east-1/rbin/rules/{RULE['Identifier']}", "/us-east-1/ec2/volumes"
    n = len(f.calls)
    assert rows(sh, volumes) == []
    assert not [o for o in ops_since(f, n) if "Rule" in o]  # known only: rel does not go and look
    assert sh.run(f"cat {rule}/metadata.json").output["ResourceType"] == "EBS_VOLUME"  # the service's own word
    row = (rule, f"{volumes}/", f"{rule}/metadata.json")
    assert rows(sh, volumes) == [row]
    assert rows(sh, f"{volumes}/{VOL}") == [row]
    assert rows(sh, "/us-west-2/ec2/volumes") == []
    matched = sh.run(f"rel --json {volumes}").output["relationships"][0]
    assert (matched["via"], matched["matched"]) == ("type", "EBS_VOLUME")
    text = sh.run(f"rel {volumes}/{VOL}").text.splitlines()
    assert text[1].split() == list(row) and text[-1] == NOTE


def test_a_word_counts_only_in_records_of_its_own_type():
    def setup(f):
        FakeCloudControl(f, {("us-east-1", "AWS::Events::Rule", "odd"): {"Name": "odd", "Kind": "EBS_VOLUME"}})

    sh, f = catalog_shell(setup)
    assert sh.run("cat events/rules/odd/metadata.json").ok
    assert rows(sh, "/us-east-1/ec2/volumes") == []


# --- nothing is stored: the answer is what the cache says now ----------------------------
def test_a_reference_that_went_is_gone_when_its_record_is_read_again():
    world = World()
    sh, f = ec2_shell(world)
    inst, data = "/us-east-1/ec2/instances/i-0aaa", "/us-east-1/ec2/volumes/vol-0data"
    assert sh.run(f"cat {inst}/metadata.json").ok
    assert pairs(sh, data) == {(inst, data)}
    world.detach("vol-0data")
    assert pairs(sh, data) == {(inst, data)}  # the cache has not heard
    for path in (inst, data):
        assert sh.run(f"cat --refresh {path}/metadata.json").ok
    res = sh.run(f"rel {data}")
    assert res.text == f"no known relationships\n{NOTE}"


def test_clear_forgets_and_a_resource_gone_from_its_listing_is_skipped():
    world = World()
    sh, f = ec2_shell(world)
    inst, root = "/us-east-1/ec2/instances/i-0aaa", "/us-east-1/ec2/volumes/vol-0root"
    assert sh.run(f"cat {inst}/metadata.json").ok
    assert (inst, root) in pairs(sh, root)
    del world.instances["i-0aaa"]
    assert sh.run("ls --refresh /us-east-1/ec2/instances").ok  # complete, newer, and without the instance
    assert pairs(sh, root) == {(root, inst)}  # the volume's own record still names it; the instance's is skipped
    sh.run("clear")
    assert rows(sh, "/us-east-1/ec2/volumes") == []


def test_the_note_says_how_old_the_oldest_source_is_past_the_ttl():
    sh, f = catalog_shell(rbin_and_a_volume)
    assert sh.run(f"cat rbin/rules/{RULE['Identifier']}/metadata.json").ok
    assert sh.run("rel /us-east-1/ec2/volumes").text.splitlines()[-1] == NOTE
    sh.ctx.now = lambda: time.time() + 720  # the TTL here is 300 s
    res = sh.run("rel /us-east-1/ec2/volumes")
    assert res.text.splitlines()[-1] == "(known relationships only, read up to 12m ago)"
    assert res.output["oldest_age_seconds"] >= 720


# --- the view and its text -----------------------------------------------------------------
def test_the_view_is_built_from_the_index_alone(monkeypatch):
    sh, f = ec2_shell(World())
    assert sh.run("cat instances/i-0aaa/metadata.json").ok
    node = sh.vfs.resolve("/us-east-1/ec2/instances/i-0aaa", "dir")

    def forbidden(*args, **kwargs):
        pytest.fail("rel's view must not resolve nodes or request AWS")

    monkeypatch.setattr(sh.vfs, "resolve", forbidden)
    monkeypatch.setattr(sh.ctx, "call", forbidden)
    monkeypatch.setattr(sh.ctx, "client", forbidden)
    view = sh.vfs.rel_view(node.path, node)
    assert len(view.rows) == 3 and view.kind == "resource" and view.oldest is None


def test_a_long_answer_is_cut_and_a_says_all():
    many = tuple(RelRow(f"/us-east-1/ec2/network-interfaces/eni-{i:017x}", "/us-east-1/ec2/security-groups/sg-1",
                        f"/us-east-1/ec2/network-interfaces/eni-{i:017x}/metadata.json", "id", "sg-1", 0.0)
                 for i in range(557))
    view = RelView("/x", "/x", "resource", many, 0.0)
    text = render.rel_text(view).splitlines()
    assert len(text) == 1 + 100 + 2 and text[-2:] == ["… 457 more rows; rel -a shows all", NOTE]
    assert len(render.rel_text(view, show_all=True).splitlines()) == 1 + 557 + 1
    assert len(render.rel_json(view)["relationships"]) == 557  # JSON is never cut
    one_more = RelView("/x", "/x", "resource", many[:101], 0.0)
    assert render.rel_text(one_more).splitlines()[-2] == "… 1 more row; rel -a shows all"


def test_json_says_how_each_relationship_was_found():
    sh, f = ec2_shell(World())
    out = sh.run("rel --json instances/i-0aaa").output
    assert out["path"] == out["canonical"] == "/us-east-1/ec2/instances/i-0aaa"
    assert out["kind"] == "resource" and out["note"] == "known relationships only" and out["oldest_age_seconds"] is None
    assert {r["via"] for r in out["relationships"]} == {"link"}  # the fake ids have no id's shape
    assert set(out["relationships"][0]) == {"from", "to", "source", "via", "matched", "age_seconds"}
