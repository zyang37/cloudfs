"""history: the cloud actions CloudTrail recorded for a path (offline).

A fake LookupEvents over a list of events honours the one lookup attribute,
the window and 50-a-page tokens, so the tests pin which attribute each scope
sends, what is filtered here, and what one command costs."""

from __future__ import annotations

import datetime as dt
import json
import re

import pytest
from fakes import ACCOUNT, cc_schema, client_error, make_shell

from cloudfs import trail
from cloudfs.commands.history import DEFAULT_LIMIT
from cloudfs.trail import actor, interface_of, parse_event, short_name

NOW = dt.datetime.now(dt.UTC).replace(microsecond=0)


@pytest.fixture(autouse=True)
def no_pacing(monkeypatch):
    """The real command waits half a second between pages (the API's rate); not here."""
    monkeypatch.setattr(trail, "PACE", 0)
UA = {
    "cli": "aws-cli/2.25.5 md/awscrt#0.23.8 ua/2.1 os/macos#27.2.0 lang/python#3.12.9 md/command#ec2.delete-volume",
    "tf": "APN/1.0 HashiCorp/1.0 Terraform/1.12.2 (+https://www.terraform.io) terraform-provider-aws/6.67.0 "
          "aws-sdk-go-v2/1.47.0 ua/2.1 os/linux lang/go#1.26.8 api/iam#1.64.0 m/n",
    "boto": "Boto3/1.43.106 md/Botocore#1.43.106 ua/2.1 os/linux#6.8.0 lang/python#3.12.3 Botocore/1.43.106",
    "browser": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/157.0.0.0 Safari/537.36",
    "cfn": "cloudformation.amazonaws.com",
    "fleet": "ec2fleet.amazonaws.com",
}


def user(name: str) -> dict:
    return {"type": "IAMUser", "userName": name, "arn": f"arn:aws:iam::{ACCOUNT}:user/{name}", "accountId": ACCOUNT}


def role(name: str, session: str, invoked_by: str | None = None) -> dict:
    d = {"type": "AssumedRole", "arn": f"arn:aws:sts::{ACCOUNT}:assumed-role/{name}/{session}", "accountId": ACCOUNT,
         "sessionContext": {"sessionIssuer": {"type": "Role", "userName": name,
                                              "arn": f"arn:aws:iam::{ACCOUNT}:role/{name}"}}}
    if invoked_by:
        d["invokedBy"] = invoked_by
    return d


_seq = iter(range(1, 100000))


def event(name: str, ago: dt.timedelta | int, *, source: str = "ec2.amazonaws.com", identity: dict | None = None,
          ua: str = UA["cli"], resources: list[tuple[str, str]] = (), error: str | None = None,
          read_only: bool = False, console: bool = False) -> dict:
    """One LookupEvents item, `ago` (minutes or a timedelta) before now."""
    t = NOW - (dt.timedelta(minutes=ago) if isinstance(ago, int) else ago)
    identity = identity or user("alice")
    j = {"eventVersion": "1.11", "eventTime": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "eventSource": source,
         "eventName": name, "readOnly": read_only, "userAgent": ua, "userIdentity": identity, "awsRegion": "us-east-1",
         "resources": [{"type": rt, "ARN": rn} for rt, rn in resources] or None, "eventCategory": "Management"}
    if error:
        j["errorCode"] = error
    if console:
        j["sessionCredentialFromConsole"] = "true"
    username = identity.get("userName") or identity.get("arn", "").rsplit("/", 1)[-1]
    return {"EventId": f"e-{next(_seq)}", "EventName": name, "ReadOnly": "true" if read_only else "false",
            "EventTime": t.astimezone(), "EventSource": source, "Username": username,
            "Resources": [{"ResourceType": rt, "ResourceName": rn} for rt, rn in resources],
            "CloudTrailEvent": json.dumps(j)}


def lookup_events(events: list[dict]):
    """A fake LookupEvents: `events` newest first; one attribute, the window, 50 a page."""
    def handler(region, p):
        attrs = p.get("LookupAttributes") or []
        assert len(attrs) <= 1, "LookupEvents takes one attribute"
        start, end = p.get("StartTime"), p.get("EndTime")
        rows = []
        for e in events:
            t = e["EventTime"]
            if (start and t < start) or (end and t > end):
                continue
            if json.loads(e["CloudTrailEvent"]).get("awsRegion", region) != region:
                continue  # each region keeps its own events
            ok = True
            for a in attrs:
                k, v = a["AttributeKey"], a["AttributeValue"]
                if k == "ReadOnly":
                    ok = e["ReadOnly"] == v
                elif k == "EventName":
                    ok = e["EventName"] == v
                elif k == "EventSource":
                    ok = e["EventSource"] == v
                elif k == "Username":
                    ok = e["Username"] == v
                elif k == "ResourceName":
                    ok = any(r["ResourceName"] == v for r in e["Resources"])
                elif k == "ResourceType":
                    ok = any(r["ResourceType"] == v for r in e["Resources"])
                else:
                    raise AssertionError(k)
            if ok:
                rows.append(e)
        n = p.get("MaxResults") or 50
        i = int(p.get("NextToken") or 0)
        out = {"Events": rows[i:i + n]}
        if i + n < len(rows):
            out["NextToken"] = str(i + n)
        return out

    return handler


def world(events: list[dict]):
    """An account with nothing listed, and these CloudTrail events."""
    def setup(f):
        f.on("cloudformation", "DescribeType", lambda r, p: cc_schema("Id"))
        f.on("cloudcontrol", "ListResources", lambda r, p: {"ResourceDescriptions": []})
        f.on("sqs", "ListQueues", lambda r, p: {"QueueUrls": []})
        f.on("sns", "ListTopics", lambda r, p: {"Topics": []})
        f.on("s3", "ListBuckets", lambda r, p: {"Buckets": []})
        f.on("s3", "ListDirectoryBuckets", lambda r, p: {"Buckets": []})
        f.on("s3tables", "ListTableBuckets", lambda r, p: {"tableBuckets": []})
        f.on("cloudwatch", "DescribeAlarms", lambda r, p: {"MetricAlarms": []})
        f.on("cloudwatch", "ListMetrics", lambda r, p: {"Metrics": []})
        f.on("ec2", "DescribeVolumes", lambda r, p: {"Volumes": []})
        f.on("cloudtrail", "LookupEvents", lookup_events(events))

    return setup


def trail_calls(f) -> list[dict]:
    return [p for s, _, op, p in f.calls if op == "LookupEvents"]


def attribute(p: dict) -> tuple[str, str] | None:
    a = p.get("LookupAttributes") or []
    return (a[0]["AttributeKey"], a[0]["AttributeValue"]) if a else None


def rows(res) -> list[list[str]]:
    """The table's data rows, split on the gaps (an empty cell vanishes)."""
    assert res.ok, res.error
    lines = res.text.splitlines()
    body = [ln for ln in lines if ln.strip() and not ln.startswith(("Last ", "From ", "Source:", "    "))]
    return [re.split(r"\s{2,}", ln.strip()) for ln in body[1:]]


def header(res) -> list[str]:
    """The column names, without the time zone in the first."""
    return re.sub(r"\(\w+\)", "", res.text.splitlines()[0]).split()


VOLUME = ("AWS::EC2::Volume", "vol-1")
BUCKET = ("AWS::S3::Bucket", "logs")


