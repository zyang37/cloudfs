"""The catalog (services/catalog.py): Cloud Control-only types, one line each.

The declaration is checked against the committed CloudFormation schemas; the
behavior against a fake account, with the catalog switched on (tests elsewhere
run without it, see fakes.make_shell).
"""

from __future__ import annotations

import json
import re

import pytest

from cloudfs.native import Lister, Reader
from cloudfs.nodes import FileDef, ResourceDef
from cloudfs.nodes import GLOBAL_SERVICES
from cloudfs.services import all_services, catalog, cloudwatch, ec2
from fakes import ACCOUNT, client_error, fixture_services, make_shell

NAME = re.compile(r"[a-z0-9-]+")

MODULES = {s.name: s for s in fixture_services()}
# The catalog's services (no operations of their own; backup, rbin and
# serverlessrepo are modules shown among them).
CATALOG_ONLY = [s for s in all_services() if s.name not in MODULES and not s.operations
                and all(isinstance(c, ResourceDef) and [ch.name for ch in c.children] == ["metadata.json"]
                        for c in s.categories)]  # lambda has links of its own: a module, not catalog-only


# --- the declaration ---------------------------------------------------------------
@pytest.mark.online
def test_every_catalog_type_lists_and_reads_without_input_per_its_live_schema(registry_schema):
    """What lets the catalog skip DescribeType: the schema says list and read
    exist and the list handler needs no input (so a parent-scoped type such
    as AWS::Lambda::Alias cannot be in the catalog), or exactly the input the
    entry's `list_models` give it, each a value the schema allows."""
    rdefs = {c.type_name: c for s in catalog.CATALOG for c in catalog.categories(s)}
    with_models = set()
    for type_name, (service, category) in catalog.types().items():
        schema = registry_schema(type_name).raw
        handlers = schema.get("handlers") or {}
        assert "list" in handlers and "read" in handlers, f"{type_name}: handlers are {sorted(handlers)}"
        required = ((handlers["list"].get("handlerSchema") or {}).get("required")) or []
        models = [m for region in ("us-east-1", "eu-west-1") for m in rdefs[type_name].models(region)]
        if not models:
            assert not required, (f"{type_name}: list needs {required}; it belongs under its parent, not in the "
                                  f"catalog (or takes list_models, if the values are a fixed few)")
            continue
        with_models.add(type_name)
        for model in models:
            assert sorted(model) == sorted(required), f"{type_name}: list needs {required}, the entry gives {model}"
            for key, value in model.items():
                prop = schema["properties"][key]
                prop = schema["definitions"][prop["$ref"].rsplit("/", 1)[-1]] if "$ref" in prop else prop
                assert value in prop["enum"], f"{type_name}: {key}={value} is not one of {prop['enum']}"
    assert with_models == {"AWS::WAFv2::WebACL", "AWS::WAFv2::RuleGroup", "AWS::Logs::AccountPolicy"}
    # Every policy type the schema names is listed, so the directory is all of the account's policies.
    enum = registry_schema("AWS::Logs::AccountPolicy").raw["properties"]["PolicyType"]["enum"]
    assert [m["PolicyType"] for m in rdefs["AWS::Logs::AccountPolicy"].models("us-east-1")] == enum


def test_catalog_names_are_directory_names_and_unique():
    seen_types = {}
    for service, entries in catalog.CATALOG.items():
        assert NAME.fullmatch(service), service
        categories = [e[0] for e in entries]
        assert categories and len(categories) == len(set(categories)), f"{service}: duplicate category"
        for e in entries:
            assert NAME.fullmatch(e[0]), f"{service}/{e[0]}"
            assert e[1].startswith("AWS::") and e[1].count("::") == 2, e[1]
            assert e[1] not in seen_types, f"{e[1]} is in both {seen_types.get(e[1])} and {service}"
            seen_types[e[1]] = service
            # besides the two names: ResourceDef fields, the type's native listing, the reader of its record
            kinds = [type(extra) for extra in e[2:]]
            assert set(kinds) <= {dict, Lister, Reader} and len(kinds) == len(set(kinds)), f"{service}/{e[0]}: {kinds}"


