"""The catalog: resource types served by Cloud Control alone, one line each.

A catalog resource is a directory of `metadata.json` files: Cloud Control lists
the type (`ListResources`) and reads one resource (`GetResource`), and the
guard's core allowlist already covers both. Nothing here calls a service API
on its own, so a catalog service declares no `operations`.

A line may also say how the service itself answers those two questions: a
`Lister` (`L(...)`: the type's native listing) and a reader (services/readers.py:
its record). With native reads enabled, the session tries the service first and falls back to Cloud Control.
Only the operations required by enabled readers are allowed.

    /<region>/<service>/<category>/<identifier>/metadata.json

Like every service directory, a catalog service is left out of its region's
listing when all of its categories are empty, and its empty categories are
left out of its own. Discovery uses fresh listings and Resource Explorer
when available. Declare each new type in explorer.TYPES or explorer.NOT_INDEXED.

Catalog types have list and read handlers that require no extra input, so
CloudFS skips the preliminary schema lookup (`type_check=False`). A type a
region does not offer lists as empty.

Directory names follow the AWS CLI (`lambda`, `iam`, `events`, ...) and
categories are the CLI's resource nouns, plural (`functions`, `roles`,
`rules`). A resource's name is its Cloud Control identifier as it is: a name
for most types, an ARN or an `a|b` compound for some (escaped by paths.escape).

A type whose list handler requires an input can still be a catalog line when
the input is one of a few fixed values: `list_models` names them, and the
directory shows the listings of all of them together (WAF's web ACLs are
listed per Scope, the account's log policies per PolicyType).

To add a type, add one line in CATALOG. To give one a better name, a link or a file, pass `ResourceDef`
fields as a dict in its entry (`("rules", "AWS::Events::Rule", {"name_of": ...})`).
To have it read natively with --service-apis, add its `L(...)` and its reader to
the entry: the listing names the operation the type's Cloud Control list
handler declares, where the items are in the response and the field that is
the identifier; `uv run pytest tests/test_service_apis.py` holds it to the schema
and to botocore. Mark a listing confirmed only when its results match Cloud Control.
When a type grows
into a module of its own (see sqs, sns), move the service there and drop it
from the catalog, or keep its generic categories here and include them with
`catalog.categories("ec2")`, as ec2 and cloudwatch do.

Covered: the resource types everyday cloud operations touch (from a list of
some 250 `service:resource` pairs seen in real tasks), where Cloud Control has
a type whose list handler takes no input (or a fixed one, see `list_models`),
about 150 of them. Left out, deliberately: types listed only under a parent
(Lambda aliases and versions, API Gateway stages, EKS node groups, log
streams), which belong under that parent as a link collection or
directory when a module wants them; things that are not resources (Athena
query executions, CloudTrail events, DynamoDB items, S3 objects, which s3/
serves); and what the service modules already cover (S3 buckets, SQS queues,
SNS topics and subscriptions, metric alarms, the core EC2 types).
"""

from __future__ import annotations

import functools
from typing import Any

from ..native import Lister as L
from ..native import Reader
from ..nodes import ResourceDef, ServiceDef, metadata_file
from . import readers
from .readers import partition

# (category, type name), then in any order: a dict of ResourceDef fields, the type's native
# listing (a Lister) and the reader of its record.
Entry = tuple[Any, ...]

NEXT = ("NextToken", "NextToken")  # the tokens of an operation botocore has no paginator model of


# --- what the native listings below need ---------------------------------------------------
def _snapshot_arn(item: Any, ctx, region: str) -> str | None:
    sid, owner = item.get("SnapshotId"), item.get("OwnerId")
    return f"arn:{partition(region)}:ec2:{region}:{owner}:snapshot/{sid}" if sid and owner else None


def _last(field: str):
    """The part of `field` after the last "/": a name from an ARN, a zone id from "/hostedzone/Z1"."""
    return lambda item, ctx, region: (item.get(field) or "").rsplit("/", 1)[-1] or None


def _metric_filter(item: Any, ctx, region: str) -> str | None:
    group, name = item.get("logGroupName"), item.get("filterName")
    return f"{group}|{name}" if group and name else None


def _eip(item: Any, ctx, region: str) -> str | None:
    ip, allocation = item.get("PublicIp"), item.get("AllocationId")
    return f"{ip}|{allocation}" if ip and allocation else None