# --- scopes --------------------------------------------------------------------
def test_service_scope_shows_the_service_s_successful_actions_newest_first():
    sh, f, _ = make_shell(world([
        event("DeleteVolume", 5, resources=[VOLUME]),
        event("DeleteBucket", 10, source="s3.amazonaws.com", resources=[BUCKET]),
        event("RunInstances", 15, error="Client.InvalidLaunchTemplateId.NotFound", identity=role("Fleet", "s1", UA["fleet"]),
              ua=UA["fleet"], resources=[("AWS::EC2::Subnet", "subnet-1")]),
        event("DescribeVolumes", 20, read_only=True),
        event("CreateVolume", 30, identity=user("bob"), ua=UA["boto"], resources=[VOLUME]),
    ]), start="/us-east-1")
    sh.startup()
    assert sh.run("cd ec2").ok
    res = sh.run("history")
    assert res.ok, res.error
    assert [attribute(p) for p in trail_calls(f)] == [("ReadOnly", "false")]
    assert header(res) == ["DATE-TIME", "ACTION", "USER", "INTERFACE", "RESOURCE"]
    assert re.match(r"DATE-TIME \(\w+\) ", res.text)  # the time zone the times are in
    assert [r[1:] for r in rows(res)] == [["DeleteVolume", "alice", "aws-cli", "vol-1"],
                                          ["CreateVolume", "bob", "boto3", "vol-1"]]
    assert res.text.splitlines()[-3:] == ["", "Last 24h; us-east-1/ec2/; 1 failed not shown (--failed)", "Source: AWS CloudTrail"]
    out = res.output
    assert out["scope"] == {"path": "/us-east-1/ec2", "level": "service", "region": "us-east-1", "service": "ec2",
                            "type": None, "resource": None, "lookup": {"key": "ReadOnly", "value": "false"}, "names": []}
    assert [a["action"] for a in out["actions"]] == ["DeleteVolume", "CreateVolume"]
    assert out["skipped"] == {"read": 0, "failed": 1, "scope": 1, "filter": 0} and out["more"] is False
    assert out["failed_attempts"] == {"RunInstances by Fleet via ec2fleet.amazonaws.com": 1}
    assert out["actions"][0]["resources"] == [{"type": "AWS::EC2::Volume", "name": "vol-1"}]
    assert out["actions"][0]["time"].endswith("Z") and out["source"] == "AWS CloudTrail"


def test_region_scope_keeps_every_service_and_the_root_asks_the_home_region():
    sh, f, _ = make_shell(world([
        event("DeleteVolume", 5, resources=[VOLUME]),
        event("DeleteBucket", 10, source="s3.amazonaws.com", resources=[BUCKET]),
    ]), start="/us-east-1")
    sh.startup()
    res = sh.run("history")
    assert [r[1] for r in rows(res)] == ["DeleteVolume", "DeleteBucket"]
    assert "\nLast 24h; us-east-1/\nSource: AWS CloudTrail" in res.text
    res = sh.run("history /")
    assert res.ok and [r[1] for r in rows(res)] == ["DeleteVolume", "DeleteBucket"]
    assert "\nLast 24h; us-east-1 (your region)\n" in res.text
    assert all(region == "us-east-1" for _, region, op, _ in f.calls if op == "LookupEvents")
    res = sh.run("history /us-west-2")
    assert res.ok and res.text == "Last 24h; us-west-2/\nSource: AWS CloudTrail"  # nothing: just where it looked
    assert [region for _, region, op, _ in f.calls if op == "LookupEvents"][-1] == "us-west-2"


def test_global_services_are_asked_in_us_east_1_and_filtered_to_the_service():
    sh, f, _ = make_shell(world([
        event("DeleteVolume", 5, resources=[VOLUME]),
        event("CreateRole", 10, source="iam.amazonaws.com", ua=UA["tf"],
              resources=[("AWS::IAM::Role", f"arn:aws:iam::{ACCOUNT}:role/deploy"), ("AWS::IAM::Role", "deploy")]),
    ]), start="/us-west-2", catalog=True)
    sh.startup()
    res = sh.run("history /global/iam")
    assert res.ok, res.error
    assert [region for _, region, op, _ in f.calls if op == "LookupEvents"] == ["us-east-1"]
    assert [r[1:] for r in rows(res)] == [["CreateRole", "alice", "terraform", "deploy"]]
    assert "\nLast 24h; global/iam/\n" in res.text and res.output["skipped"]["scope"] == 1


def test_type_scope_keeps_the_type_s_events_and_names_that_resource():
    sh, f, _ = make_shell(world([
        event("CreateSecurityGroup", 5, resources=[("AWS::EC2::VPC", "vpc-1"), ("AWS::EC2::SecurityGroup", "sg-1"),
                                                   ("AWS::EC2::SecurityGroup", "web")]),
        event("DeleteVolume", 6, resources=[VOLUME]),
    ]), start="/us-east-1")
    sh.startup()
    res = sh.run("history ec2/security-groups")
    assert res.ok, res.error
    assert [attribute(p) for p in trail_calls(f)] == [("ReadOnly", "false")]   # the one lookup; the type is matched here
    assert [r[1:] for r in rows(res)] == [["CreateSecurityGroup", "alice", "aws-cli", "sg-1 +2"]]  # +2: vpc-1, web
    assert "\nLast 24h; us-east-1/ec2/security-groups/\n" in res.text
    res = sh.run("history ec2/volumes --json")
    assert res.output["scope"]["type"] == "AWS::EC2::Volume" and res.output["cache"]["from_cache"]  # the same stream
    assert [a["action"] for a in res.output["actions"]] == ["DeleteVolume"]


def test_resource_scope_matches_the_identifier_the_arn_or_the_name():
    arn = f"arn:aws:sqs:us-east-1:{ACCOUNT}:orders"
    url = f"https://sqs.us-east-1.amazonaws.com/{ACCOUNT}/orders"
    sh, f, _ = make_shell(world([
        event("DeleteQueue", 5, source="sqs.amazonaws.com", resources=[("AWS::SQS::Queue", url)]),
        event("DeleteVolume", 6, resources=[VOLUME]),
    ]), start="/us-east-1")
    sh.startup()
    res = sh.run("history sqs/orders")
    assert res.ok, res.error
    assert [attribute(p) for p in trail_calls(f)] == [("ReadOnly", "false")]
    assert header(res) == ["DATE-TIME", "ACTION", "USER", "INTERFACE"]  # no RESOURCE column
    assert [r[1:] for r in rows(res)] == [["DeleteQueue", "alice", "aws-cli"]]
    assert "\nLast 24h; us-east-1/sqs/orders\n" in res.text
    # Recorded under its name only: every spelling is matched here, on the one stream.
    sh, f, _ = make_shell(world([
        event("DeleteQueue", 5, source="sqs.amazonaws.com", resources=[("AWS::SQS::Queue", "orders")]),
    ]), start="/us-east-1")
    sh.startup()
    res = sh.run("history sqs/orders")
    assert res.ok and [attribute(p) for p in trail_calls(f)] == [("ReadOnly", "false")]
    assert [r[1] for r in rows(res)] == ["DeleteQueue"]
    assert res.output["scope"]["names"] == [url, arn, "orders"]