def test_a_module_service_named_in_the_catalog_includes_its_catalog_categories():
    """A catalog entry for a service that has a module (ec2, cloudwatch) only
    shows up if the module says `*catalog.categories(name)`; a flat module
    service (s3, sqs, sns) cannot take one."""
    full = {s.name: s for s in all_services()}
    for name in catalog.CATALOG:
        if name not in MODULES:
            continue
        service = full[name]
        assert not service.flat, f"{name} is flat: its catalog entry can never be listed"
        types = {c.type_name for c in service.categories if isinstance(c, ResourceDef)}
        for e in catalog.CATALOG[name]:
            assert e[1] in types, f"{name} does not include catalog category {e[0]}"
    assert any(c.type_name == "AWS::EC2::NatGateway" for c in ec2.SERVICE.categories if isinstance(c, ResourceDef))
    assert any(c.type_name == "AWS::CloudWatch::CompositeAlarm"
               for c in cloudwatch.SERVICE.categories if isinstance(c, ResourceDef))


def test_catalog_services_skip_the_schema_and_hide_when_empty():
    assert len(CATALOG_ONLY) > 50
    assert [s.name for s in CATALOG_ONLY] == sorted(s.name for s in CATALOG_ONLY)
    for s in CATALOG_ONLY:
        assert s.absent_when_empty and not s.flat and not s.operations
        for c in s.categories:
            assert isinstance(c, ResourceDef) and not c.type_check and c.list_page is None and c.get is None
            assert [ch.name for ch in c.children] == ["metadata.json"]
            assert isinstance(c.children[0], FileDef) and c.children[0].source == "resource"
    # The module services keep their own switch, and their catalog categories do without the schema too.
    assert MODULES["sqs"].absent_when_empty and MODULES["ec2"].absent_when_empty
    for s in all_services():
        for c in s.categories:
            if isinstance(c, ResourceDef) and c.type_name in catalog.types():
                assert not c.type_check


# --- the behavior ------------------------------------------------------------------
FUNCTIONS = {"orders-api": {"Runtime": "python3.12", "MemorySize": 256}, "nightly-report": {"Runtime": "nodejs20.x"}}
ROLES = {"app-ops-agent": {"Path": "/"}}
RULE_ARN = f"arn:aws:events:us-east-1:{ACCOUNT}:rule/nightly"


def world(f):
    """us-east-1: two Lambda functions, one IAM role, one EventBridge rule;
    every other catalog type empty. CloudFront types exist in us-east-1 only."""
    def lst(r, p):
        t = p["TypeName"]
        if t == "AWS::Lambda::Function" and r == "us-east-1":
            return {"ResourceDescriptions": [{"Identifier": n, "Properties": json.dumps({"FunctionName": n, **v})}
                                             for n, v in FUNCTIONS.items()]}
        if t == "AWS::IAM::Role":
            # This listing carries tags (most Cloud Control listings do not).
            return {"ResourceDescriptions": [{"Identifier": n, "Properties": json.dumps(
                {"RoleName": n, "Tags": [{"Key": "Name", "Value": "ops agent"}, {"Key": "team", "Value": "x"}]})}
                for n in ROLES]}
        if t == "AWS::Events::Rule" and r == "us-east-1":
            return {"ResourceDescriptions": [{"Identifier": RULE_ARN,
                                              "Properties": json.dumps({"Arn": RULE_ARN, "Name": "nightly"})}]}
        if t.startswith("AWS::CloudFront::") and r != "us-east-1":
            raise client_error("TypeNotFoundException", f"{t} is not registered in {r}", "ListResources", 404)
        if t == "AWS::WellArchitected::Workload":
            raise client_error("UnsupportedActionException", "list is not supported", "ListResources")
        if t == "AWS::Batch::JobQueue":  # a handler that refuses to list (as ApplicationAutoScaling's did)
            raise client_error("InvalidRequestException", "AWS::Batch::JobQueue Handler returned status FAILED: "
                               "Value null at 'jobQueues' (Service: Batch, Status Code: 400, Request ID: 1234)",
                               "ListResources")
        return {"ResourceDescriptions": []}

    def get(r, p):
        t, i = p["TypeName"], p["Identifier"]
        if t == "AWS::Lambda::Function" and i in FUNCTIONS and r == "us-east-1":
            props = {"FunctionName": i, "Arn": f"arn:aws:lambda:{r}:{ACCOUNT}:function:{i}", **FUNCTIONS[i]}
            if i == "orders-api":
                props["Tags"] = [{"Key": "Name", "Value": "Orders API"}]
            return {"ResourceDescription": {"Identifier": i, "Properties": json.dumps(props)}}
        if t == "AWS::IAM::Role" and i in ROLES:
            props = {"RoleName": i, "Arn": f"arn:aws:iam::{ACCOUNT}:role/{i}", **ROLES[i]}
            return {"ResourceDescription": {"Identifier": i, "Properties": json.dumps(props)}}
        if t == "AWS::Events::Rule" and i == RULE_ARN and r == "us-east-1":
            props = {"Arn": RULE_ARN, "Name": "nightly", "State": "ENABLED", "ScheduleExpression": "rate(1 day)"}
            return {"ResourceDescription": {"Identifier": i, "Properties": json.dumps(props)}}
        raise client_error("ResourceNotFoundException", f"{i} not found", "GetResource")

    f.on("cloudcontrol", "ListResources", lst)
    f.on("cloudcontrol", "GetResource", get)


