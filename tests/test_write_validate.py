"""The arguments of a Cloud Control write, checked before sending (cloudfs/write/validate.py). No AWS."""

from __future__ import annotations

import json

from schema_examples import EXAMPLES, example
from cloudfs.write import template as tpl
from cloudfs.write import validate
from cloudfs.write.schema import Schema


URL = "https://sqs.us-east-2.amazonaws.com/123456789012/q"


def found(op: str, args: dict, current: dict | None = None) -> list[tuple[str, str, str]]:
    """(level, source, start of the message) of each finding."""
    args = {k: json.dumps(v) if k in ("DesiredState", "PatchDocument") and not isinstance(v, str) else v
            for k, v in args.items()}
    schema = example(args["TypeName"] if args.get("TypeName") in EXAMPLES else "AWS::SQS::Queue")
    return [(f["level"], f["source"], f["message"][:44]) for f in validate.findings(op, args, current, schema=schema)]


def test_the_call_is_checked_with_boto3s_model():
    assert found("create", {"TypeName": "AWS::SQS::Queue", "DesiredState": {}}) == []
    r = found("create", {"TypeName": 5, "Nope": 1})
    assert ("error", "boto3 model", 'Missing required parameter in input: "Desire') in r
    assert ("error", "boto3 model", 'Unknown parameter in input: "Nope", must be ') in r
    assert ("error", "boto3 model", "Invalid type for parameter TypeName, value: ") in r
    # what the model states and botocore does not apply: maximum lengths, patterns
    assert found("delete", {"TypeName": "AWS::SQS::Queue", "Identifier": "x" * 2000}) == [
        ("error", "boto3 model", "2000 characters, the maximum is 1024")]
    assert found("delete", {"TypeName": "sqs queue", "Identifier": "x"})[0][:2] == ("error", "boto3 model")
    # DesiredState is a string to this model: an object is a type error
    assert found("create", {"TypeName": "AWS::SQS::Queue", "DesiredState": "x"})[0][1] == "json"


def test_a_desired_state_is_checked_with_the_type_schema():
    ok = {"QueueName": "q", "VisibilityTimeout": 45, "Tags": [{"Key": "a", "Value": "b"}]}
    assert found("create", {"TypeName": "AWS::SQS::Queue", "DesiredState": ok}) == []
    bad = {"QueueName": 5, "VisibilityTimeOut": 45, "Tags": [{"Key": "a"}], "Arn": "x"}
    assert found("create", {"TypeName": "AWS::SQS::Queue", "DesiredState": bad}) == [
        ("error", "type schema", "not a property here: 'VisibilityTimeOut' (di"),   # (did you mean VisibilityTimeout?)
        ("error", "type schema", "5 is not of type 'string'"),
        ("error", "type schema", "'Value' is a required property"),
        ("warning", "type schema lists", "read-only: AWS sets it. Cloud Control accept"),   # accepted and ignored
    ]
    assert found("create", {"TypeName": "AWS::SSM::Parameter", "DesiredState": {"Type": "Secret"}}) == [
        ("error", "type schema", "'Value' is a required property"),
        ("error", "type schema", "'Secret' is not one of ['String', 'StringLis"),
    ]
    assert validate.findings("create", {"TypeName": "AWS::SQS::Queue", "DesiredState": "{}"}, schema=example("AWS::SQS::Queue")) == []


def test_the_schema_given_is_the_one_checked_against():
    """Write mode validates properties against the schema from its own region."""
    raw = json.loads(json.dumps(example("AWS::SQS::Queue").raw))
    del raw["properties"]["DelaySeconds"]
    older = Schema(raw, "DescribeType in eu-south-9")
    args = {"TypeName": "AWS::SQS::Queue", "DesiredState": json.dumps({"DelaySeconds": 5})}
    assert validate.findings("create", args, schema=example("AWS::SQS::Queue")) == []
    r = validate.findings("create", args, schema=older)
    assert r[0]["level"] == "error" and "DelaySeconds" in r[0]["message"]


def test_aws_java_style_patterns_are_applied():
    """`^[\\p{L}\\p{Z}\\p{N}\\-_.:=@'|]+$` is not a pattern Python's re takes;
    the regex module does, so the value is really checked."""
    def name_findings(name: str) -> list[str]:
        r = validate.findings("create", {"TypeName": "AWS::Connect::DataTable", "DesiredState": json.dumps({"Name": name})},
                              schema=example("AWS::Connect::DataTable"))
        return [f["message"] for f in r if f["at"] == "DesiredState/Name"]

    assert name_findings("Ünïcode name 1") == []
    assert len(name_findings("no#hash")) == 1 and "does not match" in name_findings("no#hash")[0]