def _name_of_arn(item: Any, ctx, region: str) -> str | None:
    return item.rsplit("/", 1)[-1] if isinstance(item, str) and "/" in item else None


def _function_arn(item: Any, ctx, region: str) -> str | None:
    return (item.get("FunctionMetadata") or {}).get("FunctionARN")


def _locations(*schemes: str) -> L:
    """ListLocations returns every location type. An empty page rules out all
    schemes. On the emulator the URI scheme identifies entries for this directory."""
    return L("datasync", "ListLocations", "Locations", "LocationArn", shared=True,
             kind=lambda item: str(item.get("LocationUri") or "").split("://", 1)[0] in schemes)


def _typed(service: str, operation: str, items: str, value: str) -> L:
    """A listing shared by the types of one service, its `kind` the item's Type."""
    return L(service, operation, items, "DirectoryId" if service == "ds" else "Id", shared=True,
             kind=lambda item: item.get("Type") == value)


@functools.lru_cache(maxsize=1)
def _live_stack_statuses() -> list[str]:
    """Every stack status botocore's model knows, but DELETE_COMPLETE."""
    import botocore.session

    statuses = botocore.session.get_session().get_service_model("cloudformation").shape_for("StackStatus").enum
    return [s for s in statuses if s != "DELETE_COMPLETE"]


def _live_stacks(ctx, region: str) -> dict[str, Any]:
    """Cloud Control leaves deleted stacks out; ListStacks keeps them for 90
    days. The service filters (every status but DELETE_COMPLETE), so a page
    is not emptied after it was read."""
    return {"StackStatusFilter": _live_stack_statuses()}


def _keep(*keys: str):
    """summarize: these properties of the listing's record, where present."""
    return lambda props: {k: props[k] for k in keys if (props or {}).get(k) not in (None, "")}


def waf_scopes(region: str) -> list[dict[str, Any]]:
    """WAF lists per Scope. REGIONAL (load balancers, API Gateway, ...) is in
    every region; CLOUDFRONT is served by us-east-1 alone, where the
    directory shows both (the Scope ends each name: `<name>|<id>|CLOUDFRONT`)."""
    return [{"Scope": "REGIONAL"}] + ([{"Scope": "CLOUDFRONT"}] if region == "us-east-1" else [])


# AWS::Logs::AccountPolicy lists one PolicyType at a time (the schema's enum).
LOG_POLICY_TYPES = ("DATA_PROTECTION_POLICY", "SUBSCRIPTION_FILTER_POLICY", "FIELD_INDEX_POLICY",
                    "TRANSFORMER_POLICY", "METRIC_EXTRACTION_POLICY", "RETENTION_POLICY")

# Types whose schema declares an input-free list handler but whose handler
# requires a parent or filter. These belong under the parent that supplies it.
#   AWS::ApplicationAutoScaling::ScalableTarget  needs ServiceNamespace
#   AWS::Kinesis::StreamConsumer                 needs StreamARN
#   AWS::S3Vectors::Index                        needs VectorBucketName
#   AWS::Rbin::Rule                              needs ResourceType (rbin.py lists it)
# AWS::ServerlessRepo::Application's handler answers "Too Many Requests" to a
# first listing, so it is left out as well (serverlessrepo.py lists it natively).