def shell(**kw):
    kw.setdefault("start", "/us-east-1")
    kw.setdefault("budget", 300)  # a cold region listing checks every catalog category
    sh, f, out = make_shell(world, catalog=True, **kw)
    sh.startup()
    return sh, f, out


def ops(f, since=0):
    return [(s, op, p.get("TypeName")) for s, _, op, p in f.calls[since:]]


def cc_lists(f, since=0):
    """(region, type, list input, token) of each Cloud Control listing."""
    return [(r, p["TypeName"], json.loads(p["ResourceModel"]) if "ResourceModel" in p else None, p.get("NextToken"))
            for s, r, op, p in f.calls[since:] if (s, op) == ("cloudcontrol", "ListResources")]


def test_a_catalog_service_lists_the_categories_with_something_in_them_without_describe_type():
    sh, f, _ = shell()
    n = len(f.calls)
    res = sh.run("ls lambda")
    assert res.ok and res.text == "functions/"  # event-source-mappings is empty, so left out
    assert ops(f, n) == [("cloudcontrol", "ListResources", "AWS::Lambda::Function"),
                         ("cloudcontrol", "ListResources", "AWS::Lambda::EventSourceMapping")]
    assert sh.run("ls -l lambda").text.splitlines() == ["total 1", "2 items  functions/", "(1 hidden: 1 empty; ls -a)"]
    assert sh.run("ls -l lambda/functions").text.splitlines() == ["total 2", "orders-api/", "nightly-report/"]
    assert not any(op == "DescribeType" for _, op, _ in ops(f))


def test_a_catalog_resource_is_a_metadata_json_read_with_get_resource():
    sh, f, _ = shell()
    sh.run("ls lambda/functions")
    n = len(f.calls)
    sh.run("cd lambda/functions/orders-api")
    # the visit reads the resource once; the links are derived from it (no role in this model)
    assert sh.run("ls").text == ("metadata.json\nlog-group -> /us-east-1/logs/log-groups/%2Faws%2Flambda%2Forders-api\n"
                                 "security-groups/\nsubnets/")
    res = sh.run("cat metadata.json")                 # ... and cat is served from that record
    assert res.ok and json.loads(res.text) == {
        "FunctionName": "orders-api", "Arn": f"arn:aws:lambda:us-east-1:{ACCOUNT}:function:orders-api",
        "Runtime": "python3.12", "MemorySize": 256, "Tags": [{"Key": "Name", "Value": "Orders API"}]}
    assert ops(f, n) == [("cloudcontrol", "GetResource", "AWS::Lambda::Function")]
    st = sh.run("stat .").text.splitlines()
    assert "resource_type: AWS::Lambda::Function" in st and "identifier: orders-api" in st
    assert f"arn: arn:aws:lambda:us-east-1:{ACCOUNT}:function:orders-api" in st
    assert len(f.calls) == n + 1