def test_a_patch_is_checked_operation_by_operation():
    ok = [{"op": "test", "path": "/VisibilityTimeout", "value": 30}, {"op": "replace", "path": "/VisibilityTimeout", "value": 45},
          {"op": "add", "path": "/Tags/-", "value": {"Key": "a", "Value": "b"}}]
    assert found("update", {"TypeName": "AWS::SQS::Queue", "Identifier": URL, "PatchDocument": ok}) == []
    bad = [{"op": "replace", "path": "/QueueName", "value": "q2"}, {"op": "add", "path": "/Arn", "value": "x"},
           {"op": "replace", "path": "/VisibilityTimeout", "value": "45"}, {"op": "replace", "path": "/Nope", "value": 1},
           {"op": "add", "path": "/Tags/0", "value": {"Key": "a"}}, {"op": "replace", "path": "/DelaySeconds"},
           {"op": "test", "path": "/QueueName", "value": "q"}]          # testing a create-only value is fine
    assert found("update", {"TypeName": "AWS::SQS::Queue", "Identifier": URL, "PatchDocument": bad}) == [
        ("error", "type schema lists", "create-only: Cloud Control refuses the updat"),
        ("error", "type schema lists", "read-only: Cloud Control refuses the update "),
        ("error", "type schema", "'45' is not of type 'integer'"),
        ("error", "type schema", "Nope is not a property of AWS::SQS::Queue"),
        ("error", "type schema", "'Value' is a required property"),
        ("error", "json patch", "replace needs a value"),
    ]
    assert found("update", {"TypeName": "AWS::SQS::Queue", "Identifier": URL, "PatchDocument": [{"op": "swap", "path": "/A"}]}) == [
        ("error", "json patch", "not an RFC 6902 patch: Unknown operation 'sw")]
    assert found("update", {"TypeName": "AWS::SQS::Queue", "Identifier": URL, "PatchDocument": {"op": "add"}})[0][1] == "json"
    # a free-form object (a policy document) may hold any key below it
    policy = [{"op": "replace", "path": "/RedrivePolicy/maxReceiveCount", "value": 3}]
    assert found("update", {"TypeName": "AWS::SQS::Queue", "Identifier": URL, "PatchDocument": policy}) == []


def test_a_type_without_the_handler_cannot_do_the_operation():
    r = found("update", {"TypeName": "AWS::EC2::KeyPair", "Identifier": "k", "PatchDocument": [{"op": "test", "path": "/KeyName", "value": "k"}]})
    assert r == [("error", "type schema lists", "AWS::EC2::KeyPair has no update handler: Clo")]


def test_with_the_current_properties_the_patch_is_applied():
    args = {"TypeName": "AWS::SQS::Queue", "Identifier": URL,
            "PatchDocument": [{"op": "test", "path": "/VisibilityTimeout", "value": 30},
                              {"op": "replace", "path": "/VisibilityTimeout", "value": 45}]}
    assert found("update", args, {"QueueName": "q", "VisibilityTimeout": 30}) == []
    assert found("update", args, {"QueueName": "q", "VisibilityTimeout": 60}) == [
        ("error", "json patch", "a test does not hold for the current propert")]
    gone = {"TypeName": "AWS::SQS::Queue", "Identifier": URL, "PatchDocument": [{"op": "remove", "path": "/DelaySeconds"}]}
    assert found("update", gone, {"QueueName": "q"}) == [("error", "json patch", "does not apply to the current properties: ca")]
    need = {"TypeName": "AWS::SSM::Parameter", "Identifier": "p", "PatchDocument": [{"op": "remove", "path": "/Value"}]}
    assert found("update", need, {"Name": "p", "Type": "String", "Value": "v"}) == [
        ("error", "type schema", "Value is required: it cannot be removed"),
        ("error", "type schema", "'Value' is a required property"),            # the result, checked as a whole
    ]


def test_an_identifier_has_the_parts_the_type_names():
    assert found("delete", {"TypeName": "AWS::SQS::Queue", "Identifier": URL}) == []
    assert found("delete", {"TypeName": "AWS::Glue::Table", "Identifier": "db|table"}) == [
        ("error", "type schema", "AWS::Glue::Table is identified by 3 values j")]
    assert found("delete", {"TypeName": "AWS::Glue::Table", "Identifier": "1|db|table"}) == []
    as_json = json.dumps({"CatalogId": "1", "DatabaseName": "db", "Name": "t"})
    assert found("delete", {"TypeName": "AWS::Glue::Table", "Identifier": as_json}) == []
    assert found("delete", {"TypeName": "AWS::Glue::Table", "Identifier": json.dumps({"Name": "t"})})[0][0] == "error"


def test_every_creatable_type_can_be_validated():
    """Every type with a create handler: the validator runs on the type's
    own create template without failing, and no reference is left unfollowed."""
    for name in EXAMPLES:
        s = example(name)
        if "create" not in s.handlers:
            continue
        desired = tpl.parse(tpl.create_template(s, where="/r/x", region="r", depth=3))
        r = validate.findings("create", {"TypeName": s.type_name, "DesiredState": json.dumps(desired)}, schema=s)
        assert not [x for x in r if "could not be checked" in x["message"]], s.type_name