def test_a_deleted_resource_still_has_a_history_and_nothing_checks_that_it_exists():
    sh, f, _ = make_shell(world([
        event("DeleteVolume", 5, resources=[VOLUME]),
        event("DetachVolume", 7, identity=role("deploy-role", "ci-42"), ua=UA["tf"],
              resources=[VOLUME, ("AWS::EC2::Instance", "i-1")]),
        event("ModifyVolume", 9, identity=user("bob"), resources=[VOLUME]),
    ]), start="/us-east-1")
    sh.startup()
    n = len(f.calls)
    res = sh.run("history ec2/volumes/vol-1")
    assert res.ok, res.error
    assert [c[2] for c in f.calls[n:]] == ["LookupEvents"]  # one page; no listing, no GetResource
    assert attribute(trail_calls(f)[0]) == ("ReadOnly", "false")
    assert [r[1:] for r in rows(res)] == [["DeleteVolume", "alice", "aws-cli"], ["DetachVolume", "deploy-role", "terraform"],
                                          ["ModifyVolume", "bob", "aws-cli"]]
    assert "\nLast 24h; us-east-1/ec2/volumes/vol-1\n" in res.text
    assert sh.run("history ec2/volumes/vol-1/metadata.json").ok  # a file inside: its resource's history


def test_a_resource_whose_listed_events_are_reads_still_shows_a_write_that_lists_no_resource():
    """The resource's reads name it in `Resources`; its DeleteVolume names it
    only in its request. The region's write stream holds the delete and its
    request parameters name the volume, so it is shown."""
    bare = event("DeleteVolume", 5)
    j = json.loads(bare["CloudTrailEvent"])
    j["requestParameters"] = {"volumeId": "vol-1"}
    bare["CloudTrailEvent"] = json.dumps(j)
    reads = [event("DescribeVolumes", 6 + i, read_only=True, resources=[VOLUME]) for i in range(60)]
    sh, f, _ = make_shell(world([bare, *reads]), start="/us-east-1")
    sh.startup()
    res = sh.run("history ec2/volumes/vol-1")
    assert [r[1] for r in rows(res)] == ["DeleteVolume"]
    assert [attribute(p) for p in trail_calls(f)] == [("ReadOnly", "false")]


def test_a_resource_s_events_under_every_spelling_are_shown_and_a_narrower_window_is_served_from_the_cache():
    """SQS records SetQueueAttributes under the queue's ARN and CreateQueue
    under its URL: both are the queue's. A narrower window inside the cached
    one is answered from it, with the events that window holds."""
    arn = f"arn:aws:sqs:us-east-1:{ACCOUNT}:orders"
    url = f"https://sqs.us-east-1.amazonaws.com/{ACCOUNT}/orders"
    sh, f, _ = make_shell(world([
        event("SetQueueAttributes", 5, source="sqs.amazonaws.com", resources=[("AWS::SQS::Queue", arn)]),
        event("CreateQueue", dt.timedelta(days=2), source="sqs.amazonaws.com", resources=[("AWS::SQS::Queue", url)]),
    ]), start="/us-east-1")
    sh.startup()
    res = sh.run("history sqs/orders --since 7d")
    assert [r[1] for r in rows(res)] == ["SetQueueAttributes", "CreateQueue"]
    assert [attribute(p) for p in trail_calls(f)] == [("ReadOnly", "false")]
    res = sh.run("history sqs/orders --since 1h")
    assert [r[1] for r in rows(res)] == ["SetQueueAttributes"]
    assert len(trail_calls(f)) == 1 and res.output["cache"]["from_cache"]


def test_scope_words_cut_the_working_directory_to_a_level():
    sh, f, _ = make_shell(world([event("DeleteVolume", 5, resources=[VOLUME])]), start="/us-east-1")
    sh.startup()
    assert sh.run("cd ec2/volumes").ok
    res = sh.run("history --scope service")
    assert res.ok and "\nLast 24h; us-east-1/ec2/\n" in res.text and attribute(trail_calls(f)[-1]) == ("ReadOnly", "false")
    res = sh.run("history --scope region")
    assert res.ok and "\nLast 24h; us-east-1/\n" in res.text
    res = sh.run("history --scope type")
    assert res.ok and attribute(trail_calls(f)[-1]) == ("ReadOnly", "false") and len(trail_calls(f)) == 1
    res = sh.run("history --scope resource")
    assert not res.ok and "nothing at that level under /us-east-1/ec2/volumes" in res.error
    res = sh.run("history --scope /us-east-1/ec2/volumes/vol-1")  # a path works too
    assert res.ok and len(trail_calls(f)) == 1   # every scope in the region: the one cached stream
    res = sh.run("history /us-east-1/ec2/volumes/vol-1 --scope service")  # PATH cut to the level
    assert res.ok and "\nLast 24h; us-east-1/ec2/\n" in res.text
    assert "with a PATH, --scope takes a level" in sh.run("history . --scope /us-east-1").error
    assert "PATH is /; give a region first" in sh.run("history / --scope service").error
    assert sh.run("cd /").ok
    assert sh.run("history --scope service").error == "--scope service: you are at /; cd into a region first"
    assert "No such file or directory" in sh.run("history /us-east-1/nosuch").error
    # a PATH that is not there is said with --scope too, not cut to a level that is
    assert "No such file or directory" in sh.run("history /us-east-1/nosuch --scope region").error
    assert "No such file or directory" in sh.run("history --next /us-east-1/nosuch").error
    # a level misspelt next to a PATH is named as a bad level
    err = sh.run("history /us-east-1/ec2 --scope servic").error
    assert "--scope servic" in err and "region|service|type|resource" in err
    assert "usage: history [PATH]" in sh.run("history a b").error


# --- filters -------------------------------------------------------------------
def test_an_action_exact_or_a_glob_is_matched_here():
    sh, f, _ = make_shell(world([
        event("DeleteVolume", 5, resources=[VOLUME]),
        event("DeleteBucket", 6, source="s3.amazonaws.com", resources=[BUCKET]),
        event("CreateVolume", 7, resources=[VOLUME]),
    ]), start="/us-east-1")
    sh.startup()
    res = sh.run("history --action DeleteVolume")
    assert res.ok and [attribute(p) for p in trail_calls(f)] == [("ReadOnly", "false")]
    assert [r[1] for r in rows(res)] == ["DeleteVolume"]
    res = sh.run("history --action 'Delete*'")
    assert res.ok and attribute(trail_calls(f)[-1]) == ("ReadOnly", "false")
    assert [r[1] for r in rows(res)] == ["DeleteVolume", "DeleteBucket"]
    res = sh.run("history ec2 --action 'delete*'")  # case does not matter; the service scope still holds
    assert [r[1] for r in rows(res)] == ["DeleteVolume"]
    # An action above a resource or type: both filters here, no new request.
    res = sh.run("history ec2/volumes/vol-1 --action CreateVolume")
    assert res.ok and len(trail_calls(f)) == 1
    assert [r[1] for r in rows(res)] == ["CreateVolume"]
    res = sh.run("history ec2/volumes --action DeleteBucket")
    assert res.ok and rows(res) == [] and res.output["skipped"]["scope"] == 1