def test_ls_l_and_stat_show_the_name_tag():
    """The Name tag is the details column of `ls -l` for a resource whose
    listing carries tags, or once the resource was read; plain `ls` stays
    names only; stat has it as name_tag."""
    sh, f, _ = shell()
    assert sh.run("ls /global/iam/roles").text == "app-ops-agent/"
    assert sh.run("ls -l /global/iam/roles").text.splitlines() == ["total 1", "ops agent  app-ops-agent/"]
    assert "name_tag: ops agent" in sh.run("stat /global/iam/roles/app-ops-agent").text.splitlines()
    # Lambda's listing has no tags: nothing to say until the function is read.
    assert sh.run("ls -l lambda/functions").text.splitlines() == ["total 2", "orders-api/", "nightly-report/"]
    sh.run("cat lambda/functions/orders-api/metadata.json")
    assert sh.run("ls -l lambda/functions").text.splitlines() == ["total 2", "Orders API  orders-api/", "            nightly-report/"]
    assert "name_tag: Orders API" in sh.run("stat lambda/functions/orders-api").text.splitlines()
    assert "name_tag" not in sh.run("stat lambda/functions/nightly-report").text
    assert sh.run("ls lambda/functions").text == "orders-api/\nnightly-report/"
    missing = sh.run("cat ../no-such-function/metadata.json")
    assert not missing.ok and "No such file or directory" in missing.error


def test_an_identifier_that_is_an_arn_is_the_directory_name_escaped():
    sh, f, _ = shell()
    res = sh.run("ls events/rules")
    assert res.ok and res.text == f"arn:aws:events:us-east-1:{ACCOUNT}:rule%2Fnightly/"
    assert sh.run(f"cd events/rules/arn:aws:events:us-east-1:{ACCOUNT}:rule%2Fnightly").ok
    assert "identifier: " + RULE_ARN in sh.run("stat .").text


def test_the_region_lists_the_catalog_services_with_something_in_them():
    """Hidden when empty, like every service; one listing per category to find out, once per
    TTL. A category whose listing failed is not empty, so its service shows."""
    sh, f, _ = shell()
    n = len(f.calls)
    res = sh.run("ls")
    assert res.ok, res.error
    names = res.text.splitlines()
    assert "lambda/" in names and "events/" in names
    assert "iam/" not in names and "cloudfront/" not in names        # global: under /global, not a region
    assert "batch/" in names                                        # its one category could not be listed
    assert "kms/" not in names and "wellarchitected/" not in names  # empty, unavailable: left out
    assert "sqs/" not in names and "sns/" not in names
    modules = ("ec2/", "s3/", "sqs/", "sns/", "cloudwatch/")
    assert names == sorted(names, key=lambda x: (x not in modules, x.rstrip("/")))  # modules first, then a-z
    catalog_only = {c.type_name for s in CATALOG_ONLY for c in s.categories}
    asked = [(t, json.dumps(model)) for _, t, model, _ in cc_lists(f, n) if t in catalog_only]
    assert len(asked) == len(set(asked))  # each category at most once (once per list input, where it takes one)
    listed = [t for t, _ in asked]
    for s in CATALOG_ONLY:  # a hidden service had every category checked; a shown one stops at the first with something
        if s.name in GLOBAL_SERVICES:
            continue  # under /global, not in a region's listing
        types = [c.type_name for c in s.categories]
        if s.name + "/" in names:
            assert any(t in listed for t in types), s.name
        else:
            assert all(t in listed for t in types), s.name
    before = len(f.calls)
    assert sh.run("ls").ok
    again = [t for _, op, t in ops(f, before)]
    assert set(again) <= {"AWS::Batch::JobQueue"}, again  # cached for the TTL; only the failed listing is retried
    # An empty catalog service is hidden, like an empty resource type: ls -a
    # shows it, and its path works as an empty directory's does.
    assert "kms/" in sh.run("ls -a").text.splitlines()
    res = sh.run("cd kms")
    assert res.ok, res.error
    assert sh.run("ls").text is None and sh.run("ls -a").text == "keys/\naliases/"
    assert sh.run("cd keys").ok and sh.cwd == "/us-east-1/kms/keys" and sh.run("ls").text is None


def test_a_type_the_region_does_not_offer_or_cannot_list_counts_as_empty():
    """A type the region does not have (TypeNotFound) or cannot list
    (UnsupportedAction) reads as empty, so its service is hidden, like a
    service whose types exist but hold nothing: its listing is empty, and it
    is out of its region's `ls` and `find`."""
    sh, f, _ = shell()
    for path in ("/global/cloudfront", "/us-east-1/wellarchitected"):  # exists, empty
        res = sh.run(f"ls {path}")
        assert res.ok and res.text is None, (path, res.error, res.text)
        region, service = path.rsplit("/", 1)
        assert service + "/" not in (sh.run(f"ls {region}").text or "").splitlines(), path
        assert service + "/" in sh.run(f"ls -a {region}").text.splitlines(), path
    assert sh.run("find /global -maxdepth 1 -name 'cloud*'").text is None


