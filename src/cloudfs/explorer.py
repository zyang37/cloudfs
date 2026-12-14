"""Discover regional resource types using existing AWS Resource Explorer indexes.

Only ListIndexes and ListResources are used. A region without its own index
uses normal listings. Global resources require an aggregator. Snapshots
contain counts and coverage, never resource records. Discovery decides when
a live listing takes precedence.
"""

from __future__ import annotations

import threading
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import paths
from .errors import transient as is_transient
from .guard import Budget, BudgetExceeded, Cancelled, GuardError
from .model import NodeError
from .nodes import GLOBAL, GLOBAL_SERVICES, ResourceDef, ServiceDef

if TYPE_CHECKING:
    from .nodes import Node
    from .vfs import Ctx

SERVICE = "resource-explorer-2"
OPERATIONS: frozenset[tuple[str, str]] = frozenset({(SERVICE, "ListIndexes"), (SERVICE, "ListResources")})
# Discovery has read permissions but no directory in the virtual filesystem.
DISCOVERY = ServiceDef(SERVICE, categories=[], operations=OPERATIONS)
PHASE = "warmup"  # the guard phase of the background warmup's requests
PAGE = 1000  # ListResources' largest page
MAX_ROUNDS = 6  # queries per chunk and region before the types still unseen are left uncounted
PAGES_PER_QUERY = 3  # pages of one query before the types seen so far are given up as lower bounds
# GLOBAL (nodes.GLOBAL, "global") is also Resource Explorer's "region" of IAM,
# CloudFront and Route 53 resources, and GLOBAL_SERVICES the services under /global/.
WARM_PACE = 0.25  # minimum interval between background requests
RETRY_AFTER = 30.0  # seconds a transient failure (a throttle, a 5xx) is remembered, not the TTL


# --------------------------------------------------------------------------
# CloudFormation type -> Resource Explorer type
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Mapping:
    """How a type directory reads from the index. `types`: the Resource
    Explorer types that list in this directory. `shared`: other directories
    list as these types too, so some of them says nothing about this one.
    `partial`: the directory also lists what Resource Explorer does not
    index, so none of them says nothing either."""

    types: tuple[str, ...]
    shared: bool = False
    partial: bool = False

    @property
    def is_global(self) -> bool:
        return any(t.partition(":")[0] in GLOBAL_SERVICES for t in self.types)


def shared(rex_type: str) -> Mapping:
    return Mapping((rex_type,), shared=True)


def partial(*rex_types: str) -> Mapping:
    return Mapping(tuple(rex_types), partial=True)