CATALOG: dict[str, list[Entry]] = {
    # acm/certificates is services/acm.py: Cloud Control's listing omits every
    # key type but RSA_1024 and RSA_2048.
    "amplify": [("apps", "AWS::Amplify::App",
                 L("amplify", "ListApps", "apps", "appArn", key="Arn", tokens=("nextToken", "nextToken")))],
    "apigateway": [("rest-apis", "AWS::ApiGateway::RestApi",
                    L("apigateway", "GetRestApis", "items", "id", key="RestApiId"))],
    "apigatewayv2": [("apis", "AWS::ApiGatewayV2::Api", L("apigatewayv2", "GetApis", "Items", "ApiId"))],
    "appconfig": [("applications", "AWS::AppConfig::Application",
                   L("appconfig", "ListApplications", "Items", "Id", key="ApplicationId"))],
    "appstream": [("stacks", "AWS::AppStream::Stack", L("appstream", "DescribeStacks", "Stacks", "Name"))],
    "athena": [("workgroups", "AWS::Athena::WorkGroup",
                L("athena", "ListWorkGroups", "WorkGroups", "Name", tokens=NEXT, confirmed=True),
                readers.athena_workgroup)],
    "autoscaling": [("auto-scaling-groups", "AWS::AutoScaling::AutoScalingGroup",
                     L("autoscaling", "DescribeAutoScalingGroups", "AutoScalingGroups", "AutoScalingGroupName"))],
    "backup": [
        ("backup-plans", "AWS::Backup::BackupPlan",
         L("backup", "ListBackupPlans", "BackupPlansList", "BackupPlanId", confirmed=True)),
        ("backup-selections", "AWS::Backup::BackupSelection"),
        ("backup-vaults", "AWS::Backup::BackupVault",
         L("backup", "ListBackupVaults", "BackupVaultList", "BackupVaultName", confirmed=True), readers.backup_vault),
    ],
    # batch/job-definitions is services/batch.py: Cloud Control lists only the ACTIVE ones.
    "batch": [
        ("compute-environments", "AWS::Batch::ComputeEnvironment",
         L("batch", "DescribeComputeEnvironments", "computeEnvironments", "computeEnvironmentArn",
           key="ComputeEnvironmentArn")),
        ("job-queues", "AWS::Batch::JobQueue",
         L("batch", "DescribeJobQueues", "jobQueues", "jobQueueArn", key="JobQueueArn")),
    ],
    "bedrock-agent": [("knowledge-bases", "AWS::Bedrock::KnowledgeBase",
                       L("bedrock-agent", "ListKnowledgeBases", "knowledgeBaseSummaries", "knowledgeBaseId",
                         key="KnowledgeBaseId"))],
    "bedrock-agentcore-control": [("runtimes", "AWS::BedrockAgentCore::Runtime",
                                   L("bedrock-agentcore-control", "ListAgentRuntimes", "agentRuntimes",
                                     "agentRuntimeId", key="AgentRuntimeId"))],
    "cloudformation": [("stacks", "AWS::CloudFormation::Stack",
                        L("cloudformation", "ListStacks", "StackSummaries", "StackId", args=_live_stacks,
                          confirmed=True))],
    "cloudfront": [
        ("distributions", "AWS::CloudFront::Distribution",
         L("cloudfront", "ListDistributions", "DistributionList.Items", "Id")),
        ("distribution-tenants", "AWS::CloudFront::DistributionTenant"),
        ("functions", "AWS::CloudFront::Function",
         L("cloudfront", "ListFunctions", "FunctionList.Items", _function_arn, key="FunctionARN",
           tokens=("Marker", "FunctionList.NextMarker"))),
        ("origin-access-controls", "AWS::CloudFront::OriginAccessControl",
         L("cloudfront", "ListOriginAccessControls", "OriginAccessControlList.Items", "Id", confirmed=True),
         readers.origin_access_control),
    ],
    # cloudwatch/alarms (metric alarms) and cloudwatch/metrics are services/cloudwatch.py.
    "cloudwatch": [
        ("composite-alarms", "AWS::CloudWatch::CompositeAlarm",
         L("cloudwatch", "DescribeAlarms", "CompositeAlarms", "AlarmName", args={"AlarmTypes": ["CompositeAlarm"]})),
        ("metric-streams", "AWS::CloudWatch::MetricStream",
         L("cloudwatch", "ListMetricStreams", "Entries", "Name", tokens=NEXT)),
    ],
    "codebuild": [("projects", "AWS::CodeBuild::Project", L("codebuild", "ListProjects", "projects", key="Name"))],
    "codecommit": [("repositories", "AWS::CodeCommit::Repository",
                    L("codecommit", "ListRepositories", "repositories", "repositoryId", key="RepositoryId"))],
    "codedeploy": [("applications", "AWS::CodeDeploy::Application",
                    L("codedeploy", "ListApplications", "applications", key="ApplicationName"))],
    "codepipeline": [("pipelines", "AWS::CodePipeline::Pipeline",
                      L("codepipeline", "ListPipelines", "pipelines", "name", key="Name"))],
    "cognito-idp": [("user-pools", "AWS::Cognito::UserPool",
                     L("cognito-idp", "ListUserPools", "UserPools", "Id", key="UserPoolId", args={"MaxResults": 60}))],
    "customer-profiles": [("domains", "AWS::CustomerProfiles::Domain",
                           L("customer-profiles", "ListDomains", "Items", "DomainName", tokens=NEXT))],
    "datasync": [
        ("agents", "AWS::DataSync::Agent", L("datasync", "ListAgents", "Agents", "AgentArn")),
        ("tasks", "AWS::DataSync::Task", L("datasync", "ListTasks", "Tasks", "TaskArn")),
        ("locations-s3", "AWS::DataSync::LocationS3", _locations("s3")),
        ("locations-efs", "AWS::DataSync::LocationEFS", _locations("efs")),
        ("locations-nfs", "AWS::DataSync::LocationNFS", _locations("nfs")),
        ("locations-smb", "AWS::DataSync::LocationSMB", _locations("smb")),
        ("locations-hdfs", "AWS::DataSync::LocationHDFS", _locations("hdfs")),
        ("locations-object-storage", "AWS::DataSync::LocationObjectStorage", _locations("object-storage")),
        ("locations-azure-blob", "AWS::DataSync::LocationAzureBlob", _locations("azure-blob")),
        ("locations-fsx-lustre", "AWS::DataSync::LocationFSxLustre", _locations("fsxl")),
        ("locations-fsx-ontap", "AWS::DataSync::LocationFSxONTAP", _locations("fsxn-nfs", "fsxn-smb")),
        ("locations-fsx-openzfs", "AWS::DataSync::LocationFSxOpenZFS", _locations("fsxz")),
        ("locations-fsx-windows", "AWS::DataSync::LocationFSxWindows", _locations("fsxw")),
    ],
    "dms": [
        ("endpoints", "AWS::DMS::Endpoint", L("dms", "DescribeEndpoints", "Endpoints", "EndpointArn")),
        ("replication-subnet-groups", "AWS::DMS::ReplicationSubnetGroup",
         L("dms", "DescribeReplicationSubnetGroups", "ReplicationSubnetGroups", "ReplicationSubnetGroupIdentifier")),
        ("replication-tasks", "AWS::DMS::ReplicationTask",
         L("dms", "DescribeReplicationTasks", "ReplicationTasks", "ReplicationTaskArn")),
    ],
    "ds": [
        ("microsoft-ad", "AWS::DirectoryService::MicrosoftAD",
         _typed("ds", "DescribeDirectories", "DirectoryDescriptions", "MicrosoftAD")),
        ("simple-ad", "AWS::DirectoryService::SimpleAD",
         _typed("ds", "DescribeDirectories", "DirectoryDescriptions", "SimpleAD")),
    ],
    "dynamodb": [("tables", "AWS::DynamoDB::Table", L("dynamodb", "ListTables", "TableNames", key="TableName"))],
    # ec2/instances, volumes, security-groups, vpcs, subnets, route-tables,
    # internet-gateways, nat-gateways, network-acls, network-interfaces,
    # vpc-endpoints and peering-connections are services/ec2.py (the EC2 API
    # carries the attachments Cloud Control's models leave out); these join them there.
    "ec2": [
        ("vpc-endpoint-services", "AWS::EC2::VPCEndpointService",
         L("ec2", "DescribeVpcEndpointServiceConfigurations", "ServiceConfigurations", "ServiceId")),
        # An address is named as Cloud Control identifies it, `<public address>|<allocation id>`.
        ("elastic-ips", "AWS::EC2::EIP",
         L("ec2", "DescribeAddresses", "Addresses", _eip, also={"PublicIp": "PublicIp", "AllocationId": "AllocationId"},
           confirmed=True),
         readers.elastic_ip),
        ("flow-logs", "AWS::EC2::FlowLog",
         L("ec2", "DescribeFlowLogs", "FlowLogs", "FlowLogId", key="Id", also={"Tags": "Tags"}, confirmed=True),
         readers.flow_log),
        ("transit-gateways", "AWS::EC2::TransitGateway",
         L("ec2", "DescribeTransitGateways", "TransitGateways", "TransitGatewayId", key="Id")),
        ("transit-gateway-attachments", "AWS::EC2::TransitGatewayAttachment",
         L("ec2", "DescribeTransitGatewayVpcAttachments", "TransitGatewayVpcAttachments",
           "TransitGatewayAttachmentId", key="Id")),
        ("transit-gateway-route-tables", "AWS::EC2::TransitGatewayRouteTable",
         L("ec2", "DescribeTransitGatewayRouteTables", "TransitGatewayRouteTables", "TransitGatewayRouteTableId")),
        ("key-pairs", "AWS::EC2::KeyPair",
         L("ec2", "DescribeKeyPairs", "KeyPairs", "KeyName", also={"Tags": "Tags"}, confirmed=True),
         readers.key_pair),
        ("launch-templates", "AWS::EC2::LaunchTemplate",
         L("ec2", "DescribeLaunchTemplates", "LaunchTemplates", "LaunchTemplateId", confirmed=True),
         readers.launch_template),
        ("dhcp-options", "AWS::EC2::DHCPOptions",
         L("ec2", "DescribeDhcpOptions", "DhcpOptions", "DhcpOptionsId", also={"Tags": "Tags"}, confirmed=True),
         readers.dhcp_options),
        # Cloud Control lists the account's own snapshots, by ARN; DescribeSnapshots without an
        # owner answers with every public one.
        ("snapshots", "AWS::EC2::Snapshot",
         L("ec2", "DescribeSnapshots", "Snapshots", _snapshot_arn, key="Arn", args={"OwnerIds": ["self"]},
           confirmed=True),
         readers.snapshot),
        ("ipams", "AWS::EC2::IPAM", L("ec2", "DescribeIpams", "Ipams", "IpamId")),
        ("ipam-pools", "AWS::EC2::IPAMPool", L("ec2", "DescribeIpamPools", "IpamPools", "IpamPoolId")),
        ("ipam-external-resource-verification-tokens", "AWS::EC2::IpamExternalResourceVerificationToken",
         L( "ec2", "DescribeIpamExternalResourceVerificationTokens", "IpamExternalResourceVerificationTokens",
           "IpamExternalResourceVerificationTokenArn", tokens=NEXT)),
    ],
    "ecr": [
        ("repositories", "AWS::ECR::Repository",
         L("ecr", "DescribeRepositories", "repositories", "repositoryName", key="RepositoryName", confirmed=True),
         readers.ecr_repository),
        ("registry-scanning-configurations", "AWS::ECR::RegistryScanningConfiguration"),
        ("replication-configurations", "AWS::ECR::ReplicationConfiguration"),
    ],
    "ecs": [
        ("clusters", "AWS::ECS::Cluster", L("ecs", "ListClusters", "clusterArns", _name_of_arn, key="ClusterName")),
        ("services", "AWS::ECS::Service"),
        ("task-definitions", "AWS::ECS::TaskDefinition"),
    ],
    "efs": [
        ("file-systems", "AWS::EFS::FileSystem",
         L("efs", "DescribeFileSystems", "FileSystems", "FileSystemId", confirmed=True), readers.efs_file_system),
        ("access-points", "AWS::EFS::AccessPoint", L("efs", "DescribeAccessPoints", "AccessPoints", "AccessPointId")),
    ],
    "eks": [("clusters", "AWS::EKS::Cluster", L("eks", "ListClusters", "clusters", key="Name"))],
    "elasticache": [
        ("cache-clusters", "AWS::ElastiCache::CacheCluster",
         L("elasticache", "DescribeCacheClusters", "CacheClusters", "CacheClusterId", key="ClusterName")),
        ("replication-groups", "AWS::ElastiCache::ReplicationGroup",
         L("elasticache", "DescribeReplicationGroups", "ReplicationGroups", "ReplicationGroupId")),
        ("subnet-groups", "AWS::ElastiCache::SubnetGroup",
         L("elasticache", "DescribeCacheSubnetGroups", "CacheSubnetGroups", "CacheSubnetGroupName")),
    ],
    "elbv2": [
        ("load-balancers", "AWS::ElasticLoadBalancingV2::LoadBalancer",
         L("elbv2", "DescribeLoadBalancers", "LoadBalancers", "LoadBalancerArn")),
        ("target-groups", "AWS::ElasticLoadBalancingV2::TargetGroup",
         L("elbv2", "DescribeTargetGroups", "TargetGroups", "TargetGroupArn")),
    ],
    "emr": [("clusters", "AWS::EMR::Cluster", L("emr", "ListClusters", "Clusters", "Id"))],
    "events": [
        ("event-buses", "AWS::Events::EventBus",
         L("events", "ListEventBuses", "EventBuses", "Name", tokens=NEXT, confirmed=True),
         readers.event_bus),
        ("rules", "AWS::Events::Rule", L("events", "ListRules", "Rules", "Arn", confirmed=True), readers.events_rule),
    ],
    # ListDeliveryStreams gives no token, only "there are more": 10,000 names at once, and past that Cloud Control.
    "firehose": [("delivery-streams", "AWS::KinesisFirehose::DeliveryStream",
                  L("firehose", "ListDeliveryStreams", "DeliveryStreamNames", key="DeliveryStreamName",
                    args={"Limit": 10000}, more="HasMoreDeliveryStreams"))],
    "glue": [
        ("catalogs", "AWS::Glue::Catalog"),
        ("databases", "AWS::Glue::Database", L("glue", "GetDatabases", "DatabaseList", "Name", key="DatabaseName")),
        ("jobs", "AWS::Glue::Job", L("glue", "ListJobs", "JobNames", key="Name")),
    ],
    # iam/roles and iam/instance-profiles are services/iam.py (RoleLastUsed, used-by/).
    "iam": [
        ("groups", "AWS::IAM::Group", L("iam", "ListGroups", "Groups", "GroupName", confirmed=True), readers.iam_group),
        ("policies", "AWS::IAM::ManagedPolicy",
         L("iam", "ListPolicies", "Policies", "Arn", key="PolicyArn", confirmed=True),
         readers.managed_policy),
        ("users", "AWS::IAM::User", L("iam", "ListUsers", "Users", "UserName", confirmed=True), readers.iam_user),
    ],
    "imagebuilder": [
        ("components", "AWS::ImageBuilder::Component"),
        ("distribution-configurations", "AWS::ImageBuilder::DistributionConfiguration",
         L("imagebuilder", "ListDistributionConfigurations", "distributionConfigurationSummaryList", "arn", key="Arn")),
        ("images", "AWS::ImageBuilder::Image"),
        ("image-pipelines", "AWS::ImageBuilder::ImagePipeline",
         L("imagebuilder", "ListImagePipelines", "imagePipelineList", "arn", key="Arn")),
        ("image-recipes", "AWS::ImageBuilder::ImageRecipe",
         L("imagebuilder", "ListImageRecipes", "imageRecipeSummaryList", "arn", key="Arn")),
        ("infrastructure-configurations", "AWS::ImageBuilder::InfrastructureConfiguration",
         L("imagebuilder", "ListInfrastructureConfigurations", "infrastructureConfigurationSummaryList", "arn",
           key="Arn")),
    ],
    "iot": [
        ("certificates", "AWS::IoT::Certificate",
         L("iot", "ListCertificates", "certificates", "certificateId", key="Id")),
        ("policies", "AWS::IoT::Policy", L("iot", "ListPolicies", "policies", "policyName", key="Id")),
        ("things", "AWS::IoT::Thing", L("iot", "ListThings", "things", "thingName", key="ThingName")),
        ("thing-groups", "AWS::IoT::ThingGroup",
         L("iot", "ListThingGroups", "thingGroups", "groupName", key="ThingGroupName")),
    ],
    "iotsitewise": [("asset-models", "AWS::IoTSiteWise::AssetModel",
                     L("iotsitewise", "ListAssetModels", "assetModelSummaries", "id", key="AssetModelId"))],
    "kinesis": [("streams", "AWS::Kinesis::Stream", L("kinesis", "ListStreams", "StreamNames", key="Name"))],
    "kinesisanalyticsv2": [("applications", "AWS::KinesisAnalyticsV2::Application",
                            L("kinesisanalyticsv2", "ListApplications", "ApplicationSummaries", "ApplicationName"))],
    # kms/keys is services/kms.py: Cloud Control's listing leaves out keys pending deletion.
    "kms": [
        ("aliases", "AWS::KMS::Alias",
         L("kms", "ListAliases", "Aliases", "AliasName", confirmed=True),
         readers.kms_alias),
    ],
    # lambda/functions is services/lambda_.py (links to the role, log group, VPC).
    "lambda": [
        ("event-source-mappings", "AWS::Lambda::EventSourceMapping",
         L("lambda", "ListEventSourceMappings", "EventSourceMappings", "UUID", key="Id")),
    ],
    "lightsail": [
        ("disks", "AWS::Lightsail::Disk", L("lightsail", "GetDisks", "disks", "name", key="DiskName")),
        ("instances", "AWS::Lightsail::Instance",
         L("lightsail", "GetInstances", "instances", "name", key="InstanceName")),
    ],
    "logs": [  # log-groups is services/logs.py (a name search: the directory can be too large to list)
        # A filter is named as Cloud Control identifies it, `<log group>|<filter>`.
        ("metric-filters", "AWS::Logs::MetricFilter",
         L("logs", "DescribeMetricFilters", "metricFilters", _metric_filter,
           also={"LogGroupName": "logGroupName", "FilterName": "filterName"})),
        ("destinations", "AWS::Logs::Destination",
         L("logs", "DescribeDestinations", "destinations", "destinationName", key="DestinationName")),
        ("deliveries", "AWS::Logs::Delivery", L("logs", "DescribeDeliveries", "deliveries", "id", key="DeliveryId")),
        ("resource-policies", "AWS::Logs::ResourcePolicy",
         L("logs", "DescribeResourcePolicies", "resourcePolicies", "policyName", key="PolicyName")),
        ("account-policies", "AWS::Logs::AccountPolicy",
         {"list_models": tuple({"PolicyType": t} for t in LOG_POLICY_TYPES)}),
    ],
    "mediaconvert": [("queues", "AWS::MediaConvert::Queue",
                      L("mediaconvert", "ListQueues", "Queues", "Name", confirmed=True),
                      readers.mediaconvert_queue)],
    "medialive": [
        ("inputs", "AWS::MediaLive::Input", L("medialive", "ListInputs", "Inputs", "Id")),
        ("input-security-groups", "AWS::MediaLive::InputSecurityGroup",
         L("medialive", "ListInputSecurityGroups", "InputSecurityGroups", "Id")),
    ],
    "mq": [("brokers", "AWS::AmazonMQ::Broker", L("mq", "ListBrokers", "BrokerSummaries", "BrokerId", key="Id"))],
    "neptune": [("db-clusters", "AWS::Neptune::DBCluster")],
    "neptune-graph": [("graphs", "AWS::NeptuneGraph::Graph",
                       L("neptune-graph", "ListGraphs", "graphs", "id", key="GraphId"))],
    "network-firewall": [("firewalls", "AWS::NetworkFirewall::Firewall",
                          L("network-firewall", "ListFirewalls", "Firewalls", "FirewallArn"))],
    "omics": [("sequence-stores", "AWS::Omics::SequenceStore",
               L("omics", "ListSequenceStores", "sequenceStores", "id", key="SequenceStoreId"))],
    "rds": [
        ("db-clusters", "AWS::RDS::DBCluster", L("rds", "DescribeDBClusters", "DBClusters", "DBClusterIdentifier")),
        ("db-instances", "AWS::RDS::DBInstance",
         L("rds", "DescribeDBInstances", "DBInstances", "DBInstanceIdentifier")),
        ("db-subnet-groups", "AWS::RDS::DBSubnetGroup",
         L("rds", "DescribeDBSubnetGroups", "DBSubnetGroups", "DBSubnetGroupName", confirmed=True),
         readers.db_subnet_group),
        ("option-groups", "AWS::RDS::OptionGroup",
         L("rds", "DescribeOptionGroups", "OptionGroupsList", "OptionGroupName", confirmed=True),
         readers.option_group),
    ],
    "redshift": [("clusters", "AWS::Redshift::Cluster",
                  L("redshift", "DescribeClusters", "Clusters", "ClusterIdentifier"))],
    "redshift-serverless": [("workgroups", "AWS::RedshiftServerless::Workgroup",
                             L("redshift-serverless", "ListWorkgroups", "workgroups", "workgroupName",
                               key="WorkgroupName"))],
    # Global (nodes.GLOBAL_SERVICES): /global/route53/. A zone is named by its
    # id, as Cloud Control identifies it; `ls -l` shows its domain name.
    "route53": [
        # A zone's id comes as "/hostedzone/Z123"; Cloud Control names it "Z123". Its domain name is what `ls -l` shows.
        ("hosted-zones", "AWS::Route53::HostedZone", {"summarize": _keep("Name"), "note_of": lambda s: s.get("Name")},
         L("route53", "ListHostedZones", "HostedZones", _last("Id"), key="Id", also={"Name": "Name"}, confirmed=True),
         readers.hosted_zone),
        ("health-checks", "AWS::Route53::HealthCheck",
         L("route53", "ListHealthChecks", "HealthChecks", "Id", key="HealthCheckId")),
        ("query-logging-configs", "AWS::Route53::QueryLoggingConfig"),
    ],
    # s3/ (general, directory and table buckets, their keys) is services/s3.py;
    # a bucket's policy (AWS::S3::BucketPolicy) is the .policy.json in it.
    "s3control": [("access-points", "AWS::S3::AccessPoint",
                   L("s3control", "ListAccessPoints", "AccessPointList", "Name", args=lambda ctx,
                     region: {"AccountId": ctx.account()}, tokens=NEXT))],
    "s3vectors": [("vector-buckets", "AWS::S3Vectors::VectorBucket",
                   L("s3vectors", "ListVectorBuckets", "vectorBuckets", "vectorBucketArn", key="VectorBucketArn"))],
    "sagemaker": [("images", "AWS::SageMaker::Image", L("sagemaker", "ListImages", "Images", "ImageArn"))],
    "scheduler": [("schedules", "AWS::Scheduler::Schedule", L("scheduler", "ListSchedules", "Schedules", "Name"))],
    "secretsmanager": [("secrets", "AWS::SecretsManager::Secret",
                        L("secretsmanager", "ListSecrets", "SecretList", "ARN", key="Id", confirmed=True),
                        readers.secret)],
    "servicediscovery": [
        ("http-namespaces", "AWS::ServiceDiscovery::HttpNamespace",
         _typed("servicediscovery", "ListNamespaces", "Namespaces", "HTTP")),
        ("private-dns-namespaces", "AWS::ServiceDiscovery::PrivateDnsNamespace",
         _typed("servicediscovery", "ListNamespaces", "Namespaces", "DNS_PRIVATE")),
        ("public-dns-namespaces", "AWS::ServiceDiscovery::PublicDnsNamespace",
         _typed("servicediscovery", "ListNamespaces", "Namespaces", "DNS_PUBLIC")),
        ("services", "AWS::ServiceDiscovery::Service", L("servicediscovery", "ListServices", "Services", "Id")),
    ],
    "ssm": [
        ("maintenance-windows", "AWS::SSM::MaintenanceWindow",
         L("ssm", "DescribeMaintenanceWindows", "WindowIdentities", "WindowId")),
        ("parameters", "AWS::SSM::Parameter", L("ssm", "DescribeParameters", "Parameters", "Name", confirmed=True)),
    ],
    "stepfunctions": [("state-machines", "AWS::StepFunctions::StateMachine",
                       L("stepfunctions", "ListStateMachines", "stateMachines", "stateMachineArn", key="Arn"))],
    "transfer": [("servers", "AWS::Transfer::Server", L("transfer", "ListServers", "Servers", "Arn"))],
    "wafv2": [
        ("rule-groups", "AWS::WAFv2::RuleGroup", {"list_models": waf_scopes}),
        ("web-acls", "AWS::WAFv2::WebACL", {"list_models": waf_scopes}),
    ],
    "wellarchitected": [("workloads", "AWS::WellArchitected::Workload",
                         L("wellarchitected", "ListWorkloads", "WorkloadSummaries", "WorkloadArn", tokens=NEXT))],
}


