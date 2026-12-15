"""rel: the known relationships of a resource, or of a resource type directory.

Nothing is stored for this. Each query scans the resource records the index
holds (what `cat .../metadata.json` printed or would print, of any age) and
matches on the spot, so the answer is always what the cache says now. It
makes no request: the command runs it under a request budget of zero.

A relationship is found in one of four ways:

- **id**: a value in one record that is the id or the ARN of another resource
  the index knows (a listing entry or a record has both). Only values with
  the shape of an id count (`is_id`): a plain name such as `default` names
  too many things.
- **type**: a value that names a resource type CloudFS serves, by its
  CloudFormation name, its service-qualified alias, or a service's own word
  for it (`TYPE_WORDS`). It is one relationship to the type's directory: a
  rule about every resource of the type.
- **link**: a link the record's type defines (the links `ls` shows under the
  resource), so every link is a relationship whatever it was built from: a
  name, or what CloudFS observed beside the property model (a VPC's
  instances, a volume's attachments), which metadata.json does not print.
- **used-by**: an entry of the resource's `used-by/`, when that directory was
  listed. Its lookup asks AWS, so it is never run from here.

A row's SOURCE is where the reference can be seen: the resource's
metadata.json when the reference is written in it (so only what that file
prints is matched: `printed`; a link whose target's name is in it counts),
else the link's own path, or the used-by/ directory for one of its entries.

When two resources name each other (an instance lists its volume, the volume
its attachment), that is one relationship and one row: the one whose
reference is written in a metadata.json. When both are, both rows stay (an
instance and its network interface each hold the other's id).

Relationships cover dependencies, not the other way round: nothing here adds
a link to the tree.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from . import paths
from .index import ScanRecord
from .model import Kind, ResourceRecord, Status
from .nodes import GLOBAL, FileDef, LinkDef, LinksDef, ResourceDef, ResourceNode, link_rows
from .views import RelRow, RelView

if TYPE_CHECKING:
    from .vfs import Ctx

# A service's own word for a resource type -> the type's CloudFormation name.
# AWS publishes no such mapping (only prose: "specify EBS_VOLUME for
# volumes"), so it is kept here. A word counts only in records of the type it
# is listed under: a generic one (TABLE, INSTANCE) means different types in
# different services.
TYPE_WORDS: dict[str, dict[str, str]] = {
    "AWS::Rbin::Rule": {
        "EBS_VOLUME": "AWS::EC2::Volume",
        "EBS_SNAPSHOT": "AWS::EC2::Snapshot",
        "EC2_IMAGE": "AWS::EC2::Image",
    },
}

# The shape of an id: an ARN, an AWS-generated id (a prefix and 8 to 17 hex
# digits: vol-0abc..., tgw-attach-0abc...), or a UUID (a KMS key's id).
_ID = re.compile(r"^(?:arn:\S+|[a-z][a-z0-9-]*-[0-9a-f]{8,17}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$")

RESOURCE, TYPE = "resource", "type"


def is_id(value: Any) -> bool:
    return isinstance(value, str) and _ID.match(value) is not None


def printed(props: dict[str, Any]) -> dict[str, Any]:
    """A record as its metadata.json prints it: without what CloudFS observed
    beside the property model and keeps under a key of its own (ec2's
    `_observed`; no AWS property name starts with "_"). Those show as links."""
    return {k: v for k, v in props.items() if not (isinstance(k, str) and k.startswith("_"))}


def values(doc: Any) -> Iterator[str]:
    """Every whole string in a document, dictionary keys included."""
    if isinstance(doc, str):
        yield doc
    elif isinstance(doc, dict):
        for k, v in doc.items():
            if isinstance(k, str):
                yield k
            yield from values(v)
    elif isinstance(doc, list):
        for v in doc:
            yield from values(v)


class _Listings:
    """Whether a record's resource is gone: missing from a complete listing
    of its directory that is newer than the record."""

    def __init__(self, ctx: Ctx):
        self.index = ctx.index
        self.scans: dict[str, ScanRecord | None] = {}
        self.names: dict[str, set[str]] = {}

    def gone(self, rec: ResourceRecord) -> bool:
        d = paths.parent(rec.path)
        if d not in self.scans:
            self.scans[d] = self.index.get_scan(d)
        scan = self.scans[d]
        if scan is None or scan.status != Status.OK or not scan.complete or scan.scanned_at <= rec.fetched_at:
            return False
        if d not in self.names:
            self.names[d] = self.index.entry_names(d)
        return paths.split(rec.path)[-1] not in self.names[d]

# Service-qualified type names can appear in cached policy and event records.
TYPE_ALIASES: dict[str, tuple[str, ...]] = {
    "AWS::AmazonMQ::Broker": ("mq:broker",),
    "AWS::Amplify::App": ("amplify:apps",),
    "AWS::ApiGateway::RestApi": ("apigateway:restapis",),
    "AWS::ApiGatewayV2::Api": ("apigateway:apis",),
    "AWS::AppConfig::Application": ("appconfig:application",),
    "AWS::AppStream::Stack": ("appstream:stack",),
    "AWS::Athena::WorkGroup": ("athena:workgroup",),
    "AWS::AutoScaling::AutoScalingGroup": ("autoscaling:autoScalingGroup",),
    "AWS::Backup::BackupPlan": ("backup:backup-plan",),
    "AWS::Backup::BackupVault": ("backup:backup-vault",),
    "AWS::Batch::ComputeEnvironment": ("batch:compute-environment",),
    "AWS::Batch::JobDefinition": ("batch:job-definition",),
    "AWS::Batch::JobQueue": ("batch:job-queue",),
    "AWS::Bedrock::KnowledgeBase": ("bedrock:knowledge-base",),
    "AWS::BedrockAgentCore::Runtime": ("bedrock-agentcore:runtime",),
    "AWS::CertificateManager::Certificate": ("acm:certificate",),
    "AWS::CloudFormation::Stack": ("cloudformation:stack",),
    "AWS::CloudFront::Distribution": ("cloudfront:distribution",),
    "AWS::CloudFront::Function": ("cloudfront:function",),
    "AWS::CloudFront::OriginAccessControl": ("cloudfront:origin-access-control",),
    "AWS::CloudWatch::Alarm": ("cloudwatch:alarm",),
    "AWS::CloudWatch::CompositeAlarm": ("cloudwatch:alarm",),
    "AWS::CloudWatch::MetricStream": ("cloudwatch:metric-stream",),
    "AWS::CodeBuild::Project": ("codebuild:project",),
    "AWS::CodeCommit::Repository": ("codecommit:repository",),
    "AWS::CodeDeploy::Application": ("codedeploy:application",),
    "AWS::CodePipeline::Pipeline": ("codepipeline:pipeline",),
    "AWS::Cognito::UserPool": ("cognito-idp:userpool",),
    "AWS::CustomerProfiles::Domain": ("profile:domains",),
    "AWS::DMS::Endpoint": ("dms:endpoint",),
    "AWS::DMS::ReplicationSubnetGroup": ("dms:subgrp",),
    "AWS::DMS::ReplicationTask": ("dms:task",),
    "AWS::DataSync::LocationAzureBlob": ("datasync:location",),
    "AWS::DataSync::LocationEFS": ("datasync:location",),
    "AWS::DataSync::LocationFSxLustre": ("datasync:location",),
    "AWS::DataSync::LocationFSxONTAP": ("datasync:location",),
    "AWS::DataSync::LocationFSxOpenZFS": ("datasync:location",),
    "AWS::DataSync::LocationFSxWindows": ("datasync:location",),
    "AWS::DataSync::LocationHDFS": ("datasync:location",),
    "AWS::DataSync::LocationNFS": ("datasync:location",),
    "AWS::DataSync::LocationObjectStorage": ("datasync:location",),
    "AWS::DataSync::LocationS3": ("datasync:location",),
    "AWS::DataSync::LocationSMB": ("datasync:location",),
    "AWS::DataSync::Task": ("datasync:task",),
    "AWS::DirectoryService::MicrosoftAD": ("ds:directory",),
    "AWS::DirectoryService::SimpleAD": ("ds:directory",),
    "AWS::DynamoDB::Table": ("dynamodb:table",),
    "AWS::EC2::FlowLog": ("ec2:vpc-flow-log",),
    "AWS::EC2::IPAM": ("ec2:ipam",),
    "AWS::EC2::IPAMPool": ("ec2:ipam-pool",),
    "AWS::EC2::DHCPOptions": ("ec2:dhcp-options",),
    "AWS::EC2::EIP": ("ec2:elastic-ip",),
    "AWS::EC2::Image": ("ec2:image",),
    "AWS::EC2::Instance": ("ec2:instance",),
    "AWS::EC2::InternetGateway": ("ec2:internet-gateway",),
    "AWS::EC2::KeyPair": ("ec2:key-pair",),
    "AWS::EC2::LaunchTemplate": ("ec2:launch-template",),
    "AWS::EC2::NatGateway": ("ec2:natgateway",),
    "AWS::EC2::NetworkAcl": ("ec2:network-acl",),
    "AWS::EC2::NetworkInterface": ("ec2:network-interface",),
    "AWS::EC2::RouteTable": ("ec2:route-table",),
    "AWS::EC2::SecurityGroup": ("ec2:security-group",),
    "AWS::EC2::Snapshot": ("ec2:snapshot",),
    "AWS::EC2::Subnet": ("ec2:subnet",),
    "AWS::EC2::TransitGateway": ("ec2:transit-gateway",),
    "AWS::EC2::TransitGatewayAttachment": ("ec2:transit-gateway-attachment",),
    "AWS::EC2::TransitGatewayRouteTable": ("ec2:transit-gateway-route-table",),
    "AWS::EC2::VPC": ("ec2:vpc",),
    "AWS::EC2::VPCEndpoint": ("ec2:vpc-endpoint",),
    "AWS::EC2::VPCPeeringConnection": ("ec2:vpc-peering-connection",),
    "AWS::EC2::Volume": ("ec2:volume",),
    "AWS::ECR::Repository": ("ecr:repository",),
    "AWS::ECS::Cluster": ("ecs:cluster",),
    "AWS::ECS::Service": ("ecs:service",),
    "AWS::ECS::TaskDefinition": ("ecs:task-definition",),
    "AWS::EFS::AccessPoint": ("elasticfilesystem:access-point",),
    "AWS::EFS::FileSystem": ("elasticfilesystem:file-system",),
    "AWS::EKS::Cluster": ("eks:cluster",),
    "AWS::EMR::Cluster": ("elasticmapreduce:cluster",),
    "AWS::ElastiCache::CacheCluster": ("elasticache:cluster",),
    "AWS::ElastiCache::ReplicationGroup": ("elasticache:replicationgroup",),
    "AWS::ElastiCache::SubnetGroup": ("elasticache:subnetgroup",),
    "AWS::ElasticLoadBalancingV2::LoadBalancer": ("elasticloadbalancing:loadbalancer",),
    "AWS::ElasticLoadBalancingV2::TargetGroup": ("elasticloadbalancing:targetgroup",),
    "AWS::Events::EventBus": ("events:event-bus",),
    "AWS::Events::Rule": ("events:rule",),
    "AWS::Glue::Database": ("glue:database",),
    "AWS::Glue::Job": ("glue:job",),
    "AWS::IAM::Group": ("iam:group",),
    "AWS::IAM::InstanceProfile": ("iam:instance-profile",),
    "AWS::IAM::ManagedPolicy": ("iam:policy",),
    "AWS::IAM::Role": ("iam:role",),
    "AWS::IAM::User": ("iam:user",),
    "AWS::ImageBuilder::Component": ("imagebuilder:component",),
    "AWS::ImageBuilder::DistributionConfiguration": ("imagebuilder:distribution-configuration",),
    "AWS::ImageBuilder::Image": ("imagebuilder:image",),
    "AWS::ImageBuilder::ImagePipeline": ("imagebuilder:image-pipeline",),
    "AWS::ImageBuilder::ImageRecipe": ("imagebuilder:image-recipe",),
    "AWS::ImageBuilder::InfrastructureConfiguration": ("imagebuilder:infrastructure-configuration",),
    "AWS::IoT::Certificate": ("iot:cert",),
    "AWS::IoT::Policy": ("iot:policy",),
    "AWS::IoT::Thing": ("iot:thing",),
    "AWS::IoT::ThingGroup": ("iot:thinggroup",),
    "AWS::IoTSiteWise::AssetModel": ("iotsitewise:asset-model",),
    "AWS::KMS::Key": ("kms:key",),
    "AWS::Kinesis::Stream": ("kinesis:stream",),
    "AWS::KinesisAnalyticsV2::Application": ("kinesisanalytics:application",),
    "AWS::KinesisFirehose::DeliveryStream": ("firehose:deliverystream",),
    "AWS::Lambda::EventSourceMapping": ("lambda:event-source-mapping",),
    "AWS::Lambda::Function": ("lambda:function",),
    "AWS::Logs::Destination": ("logs:destination",),
    "AWS::Logs::LogGroup": ("logs:log-group",),
    "AWS::Neptune::DBCluster": ("rds:cluster",),
    "AWS::NetworkFirewall::Firewall": ("network-firewall:firewall",),
    "AWS::RDS::DBCluster": ("rds:cluster",),
    "AWS::RDS::DBInstance": ("rds:db",),
    "AWS::RDS::DBSubnetGroup": ("rds:subgrp",),
    "AWS::RDS::OptionGroup": ("rds:og",),
    "AWS::Redshift::Cluster": ("redshift:cluster",),
    "AWS::Route53::HealthCheck": ("route53:healthcheck",),
    "AWS::Route53::HostedZone": ("route53:hostedzone",),
    "AWS::S3::AccessPoint": ("s3:accesspoint",),
    "AWS::S3::Bucket": ("s3:bucket", "s3express:bucket"),
    "AWS::SNS::Topic": ("sns:topic",),
    "AWS::SQS::Queue": ("sqs:queue",),
    "AWS::SSM::MaintenanceWindow": ("ssm:maintenancewindow",),
    "AWS::SSM::Parameter": ("ssm:parameter",),
    "AWS::SageMaker::Image": ("sagemaker:image",),
    "AWS::SecretsManager::Secret": ("secretsmanager:secret",),
    "AWS::ServiceDiscovery::Service": ("servicediscovery:service",),
    "AWS::StepFunctions::StateMachine": ("states:stateMachine",),
    "AWS::Transfer::Server": ("transfer:server",),
    "AWS::WAFv2::RuleGroup": ("wafv2:rulegroup",),
    "AWS::WAFv2::WebACL": ("wafv2:webacl",),
    "AWS::WellArchitected::Workload": ("wellarchitected:workload",),
}


class Relations:
    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        # A type's name in a shared vocabulary -> the CloudFormation names it
        # stands for in metadata records.
        self.type_names: dict[str, set[str]] = {}
        for service in ctx.services:
            for rdef in service.categories:
                if not isinstance(rdef, ResourceDef):
                    continue
                self.type_names.setdefault(rdef.type_name, set()).add(rdef.type_name)
                for name in TYPE_ALIASES.get(rdef.type_name, ()):
                    self.type_names.setdefault(name, set()).add(rdef.type_name)

    # --- a record's place in the tree, from its path alone ----------------------
    def rdef_at(self, path: str) -> ResourceDef | None:
        """The definition of the resource at `path`: /<region>/<service>/
        <category>/<name>, or /<region>/<service>/<name> for a flat service."""
        segs = paths.split(path)
        service = self.ctx.services_by_name.get(segs[1]) if len(segs) > 2 else None
        if service is None:
            return None
        if service.flat:
            rdef = service.categories[0] if len(segs) == 3 else None
        else:
            rdef = service.category(paths.unescape(segs[2])) if len(segs) == 4 else None
        return rdef if isinstance(rdef, ResourceDef) else None

    @staticmethod
    def source(path: str, rdef: ResourceDef | None) -> str:
        """Where the record is read as a file: the resource's metadata.json."""
        files = [c for c in (rdef.children if rdef is not None else []) if isinstance(c, FileDef)]
        own = [c for c in files if c.source == "resource"] or files
        return paths.child(path, paths.escape(own[0].name)) if own else path

    def links(self, rec: ResourceRecord, rdef: ResourceDef | None) -> list[tuple[str, str]]:
        """(target, the link's own path) for each link `ls` shows under the
        record's resource, from the record alone. A definition that fails,
        or that would need a request, gives none."""
        if rdef is None:
            return []
        segs = paths.split(rec.path)
        node = ResourceNode(rec.path, rec.region or segs[0], rdef, paths.unescape(segs[-1]))
        out: list[tuple[str, str]] = []
        for c in rdef.children:
            where = paths.child(rec.path, paths.escape(c.name))
            try:
                if isinstance(c, LinkDef):
                    target = c.target(self.ctx, node, rec.properties)
                    out += [(target, where)] if target else []
                elif isinstance(c, LinksDef) and not c.lazy:
                    rows = c.targets(self.ctx, node, rec.properties)
                    if isinstance(rows, tuple) and len(rows) == 2 and isinstance(rows[1], (str, type(None))):
                        rows = rows[0]  # (rows, note)
                    out += [(t, paths.child(where, paths.escape(name))) for name, t, _, _ in link_rows(list(rows))]
            except Exception:  # noqa: BLE001 - one definition's failure costs its rows only
                continue
        return [(t, w) for t, w in out if isinstance(t, str) and t.startswith("/")]

    @staticmethod
    def shown(target: str, vals: set[str], metadata: str, link: str) -> str:
        """Where a link's reference can be seen: the metadata file when the
        target's name is written in it (an id, or the name inside an ARN),
        else the link itself (built from what was observed, or derived)."""
        name = paths.unescape(paths.split(target)[-1])
        return metadata if name and any(name in v for v in vals) else link

    def merge(self, rows: dict[tuple[str, str], RelRow], path: str) -> None:
        """Two resources that name each other are one relationship: keep the
        row whose source is a metadata file. Both rows stay when both are;
        when neither is (two links), the row of the resource asked about."""
        def written(r: RelRow) -> bool:
            return r.source == self.source(r.frm, self.rdef_at(r.frm))

        for (a, b) in [k for k in rows if k[0] < k[1] and (k[1], k[0]) in rows]:
            one, other = rows[(a, b)], rows[(b, a)]
            if written(one) and written(other):
                continue
            if written(one) != written(other):
                drop = other if written(one) else one
            else:
                drop = other if one.frm == path else one
            del rows[(drop.frm, drop.to)]

    def named_types(self, rec: ResourceRecord, vals: set[str]) -> dict[str, str]:
        """The resource types a record names: CloudFormation name -> the
        value that named it."""
        out: dict[str, str] = {}
        for v in vals & self.type_names.keys():
            for type_name in self.type_names[v]:
                out.setdefault(type_name, v)
        for word, type_name in (TYPE_WORDS.get(rec.resource_type or "") or {}).items():
            if word in vals:
                out.setdefault(type_name, word)
        return out

    # --- the query -----------------------------------------------------------------
    def view(self, logical: str, path: str, rdef: ResourceDef, kind: str) -> RelView:
        """The known relationships of the resource at `path` (kind RESOURCE),
        or of the type directory at `path` (kind TYPE), from the index as it
        is. `logical`: the path as the user gave it."""
        ctx, index = self.ctx, self.ctx.index
        with index.snapshot():
            records = index.records()
            listed = index.listed_resources()
            directory = path if kind == TYPE else paths.parent(path)
            rows: dict[tuple[str, str], RelRow] = {}

            def add(frm: str, to: str, source: str, via: str, matched: str | None, read_at: float) -> None:
                rows.setdefault((frm, to), RelRow(frm, to, source, via, matched, read_at))

            # What the index knows: an id or an ARN -> the paths it names.
            known: dict[str, set[str]] = {}
            for p, ident, arn in listed:
                for k in (ident if is_id(ident) else None, arn):
                    if k:
                        known.setdefault(k, set()).add(p)
            for rec in records:
                for k in (rec.identifier if is_id(rec.identifier) else None, rec.arn):
                    if k:
                        known.setdefault(k, set()).add(rec.path)
            # The ids and ARNs of the resource asked about (none for a type directory).
            own = {k for k, where in known.items() if path in where} if kind == RESOURCE else set()

            listings = _Listings(ctx)
            region = (paths.split(directory) or [""])[0]
            for rec in records:
                if not isinstance(rec.properties, dict) or (rec.path != path and listings.gone(rec)):
                    continue
                their = self.rdef_at(rec.path)
                source = self.source(rec.path, their)
                vals = set(values(printed(rec.properties)))  # what `cat` of the source shows
                if kind == RESOURCE and rec.path == path:  # what it refers to
                    for v in sorted(v for v in vals if is_id(v) and v not in own):
                        for target in sorted(known.get(v, ())):
                            if target != path:
                                add(path, target, source, "id", v, rec.fetched_at)
                    for target, where in self.links(rec, their):
                        if target != path:
                            add(path, target, self.shown(target, vals, source, where), "link", None, rec.fetched_at)
                    continue
                if kind == RESOURCE:  # what refers to it
                    hit = sorted(vals & own)
                    if hit:
                        add(rec.path, path, source, "id", hit[0], rec.fetched_at)
                    else:
                        where = next((w for t, w in self.links(rec, their) if t == path), None)
                        if where is not None:
                            add(rec.path, path, self.shown(path, vals, source, where), "link", None, rec.fetched_at)
                # A rule about the type: one relationship, to the type's directory.
                named = self.named_types(rec, vals).get(rdef.type_name)
                theirs = (paths.split(rec.path) or [""])[0]
                if named is not None and (theirs == region or GLOBAL in (theirs, region)):
                    add(rec.path, directory + "/", source, "type", named, rec.fetched_at)

            if kind == RESOURCE:  # what its used-by/ has listed; the lookup itself is never run here
                for c in rdef.children:
                    if not (isinstance(c, LinksDef) and c.lazy):
                        continue
                    where = paths.child(path, paths.escape(c.name))
                    scan, entries = index.get_listing(where)
                    if scan is None or scan.status != Status.OK:
                        continue
                    for e in entries:
                        if e.kind == Kind.LINK and e.target and e.target.startswith("/") and e.target != path:
                            add(e.target, path, where, "used-by", None, scan.scanned_at)

            self.merge(rows, path)
            ordered = sorted(rows.values(), key=lambda r: (
                0 if r.frm == path else 2 if r.via == "type" else 1, r.to if r.frm == path else r.frm, r.to))
            oldest = min((r.read_at for r in ordered), default=None)
            stale = oldest is not None and not ctx.fresh(oldest)
            return RelView(logical, path, kind, tuple(ordered), ctx.now(), oldest if stale else None)


__all__ = ["Relations", "TYPE_WORDS", "RESOURCE", "TYPE", "is_id", "printed", "values"]
