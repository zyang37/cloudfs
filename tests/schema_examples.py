"""Synthetic CloudFormation responses for exercising CloudFS offline.

Only the properties and constraints relevant to the scenarios belong here.
These examples do not describe current AWS service capabilities.
"""

from copy import deepcopy

from cloudfs.write.schema import Schema

STRING = {"type": "string"}
INTEGER = {"type": "integer"}
BOOLEAN = {"type": "boolean"}
OBJECT = {"type": "object"}


def obj(required=(), **fields):
    return {
        "type": "object",
        "properties": fields,
        "required": list(required),
        "additionalProperties": False,
    }


def array(item):
    return {"type": "array", "items": item, "insertionOrder": False}


TAGS = array(obj(("Key", "Value"), Key=STRING, Value=STRING))


def resource(
    name,
    fields,
    *,
    ids=(),
    fixed=(),
    conditional=(),
    read=(),
    write=(),
    required=(),
    update=True,
):
    handlers = {op: {} for op in ("create", "read", "delete", "list")}
    if update:
        handlers["update"] = {}
    schema = dict(obj(required, **fields), typeName="AWS::" + name, handlers=handlers)
    for key, paths in [
        ("primaryIdentifier", ids),
        ("readOnlyProperties", read),
        ("createOnlyProperties", fixed),
        ("conditionalCreateOnlyProperties", conditional),
        ("writeOnlyProperties", write),
    ]:
        schema[key] = ["/properties/" + p for p in paths]
    return schema


QUEUE = resource(
    "SQS::Queue",
    dict(
        QueueName=STRING,
        FifoQueue=BOOLEAN,
        QueueUrl=STRING,
        Arn=STRING,
        VisibilityTimeout=INTEGER,
        DelaySeconds=INTEGER,
        Tags=TAGS,
        KmsMasterKeyId=STRING,
        RedrivePolicy=dict(
            OBJECT, description="Configure `deadLetterTargetArn` and `maxReceiveCount`."
        ),
    ),
    ids=["QueueUrl"],
    read=["QueueUrl", "Arn"],
    fixed=["FifoQueue", "QueueName"],
)
QUEUE["handlers"]["update"]["permissions"] = [
    "sqs:SetQueueAttributes",
    "sqs:GetQueueAttributes",
]
QUEUE["additionalIdentifiers"] = [["/properties/Arn"]]
QUEUE["handlers"]["delete"]["permissions"] = [
    "sqs:DeleteQueue",
    "sqs:GetQueueAttributes",
]
QUEUE["handlers"]["create"]["permissions"] = ["sqs:CreateQueue"]

NETWORK = obj(
    IpFamily=STRING, ServiceIpv6Cidr=STRING, ElasticLoadBalancing=obj(Enabled=BOOLEAN)
)
CLUSTER = resource(
    "EKS::Cluster",
    {"KubernetesNetworkConfig": {"$ref": "#/definitions/KubernetesNetworkConfig"}},
    fixed=["KubernetesNetworkConfig/IpFamily"],
    read=["KubernetesNetworkConfig/ServiceIpv6Cidr"],
)
CLUSTER["definitions"] = {"KubernetesNetworkConfig": NETWORK}