# A plain string is an exact mapping: the directory is empty when the index
# has none of that type, and has something when it has some.
TYPES: dict[str, str | Mapping] = {
    "AWS::AmazonMQ::Broker": "mq:broker",
    "AWS::Amplify::App": "amplify:apps",
    "AWS::ApiGateway::RestApi": "apigateway:restapis",
    "AWS::ApiGatewayV2::Api": "apigateway:apis",
    "AWS::AppConfig::Application": "appconfig:application",
    "AWS::AppStream::Stack": "appstream:stack",
    "AWS::Athena::WorkGroup": "athena:workgroup",
    "AWS::AutoScaling::AutoScalingGroup": "autoscaling:autoScalingGroup",
    "AWS::Backup::BackupPlan": "backup:backup-plan",
    "AWS::Backup::BackupVault": "backup:backup-vault",
    "AWS::Batch::ComputeEnvironment": "batch:compute-environment",
    # batch/job-definitions also lists the INACTIVE (deregistered) ones, which the index need not hold.
    "AWS::Batch::JobDefinition": partial("batch:job-definition"),
    "AWS::Batch::JobQueue": "batch:job-queue",
    "AWS::Bedrock::KnowledgeBase": "bedrock:knowledge-base",
    "AWS::BedrockAgentCore::Runtime": "bedrock-agentcore:runtime",
    "AWS::CertificateManager::Certificate": "acm:certificate",
    "AWS::CloudFormation::Stack": "cloudformation:stack",
    "AWS::CloudFront::Distribution": "cloudfront:distribution",
    "AWS::CloudFront::Function": "cloudfront:function",
    "AWS::CloudFront::OriginAccessControl": "cloudfront:origin-access-control",
    # Metric and composite alarms are both cloudwatch:alarm.
    "AWS::CloudWatch::Alarm": shared("cloudwatch:alarm"),
    "AWS::CloudWatch::CompositeAlarm": shared("cloudwatch:alarm"),
    "AWS::CloudWatch::MetricStream": "cloudwatch:metric-stream",
    "AWS::CodeBuild::Project": "codebuild:project",
    "AWS::CodeCommit::Repository": "codecommit:repository",
    "AWS::CodeDeploy::Application": "codedeploy:application",
    "AWS::CodePipeline::Pipeline": "codepipeline:pipeline",
    "AWS::Cognito::UserPool": "cognito-idp:userpool",
    "AWS::CustomerProfiles::Domain": "profile:domains",
    "AWS::DMS::Endpoint": "dms:endpoint",
    "AWS::DMS::ReplicationSubnetGroup": "dms:subgrp",
    "AWS::DMS::ReplicationTask": "dms:task",
    # Every DataSync location type is datasync:location.
    "AWS::DataSync::LocationAzureBlob": shared("datasync:location"),
    "AWS::DataSync::LocationEFS": shared("datasync:location"),
    "AWS::DataSync::LocationFSxLustre": shared("datasync:location"),
    "AWS::DataSync::LocationFSxONTAP": shared("datasync:location"),
    "AWS::DataSync::LocationFSxOpenZFS": shared("datasync:location"),
    "AWS::DataSync::LocationFSxWindows": shared("datasync:location"),
    "AWS::DataSync::LocationHDFS": shared("datasync:location"),
    "AWS::DataSync::LocationNFS": shared("datasync:location"),
    "AWS::DataSync::LocationObjectStorage": shared("datasync:location"),
    "AWS::DataSync::LocationS3": shared("datasync:location"),
    "AWS::DataSync::LocationSMB": shared("datasync:location"),
    "AWS::DataSync::Task": "datasync:task",
    # Both directory kinds are ds:directory.
    "AWS::DirectoryService::MicrosoftAD": shared("ds:directory"),
    "AWS::DirectoryService::SimpleAD": shared("ds:directory"),
    "AWS::DynamoDB::Table": "dynamodb:table",
    "AWS::EC2::FlowLog": "ec2:vpc-flow-log",
    "AWS::EC2::IPAM": "ec2:ipam",
    "AWS::EC2::IPAMPool": "ec2:ipam-pool",
    "AWS::EC2::DHCPOptions": "ec2:dhcp-options",
    "AWS::EC2::EIP": "ec2:elastic-ip",
    "AWS::EC2::Image": "ec2:image",
    "AWS::EC2::Instance": "ec2:instance",
    "AWS::EC2::InternetGateway": "ec2:internet-gateway",
    "AWS::EC2::KeyPair": "ec2:key-pair",
    "AWS::EC2::LaunchTemplate": "ec2:launch-template",
    "AWS::EC2::NatGateway": "ec2:natgateway",
    "AWS::EC2::NetworkAcl": "ec2:network-acl",
    "AWS::EC2::NetworkInterface": "ec2:network-interface",
    "AWS::EC2::RouteTable": "ec2:route-table",
    "AWS::EC2::SecurityGroup": "ec2:security-group",
    "AWS::EC2::Snapshot": "ec2:snapshot",
    "AWS::EC2::Subnet": "ec2:subnet",
    "AWS::EC2::TransitGateway": "ec2:transit-gateway",
    "AWS::EC2::TransitGatewayAttachment": "ec2:transit-gateway-attachment",
    "AWS::EC2::TransitGatewayRouteTable": "ec2:transit-gateway-route-table",
    "AWS::EC2::VPC": "ec2:vpc",
    "AWS::EC2::VPCEndpoint": "ec2:vpc-endpoint",
    "AWS::EC2::VPCPeeringConnection": "ec2:vpc-peering-connection",
    "AWS::EC2::Volume": "ec2:volume",
    "AWS::ECR::Repository": "ecr:repository",
    "AWS::ECS::Cluster": "ecs:cluster",
    "AWS::ECS::Service": "ecs:service",
    "AWS::ECS::TaskDefinition": "ecs:task-definition",
    "AWS::EFS::AccessPoint": "elasticfilesystem:access-point",
    "AWS::EFS::FileSystem": "elasticfilesystem:file-system",
    "AWS::EKS::Cluster": "eks:cluster",
    "AWS::EMR::Cluster": "elasticmapreduce:cluster",
    "AWS::ElastiCache::CacheCluster": "elasticache:cluster",
    "AWS::ElastiCache::ReplicationGroup": "elasticache:replicationgroup",
    "AWS::ElastiCache::SubnetGroup": "elasticache:subnetgroup",
    # The same index type also covers classic load balancers.
    "AWS::ElasticLoadBalancingV2::LoadBalancer": shared("elasticloadbalancing:loadbalancer"),
    "AWS::ElasticLoadBalancingV2::TargetGroup": "elasticloadbalancing:targetgroup",
    "AWS::Events::EventBus": "events:event-bus",
    # Rules on every event bus are indexed; events/rules/ lists the default bus's.
    "AWS::Events::Rule": shared("events:rule"),
    "AWS::Glue::Database": "glue:database",
    "AWS::Glue::Job": "glue:job",
    "AWS::IAM::Group": "iam:group",
    "AWS::IAM::InstanceProfile": "iam:instance-profile",
    "AWS::IAM::ManagedPolicy": "iam:policy",
    "AWS::IAM::Role": "iam:role",
    "AWS::IAM::User": "iam:user",
    "AWS::ImageBuilder::Component": "imagebuilder:component",
    "AWS::ImageBuilder::DistributionConfiguration": "imagebuilder:distribution-configuration",
    "AWS::ImageBuilder::Image": "imagebuilder:image",
    "AWS::ImageBuilder::ImagePipeline": "imagebuilder:image-pipeline",
    "AWS::ImageBuilder::ImageRecipe": "imagebuilder:image-recipe",
    "AWS::ImageBuilder::InfrastructureConfiguration": "imagebuilder:infrastructure-configuration",
    "AWS::IoT::Certificate": "iot:cert",
    "AWS::IoT::Policy": "iot:policy",
    "AWS::IoT::Thing": "iot:thing",
    "AWS::IoT::ThingGroup": "iot:thinggroup",
    "AWS::IoTSiteWise::AssetModel": "iotsitewise:asset-model",
    "AWS::KMS::Key": "kms:key",
    "AWS::Kinesis::Stream": "kinesis:stream",
    "AWS::KinesisAnalyticsV2::Application": "kinesisanalytics:application",
    "AWS::KinesisFirehose::DeliveryStream": "firehose:deliverystream",
    "AWS::Lambda::EventSourceMapping": "lambda:event-source-mapping",
    "AWS::Lambda::Function": "lambda:function",
    "AWS::Logs::Destination": "logs:destination",
    "AWS::Logs::LogGroup": "logs:log-group",
    # Neptune and DocumentDB clusters and instances carry RDS ARNs, and the
    # RDS directories list them too.
    "AWS::Neptune::DBCluster": shared("rds:cluster"),
    "AWS::NetworkFirewall::Firewall": "network-firewall:firewall",
    "AWS::RDS::DBCluster": shared("rds:cluster"),
    "AWS::RDS::DBInstance": shared("rds:db"),
    "AWS::RDS::DBSubnetGroup": "rds:subgrp",
    "AWS::RDS::OptionGroup": "rds:og",
    "AWS::Redshift::Cluster": "redshift:cluster",
    "AWS::Route53::HealthCheck": "route53:healthcheck",
    "AWS::Route53::HostedZone": "route53:hostedzone",
    "AWS::S3::AccessPoint": "s3:accesspoint",
    # s3/ lists general, directory and table buckets; table buckets are not indexed.
    "AWS::S3::Bucket": partial("s3:bucket", "s3express:bucket"),
    "AWS::SNS::Topic": "sns:topic",
    "AWS::SQS::Queue": "sqs:queue",
    "AWS::SSM::MaintenanceWindow": "ssm:maintenancewindow",
    "AWS::SSM::Parameter": "ssm:parameter",
    "AWS::SageMaker::Image": "sagemaker:image",
    "AWS::SecretsManager::Secret": "secretsmanager:secret",
    "AWS::ServiceDiscovery::Service": "servicediscovery:service",
    "AWS::StepFunctions::StateMachine": "states:stateMachine",
    "AWS::Transfer::Server": "transfer:server",
    # Both scopes: the index files a CLOUDFRONT-scope web ACL under us-east-1,
    # where wafv2/ lists it.
    "AWS::WAFv2::RuleGroup": "wafv2:rulegroup",
    "AWS::WAFv2::WebACL": "wafv2:webacl",
    "AWS::WellArchitected::Workload": "wellarchitected:workload",
}