def test_user_and_interface_filters_match_every_name_the_actor_goes_by():
    events = [
        event("DeleteVolume", 5, resources=[VOLUME]),
        event("DetachVolume", 7, identity=role("deploy-role", "ci-42"), ua=UA["tf"], resources=[VOLUME]),
        event("ModifyVolume", 9, identity=user("bob"), ua=UA["boto"], resources=[VOLUME]),
    ]
    sh, f, _ = make_shell(world(events), start="/us-east-1")
    sh.startup()
    assert [r[1] for r in rows(sh.run("history --user alice"))] == ["DeleteVolume"]
    assert [r[1] for r in rows(sh.run("history --user deploy-role"))] == ["DetachVolume"]  # the role's name
    assert [r[1] for r in rows(sh.run("history --user ci-42"))] == ["DetachVolume"]        # or its session's name
    assert [r[1] for r in rows(sh.run("history --user 'b*'"))] == ["ModifyVolume"]
    assert [r[1] for r in rows(sh.run("history --interface terraform"))] == ["DetachVolume"]
    assert [r[1] for r in rows(sh.run("history --interface 'aws-*'"))] == ["DeleteVolume"]
    # Every name is matched here, on the one write stream: no lookup by user name (a CloudFS
    # user's own Username stream is thousands of reads deep; `--user` must agree with `history`).
    res = sh.run("history --user bob")
    assert [r[1] for r in rows(res)] == ["ModifyVolume"] and res.output["skipped"]["filter"] == 2
    res = sh.run("history --user nobody")
    assert res.ok and rows(res) == [] and res.output["skipped"]["filter"] == 3
    assert res.text == "Last 24h; us-east-1/; 3 not matching\nSource: AWS CloudTrail"  # an empty table says why
    assert len(trail_calls(f)) == 1   # all of it from the stream `history --user alice` read


def test_a_user_pattern_matches_an_arn_only_when_it_has_a_colon():
    """Every ARN starts with "arn:", so `--user 'a*'` must not reach the ARNs:
    it means the names that start with a. A pattern with a colon is an ARN's."""
    sh, f, _ = make_shell(world([
        event("DeleteVolume", 5, identity=user("bob"), resources=[VOLUME]),
        event("DetachVolume", 7, identity=role("deploy-role", "ci-42"), ua=UA["tf"], resources=[VOLUME]),
        event("ModifyVolume", 9, identity=user("alice"), resources=[VOLUME]),
    ]), start="/us-east-1")
    sh.startup()
    assert [r[1] for r in rows(sh.run("history --user 'a*'"))] == ["ModifyVolume"]
    assert [r[1] for r in rows(sh.run("history --user 'arn:*'"))] == ["DeleteVolume", "DetachVolume", "ModifyVolume"]
    assert [r[1] for r in rows(sh.run(f"history --user arn:aws:iam::{ACCOUNT}:user/bob"))] == ["DeleteVolume"]
    assert [r[1] for r in rows(sh.run("history --user '*:assumed-role/deploy-role/*'"))] == ["DetachVolume"]
    assert len(trail_calls(f)) == 1


def test_failed_attempts_are_counted_until_asked_for():
    sh, _, _ = make_shell(world([
        event("DeleteSecurityGroup", 5, ua=UA["cfn"], identity={**user("zhenning"), "invokedBy": "cloudformation.amazonaws.com"},
              resources=[("AWS::EC2::SecurityGroup", "sg-1")]),
        event("DeleteSecurityGroup", 6, ua=UA["cfn"], identity={**user("zhenning"), "invokedBy": "cloudformation.amazonaws.com"},
              resources=[("AWS::EC2::SecurityGroup", "sg-1")], error="Client.DependencyViolation"),
        event("RunInstances", 7, error="Client.InvalidLaunchTemplateId.NotFound", identity=role("Fleet", "s1", UA["fleet"]),
              ua=UA["fleet"]),
        event("RunInstances", 8, error="Client.InvalidLaunchTemplateId.NotFound", identity=role("Fleet", "s2", UA["fleet"]),
              ua=UA["fleet"]),
    ]), start="/us-east-1")
    sh.startup()
    res = sh.run("history ec2")
    assert [r[1:] for r in rows(res)] == [["DeleteSecurityGroup", "zhenning", "cloudformation.amazonaws.com", "sg-1"]]
    assert "\nLast 24h; us-east-1/ec2/; 3 failed not shown (--failed)\n" in res.text
    assert res.output["failed_attempts"] == {"RunInstances by Fleet via ec2fleet.amazonaws.com": 2,
                                             "DeleteSecurityGroup by zhenning via cloudformation.amazonaws.com": 1}
    res = sh.run("history ec2 --interface cloudformation")   # the domain's first label matches too
    assert [r[1:] for r in rows(res)] == [["DeleteSecurityGroup", "zhenning", "cloudformation.amazonaws.com", "sg-1"]]
    assert rows(sh.run("history ec2 --interface aws-cli")) == []
    assert rows(sh.run("history ec2 --interface cloud")) == []   # a label, not a prefix
    assert rows(sh.run("history ec2 --interface cloud")) == []   # a label, not a prefix
    res = sh.run("history ec2 --failed")
    assert header(res) == ["DATE-TIME", "ACTION", "USER", "INTERFACE", "RESOURCE", "ERROR"]
    assert [r[1:] for r in rows(res)] == [
        ["DeleteSecurityGroup", "zhenning", "cloudformation.amazonaws.com", "sg-1"],
        ["DeleteSecurityGroup", "zhenning", "cloudformation.amazonaws.com", "sg-1", "Client.DependencyViolation"],
        ["RunInstances", "Fleet", "ec2fleet.amazonaws.com", "Client.InvalidLaunchTemplateId.NotFound"],
        ["RunInstances", "Fleet", "ec2fleet.amazonaws.com", "Client.InvalidLaunchTemplateId.NotFound"],
    ]
    assert "failed not shown" not in res.text
    assert [a["error"] for a in res.output["actions"]] == [None, "Client.DependencyViolation",
                                                          "Client.InvalidLaunchTemplateId.NotFound",
                                                          "Client.InvalidLaunchTemplateId.NotFound"]


# --- the window ----------------------------------------------------------------
def test_since_and_until_take_durations_or_times():
    sh, f, _ = make_shell(world([
        event("DeleteVolume", 30, resources=[VOLUME]),
        event("CreateVolume", dt.timedelta(hours=30), resources=[VOLUME]),
        event("AttachVolume", dt.timedelta(days=9), resources=[VOLUME]),
    ]), start="/us-east-1")
    sh.startup()
    res = sh.run("history")
    assert [r[1] for r in rows(res)] == ["DeleteVolume"] and "Last 24h;" in res.text
    p = trail_calls(f)[-1]
    assert dt.timedelta(hours=23, minutes=59) <= p["EndTime"] - p["StartTime"] <= dt.timedelta(hours=24, seconds=1)
    res = sh.run("history --since 2d")
    assert [r[1] for r in rows(res)] == ["DeleteVolume", "CreateVolume"] and "Last 2d;" in res.text
    res = sh.run("history --since 10d --until 1d")
    assert [r[1] for r in rows(res)] == ["CreateVolume", "AttachVolume"] and res.text.startswith("DATE-TIME")
    assert re.search(r"\nFrom \d{4}-\d\d-\d\d \d\d:\d\d to \d{4}-\d\d-\d\d \d\d:\d\d; us-east-1/\n", res.text)
    start = (NOW - dt.timedelta(hours=31)).strftime("%Y-%m-%dT%H:%M:%SZ")
    res = sh.run(f"history --since {start}")
    assert [r[1] for r in rows(res)] == ["DeleteVolume", "CreateVolume"]
    assert res.output["window"]["start"] == start
    assert "bad time '1x'" in sh.run("history --since 1x").error
    assert "--since must be before --until" in sh.run("history --since 1h --until 2h").error
    assert "covers the last 90 days" in sh.run("history --since 91d").error
    assert "bad --limit" in sh.run("history --limit x").error
    assert "unknown option --nope" in sh.run("history --nope").error