EXAMPLES = {
    doc["typeName"]: doc
    for doc in [
        QUEUE,
        CLUSTER,
        resource(
            "EC2::Instance",
            dict(
                InstanceId=STRING,
                ImageId=STRING,
                InstanceType=STRING,
                SubnetId=STRING,
                SecurityGroupIds=array(STRING),
                Tags=TAGS,
            ),
            ids=["InstanceId"],
            read=["InstanceId"],
            conditional=["SecurityGroupIds"],
        ),
        resource(
            "EC2::KeyPair",
            dict(KeyName=STRING, KeyType=STRING, Tags=TAGS),
            ids=["KeyName"],
            update=False,
        ),
        resource(
            "EC2::SecurityGroup",
            dict(
                Id=STRING,
                GroupId=STRING,
                GroupName=STRING,
                GroupDescription=STRING,
                VpcId=STRING,
                SecurityGroupIngress=array(OBJECT),
            ),
            ids=["Id"],
            read=["Id", "GroupId"],
            fixed=["GroupName"],
            required=["GroupDescription"],
        ),
        resource(
            "EC2::Subnet",
            dict(
                SubnetId=STRING,
                VpcId=STRING,
                CidrBlock=STRING,
                Tags=TAGS,
                MapPublicIpOnLaunch=BOOLEAN,
            ),
            ids=["SubnetId"],
            read=["SubnetId"],
            fixed=["VpcId"],
        ),
        resource(
            "EC2::VPC",
            dict(VpcId=STRING, CidrBlock=STRING, Tags=TAGS),
            ids=["VpcId"],
            read=["VpcId"],
        ),
        resource(
            "EC2::Volume",
            dict(VolumeId=STRING, Size=INTEGER, AvailabilityZone=STRING),
            ids=["VolumeId"],
            read=["VolumeId"],
            required=["AvailabilityZone"],
        ),
        resource("EC2::Route", {}),
        resource(
            "EFS::FileSystem",
            dict(FileSystemId=STRING, Encrypted=BOOLEAN),
            ids=["FileSystemId"],
            read=["FileSystemId"],
        ),
        resource(
            "IAM::User",
            dict(
                UserName=STRING,
                Arn=STRING,
                Path=STRING,
                LoginProfile=obj(
                    ["Password"], Password=STRING, PasswordResetRequired=BOOLEAN
                ),
                Policies=array(
                    obj(
                        ["PolicyDocument", "PolicyName"],
                        PolicyDocument=OBJECT,
                        PolicyName=STRING,
                    )
                ),
            ),
            ids=["UserName"],
            read=["Arn"],
            write=["LoginProfile/Password"],
        ),
        resource(
            "SSM::Parameter",
            dict(
                Name=STRING,
                Type=dict(STRING, enum=["String", "StringList"]),
                Value=STRING,
                Description=STRING,
                Tier=dict(STRING, enum=["Standard", "Advanced", "Intelligent-Tiering"]),
                Tags=dict(OBJECT, description="Map of tag keys to values."),
            ),
            ids=["Name"],
            fixed=["Name"],
            required=["Type", "Value"],
            write=["Description", "Tier"],
        ),
        resource(
            "Logs::LogGroup",
            dict(
                LogGroupName=STRING,
                Arn=STRING,
                LogGroupClass=dict(
                    STRING, enum=["STANDARD", "INFREQUENT_ACCESS"], default="STANDARD"
                ),
            ),
            ids=["LogGroupName"],
            fixed=["LogGroupName"],
            read=["Arn"],
        ),
        resource(
            "Lambda::Function",
            dict(
                FunctionName=STRING,
                Role=STRING,
                Handler=STRING,
                Runtime=STRING,
                Arn=STRING,
                PackageType=STRING,
                Code=obj(ZipFile=STRING, S3Bucket=STRING, S3Key=STRING),
                VpcConfig=obj(SubnetIds=array(STRING)),
                Environment=obj(Variables=OBJECT),
                Tags=TAGS,
                MemorySize=INTEGER,
                Timeout=INTEGER,
                Layers=array(STRING),
                Description=STRING,
                ReservedConcurrentExecutions=INTEGER,
                Architectures=array(STRING),
                KmsKeyArn=STRING,
            ),
            ids=["FunctionName"],
            fixed=["FunctionName", "PackageType"],
            read=["Arn"],
            required=["Code", "Role"],
            write=["Code/ZipFile", "Code/S3Bucket", "Code/S3Key"],
        ),
        resource(
            "Glue::Table",
            dict(CatalogId=STRING, DatabaseName=STRING, Name=STRING),
            ids=["CatalogId", "DatabaseName", "Name"],
        ),
        resource(
            "AppStream::DirectoryConfig",
            dict(
                DirectoryName=STRING,
                OrganizationalUnitDistinguishedNames=array(STRING),
                ServiceAccountCredentials=obj(
                    AccountName=STRING, AccountPassword=STRING
                ),
            ),
            write=["ServiceAccountCredentials/AccountPassword"],
        ),
        resource(
            "Connect::DataTable", dict(Name=dict(STRING, pattern=r"^[\p{L}\p{N} ]+$"))
        ),
        resource(
            "RDS::DBInstance",
            dict(
                DBInstanceIdentifier=STRING,
                Engine=STRING,
                MultiAZ=BOOLEAN,
                DBInstanceClass=STRING,
                AutoMinorVersionUpgrade=BOOLEAN,
            ),
            ids=["DBInstanceIdentifier"],
            fixed=["DBInstanceIdentifier"],
            conditional=["Engine", "MultiAZ", "AutoMinorVersionUpgrade"],
        ),
        resource(
            "SNS::Topic",
            dict(
                TopicName=STRING,
                DisplayName=STRING,
                ArchivePolicy=OBJECT,
                Subscription=array(OBJECT),
                FifoTopic=BOOLEAN,
                TopicArn=STRING,
            ),
            ids=["TopicArn"],
            fixed=["TopicName"],
            read=["TopicArn"],
        ),
        resource("SQS::QueuePolicy", {}),
        resource("ElasticLoadBalancingV2::Listener", {}),
    ]
}


def example(type_name):
    return Schema(deepcopy(EXAMPLES[type_name]), "synthetic DescribeType response")
