"""A made-up account of adjustable size for the performance tests.

`Account(size)` has `size` resources of each type in us-east-1, half as many in us-west-2, and
`size` IAM roles. Lists come in pages as long as the real services' are, so the number of requests
grows as it would on AWS. Every other service answers with an empty list.
"""

from __future__ import annotations

import functools
import json
import threading
import time

from fakes import _BOTO, ACCOUNT, FakeFactory, client_error, explorer_fixture

EAST, WEST = "us-east-1", "us-west-2"
TRUST = {"Version": "2012-10-17", "Statement": [
    {"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}]}
TAGS = [{"Key": "team", "Value": "example"}]


def arn(service: str, region: str, rest: str) -> str:
    return f"arn:aws:{service}:{region}:{ACCOUNT}:{rest}"


def role_arn(name: str) -> str:
    return f"arn:aws:iam::{ACCOUNT}:role/{name}"


def queue(region: str, i: int) -> dict:
    name = f"queue-{i:05d}"
    return {"QueueUrl": f"https://sqs.{region}.amazonaws.com/{ACCOUNT}/{name}", "QueueName": name,
            "Arn": arn("sqs", region, name), "VisibilityTimeout": 30}


def function(region: str, i: int) -> dict:
    name = f"function-{i:05d}"
    return {"FunctionName": name, "Arn": arn("lambda", region, f"function:{name}"), "Runtime": "python3.13",
            "Handler": "app.handler", "Role": role_arn(f"role-{i:05d}"), "MemorySize": 256, "Timeout": 30,
            "Code": {}, "FileSystemConfigs": [], "RuntimeManagementConfig": {"UpdateRuntimeOn": "Auto"},
            "RecursiveLoop": "Terminate", "Tags": TAGS}


def log_group(region: str, i: int) -> dict:
    name = f"group-{i:05d}"
    return {"LogGroupName": name, "Arn": arn("logs", region, f"log-group:{name}:*"), "RetentionInDays": 30,
            "LogGroupClass": "STANDARD", "DataProtectionPolicy": {}, "FieldIndexPolicies": []}


def volume(region: str, i: int) -> dict:
    return {"VolumeId": f"vol-{i:08x}", "VolumeType": "gp3", "Size": 8, "AvailabilityZone": f"{region}a",
            "AutoEnableIO": False, "Tags": TAGS}


def table(region: str, i: int) -> dict:
    name = f"table-{i:05d}"
    return {"TableName": name, "Arn": arn("dynamodb", region, f"table/{name}"), "BillingMode": "PAY_PER_REQUEST"}


def role(region: str, i: int) -> dict:
    name = f"role-{i:05d}"
    return {"RoleName": name, "RoleId": f"AROA{i:05d}", "Arn": role_arn(name), "Path": "/",
            "AssumeRolePolicyDocument": TRUST}


# type -> its example record, its identifier, and its name in Resource Explorer
TYPES = {
    "AWS::SQS::Queue": (queue, "QueueUrl", "sqs:queue"),
    "AWS::Lambda::Function": (function, "FunctionName", "lambda:function"),
    "AWS::Logs::LogGroup": (log_group, "LogGroupName", "logs:log-group"),
    "AWS::EC2::Volume": (volume, "VolumeId", "ec2:volume"),
    "AWS::DynamoDB::Table": (table, "TableName", "dynamodb:table"),
    "AWS::IAM::Role": (role, "RoleName", "iam:role"),
}


def _kind(value) -> dict:
    """The JSON Schema of an example value."""
    if isinstance(value, dict):
        return {"type": "object"}
    if isinstance(value, list):
        return {"type": "array", "items": _kind(value[0]) if value else {}}
    return {"type": {bool: "boolean", int: "integer"}.get(type(value), "string")}


@functools.cache
def _empty(service: str, operation: str) -> dict:
    """The answer of a list operation that has nothing to list."""
    shape = _BOTO.get_service_model(service).operation_model(operation).output_shape
    return {name: [] for name, member in (shape.members if shape else {}).items() if member.type_name == "list"}


class Account:
    def __init__(self, size: int):
        self.size = size
        self.resources: dict[tuple[str, str], dict[str, dict]] = {}
        for type_name, (make, key, _) in TYPES.items():
            for region, count in ((EAST, size), (WEST, size // 2)):
                if type_name == "AWS::IAM::Role" and region != EAST:
                    continue  # global: kept once
                records = [make(region, i) for i in range(count)]
                self.resources[region, type_name] = {record[key]: record for record in records}

    def records(self, region: str, type_name: str) -> list[dict]:
        return list(self.resources.get((region, type_name), {}).values())

    def record(self, region: str, type_name: str, identifier: str) -> dict:
        found = self.resources.get((region, type_name), {}).get(identifier)
        if found is None:
            raise client_error("ResourceNotFoundException", f"{identifier} not found", "GetResource", 404)
        return found

    def setup(self, f: FakeFactory) -> None:
        f.on("cloudformation", "DescribeType", self._describe_type)
        f.on("cloudcontrol", "GetResource", lambda r, p: {"ResourceDescription": {
            "Identifier": p["Identifier"],
            "Properties": json.dumps(self.record(r, p["TypeName"], p["Identifier"]))}})
        f.on("cloudcontrol", "ListResources", lambda r, p: self._page(
            "ResourceDescriptions", "NextToken", "NextToken", 100, p,
            [{"Identifier": i, "Properties": json.dumps(x)}
             for i, x in self.resources.get((r, p["TypeName"]), {}).items()]))
        for part in (self._sqs, self._lambda, self._logs, self._ec2, self._dynamodb, self._iam):
            part(f)
        explorer_fixture(f, {EAST: "AGGREGATOR", WEST: "LOCAL"}, {
            **{region: {name: len(self.records(region, t)) for t, (_, _, name) in TYPES.items() if name != "iam:role"}
               for region in (EAST, WEST)}, "global": {"iam:role": self.size}})

    @staticmethod
    def _page(member: str, given: str, returned: str, length: int, p: dict, items: list) -> dict:
        start = int(p.get(given) or 0)
        out = {member: items[start:start + length]}
        if start + length < len(items):
            out[returned] = str(start + length)
        return out

    def _describe_type(self, region: str, p: dict) -> dict:
        if p["TypeName"] not in TYPES:
            raise client_error("TypeNotFoundException", f"The type '{p['TypeName']}' cannot be found.", "DescribeType")
        make, key, _ = TYPES[p["TypeName"]]
        return {"Schema": json.dumps({
            "typeName": p["TypeName"], "primaryIdentifier": [f"/properties/{key}"], "handlers": {"read": {}, "list": {}},
            "properties": {name: _kind(value) for name, value in make(region, 0).items()}})}

    def _sqs(self, f: FakeFactory) -> None:
        kind = "AWS::SQS::Queue"
        f.on("sqs", "ListQueues", lambda r, p: self._page(
            "QueueUrls", "NextToken", "NextToken", p.get("MaxResults", 1000), p, list(self.resources[r, kind])))
        f.on("sqs", "GetQueueAttributes", lambda r, p: {"Attributes": {
            "QueueArn": self.record(r, kind, p["QueueUrl"])["Arn"], "VisibilityTimeout": "30"}})
        f.on("sqs", "ListQueueTags", lambda r, p: {"Tags": {}})

    def _lambda(self, f: FakeFactory) -> None:
        kind = "AWS::Lambda::Function"

        def configuration(x: dict) -> dict:
            return {"FunctionArn": x["Arn"], **{key: x[key] for key in (
                "FunctionName", "Runtime", "Handler", "Role", "MemorySize", "Timeout")}}

        f.on("lambda", "ListFunctions", lambda r, p: self._page(
            "Functions", "Marker", "NextMarker", 50, p, [configuration(x) for x in self.records(r, kind)]))
        f.on("lambda", "GetFunction", lambda r, p: {
            "Configuration": configuration(self.record(r, kind, p["FunctionName"])), "Tags": {"team": "example"}})
        f.on("lambda", "GetFunctionCodeSigningConfig", lambda r, p: {"FunctionName": p["FunctionName"]})
        f.on("lambda", "GetRuntimeManagementConfig", lambda r, p: {"UpdateRuntimeOn": "Auto"})
        f.on("lambda", "GetFunctionRecursionConfig", lambda r, p: {"RecursiveLoop": "Terminate"})

    def _logs(self, f: FakeFactory) -> None:
        def groups(region: str, p: dict) -> dict:
            found = [{"logGroupName": x["LogGroupName"], "arn": x["Arn"], "logGroupArn": x["Arn"][:-2],
                      "logGroupClass": "STANDARD", "retentionInDays": 30}
                     for x in self.records(region, "AWS::Logs::LogGroup")
                     if x["LogGroupName"].startswith(p.get("logGroupNamePrefix", ""))]
            return self._page("logGroups", "nextToken", "nextToken", p.get("limit", 50), p, found)

        f.on("logs", "DescribeLogGroups", groups)
        f.on("logs", "ListTagsForResource", lambda r, p: {"tags": {}})

    def _ec2(self, f: FakeFactory) -> None:
        def volumes(region: str, p: dict) -> dict:
            wanted = p.get("VolumeIds") or next(
                (x["Values"] for x in p.get("Filters", []) if x["Name"] == "volume-id"), None)
            return {"Volumes": [
                {**{k: v for k, v in x.items() if k != "AutoEnableIO"}, "State": "available", "Attachments": []}
                for i, x in self.resources[region, "AWS::EC2::Volume"].items() if wanted is None or i in wanted]}

        f.on("ec2", "DescribeVolumes", volumes)
        f.on("ec2", "DescribeVolumeAttribute", lambda r, p: {"AutoEnableIO": {"Value": False}})

    def _dynamodb(self, f: FakeFactory) -> None:
        f.on("dynamodb", "ListTables", lambda r, p: self._page(
            "TableNames", "ExclusiveStartTableName", "LastEvaluatedTableName", 100, p,
            list(self.resources[r, "AWS::DynamoDB::Table"])))

    def _iam(self, f: FakeFactory) -> None:
        kind = "AWS::IAM::Role"

        def roles(region: str, p: dict) -> dict:
            page = self._page("Roles", "Marker", "Marker", 100, p, self.records(EAST, kind))
            return {**page, "IsTruncated": "Marker" in page}

        f.on("iam", "ListRoles", roles)
        f.on("iam", "GetRole", lambda r, p: {"Role": {**self.record(EAST, kind, p["RoleName"]), "RoleLastUsed": {}}})


class Factory(FakeFactory):
    """FakeFactory, with empty answers for the services this account does not use, and the time
    each request was in flight."""

    isolate_schema_cache = True  # each session starts without schemas, as a first-time user's does

    def __init__(self, guard):
        super().__init__(guard)
        self.spans: list[tuple[float, float]] = []
        self._lock = threading.Lock()
        self.handlers = _Handlers(self, self.handlers)

    def timed(self, answer):
        def call(region, params):
            started = time.perf_counter() - self.delay  # FakeClient has just slept for `delay`
            try:
                return answer(region, params)
            finally:
                with self._lock:
                    self.spans.append((started, time.perf_counter()))
        return call


class _Handlers(dict):
    def __init__(self, factory: Factory, handlers: dict):
        super().__init__(handlers)
        self.factory = factory

    def get(self, key, default=None):
        return self.factory.timed(super().get(key) or (lambda region, params: dict(_empty(*key))))