# --- paging ---------------------------------------------------------------------
def test_limit_then_next_carries_on_without_reading_pages_twice():
    events = [event("DeleteVolume", i + 1, resources=[("AWS::EC2::Volume", f"vol-{i}")]) for i in range(7)]
    sh, f, _ = make_shell(world(events), start="/us-east-1", budget=50)
    sh.startup()
    res = sh.run("history --limit 3")
    assert [r[-1] for r in rows(res)] == ["vol-0", "vol-1", "vol-2"]
    assert "\nLast 24h; us-east-1/; more: history --next\n" in res.text
    assert len(trail_calls(f)) == 1 and res.output["more"] is True
    res = sh.run("history --next --limit 3")
    assert [r[-1] for r in rows(res)] == ["vol-3", "vol-4", "vol-5"]
    assert "more: history --next" in res.text and len(trail_calls(f)) == 1  # from the page in hand
    res = sh.run("history --next")
    assert [r[-1] for r in rows(res)] == ["vol-6"] and "more:" not in res.text
    res = sh.run("history --next")
    assert res.ok and rows(res) == [] and res.text == "Last 24h; us-east-1/; no more\nSource: AWS CloudTrail"
    err = sh.run("history --next --since 1h").error
    assert "--next carries on from the last history (/us-east-1, Last 24h), but this asks for the window Last 1h" in err
    assert "but this asks for the scope /us-east-1/ec2" in sh.run("history --next ec2").error
    assert "but this asks for --action Delete*" in sh.run("history --next --action 'Delete*'").error
    # The same line again, with --next added, carries on.
    sh.run("history --limit 2")
    res = sh.run("history --limit 2 --since 24h --next")
    assert res.ok and [r[-1] for r in rows(res)] == ["vol-2", "vol-3"]


def test_a_command_reads_at_most_the_page_cap_and_says_what_it_skipped():
    """A read is the newest 100 events, two pages, whatever they are; a stream
    that is all failures shows an empty table and says so, and every --next
    reads the next two pages."""
    noise = [event("RunInstances", dt.timedelta(seconds=10 * i), error="Client.InvalidLaunchTemplateId.NotFound",
                   ua=UA["fleet"], identity=role("AWSServiceRoleForEC2Fleet", f"s{i}", UA["fleet"]),
                   resources=[("AWS::EC2::Subnet", "subnet-1")]) for i in range(1, 601)]  # 100 minutes, every 10 s
    events = noise[:520] + [event("TerminateInstances", dt.timedelta(seconds=5205),
                                  resources=[("AWS::EC2::Instance", "i-1")])] + noise[520:]
    sh, f, _ = make_shell(world(events), start="/us-east-1", budget=50)
    sh.startup()
    res = sh.run("history ec2")
    assert res.ok, res.error
    assert len(trail_calls(f)) == 2 and rows(res) == []
    assert res.text == ("Last 24h; us-east-1/ec2/; 100 failed not shown (--failed); more: history --next\n"
                        "Source: AWS CloudTrail")
    assert res.output["scanned"] == 100 and res.output["pages"] == 2 and res.output["exhausted"] is False
    assert res.output["failed_attempts"] == {"RunInstances by AWSServiceRoleForEC2Fleet via ec2fleet.amazonaws.com": 100}
    for n in range(4):              # pages 3 to 10: still failures, two pages a --next
        res = sh.run("history --next")
        assert rows(res) == [] and len(trail_calls(f)) == 4 + 2 * n and res.output["more"]
        assert f"{200 + 100 * n} failed not shown (--failed); more: history --next" in res.text
    res = sh.run("history --next")  # pages 11 and 12: the one success is on page 11
    assert [r[1] for r in rows(res)] == ["TerminateInstances"] and len(trail_calls(f)) == 12
    assert "more:" in res.text and res.output["exhausted"] is False
    res = sh.run("history --next")  # page 13: the window ends
    assert rows(res) == [] and len(trail_calls(f)) == 13 and res.output["exhausted"] is True and "no more" in res.text


def test_the_request_budget_ends_the_paging_with_a_note_not_an_error():
    events = [event("RunInstances", i, error="X", ua=UA["fleet"], identity=role("Fleet", f"s{i}", UA["fleet"]))
              for i in range(1, 301)]
    sh, f, _ = make_shell(world(events), start="/us-east-1", budget=1)
    sh.startup()
    res = sh.run("history ec2")  # one page of the two a cold read wants
    assert res.ok, res.error
    assert len(trail_calls(f)) == 1 and res.output["scanned"] == 50
    assert "; 50 failed not shown (--failed); request budget used up; more: history --next\n" in res.text
    res = sh.run("history --next")  # one more page, under the same budget
    assert res.ok and res.output["scanned"] == 100 and "request budget used up" in res.text and res.output["more"]
    for _ in range(4):              # pages 3 to 6: the window ends, and the note goes with it
        res = sh.run("history --next")
    assert res.ok and res.output["scanned"] == 300 and res.output["exhausted"] is True and not res.output["more"]
    assert "request budget used up" not in res.text and "no more" in res.text
    for _ in range(4):              # pages 3 to 6: the window ends, and the note goes with it
        res = sh.run("history --next")
    assert res.ok and res.output["scanned"] == 300 and res.output["exhausted"] is True and not res.output["more"]
    assert "request budget used up" not in res.text and "no more" in res.text


def test_denied_and_errors_read_like_the_shell_s():
    def setup(f):
        world([])(f)
        f.on("cloudtrail", "LookupEvents", lambda r, p: (_ for _ in ()).throw(
            client_error("AccessDeniedException", "not authorized to perform: cloudtrail:LookupEvents", "LookupEvents")))

    sh, _, _ = make_shell(setup, start="/us-east-1")
    sh.startup()
    res = sh.run("history ec2")
    assert not res.ok and res.error == "/us-east-1/ec2: Permission denied (needs cloudtrail:LookupEvents)"
    assert "AccessDeniedException" in res.detail
    assert "nothing to carry on from" in sh.run("history --next").error


def test_the_allowlist_admits_lookup_events_and_nothing_else_of_cloudtrail():
    from cloudfs.guard import default_allowlist

    allowed = default_allowlist()
    assert ("cloudtrail", "LookupEvents") in allowed
    assert not any(s == "cloudtrail" and op != "LookupEvents" for s, op in allowed)
    assert trail.OPERATIONS <= allowed