def test_cloud_control_calls_are_capped_in_flight():
    """Cloud Control throttles at a few ListResources a second: a cold region
    listing checks every catalog category, so at most CLOUD_CONTROL_IN_FLIGHT
    of those calls run at once, at any pool width."""
    import threading
    import time

    from cloudfs.aws import CLOUD_CONTROL_IN_FLIGHT

    peak = {"cloudcontrol": 0, "now": 0}
    lock = threading.Lock()

    def setup(f):
        world(f)
        inner = f.handlers[("cloudcontrol", "ListResources")]

        def slow(r, p):
            with lock:
                peak["now"] += 1
                peak["cloudcontrol"] = max(peak["cloudcontrol"], peak["now"])
            try:
                time.sleep(0.01)
                return inner(r, p)
            finally:
                with lock:
                    peak["now"] -= 1
        f.on("cloudcontrol", "ListResources", slow)

    sh, f, _ = make_shell(setup, start="/us-east-1", budget=300, catalog=True, parallel=16)
    sh.startup()
    assert sh.run("ls").ok
    assert 1 < peak["cloudcontrol"] <= CLOUD_CONTROL_IN_FLIGHT == 4


def test_iam_is_global_so_it_lives_once_under_global():
    """IAM and CloudFront are not regional: they are under /global/, not
    under every region, and a regional path to them says where
    they are."""
    sh, f, _ = shell()
    assert sh.run("ls /").text.splitlines()[0] == "global/"
    assert sh.run("ls /global").text == "iam/"  # cloudfront and route53 are empty here
    assert sh.run("ls /global/iam").text == "roles/"
    assert sh.run("cat /global/iam/roles/app-ops-agent/metadata.json").ok
    res = sh.run("ls iam")
    assert not res.ok and res.error == ("/us-east-1/iam: No such file or directory "
                                        "(iam is global, not regional: try /global/iam)")
    res = sh.run("ls /iam/roles")
    assert not res.ok and res.error.endswith("(iam is global: try /global/iam/roles)")
    assert not sh.run("ls /us-west-2/iam").ok
    assert sh.run("cd /global/iam/roles/app-ops-agent").ok and sh.cwd == "/global/iam/roles/app-ops-agent"


BROKEN = ("/us-east-1/batch/job-queues: ListResources: InvalidRequestException: "
          "AWS::Batch::JobQueue Handler returned status FAILED: Value null at 'jobQueues'")


def test_a_directory_whose_listing_fails_is_named_and_skipped_by_walks():
    """A recursive command reports unreadable directories and continues searching."""
    sh, f, _ = shell()
    res = sh.run("grep -rl python3.12 /us-east-1")
    assert res.text == "/us-east-1/lambda/functions/orders-api/metadata.json"   # found past the broken type
    assert not res.ok and res.error == BROKEN                                    # the AWS boilerplate cut
    assert res.output["skipped"] == [{"path": "/us-east-1/batch/job-queues",
                                      "error": BROKEN.split(": ", 1)[1] + " (Service: Batch, Status Code: 400, Request ID: 1234)"}]
    assert res.output["complete"] is False and res.output["stopped"] is None
    res = sh.run("find /us-east-1 -name 'orders*'")
    assert res.text == "/us-east-1/lambda/functions/orders-api" and not res.ok and res.error == BROKEN
    res = sh.run("find batch -type d")   # the directory exists (its listing failed, it is not empty)
    assert res.text == "batch\nbatch/job-queues" and res.error == "batch/job-queues: " + BROKEN.split(": ", 1)[1]
    res = sh.run("ls -R batch")
    assert res.text == "/us-east-1/batch:\njob-queues/" and not res.ok and res.error == BROKEN
    assert sh.run("ls batch").text == "job-queues/"   # a failed listing is not empty: the directory shows
    res = sh.run("ls batch/job-queues")
    assert not res.ok and "/us-east-1/batch/job-queues: ListResources: InvalidRequestException" in res.error


def test_find_and_grep_reach_catalog_resources():
    sh, f, _ = shell()
    res = sh.run("find lambda -name '*orders*'")
    assert res.ok and res.text == "lambda/functions/orders-api"
    res = sh.run("find /us-east-1/lambda -name '*orders*'")
    assert res.ok and res.text == "/us-east-1/lambda/functions/orders-api"
    res = sh.run("grep -rl python3.12 lambda")
    assert res.ok and res.text == "lambda/functions/orders-api/metadata.json"
    res = sh.run("find . -maxdepth 1 -name 'l*'")
    assert res.ok and res.text == "./lambda"   # logs/ is empty, so it is not there