def resource(service: str, category: str, type_name: str, **overrides: Any) -> ResourceDef:
    """A Cloud Control resource directory of `metadata.json` files. `overrides`
    are `ResourceDef` fields (name_of, summarize, children, ...)."""
    fields: dict[str, Any] = {"children": [metadata_file()], "type_check": False}
    fields.update(overrides)
    return ResourceDef(service=service, category=category, type_name=type_name, **fields)


def categories(service: str) -> list[ResourceDef]:
    """The catalog's resource definitions for one service, in catalog order
    (for a service module to include next to its own)."""
    out = []
    for category, type_name, *more in CATALOG.get(service, []):
        overrides: dict[str, Any] = {}
        for extra in more:
            if isinstance(extra, L):
                overrides["native_list"] = extra
            elif isinstance(extra, Reader):
                overrides["native_read"] = extra
            else:
                overrides.update(extra)
        out.append(resource(service, category, type_name, **overrides))
    return out


def services(exclude: set[str] | frozenset[str] = frozenset()) -> list[ServiceDef]:
    """One `ServiceDef` per catalog service not in `exclude` (the services
    with a module of their own), alphabetical."""
    return [ServiceDef(name, categories(name)) for name in sorted(CATALOG) if name not in exclude]


def types() -> dict[str, tuple[str, str]]:
    """Every catalog type name -> (service, category)."""
    return {entry[1]: (service, entry[0]) for service, entries in CATALOG.items() for entry in entries}