# These types require direct listings. A regional ls marks them as unindexed.
NOT_INDEXED: dict[str, str] = {
    "AWS::Backup::BackupSelection": "part of a backup plan",
    "AWS::CloudFront::DistributionTenant": "no Resource Explorer type",
    "AWS::DataSync::Agent": "no Resource Explorer type",
    "AWS::EC2::IpamExternalResourceVerificationToken": "no Resource Explorer type",
    "AWS::EC2::VPCEndpointService": "no Resource Explorer type",
    "AWS::ECR::RegistryScanningConfiguration": "a setting, not a resource",
    "AWS::ECR::ReplicationConfiguration": "a setting, not a resource",
    "AWS::Glue::Catalog": "a setting, not a resource",
    "AWS::KMS::Alias": "no Resource Explorer type",
    "AWS::Lightsail::Disk": "no Resource Explorer type",
    "AWS::Lightsail::Instance": "no Resource Explorer type",
    "AWS::Logs::AccountPolicy": "a setting, not a resource",
    "AWS::Logs::Delivery": "no Resource Explorer type",
    "AWS::Logs::MetricFilter": "part of a log group",
    "AWS::Logs::ResourcePolicy": "no Resource Explorer type",
    "AWS::MediaConvert::Queue": "no Resource Explorer type",
    "AWS::MediaLive::Input": "no Resource Explorer type",
    "AWS::MediaLive::InputSecurityGroup": "no Resource Explorer type",
    "AWS::NeptuneGraph::Graph": "no Resource Explorer type",
    "AWS::Omics::SequenceStore": "no Resource Explorer type",
    "AWS::Rbin::Rule": "no Resource Explorer type",
    "AWS::Route53::QueryLoggingConfig": "no Resource Explorer type",
    "AWS::RedshiftServerless::Workgroup": "no Resource Explorer type",
    "AWS::S3Vectors::VectorBucket": "no Resource Explorer type",
    "AWS::Scheduler::Schedule": "only schedule groups are indexed",
    "AWS::ServerlessRepo::Application": "no Resource Explorer type",
    "AWS::ServiceDiscovery::HttpNamespace": "only services are indexed",
    "AWS::ServiceDiscovery::PrivateDnsNamespace": "only services are indexed",
    "AWS::ServiceDiscovery::PublicDnsNamespace": "only services are indexed",
}