# --- reading one event -------------------------------------------------------------
@pytest.mark.parametrize("ua, identity, word", [
    (UA["cli"], user("a"), "aws-cli"),
    (UA["tf"], user("a"), "terraform"),                      # Terraform before the Go SDK it embeds
    (UA["boto"], user("a"), "boto3"),
    ("[" + UA["cli"] + "]", user("a"), "aws-cli"),           # S3 brackets the string
    (UA["browser"], user("a"), "console"),
    ("console.amazonaws.com", user("a"), "console"),
    ("cloudformation.amazonaws.com", {**user("a"), "invokedBy": "cloudformation.amazonaws.com"}, "cloudformation.amazonaws.com"),
    ("ec2fleet.amazonaws.com", role("Fleet", "s", "ec2fleet.amazonaws.com"), "ec2fleet.amazonaws.com"),
    ("aws-sdk-go-v2/1.41.7 ua/2.1 os/linux", user("a"), "aws-sdk-go"),
    ("aws-sdk-java/2.20.0 Linux/5.10", user("a"), "aws-sdk-java"),
    ("aws-cdk/2.100.0 ...", user("a"), "cdk"),
    ("cloudfs/0.1 Boto3/1.43", user("a"), "cloudfs"),
    ("Custom Tool/1.0", user("a"), "custom"),
    (None, user("a"), "?"),
])
def test_interface_words(ua, identity, word):
    assert interface_of(ua, identity) == word


def test_actor_words():
    assert actor(user("archit"), "archit")[0] == "archit"
    who, session, names = actor(role("infra-deployer", "aws-go-sdk-1793"), "aws-go-sdk-1793")
    assert (who, session) == ("infra-deployer", "aws-go-sdk-1793") and {"infra-deployer", "aws-go-sdk-1793"} <= set(names)
    assert actor(role("AWSReservedSSO_Admin_abc", "alice@example.com"), "alice@example.com")[0] == "alice@example.com"
    assert actor({"type": "Root", "arn": f"arn:aws:iam::{ACCOUNT}:root"}, None)[0] == "root"
    assert actor({"type": "AWSService", "invokedBy": "backup.amazonaws.com"}, None)[0] == "backup"
    assert actor({"type": "AWSAccount", "accountId": "111"}, None)[0] == "account 111"
    assert actor({"type": "Unknown"}, "someone")[0] == "someone"
    # EC2's own housekeeping after a termination: no type, only the account and the service.
    assert actor({"accountId": ACCOUNT, "invokedBy": "ec2.amazonaws.com"}, None)[0] == "ec2"
    assert interface_of("ec2.amazonaws.com", {"accountId": ACCOUNT, "invokedBy": "ec2.amazonaws.com"}) == "ec2.amazonaws.com"


def test_parse_event_and_short_names():
    e = event("CreateRole", 5, source="iam.amazonaws.com", ua=UA["tf"],
              resources=[("AWS::IAM::Role", f"arn:aws:iam::{ACCOUNT}:role/deploy"), ("AWS::IAM::Role", "deploy"),
                         ("AWS::IAM::Role", "AROA123")])
    a = parse_event(e)
    assert (a.action, a.user, a.interface, a.source, a.ok, a.read_only) == ("CreateRole", "alice", "terraform", "iam", True, False)
    assert a.resource() == "deploy +1" and a.time.tzinfo is not None
    assert short_name(f"https://sqs.us-east-1.amazonaws.com/{ACCOUNT}/orders") == "orders"
    assert short_name(f"arn:aws:sns:us-east-1:{ACCOUNT}:alerts") == "alerts"
    assert short_name(f"arn:aws:dynamodb:us-east-1:{ACCOUNT}:table/users") == "users"
    assert short_name("vol-1") == "vol-1"
    a = parse_event(event("RunInstances", 5, resources=[("AWS::EC2::Subnet", "subnet-1"), ("AWS::EC2::Instance", "i-1")]))
    assert a.resource() == "i-1 +1"  # the action's noun wins over the order listed
    assert a.resource("AWS::EC2::Subnet") == "subnet-1 +1"  # unless the scope's type is asked for
    j = a.to_json()
    assert set(j) >= {"time", "action", "user", "interface", "resource", "resources", "source", "region", "event_id",
                      "error", "identity", "user_agent"}
    # An event whose JSON cannot be read still makes a row from the summary fields.
    e = event("DeleteVolume", 5, resources=[VOLUME])
    e["CloudTrailEvent"] = "{not json"
    a = parse_event(e)
    assert (a.action, a.user, a.interface, a.source) == ("DeleteVolume", "alice", "?", "ec2")


def test_an_event_without_resources_names_them_from_its_request():
    """CloudTrail leaves `Resources` empty for some calls (DeleteFleets, seen in
    a fleet delete can omit the individual resources). The
    request's id, name, ARN and URL parameters name them instead; filters and
    tags in the request do not."""
    e = event("DeleteFleets", 5)
    j = json.loads(e["CloudTrailEvent"])
    j["requestParameters"] = {"DeleteFleetsRequest": {
        "FleetId": [{"tag": 1, "content": "fleet-3f0839ea-3212-4814-8ca1-2146524d9a4b"},
                    {"tag": 2, "content": "fleet-1d6512ff-fed8-40c4-b5b0-b4a1c2d3e4f5"}],
        "TerminateInstances": False,
        "TagSpecification": [{"Tag": [{"Key": "Name", "Value": "not-a-resource"}]}],
        "Filter": [{"Name": "state", "Value": ["active"]}]}}
    e["CloudTrailEvent"] = json.dumps(j)
    a = parse_event(e)
    assert a.resources == [("AWS::EC2::Fleet", "fleet-3f0839ea-3212-4814-8ca1-2146524d9a4b"),
                           ("AWS::EC2::Fleet", "fleet-1d6512ff-fed8-40c4-b5b0-b4a1c2d3e4f5")]
    assert a.resource() == "fleet-3f0839ea-3212-4814-8ca1-2146524d9a4b +1"
    # The older EC2 shape, and another service's plain names.
    e = event("TerminateInstances", 5)
    j = json.loads(e["CloudTrailEvent"])
    j["requestParameters"] = {"instancesSet": {"items": [{"instanceId": "i-0123456789abcdef0"}]}}
    e["CloudTrailEvent"] = json.dumps(j)
    assert parse_event(e).resources == [("AWS::EC2::Instance", "i-0123456789abcdef0")]
    e = event("DeleteFunction", 5, source="lambda.amazonaws.com")
    j = json.loads(e["CloudTrailEvent"])
    j["requestParameters"] = {"functionName": "orders-worker", "qualifier": "3"}
    e["CloudTrailEvent"] = json.dumps(j)
    assert parse_event(e).resources == [("AWS::Lambda::Function", "orders-worker")]
    # What CloudTrail does list wins: the request is read only when it lists nothing.
    e = event("DeleteVolume", 5, resources=[VOLUME])
    j = json.loads(e["CloudTrailEvent"])
    j["requestParameters"] = {"volumeId": "vol-other"}
    e["CloudTrailEvent"] = json.dumps(j)
    assert parse_event(e).resources == [VOLUME]


def test_default_limit_is_a_page_or_less():
    assert 0 < DEFAULT_LIMIT <= trail.PAGE