def test_lookahead_fills_catalog_categories():
    sh, f, _ = shell(lookahead=5)
    sh.run("ls lambda")
    n = len(f.calls)
    assert sh.run("ls lambda/functions").ok
    assert ops(f, n) == []
    assert sh.run("cat lambda/functions/orders-api/metadata.json").ok
    assert len(f.calls) == n + 1


def test_ec2_lists_its_catalog_categories_next_to_its_own():
    """A key pair shows up under ec2/key-pairs with the module's own
    categories (whose native listings the fake does not answer)."""
    def setup(f):
        world(f)
        inner = f.handlers[("cloudcontrol", "ListResources")]

        def lst(r, p):
            if p["TypeName"] == "AWS::EC2::KeyPair" and r == "us-east-1":
                return {"ResourceDescriptions": [{"Identifier": "deploy", "Properties": json.dumps({"KeyName": "deploy"})}]}
            return inner(r, p)
        f.on("cloudcontrol", "ListResources", lst)

    sh, f, _ = make_shell(setup, start="/us-east-1", budget=100, catalog=True)
    sh.startup()
    res = sh.run("ls ec2")
    assert res.ok and res.text == "key-pairs/"
    assert sh.run("ls ec2/key-pairs").text == "deploy/"
    assert "ec2/" in sh.run("ls").text.splitlines()



# --- types listed with an input -----------------------------------------------------
def waf_world(f):
    """us-east-1: one REGIONAL web ACL and one CLOUDFRONT one, the latter on a
    second page after an empty first. Elsewhere nothing, and
    the CLOUDFRONT scope is refused, as WAF refuses it outside us-east-1."""
    def desc(name, scope):
        props = {"Name": name, "Id": f"id-{name}", "Scope": scope}
        return {"Identifier": f"{name}|id-{name}|{scope}", "Properties": json.dumps(props)}

    def lst(r, p):
        t, model, token = p["TypeName"], json.loads(p.get("ResourceModel") or "{}"), p.get("NextToken")
        if t in ("AWS::WAFv2::WebACL", "AWS::WAFv2::RuleGroup"):
            scope = model.get("Scope")
            if scope is None:  # the token alone is refused too
                raise client_error("InvalidRequestException", "Missing or invalid ResourceModel property in "
                                   f"{t} list handler request input.", "ListResources")
            if scope == "CLOUDFRONT" and r != "us-east-1":
                raise client_error("InvalidRequestException", f"{t} Handler returned status FAILED: "
                                   "Error reason: The scope is not valid., field: SCOPE_VALUE", "ListResources")
            if t == "AWS::WAFv2::WebACL" and r == "us-east-1":
                if scope == "REGIONAL":
                    return {"ResourceDescriptions": [desc("alb-acl", scope)]}
                if token is None:
                    return {"ResourceDescriptions": [], "NextToken": "page-2"}
                assert token == "page-2"
                return {"ResourceDescriptions": [desc("cdn-acl", scope)]}
        if t == "AWS::Logs::AccountPolicy":
            if "PolicyType" not in model:
                raise client_error("InvalidRequestException", "Missing or invalid ResourceModel property in "
                                   f"{t} list handler request input.", "ListResources")
            if r == "us-east-1" and model["PolicyType"] == "FIELD_INDEX_POLICY":
                ident = f"{ACCOUNT}|FIELD_INDEX_POLICY|index-request-id"
                return {"ResourceDescriptions": [{"Identifier": ident, "Properties": json.dumps(
                    {"AccountId": ACCOUNT, "PolicyType": "FIELD_INDEX_POLICY", "PolicyName": "index-request-id"})}]}
        if t == "AWS::Route53::HostedZone":
            return {"ResourceDescriptions": [{"Identifier": "Z0ABC", "Properties": json.dumps(
                {"Id": "Z0ABC", "Name": "example.com.", "HostedZoneConfig": {"Comment": "main"}})}]}
        return {"ResourceDescriptions": []}

    def get(r, p):
        t, i = p["TypeName"], p["Identifier"]
        if t == "AWS::WAFv2::WebACL" and r == "us-east-1" and i == "cdn-acl|id-cdn-acl|CLOUDFRONT":
            return {"ResourceDescription": {"Identifier": i, "Properties": json.dumps(
                {"Name": "cdn-acl", "Id": "id-cdn-acl", "Scope": "CLOUDFRONT", "DefaultAction": {"Allow": {}}})}}
        if t == "AWS::Route53::HostedZone" and i == "Z0ABC":
            return {"ResourceDescription": {"Identifier": i, "Properties": json.dumps(
                {"Id": "Z0ABC", "Name": "example.com."})}}
        raise client_error("ResourceNotFoundException", f"{i} not found", "GetResource")

    f.on("cloudcontrol", "ListResources", lst)
    f.on("cloudcontrol", "GetResource", get)