# Services whose directories list a part of a type, not the type: the Recycle
# Bin's images/, snapshots/ and volumes/ are what a rule kept, under the EC2
# type names, while the index counts every image, snapshot and volume there
# is. The index says nothing about them; they are checked as before.
UNINDEXED_SERVICES: frozenset[str] = frozenset({"rbin"})

MAPPINGS: dict[str, Mapping] = {k: (v if isinstance(v, Mapping) else Mapping((v,))) for k, v in TYPES.items()}


# Keep unrelated types out of the pages and leave space for the region filter.
FILTER_MAX = 1800  # room left for "region:<name> "


def _chunks(types: list[str], limit: int = FILTER_MAX) -> list[str]:
    out: list[list[str]] = [[]]
    for t in types:
        if out[-1] and len("resourcetype:" + ",".join(out[-1] + [t])) > limit:
            out.append([])
        out[-1].append(t)
    return ["resourcetype:" + ",".join(c) for c in out if c]


CHUNKS: list[str] = _chunks(sorted({t for m in MAPPINGS.values() for t in m.types}))


# --------------------------------------------------------------------------
# What the index said about one region
# --------------------------------------------------------------------------
@dataclass
class Snapshot:
    """One region's resources by Resource Explorer type, as of `at`.
    `atleast`: types seen in a full page, whose count is what was seen, at
    least (they have something, which is all the pruning needs); `uncounted`:
    types never seen because the queries ran out (MAX_ROUNDS), so none of
    them says nothing; `error`: the region could not be read (why), and
    nothing is known; `transient`: that error may pass if asked again soon."""

    at: float
    counts: dict[str, int]
    atleast: list[str] = field(default_factory=list)
    uncounted: list[str] = field(default_factory=list)
    error: str | None = None
    transient: bool = False

    @property
    def complete(self) -> bool:
        return not self.uncounted and not self.error

    def to_json(self) -> dict[str, Any]:
        return {
            "at": self.at,
            "counts": self.counts,
            "atleast": self.atleast,
            "uncounted": self.uncounted,
            "error": self.error,
            "transient": self.transient,
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> Snapshot:
        return cls(
            float(d["at"]),
            dict(d.get("counts") or {}),
            list(d.get("atleast") or []),
            list(d.get("uncounted") or []),
            d.get("error"),
            bool(d.get("transient")),
        )

    def count(self, types: tuple[str, ...]) -> int:
        return sum(self.counts.get(t, 0) for t in types)

    def exact(self, types: tuple[str, ...]) -> bool:
        """Whether `count(types)` is the number there are, not a lower bound."""
        return not any(t in self.atleast or t in self.uncounted for t in types)

    def knows_none(self, types: tuple[str, ...]) -> bool:
        """Whether seeing none of `types` means there are none."""
        return not self.error and not any(t in self.uncounted for t in types)


class Explorer:
    """The session's reader of the Resource Explorer index (see the module
    docstring). Requests go through `ctx.call`, so the guard, the budget of
    the calling thread and --debug see them like any other."""

    KEY = "explorer"

    def __init__(self, ctx: Ctx, ttl: float = 300.0):
        self.ctx = ctx
        self.ttl = ttl
        self._lock = threading.Lock()
        self._loading: dict[str, threading.Lock] = {}
        self._warm: threading.Thread | None = None
        self._stop = threading.Event()
        self._pace = WARM_PACE
        self._demand = threading.Event()

    # --- what a directory's emptiness check can take from the index --------------
    def state(self, node: Node, fetch: bool = True) -> bool | None:
        """True: the index says this type directory is empty in its region.
        False: it has something. None: the index does not say (an unmapped
        or shared type, a region without an index of the account's own, a
        read that failed, or nothing fetched yet with `fetch` off)."""
        rdef = getattr(node, "rdef", None)
        if not isinstance(rdef, ResourceDef) or node.region is None or rdef.service in UNINDEXED_SERVICES:
            return None
        m = MAPPINGS.get(rdef.type_name)
        if m is None:
            return None
        snap = self.snapshot(GLOBAL if m.is_global else node.region, fetch)
        if snap is None or snap.error:
            return None
        n = snap.count(m.types)
        if n == 0:
            return True if snap.knows_none(m.types) and not m.partial else None
        return None if m.shared else False

    def unindexed(self, node: Node, fetch: bool = True) -> bool:
        """Whether `node` is a type directory the index says nothing about
        although it has a reading for the region: a type Resource Explorer
        does not index (NOT_INDEXED, or a service in UNINDEXED_SERVICES) while
        the region's snapshot is there and without error. Only a listing can
        say whether such a directory is empty; `ls` hides it as "not indexed"
        rather than pay for one. A mapped type is never "unindexed": `state`
        answers for it, or the listing does (shared and partial mappings)."""
        rdef = getattr(node, "rdef", None)
        if not isinstance(rdef, ResourceDef) or node.region is None:
            return False
        if rdef.type_name in MAPPINGS and rdef.service not in UNINDEXED_SERVICES:
            return False
        # A global service's reading is the account's global one (the aggregator's).
        snap = self.snapshot(GLOBAL if rdef.service in GLOBAL_SERVICES else node.region, fetch)
        return snap is not None and not snap.error

    def regions_without_index(self) -> list[str]:
        """Return known unindexed regions so multi-region listings can check them last."""
        out = []
        for key, d in self.ctx.index.kv_items(f"{self.KEY}:").items():
            region = key[len(self.KEY) + 1 :]
            if region not in ("indexes", GLOBAL) and (d.get("error") or "").startswith("no Resource Explorer index"):
                out.append(region)
        return sorted(out)

    def count(self, path: str) -> tuple[int, bool] | None:
        """How many resources the index has for the type directory at `path`
        (a region's, from what was already fetched), when that is what the
        directory lists, and whether that is the number rather than a lower
        bound; None when it does not know."""
        segs = paths.split(path)
        if len(segs) not in (2, 3):
            return None
        service = self.ctx.services_by_name.get(segs[1])
        if service is None:
            return None
        if len(segs) == 2:
            rdef = service.categories[0] if service.flat and service.categories else None
        else:
            rdef = service.category(paths.unescape(segs[2])) if not service.flat else None
        if not isinstance(rdef, ResourceDef) or rdef.service in UNINDEXED_SERVICES:
            return None
        m = MAPPINGS.get(rdef.type_name)
        if m is None or m.shared:
            return None
        snap = self.snapshot(GLOBAL if m.is_global else segs[0], fetch=False)
        if snap is None or snap.error:
            return None
        n = snap.count(m.types)
        if n == 0 and (not snap.knows_none(m.types) or m.partial):
            return None
        return n, snap.exact(m.types) and not m.partial

    def age(self, path: str) -> float | None:
        """When the reading that answers for `path` (its region's, or the
        account's global one) was taken; None when there is none."""
        segs = paths.split(path)
        if not segs:
            return None
        snap = self._load(segs[0])
        return snap.at if snap is not None else None

    # --- snapshots ---------------------------------------------------------------
    def snapshot(self, region: str, fetch: bool = True) -> Snapshot | None:
        """The region's snapshot (GLOBAL: the account's global resources),
        fresh within the TTL, fetched now if `fetch` and it is not. Parallel
        callers asking for the same region wait for one fetch."""
        snap = self._load(region)
        if snap is not None and self._fresh(snap.at, snap.transient):
            return snap
        if not fetch:
            return None
        # A foreground miss can be waiting for the region or the shared
        # ListIndexes lock. Let the current warmup finish without pacing.
        if self._warm is not None and self.ctx.guard.phase == "command":
            self._demand.set()
        with self._lock:
            lock = self._loading.setdefault(region, threading.Lock())
        with lock:
            snap = self._load(region)
            if snap is not None and self._fresh(snap.at, snap.transient):
                return snap
            return self._fetch(region)

    def prime(self, regions: list[str]) -> None:
        """Fetch indexed regions before direct listings can exhaust the budget."""
        todo = []
        for region in dict.fromkeys(regions):
            snap = self._load(region)
            if snap is None or not self._fresh(snap.at, snap.transient):
                todo.append(region)

        def one(region: str) -> None:
            try:
                self.snapshot(region)
            except BudgetExceeded:
                pass

        if todo:
            self.ctx.map(one, todo)

    def _fresh(self, at: float, transient: bool = False) -> bool:
        """Whether a reading taken at `at` still answers: the TTL, or
        RETRY_AFTER for a transient failure."""
        return self.ctx.fresh(at, min(self.ttl, RETRY_AFTER) if transient else self.ttl)

    def _load(self, region: str) -> Snapshot | None:
        d = self.ctx.index.kv_get(f"{self.KEY}:{region}")
        return Snapshot.from_json(d) if d else None

    def _store(self, region: str, snap: Snapshot) -> Snapshot:
        self.ctx.index.kv_set(f"{self.KEY}:{region}", snap.to_json())
        return snap

    def indexes(self) -> dict[str, str] | None:
        """Region -> index type ("LOCAL" or "AGGREGATOR") for the regions
        where the account has an index of its own (ListIndexes, once per
        TTL); None when that could not be read (remembered for the TTL, or
        RETRY_AFTER when the failure was transient)."""
        key = f"{self.KEY}:indexes"
        d = self.ctx.index.kv_get(key)
        if d and self._fresh(float(d["at"]), bool(d.get("transient"))):
            return d.get("regions")
        with self._lock:
            lock = self._loading.setdefault(key, threading.Lock())
        with lock:
            d = self.ctx.index.kv_get(key)
            if d and self._fresh(float(d["at"]), bool(d.get("transient"))):
                return d.get("regions")
            now = self.ctx.now()
            try:
                regions: dict[str, str] = {}
                token = None
                while True:
                    kw: dict[str, Any] = {"MaxResults": 100}
                    if token:
                        kw["NextToken"] = token
                    resp = self._call(self.ctx.aws.home_region, "list_indexes", **kw)
                    for i in resp.get("Indexes", []):
                        if i.get("Region") and i.get("Type") in ("LOCAL", "AGGREGATOR"):
                            regions[i["Region"]] = i["Type"]
                    token = resp.get("NextToken")
                    if not token:
                        break
            except NodeError as exc:
                self.ctx.index.kv_set(
                    key, {"at": now, "regions": None, "error": str(exc), "transient": is_transient(exc)}
                )
                return None
            self.ctx.index.kv_set(key, {"at": now, "regions": regions})
            return regions

    def _fetch(self, region: str) -> Snapshot | None:
        """Read one region's mapped resources (GLOBAL: the account's global
        ones, from the aggregator region) and store the snapshot. Only
        regions with an index of the account's own are read (see the module
        docstring)."""
        indexes = self.indexes()
        now = self.ctx.now()
        if indexes is None:
            return None  # the failure is remembered under the indexes key
        if region == GLOBAL:
            agg = next((r for r, t in indexes.items() if t == "AGGREGATOR"), None)
            if agg is None:
                return self._store(
                    region, Snapshot(now, {}, error="no aggregator index: global resources are " "indexed only there")
                )
            return self._store(region, self._list(agg, GLOBAL))
        if region not in indexes:
            return self._store(region, Snapshot(now, {}, error=f"no Resource Explorer index in {region}"))
        return self._store(region, self._list(region, region))

    def _list(self, call_region: str, region: str) -> Snapshot:
        """ListResources in `call_region` for `region`'s resources of the
        mapped types. Read up to PAGES_PER_QUERY pages per chunk, then
        narrow the next query to types still unseen. When MAX_ROUNDS is
        reached, those types remain unknown."""
        counts: Counter[str] = Counter()
        atleast: list[str] = []
        uncounted: list[str] = []
        now = self.ctx.now()
        try:
            for chunk in CHUNKS:
                remaining = chunk[len("resourcetype:") :].split(",")
                for _ in range(MAX_ROUNDS):
                    # Bound pagination for common types, then query only the unseen types.
                    seen: Counter[str] = Counter()
                    token = None
                    for _page in range(PAGES_PER_QUERY):
                        kw: dict[str, Any] = {
                            "Filters": {"FilterString": f"region:{region} resourcetype:" + ",".join(remaining)},
                            "MaxResults": PAGE,
                        }
                        if token:
                            kw["NextToken"] = token
                        resp = self._call(call_region, "list_resources", **kw)
                        seen.update(str(r.get("ResourceType", "")) for r in resp.get("Resources", []))
                        token = resp.get("NextToken")
                        if not token:
                            break
                    counts.update(seen)
                    if not token:
                        remaining = []
                        break
                    atleast += [t for t in remaining if t in seen]
                    remaining = [t for t in remaining if t not in seen]
                    if not remaining or not seen:
                        break
                uncounted += remaining
        except NodeError as exc:
            return Snapshot(now, {}, error=str(exc), transient=is_transient(exc))
        return Snapshot(now, dict(counts), atleast, uncounted)

    # --- the background warmup (shell) -------------------------------------------
    def warm(self, regions: list[str] | None = None) -> None:
        """Fetch what is not fresh: the global resources, then every enabled
        region (or `regions`), one at a time. Runs on
        the calling thread under its budget."""
        if regions is None:
            regions = self.ctx.regions()
        index = self.ctx.index
        for region in [GLOBAL, *regions]:
            pinned = index.pinned()
            if pinned is not None and pinned != index.epoch:
                return  # `clear` since we started: what we would store is dropped anyway
            snap = self._load(region)
            if snap is not None and self._fresh(snap.at, snap.transient):
                continue
            self._demand.clear()
            if self._stop.is_set():
                return
            self.snapshot(region)

    def _call(self, region: str, operation: str, **params: Any) -> dict:
        # Pace each background page, including retries with a narrower filter.
        if self.ctx.guard.phase == PHASE:
            self._demand.wait(self._pace)
            if self._stop.is_set():
                raise Cancelled("Resource Explorer warmup cancelled")
        return self.ctx.call(SERVICE, region, operation, **params)

    def warm_in_background(self, limit: int = 200, rate: float = 4.0) -> None:
        """Start `warm` on a daemon thread with a budget of its own (phase
        "warmup"), pinned to the index epoch it starts in."""
        if rate <= 0 or (self._warm is not None and self._warm.is_alive()):
            return
        ctx = self.ctx

        self._pace = max(WARM_PACE, 1 / rate)
        epoch = ctx.index.epoch
        budget = Budget(limit, label=PHASE, command=ctx.guard.command_no, cancel=self._stop, session=False)

        def run():
            with ctx.scope(budget, PHASE, epoch):
                try:
                    self.warm()
                except (GuardError, NodeError):
                    return

        self._warm = threading.Thread(target=run, name="cloudfs-warmup", daemon=True)
        self._warm.start()

    def close(self) -> None:
        """Stop warming before the session closes its index."""
        self._stop.set()
        self._demand.set()
        self.wait()

    def wait(self, timeout: float | None = None) -> None:
        if self._warm is not None:
            self._warm.join(timeout)