def test_next_carries_on_from_a_session_file_in_another_process():
    """exec --session: the memo is JSON, saved with the working directory, and
    a fresh shell restored from it carries on without reading pages twice."""
    events = [event("DeleteVolume", i + 1, resources=[("AWS::EC2::Volume", f"vol-{i}")]) for i in range(5)]
    sh, _, _ = make_shell(world(events), start="/us-east-1", budget=50)
    sh.startup()
    res = sh.run("history --limit 2")
    assert [r[-1] for r in rows(res)] == ["vol-0", "vol-1"]
    saved = json.loads(json.dumps({"cwd": sh.cwd, "prev": sh.prev, "memo": sh.memo}))  # what cli.py writes
    assert len(json.dumps(saved)) < 2000  # a position, not the events: those are in the index
    sh2, f2, _ = make_shell(world(events), start="/us-east-1", budget=50, index=sh.ctx.index)  # the same index file
    sh2.restore(saved["cwd"], saved["prev"], saved["memo"])
    res = sh2.run("history --next --limit 2")
    assert [r[-1] for r in rows(res)] == ["vol-2", "vol-3"] and "more: history --next" in res.text
    assert trail_calls(f2) == []  # from the page the first process read, kept in the index
    res = sh2.run("history --next")
    assert [r[-1] for r in rows(res)] == ["vol-4"] and res.output["exhausted"] is True
    assert json.dumps(sh2.memo)  # still JSON-able after the run
    # With a cold index (deleted, or another machine), --next reads the window again and carries on.
    sh4, f4, _ = make_shell(world(events), start="/us-east-1", budget=50)
    sh4.restore(saved["cwd"], saved["prev"], saved["memo"])
    res = sh4.run("history --next --limit 2")
    assert [r[-1] for r in rows(res)] == ["vol-2", "vol-3"] and len(trail_calls(f4)) == 1
    sh3, _, _ = make_shell(world(events), start="/us-east-1")
    sh3.restore("/us-east-1", None, {})
    assert "nothing to carry on from" in sh3.run("history --next").error


def test_next_reads_its_window_again_when_another_session_narrowed_the_stream():
    """The stored stream is the region's, shared by every session on the index.
    Another session's `history --since 25m --refresh` replaces it with one that
    ends 25 minutes back: --next must not read that as the end of its own 24 h."""
    events = [event("DeleteVolume", 10 * (i + 1), resources=[("AWS::EC2::Volume", f"vol-{i}")]) for i in range(10)]
    sh, f, _ = make_shell(world(events), start="/us-east-1", budget=50)
    sh.startup()
    assert [r[-1] for r in rows(sh.run("history --limit 3"))] == ["vol-0", "vol-1", "vol-2"]
    other, _, _ = make_shell(world(events), start="/us-east-1", budget=50, index=sh.ctx.index)
    other.startup()
    assert [r[-1] for r in rows(other.run("history --since 25m --refresh"))] == ["vol-0", "vol-1"]
    n = len(trail_calls(f))
    res = sh.run("history --next --limit 3")
    assert [r[-1] for r in rows(res)] == ["vol-3", "vol-4", "vol-5"] and "more: history --next" in res.text
    assert len(trail_calls(f)) == n + 1   # its own window, read again from the top
    res = sh.run("history --next --limit 10")
    assert [r[-1] for r in rows(res)] == ["vol-6", "vol-7", "vol-8", "vol-9"] and "more:" not in res.text


def test_a_cold_read_fills_the_stream_before_any_filter():
    """The first read of a stream is its newest 100 events, two pages (or the
    window ends), whatever the command asked, so every later filter on the
    stream is answered from the cache."""
    noise = [event("RunInstances", i, error="X", ua=UA["fleet"], identity=role("Fleet", f"s{i}", UA["fleet"]))
             for i in range(1, 51)]
    good = [event("DeleteVolume", 50 + i, resources=[("AWS::EC2::Volume", f"vol-{i}")],
                  **({"identity": user("bob"), "ua": UA["boto"]} if i % 3 == 0 else {})) for i in range(1, 151)]
    events = noise + good  # 200 events: a page of failures, then three of successes
    sh, f, _ = make_shell(world(events), start="/us-east-1", budget=50)
    sh.startup()
    res = sh.run("history ec2")  # twenty rows asked; two pages read: 50 failures and 50 successes are in
    assert len(rows(res)) == 20 and len(trail_calls(f)) == 2 and res.output["cache"]["events"] == 100
    assert res.output["more"] and res.output["skipped"]["failed"] == 50
    for line in ("history ec2", "history ec2 --action 'Delete*'", "history --user 'b*'", "history ec2 -l",
                 "history --interface boto3", "history ec2 --limit 1", "history --interface terraform"):
        res = sh.run(line)
        assert res.ok and len(trail_calls(f)) == 2 and res.output["cache"]["from_cache"], line
    assert len(rows(sh.run("history --interface boto3 --limit 50"))) == 16  # of the 50 cached successes
    assert rows(sh.run("history --interface terraform")) == []
    assert len(rows(sh.run("history ec2"))) == 20 and len(trail_calls(f)) == 2
    res = sh.run("history --next --limit 100")  # carries on from `history ec2`: 30 in hand, two pages for the rest
    assert len(rows(res)) == 100 and len(trail_calls(f)) == 4 and res.output["exhausted"]
    # A quiet stream: every event a success, so the fill is reached after two pages.
    quiet = [event("DeleteVolume", i + 1, resources=[("AWS::EC2::Volume", f"vol-{i}")]) for i in range(600)]
    sh, f, _ = make_shell(world(quiet), start="/us-east-1", budget=50)
    sh.startup()
    res = sh.run("history")
    assert len(rows(res)) == DEFAULT_LIMIT == 20 and len(trail_calls(f)) == 2 and res.output["more"]
    assert res.output["cache"]["events"] == 100
    res = sh.run("history --next --limit 100")
    assert [r[-1] for r in rows(res)][0] == "vol-20" and len(rows(res)) == 100 and len(trail_calls(f)) == 4


def test_long_lists_every_resource_and_readable_names_win():
    sh, _, _ = make_shell(world([
        event("RunInstances", 5, resources=[("AWS::EC2::VPC", "vpc-1"), ("AWS::EC2::Ami", "ami-1"),
                                            ("AWS::EC2::Instance", "i-1"), ("AWS::EC2::SecurityGroup", "default"),
                                            ("AWS::EC2::SecurityGroup", "sg-1"), ("AWS::EC2::Subnet", "subnet-1")]),
        event("CreateRole", 6, source="iam.amazonaws.com", ua=UA["tf"],
              resources=[("AWS::IAM::Role", "AROAYS2NWBKC2CW6ZMSZI"), ("AWS::IAM::Role", f"arn:aws:iam::{ACCOUNT}:role/deploy"),
                         ("AWS::IAM::Role", "deploy")]),
    ]), start="/us-east-1")
    sh.startup()
    res = sh.run("history")
    assert [r[-1] for r in rows(res)] == ["i-1 +5", "deploy +1"]  # the id for EC2, the name for IAM, never the AROA id
    res = sh.run("history -l")
    lines = res.text.splitlines()
    assert lines[2] == "    vpc-1 (VPC), ami-1 (Ami), i-1 (Instance), default (SecurityGroup), sg-1 (SecurityGroup), subnet-1 (Subnet)"
    assert lines[4] == "    AROAYS2NWBKC2CW6ZMSZI (Role), deploy (Role), deploy (Role)"
    assert rows(res) == rows(sh.run("history"))  # the table itself is unchanged
    assert sh.run("history --long").ok