def waf_shell():
    sh, f, out = make_shell(waf_world, catalog=True, start="/us-east-1", budget=300)
    sh.startup()
    return sh, f


def test_waf_is_listed_per_scope_and_us_east_1_shows_the_cloudfront_scope_too():
    """A WAF listing requires a Scope. REGIONAL is asked in every region,
    CLOUDFRONT in us-east-1 alone (the one region that serves it), and the
    one directory shows both. Each further page carries its scope again."""
    sh, f = waf_shell()
    n = len(f.calls)
    res = sh.run("ls wafv2/web-acls")
    assert res.ok and res.text == "alb-acl|id-alb-acl|REGIONAL/\ncdn-acl|id-cdn-acl|CLOUDFRONT/"
    t = "AWS::WAFv2::WebACL"
    assert cc_lists(f, n) == [("us-east-1", t, {"Scope": "REGIONAL"}, None),
                              ("us-east-1", t, {"Scope": "CLOUDFRONT"}, None),
                              ("us-east-1", t, {"Scope": "CLOUDFRONT"}, "page-2")]  # only the scope that had more
    res = sh.run("cat 'wafv2/web-acls/cdn-acl|id-cdn-acl|CLOUDFRONT/metadata.json'")
    assert res.ok and json.loads(res.text)["DefaultAction"] == {"Allow": {}}
    assert sh.run("ls wafv2").text == "web-acls/"  # rule-groups: nothing in either scope
    n = len(f.calls)
    res = sh.run("ls /us-west-2/wafv2/web-acls")
    assert res.ok and not res.text
    assert cc_lists(f, n) == [("us-west-2", t, {"Scope": "REGIONAL"}, None)]


def test_a_listing_with_inputs_counts_one_request_per_input():
    sh, f = waf_shell()
    cost = lambda path: sh.vfs.resolve(path, "dir").scan_cost(sh.ctx)
    assert cost("/us-east-1/wafv2/web-acls") == 2 and cost("/us-west-2/wafv2/web-acls") == 1
    assert cost("/us-east-1/logs/account-policies") == len(catalog.LOG_POLICY_TYPES) == 6
    assert cost("/us-east-1/lambda/event-source-mappings") == 1


def test_account_log_policies_of_every_policy_type_are_one_directory():
    sh, f = waf_shell()
    n = len(f.calls)
    res = sh.run("ls logs/account-policies")
    assert res.ok and res.text == f"{ACCOUNT}|FIELD_INDEX_POLICY|index-request-id/"
    requests = [(t, m["PolicyType"]) for _, t, m, _ in cc_lists(f, n)]
    assert ("AWS::Logs::AccountPolicy", "RETENTION_POLICY") in requests
    assert requests == [
        ("AWS::Logs::AccountPolicy", p) for p in catalog.LOG_POLICY_TYPES]


def test_route53_is_global_and_a_zone_shows_its_domain_name():
    """Hosted zones are named by their id (what Cloud Control reads them
    by); `ls -l` has the domain name. Route 53 is not regional: /global/."""
    sh, f = waf_shell()
    assert "route53/" in sh.run("ls /global").text.splitlines()
    assert sh.run("ls /global/route53").text == "hosted-zones/"  # no health checks, no query logging
    assert sh.run("ls -l /global/route53/hosted-zones").text.splitlines() == ["total 1", "example.com.  Z0ABC/"]
    assert json.loads(sh.run("cat /global/route53/hosted-zones/Z0ABC/metadata.json").text)["Name"] == "example.com."
    res = sh.run("ls route53")
    assert not res.ok and res.error == ("/us-east-1/route53: No such file or directory "
                                        "(route53 is global, not regional: try /global/route53)")

