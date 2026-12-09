"""What a type schema says about writes (cloudfs/write/schema.py). No AWS."""

from __future__ import annotations

import time

import pytest

from schema_examples import example
from cloudfs.write.schema import NoSchema, collect, load, strip
from fakes import FakeCloudControl, client_error, make_shell


def test_a_type_without_an_update_handler_has_nothing_mutable():
    s = example("AWS::EC2::KeyPair")
    assert not s.updatable
    assert s.mutability(("Tags",)) == "create-only"
    assert s.has("delete") and not s.has("update")


def test_name_property():
    assert example("AWS::Logs::LogGroup").name_property() == "LogGroupName"   # the identifier itself
    assert example("AWS::SQS::Queue").name_property() == "QueueName"          # a create-only *Name
    assert example("AWS::EC2::SecurityGroup").name_property() == "GroupName"
    assert example("AWS::EC2::Volume").name_property() is None                # AWS names it
    assert example("AWS::EC2::Instance").name_property() is None


def test_the_handlers_permissions_are_the_iam_actions_a_write_needs():
    s = example("AWS::SQS::Queue")
    assert "sqs:DeleteQueue" in s.permissions("delete") and "sqs:CreateQueue" in s.permissions("create")
    assert s.permissions("nope") == []


def test_strip_and_collect_follow_pointers_through_arrays():
    doc = {"A": 1, "L": [{"Id": "x", "K": 1}, {"Id": "y", "K": 2}], "O": {"In": {"Arn": "a", "V": 3}}}
    assert strip([("A",), ("L", "Id"), ("O", "In", "Arn")], doc) == {"L": [{"K": 1}, {"K": 2}], "O": {"In": {"V": 3}}}
    assert collect(doc, ("L", "Id")) == ["x", "y"] and collect(doc, ("O", "In", "V")) == [3]
    assert doc["L"][0]["Id"] == "x"  # the original is untouched


# Regional lookup and cache behaviour
def session(setup=None):
    sh, f, _ = make_shell(setup)
    return sh.ctx, f


def describes(f) -> int:
    return sum(1 for s, _, op, _ in f.calls if (s, op) == ("cloudformation", "DescribeType"))


def test_load_reads_the_regions_schema_once_and_caches_the_document(tmp_path):
    ctx, f = session(lambda f: FakeCloudControl(f))
    s = load(ctx, "us-west-2", "AWS::SQS::Queue", cache=tmp_path)
    assert s.source == "DescribeType in us-west-2" and s.type_name == "AWS::SQS::Queue" and len(s.hash) == 16
    assert (tmp_path / "us-west-2" / "AWS-SQS-Queue.json").exists()
    again = load(ctx, "us-west-2", "AWS::SQS::Queue", cache=tmp_path)
    assert again.source == "DescribeType in us-west-2 (cached)" and again.hash == s.hash
    assert describes(f) == 1
    load(ctx, "us-east-1", "AWS::SQS::Queue", cache=tmp_path)  # another region is another schema
    assert describes(f) == 2


def test_a_cached_schema_older_than_a_day_is_read_again(tmp_path):
    ctx, f = session(lambda f: FakeCloudControl(f))
    load(ctx, "us-east-1", "AWS::SQS::Queue", cache=tmp_path)
    file = tmp_path / "us-east-1" / "AWS-SQS-Queue.json"
    old = time.time() - 25 * 3600
    import os

    os.utime(file, (old, old))
    assert load(ctx, "us-east-1", "AWS::SQS::Queue", cache=tmp_path).source == "DescribeType in us-east-1"
    assert describes(f) == 2


def test_a_region_that_does_not_offer_the_type_is_believed(tmp_path):
    def setup(f):
        f.on("cloudformation", "DescribeType",
             lambda r, p: (_ for _ in ()).throw(client_error("TypeNotFoundException", "cannot be found", "DescribeType")))

    ctx, _ = session(setup)
    with pytest.raises(NoSchema, match="AWS::SQS::Queue is not a type Cloud Control offers in us-east-1"):
        load(ctx, "us-east-1", "AWS::SQS::Queue", cache=tmp_path)  # never the us-east-1 copy in its place


def test_unavailable_schema_is_reported_and_never_cached(tmp_path):
    def denied(f):
        f.on("cloudformation", "DescribeType",
             lambda r, p: (_ for _ in ()).throw(client_error("AccessDenied", "no", "DescribeType", 403)))

    for setup in (None, denied):  # a session with no DescribeType at all (a replay), and one denied it
        ctx, _ = session(setup)
        with pytest.raises(NoSchema, match="could not be read"):
            load(ctx, "us-east-1", "AWS::SQS::Queue", cache=tmp_path)
        assert not (tmp_path / "us-east-1").exists()
    ctx, _ = session()
    with pytest.raises(NoSchema, match="no schema for AWS::No::Such"):
        load(ctx, "us-east-1", "AWS::No::Such", cache=tmp_path)