def test_a_throttled_page_is_tried_once_more():
    calls = {"n": 0}
    events = [event("DeleteVolume", 5, resources=[VOLUME])]

    def setup(f):
        world(events)(f)
        inner = lookup_events(events)

        def flaky(region, p):
            calls["n"] += 1
            if calls["n"] == 1:
                raise client_error("ThrottlingException", "Rate exceeded", "LookupEvents")
            return inner(region, p)

        f.on("cloudtrail", "LookupEvents", flaky)

    sh, _, _ = make_shell(setup, start="/us-east-1")
    sh.startup()
    res = sh.run("history")
    assert res.ok and [r[1] for r in rows(res)] == ["DeleteVolume"] and calls["n"] == 2


# --- the cache -----------------------------------------------------------------
def test_the_same_scope_asked_again_costs_nothing_for_three_minutes():
    sh, f, _ = make_shell(world([
        event("DeleteVolume", 5, resources=[VOLUME]),
        event("DeleteBucket", 10, source="s3.amazonaws.com", resources=[BUCKET]),
        event("CreateVolume", 30, identity=user("bob"), ua=UA["boto"], resources=[VOLUME]),
    ]), start="/us-east-1")
    sh.startup()
    res = sh.run("history ec2")
    assert [r[1] for r in rows(res)] == ["DeleteVolume", "CreateVolume"] and len(trail_calls(f)) == 1
    assert res.output["cache"]["from_cache"] is False
    for line in ("history ec2 -l", "history ec2 --json", "history ec2 --interface boto3", "history ec2 --user bob",
                 "history ec2 --action 'Create*'", "history ec2 --limit 1", "history --next", "history",
                 "history --action 'Delete*'", "history ec2/volumes/vol-1 --action DeleteVolume --json"):
        res = sh.run(line)
        assert res.ok, (line, res.error)
    assert len(trail_calls(f)) == 1  # one stream a region: every path and flag was answered from it
    assert [attribute(p) for p in trail_calls(f)] == [("ReadOnly", "false")]
    res = sh.run("history --interface boto3")
    assert [r[1] for r in rows(res)] == ["CreateVolume"] and res.output["cache"]["from_cache"] is True
    assert res.output["cache"]["events"] == 3 and res.output["cache"]["read_at"].endswith("Z")
    assert sh.ctx.cache_reads  # --debug would say "answered from the cache, read Ns ago"


def test_a_window_inside_the_cached_one_is_served_and_a_wider_one_reads_again():
    sh, f, _ = make_shell(world([
        event("DeleteVolume", 30, resources=[VOLUME]),
        event("CreateVolume", dt.timedelta(hours=30), resources=[VOLUME]),
        event("AttachVolume", dt.timedelta(days=9), resources=[VOLUME]),
    ]), start="/us-east-1")
    sh.startup()
    res = sh.run("history --since 7d")
    assert [r[1] for r in rows(res)] == ["DeleteVolume", "CreateVolume"] and len(trail_calls(f)) == 1
    res = sh.run("history")  # the last 24 h: inside the 7 d stream
    assert [r[1] for r in rows(res)] == ["DeleteVolume"] and len(trail_calls(f)) == 1 and res.output["scanned"] == 1
    res = sh.run("history --since 2d --until 1d")
    assert [r[1] for r in rows(res)] == ["CreateVolume"] and len(trail_calls(f)) == 1
    res = sh.run("history --since 30d")  # further back than the stream was asked for: a new one
    assert [r[1] for r in rows(res)] == ["DeleteVolume", "CreateVolume", "AttachVolume"] and len(trail_calls(f)) == 2
    res = sh.run("history --since 7d")  # inside the 30 d stream now
    assert [r[1] for r in rows(res)] == ["DeleteVolume", "CreateVolume"] and len(trail_calls(f)) == 2


def test_a_window_the_cached_pages_never_reached_is_read_not_answered_empty():
    """A time window outside the cached pages needs its own lookup."""
    recent = [event("DeleteVolume", i + 1, resources=[("AWS::EC2::Volume", f"vol-{i}")]) for i in range(150)]
    old = [event("DeleteBucket", dt.timedelta(days=3), source="s3.amazonaws.com", resources=[BUCKET])]
    sh, f, _ = make_shell(world(recent + old), start="/us-east-1", budget=50)
    sh.startup()
    res = sh.run("history --since 7d")
    assert len(trail_calls(f)) == 2 and res.output["cache"]["events"] == 100   # the last 100 minutes
    res = sh.run("history --since 7d --until 30m --limit 100")   # ends within what was loaded: the cache answers
    assert res.output["cache"]["from_cache"] is True and len(trail_calls(f)) == 2
    shown = [r[-1] for r in rows(res)]
    assert len(shown) > 50 and not {"vol-0", "vol-10", "vol-20"} & set(shown) and res.output["more"]
    asked = dt.datetime.now(dt.UTC)  # not NOW: a full run can get here minutes after this file was loaded
    res = sh.run("history --since 7d --until 2d")
    assert [r[1] for r in rows(res)] == ["DeleteBucket"]
    assert len(trail_calls(f)) == 3 and res.output["cache"]["from_cache"] is False
    p = trail_calls(f)[-1]
    assert asked - p["EndTime"] >= dt.timedelta(days=2) - dt.timedelta(minutes=1)   # the window, asked server-side


def test_the_cache_expires_refresh_rereads_and_clear_drops_it(monkeypatch):
    sh, f, _ = make_shell(world([event("DeleteVolume", 5, resources=[VOLUME])]), start="/us-east-1")
    sh.startup()
    assert sh.run("history ec2").ok and len(trail_calls(f)) == 1
    assert sh.run("history ec2").ok and len(trail_calls(f)) == 1
    assert sh.run("history ec2 --refresh").ok and len(trail_calls(f)) == 2
    real = trail.time.time
    monkeypatch.setattr(trail.time, "time", lambda: real() + trail.TTL + 1)
    res = sh.run("history ec2")
    assert res.ok and len(trail_calls(f)) == 3 and res.output["cache"]["from_cache"] is False
    monkeypatch.setattr(trail.time, "time", real)
    assert sh.run("history ec2").ok and len(trail_calls(f)) == 3
    assert sh.run("clear").ok
    assert sh.run("history ec2").ok and len(trail_calls(f)) == 4
    assert trail.TTL == 180.0


def test_expired_streams_are_swept_when_a_page_is_stored(monkeypatch):
    sh, _, _ = make_shell(world([
        event("DeleteVolume", 5, resources=[VOLUME]),
        event("ModifyVolume", 9, identity=user("bob"), ua=UA["boto"], resources=[VOLUME]),
    ]), start="/us-east-1")
    sh.startup()
    assert sh.run("history ec2").ok and sh.run("history /us-west-2").ok
    keys = lambda: sorted(sh.ctx.index.kv_items(trail.KV_PREFIX))
    assert keys() == ["trail|us-east-1|ReadOnly=false", "trail|us-west-2|ReadOnly=false"]
    real = trail.time.time
    monkeypatch.setattr(trail.time, "time", lambda: real() + trail.TTL + 1)
    assert sh.run("history ec2").ok  # expired: read again, and the other expired stream is swept
    assert keys() == ["trail|us-east-1|ReadOnly=false"]
    assert sh.ctx.index.kv_get("trail|us-east-1|ReadOnly=false")["pages"] == 1
