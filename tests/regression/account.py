"""The made-up AWS account the regression cases browse.

Every value is fixed, so the same command always prints the same thing. `setup`
answers each request a case sends; a request without an answer fails the case.
Changing this account changes saved output: run with --update-golden and review the diff.
"""

from __future__ import annotations

import datetime as dt
import json

from fakes import ACCOUNT, FakeFactory, client_error, explorer_fixture

EAST, WEST = "us-east-1", "us-west-2"
T = dt.datetime(2026, 1, 15, 9, 30, tzinfo=dt.UTC)


def arn(service: str, rest: str, region: str = EAST) -> str:
    return f"arn:aws:{service}:{region}:{ACCOUNT}:{rest}"


def queue_url(region: str, name: str) -> str:
    return f"https://sqs.{region}.amazonaws.com/{ACCOUNT}/{name}"


ROLE = "process-orders-role"
ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/{ROLE}"
FUNCTION = "process-orders"
LOG_GROUP = f"/aws/lambda/{FUNCTION}"
TOPIC = arn("sns", "order-events")
ALARM = "orders-backlog"
BUCKET = "example-documents"
INSTANCE, VOLUME, SPARE, GROUP, SUBNET, VPC = (
    "i-0a1b2c3d", "vol-0a1b2c3d", "vol-0spare01", "sg-0a1b2c3d", "subnet-0a1b2c3d", "vpc-0a1b2c3d")

QUEUES = {
    EAST: {
        "orders": {"VisibilityTimeout": 30, "RedrivePolicy": {
            "deadLetterTargetArn": arn("sqs", "orders-dlq"), "maxReceiveCount": 3}},
        "orders-dlq": {"VisibilityTimeout": 30},
    },
    WEST: {"orders": {"VisibilityTimeout": 60}},
}
TRUST = {"Version": "2012-10-17", "Statement": [
    {"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}]}
OBJECTS = {"readme.txt": 120, "reports/daily.csv": 2048, "reports/2026/january.csv": 4096}

# What Cloud Control holds: (region, type) -> identifier -> properties.
RESOURCES = {
    **{(region, "AWS::SQS::Queue"): {
        queue_url(region, name): {"QueueUrl": queue_url(region, name), "QueueName": name,
                                  "Arn": arn("sqs", name, region), **props}
        for name, props in queues.items()} for region, queues in QUEUES.items()},
    (EAST, "AWS::EC2::Instance"): {INSTANCE: {
        "InstanceId": INSTANCE, "InstanceType": "t3.small", "State": {"Code": "16", "Name": "running"},
        "AvailabilityZone": "us-east-1a", "SubnetId": SUBNET, "VpcId": VPC, "SecurityGroupIds": [GROUP],
        "Volumes": [{"VolumeId": VOLUME, "Device": "/dev/xvda"}], "Tags": [{"Key": "Name", "Value": "web-1"}]}},
    (EAST, "AWS::EC2::Volume"): {
        VOLUME: {"VolumeId": VOLUME, "Size": 8, "VolumeType": "gp3", "AvailabilityZone": "us-east-1a",
                 "AutoEnableIO": False, "Tags": []},
        SPARE: {"VolumeId": SPARE, "Size": 100, "VolumeType": "gp2", "AvailabilityZone": "us-east-1b",
                "AutoEnableIO": False, "Tags": []}},
    (EAST, "AWS::EC2::SecurityGroup"): {GROUP: {
        "Id": GROUP, "GroupId": GROUP, "GroupName": "web", "GroupDescription": "Web servers", "VpcId": VPC,
        "SecurityGroupIngress": [{"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443, "CidrIp": "10.0.0.0/8"}],
        "SecurityGroupEgress": [{"IpProtocol": "-1", "CidrIp": "0.0.0.0/0"}]}},
    (EAST, "AWS::EC2::Subnet"): {SUBNET: {"SubnetId": SUBNET, "VpcId": VPC, "CidrBlock": "10.0.1.0/24"}},
    (EAST, "AWS::EC2::VPC"): {VPC: {"VpcId": VPC, "CidrBlock": "10.0.0.0/16"}},
    (EAST, "AWS::Lambda::Function"): {FUNCTION: {
        "FunctionName": FUNCTION, "Arn": arn("lambda", f"function:{FUNCTION}"), "Runtime": "python3.13",
        "Handler": "app.handler", "Role": ROLE_ARN, "MemorySize": 256, "Timeout": 30,
        "LoggingConfig": {"LogFormat": "Text", "LogGroup": LOG_GROUP}, "Code": {}, "FileSystemConfigs": [],
        "RuntimeManagementConfig": {"UpdateRuntimeOn": "Auto"}, "RecursiveLoop": "Terminate",
        "Tags": [{"Key": "team", "Value": "orders"}]}},
    (EAST, "AWS::Logs::LogGroup"): {
        LOG_GROUP: {"LogGroupName": LOG_GROUP, "RetentionInDays": 30, "Arn": arn("logs", f"log-group:{LOG_GROUP}:*"),
                    "LogGroupClass": "STANDARD", "DataProtectionPolicy": {}, "FieldIndexPolicies": []}},
    (EAST, "AWS::IAM::Role"): {ROLE: {
        "RoleName": ROLE, "RoleId": "AROAEXAMPLE", "Arn": ROLE_ARN, "Path": "/", "AssumeRolePolicyDocument": TRUST,
        "ManagedPolicyArns": ["arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"]}},
    (EAST, "AWS::CloudWatch::Alarm"): {ALARM: {
        "AlarmName": ALARM, "Arn": arn("cloudwatch", f"alarm:{ALARM}"), "Namespace": "AWS/SQS",
        "MetricName": "ApproximateNumberOfMessagesVisible", "Threshold": 100,
        "Dimensions": [{"Name": "QueueName", "Value": "orders"}], "AlarmActions": [TOPIC]}},
}
PRIMARY = {"AWS::SQS::Queue": "QueueUrl", "AWS::EC2::Instance": "InstanceId", "AWS::EC2::Volume": "VolumeId",
           "AWS::EC2::SecurityGroup": "Id", "AWS::EC2::Subnet": "SubnetId", "AWS::EC2::VPC": "VpcId",
           "AWS::Lambda::Function": "FunctionName", "AWS::Logs::LogGroup": "LogGroupName",
           "AWS::IAM::Role": "RoleName", "AWS::CloudWatch::Alarm": "AlarmName"}
DENIED_TYPE = "AWS::SecretsManager::Secret"




def _kind(value) -> dict:
    """The JSON Schema of an example value."""
    if isinstance(value, dict):
        return {"type": "object"}
    if isinstance(value, list):
        return {"type": "array", "insertionOrder": False, "items": _kind(value[0]) if value else {}}
    return {"type": {bool: "boolean", int: "integer"}.get(type(value), "string")}


def _schema(type_name: str) -> dict:
    """A type's schema, from the example resources it has here."""
    if type_name not in PRIMARY:
        raise client_error("TypeNotFoundException", f"The type '{type_name}' cannot be found.", "DescribeType")
    properties = {}
    for (_, name), held in RESOURCES.items():
        for record in held.values() if name == type_name else ():
            properties.update({key: _kind(value) for key, value in record.items()})
    return {"typeName": type_name, "properties": properties, "handlers": {"read": {}, "list": {}},
            "primaryIdentifier": [f"/properties/{PRIMARY[type_name]}"]}


def _cloud_control(f: FakeFactory) -> None:
    def listed(region, p):
        if p["TypeName"] == DENIED_TYPE:
            raise client_error("AccessDeniedException", "not authorized to perform this action", "ListResources", 403)
        held = RESOURCES.get((region, p["TypeName"]), {})
        return {"ResourceDescriptions": [{"Identifier": i, "Properties": json.dumps(props)} for i, props in held.items()]}

    def read(region, p):
        props = RESOURCES.get((region, p["TypeName"]), {}).get(p["Identifier"])
        if props is None:
            raise client_error("ResourceNotFoundException", f"{p['Identifier']} not found", "GetResource", 404)
        return {"TypeName": p["TypeName"],
                "ResourceDescription": {"Identifier": p["Identifier"], "Properties": json.dumps(props)}}

    f.on("cloudformation", "DescribeType", lambda r, p: {"Schema": json.dumps(_schema(p["TypeName"]))})
    f.on("cloudcontrol", "ListResources", listed)
    f.on("cloudcontrol", "GetResource", read)


def _sqs(f: FakeFactory) -> None:
    def attributes(region, p):
        name = p["QueueUrl"].rsplit("/", 1)[-1]
        if name not in QUEUES.get(region, {}):
            raise client_error("AWS.SimpleQueueService.NonExistentQueue", "The specified queue does not exist.")
        props = QUEUES[region][name]
        out = {"QueueArn": arn("sqs", name, region), "VisibilityTimeout": str(props["VisibilityTimeout"]),
               "ApproximateNumberOfMessages": "4", "ApproximateNumberOfMessagesNotVisible": "1",
               "ApproximateNumberOfMessagesDelayed": "0"}
        if "RedrivePolicy" in props:
            out["RedrivePolicy"] = json.dumps(props["RedrivePolicy"])
        return {"Attributes": out}

    f.on("sqs", "ListQueues", lambda r, p: {"QueueUrls": [queue_url(r, n) for n in QUEUES.get(r, {})]})
    f.on("sqs", "GetQueueAttributes", attributes)
    f.on("sqs", "ListQueueTags", lambda r, p: {"Tags": {}})


def _sns(f: FakeFactory) -> None:
    subscription = {"SubscriptionArn": f"{TOPIC}:11111111-2222-3333-4444-555555555555", "Owner": ACCOUNT,
                    "Protocol": "sqs", "Endpoint": arn("sqs", "orders"), "TopicArn": TOPIC}
    f.on("sns", "ListTopics", lambda r, p: {"Topics": [{"TopicArn": TOPIC}] if r == EAST else []})
    f.on("sns", "GetTopicAttributes", lambda r, p: {"Attributes": {
        "TopicArn": TOPIC, "Owner": ACCOUNT, "SubscriptionsConfirmed": "1", "SubscriptionsPending": "0"}})
    f.on("sns", "ListSubscriptionsByTopic", lambda r, p: {"Subscriptions": [subscription]})
    f.on("sns", "GetSubscriptionAttributes", lambda r, p: {"Attributes": {
        "SubscriptionArn": subscription["SubscriptionArn"], "Protocol": "sqs", "RawMessageDelivery": "false"}})


def _s3(f: FakeFactory) -> None:
    def objects(region, p):
        prefix, folders, contents = p.get("Prefix", ""), [], []
        for key, size in OBJECTS.items():
            if not key.startswith(prefix):
                continue
            folder, below, _ = key[len(prefix):].partition("/")
            if below:
                folders.append(f"{prefix}{folder}/")
            else:
                contents.append({"Key": key, "Size": size, "LastModified": T, "StorageClass": "STANDARD",
                                 "ETag": '"0123456789abcdef"'})
        return {"IsTruncated": False, "Contents": contents,
                "CommonPrefixes": [{"Prefix": x} for x in dict.fromkeys(folders)]}

    def head(region, p):
        if p["Key"] not in OBJECTS:
            raise client_error("404", "Not Found", "HeadObject", 404)
        return {"ContentLength": OBJECTS[p["Key"]], "ContentType": "text/csv", "LastModified": T,
                "ETag": '"0123456789abcdef"', "Metadata": {"source": "example"}}

    f.on("s3", "ListBuckets", lambda r, p: {
        "Buckets": [{"Name": BUCKET, "BucketRegion": EAST, "CreationDate": T}] if p.get("BucketRegion") == EAST else []})
    f.on("s3", "ListDirectoryBuckets", lambda r, p: {"Buckets": []})
    f.on("s3tables", "ListTableBuckets", lambda r, p: {"tableBuckets": []})
    f.on("s3", "HeadBucket", lambda r, p: {"BucketRegion": EAST})
    f.on("s3", "ListObjectsV2", objects)
    f.on("s3", "HeadObject", head)
    f.on("s3", "ListMultipartUploads", lambda r, p: {"IsTruncated": False, "Uploads": []})


def _matching(records: dict, ids: list[str] | None, p: dict, filter_name: str) -> list[str]:
    """The identifiers a Describe* call asks for, by id or by filter; all of them by default."""
    for given in p.get("Filters", []):
        if given["Name"] == filter_name:
            ids = given["Values"]
    return [i for i in records if ids is None or i in ids]


def _ec2(f: FakeFactory) -> None:
    def instances(region, p):
        wanted = p.get("InstanceIds")
        if region != EAST:
            return {"Reservations": []}
        if wanted and INSTANCE not in wanted:
            raise client_error("InvalidInstanceID.NotFound", f"The instance ID '{wanted[0]}' does not exist")
        # ElasticGpuAssociations is a field the native reader does not know: the record comes from Cloud Control.
        return {"Reservations": [{"Instances": [{
            "InstanceId": INSTANCE, "InstanceType": "t3.small", "State": {"Code": 16, "Name": "running"},
            "Tags": [{"Key": "Name", "Value": "web-1"}], "ElasticGpuAssociations": []}]}]}

    def volumes(region, p):
        records = RESOURCES[EAST, "AWS::EC2::Volume"] if region == EAST else {}
        return {"Volumes": [{
            **{k: v for k, v in records[i].items() if k != "AutoEnableIO"},
            "State": "in-use" if i == VOLUME else "available",
            "Attachments": [{"InstanceId": INSTANCE, "Device": "/dev/xvda", "State": "attached"}] if i == VOLUME else [],
        } for i in _matching(records, p.get("VolumeIds"), p, "volume-id")]}

    def groups(region, p):
        records = {GROUP: {}} if region == EAST else {}
        return {"SecurityGroups": [{
            "GroupId": i, "GroupName": "web", "Description": "Web servers", "VpcId": VPC, "OwnerId": ACCOUNT, "Tags": [],
            "IpPermissions": [{"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443, "IpRanges": [{"CidrIp": "10.0.0.0/8"}]}],
            "IpPermissionsEgress": [{"IpProtocol": "-1", "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}],
        } for i in _matching(records, p.get("GroupIds"), p, "group-id")]}

    f.on("ec2", "DescribeInstances", instances)
    f.on("ec2", "DescribeVolumes", volumes)
    f.on("ec2", "DescribeVolumeAttribute", lambda r, p: {"AutoEnableIO": {"Value": False}})
    f.on("ec2", "DescribeSecurityGroups", groups)
    # Types Resource Explorer does not index: looked up directly, and empty here.
    f.on("ec2", "DescribeIpamExternalResourceVerificationTokens",
         lambda r, p: {"IpamExternalResourceVerificationTokens": []})
    f.on("ec2", "DescribeVpcEndpointServiceConfigurations", lambda r, p: {"ServiceConfigurations": []})


def _lambda(f: FakeFactory) -> None:
    record = RESOURCES[EAST, "AWS::Lambda::Function"][FUNCTION]
    configuration = {"FunctionArn": record["Arn"], **{key: record[key] for key in (
        "FunctionName", "Runtime", "Handler", "Role", "MemorySize", "Timeout", "LoggingConfig")}}
    f.on("lambda", "ListFunctions", lambda r, p: {"Functions": [configuration] if r == EAST else []})
    f.on("lambda", "GetFunction", lambda r, p: {"Configuration": configuration, "Code": {}, "Tags": {"team": "orders"}})
    f.on("lambda", "GetFunctionCodeSigningConfig", lambda r, p: {"FunctionName": FUNCTION})
    f.on("lambda", "GetRuntimeManagementConfig", lambda r, p: {"UpdateRuntimeOn": "Auto"})
    f.on("lambda", "GetFunctionRecursionConfig", lambda r, p: {"RecursiveLoop": "Terminate"})


def _logs(f: FakeFactory) -> None:
    group = {"logGroupName": LOG_GROUP, "retentionInDays": 30, "arn": arn("logs", f"log-group:{LOG_GROUP}:*"),
             "logGroupArn": arn("logs", f"log-group:{LOG_GROUP}"), "logGroupClass": "STANDARD"}
    f.on("logs", "DescribeLogGroups", lambda r, p: {
        "logGroups": [group] if r == EAST and LOG_GROUP.startswith(p.get("logGroupNamePrefix", "")) else []})
    f.on("logs", "ListTagsForResource", lambda r, p: {"tags": {}})
    f.on("logs", "DescribeIndexPolicies", lambda r, p: {"indexPolicies": []})
    f.on("logs", "DescribeResourcePolicies", lambda r, p: {"resourcePolicies": []})


def _iam(f: FakeFactory) -> None:
    role = {"RoleName": ROLE, "RoleId": "AROAEXAMPLE", "Arn": ROLE_ARN, "Path": "/", "CreateDate": T,
            "AssumeRolePolicyDocument": TRUST}
    policies = RESOURCES[EAST, "AWS::IAM::Role"][ROLE]["ManagedPolicyArns"]
    f.on("iam", "ListRoles", lambda r, p: {"Roles": [role], "IsTruncated": False})
    f.on("iam", "GetRole", lambda r, p: {"Role": {**role, "RoleLastUsed": {"LastUsedDate": T, "Region": EAST}}})
    f.on("iam", "ListRolePolicies", lambda r, p: {"PolicyNames": [], "IsTruncated": False})
    f.on("iam", "ListAttachedRolePolicies", lambda r, p: {"IsTruncated": False, "AttachedPolicies": [
        {"PolicyName": x.rsplit("/", 1)[-1], "PolicyArn": x} for x in policies]})


def _cloudwatch(f: FakeFactory) -> None:
    record = RESOURCES[EAST, "AWS::CloudWatch::Alarm"][ALARM]
    alarm = {"AlarmName": ALARM, "AlarmArn": record["Arn"], "StateValue": "ALARM", "StateUpdatedTimestamp": T,
             "StateReason": "Threshold Crossed: 1 datapoint (120.0) was greater than the threshold (100.0).",
             **{key: record[key] for key in ("Namespace", "MetricName", "Threshold", "Dimensions", "AlarmActions")}}

    def alarms(region, p):
        wanted = region == EAST and "MetricAlarm" in p["AlarmTypes"] and ALARM in p.get("AlarmNames", [ALARM])
        return {"MetricAlarms": [alarm] if wanted else [], "CompositeAlarms": []}

    f.on("cloudwatch", "DescribeAlarms", alarms)
    f.on("cloudwatch", "ListMetrics", lambda r, p: {"Metrics": [{
        "Namespace": "AWS/SQS", "MetricName": record["MetricName"], "Dimensions": record["Dimensions"]}] if r == EAST else []})
    f.on("cloudwatch", "GetMetricData", lambda r, p: {"MetricDataResults": [{
        "Id": p["MetricDataQueries"][0]["Id"], "Timestamps": [T + dt.timedelta(minutes=1), T], "Values": [120.0, 80.0],
        "StatusCode": "Complete"}]})


def _denied(f: FakeFactory) -> None:
    def refuse(region, p):
        raise client_error("AccessDeniedException", "not authorized to perform this action", "ListSecrets", 403)

    f.on("secretsmanager", "ListSecrets", refuse)


def _explorer(f: FakeFactory) -> None:
    """Resource Explorer counts, so a region's `ls` takes a few requests."""
    explorer_fixture(f, {EAST: "AGGREGATOR", WEST: "LOCAL"}, {
        EAST: {"sqs:queue": 2, "sns:topic": 1, "s3:bucket": 1, "ec2:instance": 1, "ec2:volume": 2,
               "ec2:security-group": 1, "ec2:subnet": 1, "ec2:vpc": 1, "lambda:function": 1, "logs:log-group": 1,
               "cloudwatch:alarm": 1},
        WEST: {"sqs:queue": 1},
        "global": {"iam:role": 1},
    })


def setup(f: FakeFactory) -> None:
    for part in (_cloud_control, _sqs, _sns, _s3, _ec2, _lambda, _logs, _iam, _cloudwatch, _denied, _explorer):
        part(f)
