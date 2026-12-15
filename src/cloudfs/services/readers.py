"""The native records: how a type's Cloud Control record is built from its service's own API.

A reader is a function under `@reader(service, operations it sends)`; the
type's line (services/catalog.py, or its module) names it as `native_read`.

Readers map service fields to Cloud Control properties, including fields that
Cloud Control derives from additional requests. The read path orders the
properties and checks them against the regional schema. Readers raise `Unsure`
for fields or settings they cannot map, so Cloud Control can supply the record.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterable, Mapping
from typing import Any

from ..model import NodeError, NotFound
from ..native import Reader, Unsure, reader, trusted
from ..service_apis.order import bucket, table_size

UTC = dt.UTC


def partition(region: str) -> str:
    if region.startswith("us-gov-"):
        return "aws-us-gov"
    return "aws-cn" if region.startswith("cn-") else "aws"


def instant(value: Any) -> str | None:
    """A time as Cloud Control writes it (Java's `Instant.toString`): UTC with
    a Z, the fraction of a second in groups of three digits and only when
    there is one: 2024-02-08T02:58:59.097Z, 2026-01-13T19:06:35Z."""
    if not isinstance(value, dt.datetime):
        return None if value is None else str(value)
    value = (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC)
    text = value.strftime("%Y-%m-%dT%H:%M:%S")
    if value.microsecond:
        ms, rest = divmod(value.microsecond, 1000)
        text += f".{ms:03d}" + (f"{rest:03d}" if rest else "")
    return text + "Z"


def tags(pairs: Any) -> list[dict[str, str]]:
    """Tags as Cloud Control lists them, [{"Key", "Value"}], from a service's
    list of pairs (whatever case it spells the two names in) or its dict."""
    if isinstance(pairs, dict):
        return [{"Key": k, "Value": v} for k, v in pairs.items()]
    out = []
    for t in pairs or []:
        low = {str(k).lower(): v for k, v in t.items()}
        out.append({"Key": low.get("key"), "Value": low.get("value")})
    return out


def tag_map(pairs: Any) -> dict[str, Any]:
    """A service's map of tags in the order Cloud Control gives it: a Java
    HashMap's, by the bucket of each key (service_apis/order.py). The schema
    declares no key of such a map, so the read path leaves its order alone."""
    pairs = dict(pairs or {})
    capacity = table_size(len(pairs))
    return dict(sorted(pairs.items(), key=lambda kv: bucket(str(kv[0]), capacity)))


def absent(ctx, service: str, region: str, operation: str, codes: str, **kwargs: Any) -> dict[str, Any] | None:
    """The operation's answer, or None when the service says there is no such
    thing: a part of a resource that it has only when one was set (a
    lifecycle policy, an access policy), asked for by a read of its own that
    fails with one of `codes` when there is none."""
    try:
        return ctx.call(service, region, operation, **kwargs)
    except NodeError as exc:
        if exc.code not in codes.split():
            raise
        return None


def _names(names: str | Iterable[str]) -> list[str]:
    return names.split() if isinstance(names, str) else list(names)


def check(item: Mapping[str, Any], *known: str | Iterable[str]) -> None:
    """Raise Unsure for fields outside the reader's supported response shape."""
    names = {"ResponseMetadata"}.union(*(_names(k) for k in known))  # the SDK's own, on a whole response
    unknown = sorted(k for k in item if k not in names)
    if unknown:
        raise Unsure(f"{', '.join(unknown[:6])} in the service's answer: unsupported fields")


def take(item: Mapping[str, Any], same: str | Iterable[str] = "", *, rename: Mapping[str, str] | None = None,
         skip: str | Iterable[str] = "") -> dict[str, Any]:
    """The properties a service's answer `item` gives a record: its fields
    named in `same` under their own names and those of `rename` under Cloud
    Control's (`{"PublicKey": "PublicKeyMaterial"}`), where they have a
    value; a time as Cloud Control writes it. `skip`: the fields the record
    does not have, and those the reader converts itself. Any other field of
    `item` is `Unsure` (`check`)."""
    rename = dict(rename or {})
    check(item, same, rename, skip)
    out = {name: item[name] for name in _names(same) if item.get(name) is not None}
    out.update({to: item[name] for name, to in rename.items() if item.get(name) is not None})
    return {k: instant(v) if isinstance(v, dt.datetime) else v for k, v in out.items()}


def present(record: dict[str, Any]) -> dict[str, Any]:
    """The record without the properties that have no value."""
    return {k: v for k, v in record.items() if v is not None}


def only(items: Any, what: str) -> dict[str, Any]:
    """The one item a describe-by-name answered with, or NotFound."""
    if not items:
        raise NotFound(f"not found: {what}")
    return items[0]


# --- kms ---------------------------------------------------------------------------------------
@reader("kms", "ListAliases")
def kms_alias(ctx, region: str, name: str) -> dict[str, Any]:
    """AWS::KMS::Alias. There is no read of one alias: ListAliases, to the one named."""
    marker = None
    while True:
        resp = ctx.call("kms", region, "list_aliases", **({"Marker": marker} if marker else {}))
        for a in resp.get("Aliases") or []:
            if a.get("AliasName") == name:  # an AWS alias whose key was never made has no TargetKeyId
                return take(a, "AliasName TargetKeyId", skip="AliasArn CreationDate LastUpdatedDate")
        marker = resp.get("NextMarker") if resp.get("Truncated") else None
        if not marker:
            raise NotFound(f"not found: {name}")


# --- ec2 ---------------------------------------------------------------------------------------
@reader("ec2", "DescribeKeyPairs")
def key_pair(ctx, region: str, name: str) -> dict[str, Any]:
    """AWS::EC2::KeyPair: DescribeKeyPairs with the public key, which Cloud
    Control calls PublicKeyMaterial."""
    k = only(ctx.call("ec2", region, "describe_key_pairs", KeyNames=[name], IncludePublicKey=True).get("KeyPairs"), name)
    return {**take(k, "KeyName KeyType KeyPairId KeyFingerprint", rename={"PublicKey": "PublicKeyMaterial"},
                   skip="Tags CreateTime"),
            "Tags": tags(k.get("Tags"))}


@reader("ec2", "DescribeLaunchTemplates")
def launch_template(ctx, region: str, template_id: str) -> dict[str, Any]:
    """AWS::EC2::LaunchTemplate: the template's id, name and its two version
    numbers, as text. (The settings of a version are not in the record.)"""
    t = only(ctx.call("ec2", region, "describe_launch_templates", LaunchTemplateIds=[template_id]).get("LaunchTemplates"),
             template_id)
    return {**take(t, "LaunchTemplateId LaunchTemplateName",
                   skip="DefaultVersionNumber LatestVersionNumber CreateTime CreatedBy Operator Tags"),
            "DefaultVersionNumber": str(t.get("DefaultVersionNumber")), "LatestVersionNumber": str(t.get("LatestVersionNumber"))}


# DhcpConfigurations key -> (property, whether it is a list)
DHCP = {"domain-name": ("DomainName", False), "domain-name-servers": ("DomainNameServers", True)}


@reader("ec2", "DescribeDhcpOptions")
def dhcp_options(ctx, region: str, options_id: str) -> dict[str, Any]:
    """AWS::EC2::DHCPOptions: each DhcpConfiguration becomes a property."""
    o = only(ctx.call("ec2", region, "describe_dhcp_options", DhcpOptionsIds=[options_id]).get("DhcpOptions"), options_id)
    out = take(o, "DhcpOptionsId", skip="DhcpConfigurations Tags OwnerId")
    for cfg in o.get("DhcpConfigurations") or []:
        if cfg.get("Key") not in DHCP:
            raise Unsure(f"the DHCP option {cfg.get('Key')}")
        name, many = DHCP[cfg["Key"]]
        values = [v.get("Value") for v in cfg.get("Values") or []]
        out[name] = values if many else " ".join(values)
    out["Tags"] = tags(o.get("Tags"))
    return out


@reader("ec2", "DescribeSnapshots")
def snapshot(ctx, region: str, arn: str) -> dict[str, Any]:
    """AWS::EC2::Snapshot, identified by its ARN: DescribeSnapshots by id."""
    s = only(ctx.call("ec2", region, "describe_snapshots", SnapshotIds=[arn.rsplit("/", 1)[-1]]).get("Snapshots"), arn)
    # (an encrypted snapshot, one on an Outpost: KmsKeyId, OutpostArn, not named)
    return {"Arn": arn,
            **take(s, "SnapshotId VolumeId VolumeSize State Progress StartTime Description Encrypted OwnerId StorageTier",
                   skip="CompletionTime FullSnapshotSizeInBytes TransferType Tags"),
            "Tags": tags(s.get("Tags"))}


@reader("ec2", "DescribeFlowLogs")
def flow_log(ctx, region: str, log_id: str) -> dict[str, Any]:
    """AWS::EC2::FlowLog. Cloud Control adds ResourceType, which DescribeFlowLogs
    does not return: it is read off the resource id."""
    f = only(ctx.call("ec2", region, "describe_flow_logs", FlowLogIds=[log_id]).get("FlowLogs"), log_id)
    resource = f.get("ResourceId") or ""
    if not resource.startswith("vpc-") or f.get("LogDestinationType") != "cloud-watch-logs":  # (DestinationOptions: not named)
        raise Unsure("a flow log of a subnet or an interface, or one delivered to S3 or Firehose")
    return {**take(f, "ResourceId TrafficType LogDestinationType LogGroupName LogFormat DeliverLogsPermissionArn "
                      "MaxAggregationInterval", rename={"FlowLogId": "Id"},
                   skip="Tags CreationTime DeliverLogsStatus FlowLogStatus"),
            "ResourceType": "VPC", "Tags": tags(f.get("Tags"))}


# --- iam ---------------------------------------------------------------------------------------
@reader("iam", "GetInstanceProfile")
def instance_profile(ctx, region: str, name: str) -> dict[str, Any]:
    """AWS::IAM::InstanceProfile: its roles by name."""
    p = ctx.call("iam", region, "get_instance_profile", InstanceProfileName=name)["InstanceProfile"]
    roles = [r.get("RoleName") for r in p.get("Roles") or []]  # (none: Roles is there, and empty)
    return {**take(p, "InstanceProfileName Path Arn", skip="Roles InstanceProfileId CreateDate Tags"), "Roles": roles}


def _all(ctx, region: str, service: str, op: str, key: str, **kw: Any) -> list[Any]:
    """Every item of an IAM-style listing (Marker, IsTruncated)."""
    out, marker = [], None
    while True:
        resp = ctx.call(service, region, op, **kw, **({"Marker": marker} if marker else {}))
        out += resp.get(key) or []
        marker = resp.get("Marker") if resp.get("IsTruncated") else None
        if not marker:
            return out


@reader("iam", "GetGroup", "ListGroupPolicies", "ListAttachedGroupPolicies")
def iam_group(ctx, region: str, name: str) -> dict[str, Any]:
    """AWS::IAM::Group: the group, and the ARNs of its managed policies when it has any."""
    g = ctx.call("iam", region, "get_group", GroupName=name, MaxItems=1)["Group"]
    if _all(ctx, region, "iam", "list_group_policies", "PolicyNames", GroupName=name):
        raise Unsure("a group with inline policies")
    attached = _all(ctx, region, "iam", "list_attached_group_policies", "AttachedPolicies", GroupName=name)
    out = take(g, "GroupName Path Arn", skip="GroupId CreateDate")
    if attached:
        out["ManagedPolicyArns"] = [p.get("PolicyArn") for p in attached]
    return out


@reader("iam", "GetPolicy", "GetPolicyVersion", "ListEntitiesForPolicy")
def managed_policy(ctx, region: str, arn: str) -> dict[str, Any]:
    """AWS::IAM::ManagedPolicy: the policy, the document of its default
    version, and who it is attached to, by name. Cloud Control writes the two
    dates as `Optional[...]` (its handler prints a Java Optional), and an
    absent description as ""."""
    p = ctx.call("iam", region, "get_policy", PolicyArn=arn)["Policy"]
    version = ctx.call("iam", region, "get_policy_version", PolicyArn=arn, VersionId=p["DefaultVersionId"])
    who: dict[str, list[str]] = {"PolicyGroups": [], "PolicyRoles": [], "PolicyUsers": []}
    marker = None
    while True:
        resp = ctx.call("iam", region, "list_entities_for_policy", PolicyArn=arn, **({"Marker": marker} if marker else {}))
        for key in who:
            who[key] += resp.get(key) or []
        marker = resp.get("Marker") if resp.get("IsTruncated") else None
        if not marker:
            break
    return {**take(p, "PolicyId Path DefaultVersionId AttachmentCount PermissionsBoundaryUsageCount IsAttachable",
                   rename={"PolicyName": "ManagedPolicyName", "Arn": "PolicyArn"},
                   skip="Description CreateDate UpdateDate Tags"),
            "Description": p.get("Description") or "",
            "CreateDate": f"Optional[{instant(p.get('CreateDate'))}]",
            "UpdateDate": f"Optional[{instant(p.get('UpdateDate'))}]",
            "PolicyDocument": version["PolicyVersion"]["Document"],
            "Groups": [g.get("GroupName") for g in who["PolicyGroups"]],
            "Roles": [r.get("RoleName") for r in who["PolicyRoles"]],
            "Users": [u.get("UserName") for u in who["PolicyUsers"]]}


# --- lambda ------------------------------------------------------------------------------------
# What GetFunction's Configuration holds that the record does not (state, versions, sizes and hashes) ...
LAMBDA_NOT_IN_RECORD = {"CodeSize", "LastModified", "CodeSha256", "Version", "RevisionId", "State", "LastUpdateStatus",
                        "RuntimeVersionConfig"}
# ... and what it holds that the record has under the same name.
LAMBDA_AS_IS = ("FunctionName", "Runtime", "Role", "Handler", "Description", "Timeout", "MemorySize", "PackageType",
                "Architectures", "TracingConfig", "EphemeralStorage", "LoggingConfig")
LAMBDA_CONVERTED = {"FunctionArn", "Environment", "SnapStart", "VpcConfig"}


@reader("lambda", "GetFunction", "GetFunctionCodeSigningConfig", "GetRuntimeManagementConfig", "GetFunctionRecursionConfig")
def lambda_function(ctx, region: str, name: str) -> dict[str, Any]:
    """AWS::Lambda::Function: GetFunction, plus the two settings that have a
    read of their own (the recursion guard, runtime updates) and the code
    signing configuration. Cloud Control renames FunctionArn (Arn) and
    SnapStart (SnapStartResponse), keeps only the variables of Environment,
    leaves the VPC id out of VpcConfig, lists the tags, and always gives an
    empty Code (where the code is stored is write-only)."""
    f = ctx.call("lambda", region, "get_function", FunctionName=name)
    c = f["Configuration"]
    # layers, a dead-letter queue, an own KMS key, a container image, ...: fields of the configuration not named here
    check(c, LAMBDA_NOT_IN_RECORD, LAMBDA_AS_IS, LAMBDA_CONVERTED)
    check(f, "Configuration Code Tags")  # (reserved concurrency: Concurrency, not named)
    if ctx.call("lambda", region, "get_function_code_signing_config", FunctionName=name).get("CodeSigningConfigArn"):
        raise Unsure("a function with a code signing configuration")
    updates = ctx.call("lambda", region, "get_runtime_management_config", FunctionName=name)
    if updates.get("UpdateRuntimeOn") != "Auto":
        raise Unsure("a function pinned to a runtime version")
    out: dict[str, Any] = {k: c[k] for k in LAMBDA_AS_IS if k in c}
    out.update(Arn=c.get("FunctionArn"), Code={}, FileSystemConfigs=[],
               RuntimeManagementConfig={"UpdateRuntimeOn": "Auto"},
               RecursiveLoop=ctx.call("lambda", region, "get_function_recursion_config",
                                      FunctionName=name).get("RecursiveLoop"),
               Tags=tags(f.get("Tags") or {}))
    if "Environment" in c:
        if c["Environment"].get("Error"):
            raise Unsure("a function whose environment could not be read")
        out["Environment"] = {"Variables": c["Environment"].get("Variables") or {}}
    if "SnapStart" in c:
        out["SnapStartResponse"] = c["SnapStart"]
    if "VpcConfig" in c:
        out["VpcConfig"] = {k: c["VpcConfig"][k] for k in ("SubnetIds", "SecurityGroupIds", "Ipv6AllowedForDualStack")
                            if k in c["VpcConfig"]}
    return present(out)


# --- sqs ---------------------------------------------------------------------------------------
# GetQueueAttributes answers in text. Cloud Control gives these as numbers and these as booleans,
# leaves out what the type's schema does not declare (the counts, the timestamps),
# and adds QueueName and the tags.
SQS_NUMBERS = ("DelaySeconds", "MaximumMessageSize", "MessageRetentionPeriod", "ReceiveMessageWaitTimeSeconds",
               "VisibilityTimeout")
SQS_FLAGS = ("FifoQueue", "ContentBasedDeduplication", "SqsManagedSseEnabled")
SQS_TEXT = ("DeduplicationScope", "FifoThroughputLimit")
SQS_NOT_IN_RECORD = ("ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible",
                     "ApproximateNumberOfMessagesDelayed", "CreatedTimestamp", "LastModifiedTimestamp",
                     "Policy")  # Cloud Control's record of a queue with a policy has none


@reader("sqs", "GetQueueAttributes", "ListQueueTags")
def sqs_queue(ctx, region: str, url: str) -> dict[str, Any]:
    """AWS::SQS::Queue, identified by its URL."""
    a = ctx.call("sqs", region, "get_queue_attributes", QueueUrl=url, AttributeNames=["All"]).get("Attributes") or {}
    # a dead-letter queue, its own KMS key: attributes not named here
    check(a, SQS_NUMBERS, SQS_FLAGS, SQS_TEXT, SQS_NOT_IN_RECORD, "QueueArn")
    out: dict[str, Any] = {"QueueUrl": url, "QueueName": url.rstrip("/").rsplit("/", 1)[-1], "Arn": a.get("QueueArn")}
    out.update({k: int(a[k]) for k in SQS_NUMBERS if k in a})
    out.update({k: a[k] == "true" for k in SQS_FLAGS if k in a})
    out.update({k: a[k] for k in SQS_TEXT if k in a})
    listed = tags(ctx.call("sqs", region, "list_queue_tags", QueueUrl=url).get("Tags") or {})
    if listed:  # (a queue without tags has no Tags property)
        out["Tags"] = listed
    return present(out)


# --- ec2: elastic IPs --------------------------------------------------------------------------
@reader("ec2", "DescribeAddresses")
def elastic_ip(ctx, region: str, identifier: str) -> dict[str, Any]:
    """AWS::EC2::EIP, identified by `<public address>|<allocation id>`:
    DescribeAddresses by the allocation. (An address in use has an
    association, an instance, an interface: fields not named.)"""
    allocation = identifier.rsplit("|", 1)[-1]
    a = only(ctx.call("ec2", region, "describe_addresses", AllocationIds=[allocation]).get("Addresses"), identifier)
    return {**take(a, "PublicIp AllocationId PublicIpv4Pool Domain NetworkBorderGroup", skip="Tags"),
            "Tags": tags(a.get("Tags"))}


# --- efs ---------------------------------------------------------------------------------------
@reader("efs", "DescribeFileSystems", "DescribeLifecycleConfiguration", "DescribeBackupPolicy", "DescribeFileSystemPolicy",
        "DescribeReplicationConfigurations")
def efs_file_system(ctx, region: str, fs_id: str) -> dict[str, Any]:
    """AWS::EFS::FileSystem: the file system, its lifecycle policies and
    whether backups are on (DISABLED when it has no backup policy). Each of
    those is a read of its own, as in Cloud Control's handler."""
    f = only(ctx.call("efs", region, "describe_file_systems", FileSystemId=fs_id).get("FileSystems"), fs_id)
    # (provisioned or elastic throughput settings, a One Zone file system: fields not named. Name is the Name tag.)
    out = take(f, "FileSystemId Encrypted KmsKeyId PerformanceMode ThroughputMode FileSystemProtection",
               rename={"FileSystemArn": "Arn"},
               skip="OwnerId CreationToken CreationTime LifeCycleState NumberOfMountTargets SizeInBytes Tags Name")
    check(out.get("FileSystemProtection") or {}, "ReplicationOverwriteProtection")
    out["FileSystemTags"] = tags(f.get("Tags"))
    out["LifecyclePolicies"] = [take(p, "TransitionToIA") for p in
                                ctx.call("efs", region, "describe_lifecycle_configuration", FileSystemId=fs_id)
                                .get("LifecyclePolicies") or []]
    backup = absent(ctx, "efs", region, "describe_backup_policy", "PolicyNotFound", FileSystemId=fs_id)
    status = ((backup or {}).get("BackupPolicy") or {}).get("Status", "DISABLED")
    if status not in ("ENABLED", "DISABLED"):
        raise Unsure(f"a backup policy that is {status}")  # ENABLING, DISABLING: pass in moments
    out["BackupPolicy"] = {"Status": status}
    if absent(ctx, "efs", region, "describe_file_system_policy", "PolicyNotFound", FileSystemId=fs_id) is not None:
        raise Unsure("a file system with a policy")
    replication = absent(ctx, "efs", region, "describe_replication_configurations", "ReplicationNotFound", FileSystemId=fs_id)
    if replication is not None and replication.get("Replications"):
        raise Unsure("a replicated file system")
    return out


# --- backup ------------------------------------------------------------------------------------
@reader("backup", "DescribeBackupVault", "ListTags", "GetBackupVaultAccessPolicy", "GetBackupVaultNotifications")
def backup_vault(ctx, region: str, name: str) -> dict[str, Any]:
    """AWS::Backup::BackupVault: the vault, and its tags as an object."""
    v = ctx.call("backup", region, "describe_backup_vault", BackupVaultName=name)
    if v.get("VaultType") != "BACKUP_VAULT" or v.get("Locked"):
        raise Unsure("a locked vault, or one of another kind")  # (lock settings: fields not named)
    out = take(v, "BackupVaultName BackupVaultArn EncryptionKeyArn",
               skip="VaultType CreationDate CreatorRequestId NumberOfRecoveryPoints Locked")
    listed = ctx.call("backup", region, "list_tags", ResourceArn=v["BackupVaultArn"])
    if listed.get("NextToken"):
        raise Unsure("a vault with more tags than one response holds")
    out["BackupVaultTags"] = tag_map(listed.get("Tags"))
    for operation, what in (("get_backup_vault_access_policy", "an access policy"),
                            ("get_backup_vault_notifications", "notifications")):
        if absent(ctx, "backup", region, operation, "ResourceNotFoundException", BackupVaultName=name) is not None:
            raise Unsure(f"a vault with {what}")
    return out


# --- ecr ---------------------------------------------------------------------------------------
@reader("ecr", "DescribeRepositories", "GetLifecyclePolicy", "GetRepositoryPolicy", "ListTagsForResource")
def ecr_repository(ctx, region: str, name: str) -> dict[str, Any]:
    """AWS::ECR::Repository: the repository, its lifecycle policy as text
    (when it has one) and its tags."""
    r = only(ctx.call("ecr", region, "describe_repositories", repositoryNames=[name]).get("repositories"), name)
    # (tag mutability exclusion filters: a field not named)
    out = take(r, rename={"repositoryName": "RepositoryName", "repositoryUri": "RepositoryUri", "repositoryArn": "Arn",
                          "imageTagMutability": "ImageTagMutability"},
               skip="registryId createdAt imageScanningConfiguration encryptionConfiguration")
    scanning, encryption = r.get("imageScanningConfiguration") or {}, r.get("encryptionConfiguration") or {}
    check(scanning, "scanOnPush")
    check(encryption, "encryptionType")  # (a KMS key: kmsKey, not named)
    if encryption.get("encryptionType") != "AES256":
        raise Unsure("a repository encrypted with a KMS key")
    out["ImageScanningConfiguration"] = {"ScanOnPush": scanning.get("scanOnPush")}
    out["EncryptionConfiguration"] = {"EncryptionType": "AES256"}
    lifecycle = absent(ctx, "ecr", region, "get_lifecycle_policy", "LifecyclePolicyNotFoundException", repositoryName=name)
    if lifecycle is not None:
        out["LifecyclePolicy"] = take(lifecycle, rename={"lifecyclePolicyText": "LifecyclePolicyText",
                                                         "registryId": "RegistryId"},
                                      skip="repositoryName lastEvaluatedAt")
    if absent(ctx, "ecr", region, "get_repository_policy", "RepositoryPolicyNotFoundException", repositoryName=name) is not None:
        raise Unsure("a repository with a policy")
    out["Tags"] = tags(ctx.call("ecr", region, "list_tags_for_resource", resourceArn=r["repositoryArn"]).get("tags"))
    return out


# --- secretsmanager ----------------------------------------------------------------------------
@reader("secretsmanager", "DescribeSecret")
def secret(ctx, region: str, arn: str) -> dict[str, Any]:
    """AWS::SecretsManager::Secret, identified by its ARN: what describes
    the secret, never its value (the record has none). A secret with a key
    of its own, a rotation, a replica or an owning service has fields this
    does not name."""
    d = ctx.call("secretsmanager", region, "describe_secret", SecretId=arn)
    return {**take(d, "Name Description", rename={"ARN": "Id"},
                   skip="LastChangedDate CreatedDate LastAccessedDate VersionIdsToStages Tags"),
            "ReplicaRegions": [], "Tags": tags(d.get("Tags"))}


# --- route53 -----------------------------------------------------------------------------------
@reader("route53", "GetHostedZone", "ListTagsForResource")
def hosted_zone(ctx, region: str, zone_id: str) -> dict[str, Any]:
    """AWS::Route53::HostedZone, for a session that trusts the services
    only on the emulator. Cloud Control's record of a zone holds
    settings GetHostedZone does not return (its features: change history,
    guardrails, its tier), so on an account this cannot be Cloud Control's
    record and the read is left to it. Where Cloud Control has no record
    (the AWS Emulator's), this is the zone as the service describes it,
    under Cloud Control's names."""
    if not trusted():
        raise Unsure("a hosted zone's features, which GetHostedZone does not return")
    z = ctx.call("route53", region, "get_hosted_zone", Id=zone_id)
    zone, config = z.get("HostedZone") or {}, (z.get("HostedZone") or {}).get("Config") or {}
    out: dict[str, Any] = {"Id": zone_id, "Name": zone.get("Name")}
    if config.get("Comment"):
        out["HostedZoneConfig"] = {"Comment": config["Comment"]}
    if (z.get("DelegationSet") or {}).get("NameServers"):
        out["NameServers"] = list(z["DelegationSet"]["NameServers"])
    if z.get("VPCs"):
        out["VPCs"] = [{"VPCId": v.get("VPCId"), "VPCRegion": v.get("VPCRegion")} for v in z["VPCs"]]
    listed = ctx.call("route53", region, "list_tags_for_resource", ResourceType="hostedzone", ResourceId=zone_id)
    out["HostedZoneTags"] = tags((listed.get("ResourceTagSet") or {}).get("Tags"))
    return out


# --- events ------------------------------------------------------------------------------------
@reader("events", "DescribeEventBus", "ListTagsForResource")
def event_bus(ctx, region: str, name: str) -> dict[str, Any]:
    """AWS::Events::EventBus: the bus and its tags."""
    b = ctx.call("events", region, "describe_event_bus", Name=name)
    # (a bus with a policy, a description, a key, a dead-letter queue or logging: fields not named)
    return {**take(b, "Name Arn", skip="CreationTime LastModifiedTime"),
            "Tags": tags(ctx.call("events", region, "list_tags_for_resource", ResourceARN=b["Arn"]).get("Tags"))}


# --- rds ---------------------------------------------------------------------------------------
@reader("rds", "DescribeOptionGroups", "ListTagsForResource")
def option_group(ctx, region: str, name: str) -> dict[str, Any]:
    """AWS::RDS::OptionGroup: the group and its tags; its options as OptionConfigurations."""
    g = only(ctx.call("rds", region, "describe_option_groups", OptionGroupName=name).get("OptionGroupsList"), name)
    if g.get("Options"):
        raise Unsure("an option group with options")
    listed = ctx.call("rds", region, "list_tags_for_resource", ResourceName=g["OptionGroupArn"]).get("TagList")
    return {**take(g, "OptionGroupName OptionGroupDescription EngineName MajorEngineVersion",
                   skip="Options OptionGroupArn AllowsVpcAndNonVpcInstanceMemberships"),
            "OptionConfigurations": [], "Tags": tags(listed)}


@reader("rds", "DescribeDBSubnetGroups", "ListTagsForResource")
def db_subnet_group(ctx, region: str, name: str) -> dict[str, Any]:
    """AWS::RDS::DBSubnetGroup: its subnets by id, and its tags. (No Tags property when there are none.)"""
    g = only(ctx.call("rds", region, "describe_db_subnet_groups", DBSubnetGroupName=name).get("DBSubnetGroups"), name)
    listed = ctx.call("rds", region, "list_tags_for_resource", ResourceName=g["DBSubnetGroupArn"]).get("TagList")
    return {**take(g, "DBSubnetGroupName DBSubnetGroupDescription DBSubnetGroupArn",
                   skip="Subnets VpcId SubnetGroupStatus SupportedNetworkTypes"),
            "SubnetIds": [s.get("SubnetIdentifier") for s in g.get("Subnets") or []],
            **({"Tags": tags(listed)} if listed else {})}


# --- cloudfront --------------------------------------------------------------------------------
@reader("cloudfront", "GetOriginAccessControl")
def origin_access_control(ctx, region: str, oac_id: str) -> dict[str, Any]:
    """AWS::CloudFront::OriginAccessControl: its id and its configuration as
    the API gives it, with "" for a description it does not have."""
    o = ctx.call("cloudfront", region, "get_origin_access_control", Id=oac_id)["OriginAccessControl"]
    return {**take(o, "Id", skip="OriginAccessControlConfig"),
            "OriginAccessControlConfig": {"Description": "", **(o.get("OriginAccessControlConfig") or {})}}


# --- mediaconvert ------------------------------------------------------------------------------
@reader("mediaconvert", "GetQueue", "ListTagsForResource")
def mediaconvert_queue(ctx, region: str, name: str) -> dict[str, Any]:
    """AWS::MediaConvert::Queue: the queue, and its tags as an object (not a list)."""
    q = ctx.call("mediaconvert", region, "get_queue", Name=name)["Queue"]
    if q.get("ServiceOverrides"):
        raise Unsure("a queue with service overrides")
    listed = ctx.call("mediaconvert", region, "list_tags_for_resource", Arn=q["Arn"]).get("ResourceTags") or {}
    return {**take(q, "Arn Name Status PricingPlan ConcurrentJobs MaximumConcurrentFeeds",
                   skip="CreatedAt LastUpdated ProgressingJobsCount SubmittedJobsCount Type ServiceOverrides"),
            "Tags": dict(listed.get("Tags") or {})}


# --- athena ------------------------------------------------------------------------------------
@reader("athena", "GetWorkGroup", "ListTagsForResource")
def athena_workgroup(ctx, region: str, name: str) -> dict[str, Any]:
    """AWS::Athena::WorkGroup: its configuration as the API gives it, its
    creation time in seconds since 1970, as text, and its tags."""
    w = ctx.call("athena", region, "get_work_group", WorkGroup=name)["WorkGroup"]
    config = w.get("Configuration") or {}
    shown = "EnforceWorkGroupConfiguration EngineVersion PublishCloudWatchMetricsEnabled RequesterPaysEnabled " \
            "ResultConfiguration"
    check(config, shown, "EnableMinimumEncryptionConfiguration")  # this one is not in the record when it is off
    if config.get("ResultConfiguration") or config.get("EnableMinimumEncryptionConfiguration"):
        raise Unsure("a workgroup with a result location or a minimum encryption")
    arn = f"arn:{partition(region)}:athena:{region}:{ctx.account()}:workgroup/{name}"
    listed = ctx.call("athena", region, "list_tags_for_resource", ResourceARN=arn)
    if listed.get("NextToken"):
        raise Unsure("a workgroup with more tags than one response holds")
    return {**take(w, "Name State", skip="Configuration CreationTime"),
            "WorkGroupConfiguration": {k: config[k] for k in shown.split() if k in config},
            "CreationTime": str(int(w["CreationTime"].timestamp())),
            "Tags": tags(listed.get("Tags"))}


# --- events: rules -----------------------------------------------------------------------------
@reader("events", "DescribeRule", "ListTargetsByRule", "ListTagsForResource", beyond="Id")
def events_rule(ctx, region: str, arn: str) -> dict[str, Any]:
    """AWS::Events::Rule, identified by its ARN: the rule, its pattern as an
    object, its targets (none: an empty list) and its tags. Cloud Control gives the rule's name
    three times (Name, RuleName, and Id, which the type's schema does not have)."""
    bus, _, name = arn.split(":rule/", 1)[-1].rpartition("/")
    on = {"EventBusName": bus} if bus else {}
    r = ctx.call("events", region, "describe_rule", Name=name, **on)
    out = take(r, "Arn Name EventBusName State Description ScheduleExpression", skip="EventPattern CreatedBy ManagedBy")
    out.update(RuleName=name, Id=name)
    if r.get("EventPattern"):
        out["EventPattern"] = json.loads(r["EventPattern"])
    targets, token = [], None
    while True:
        resp = ctx.call("events", region, "list_targets_by_rule", Rule=name, **on, **({"NextToken": token} if token else {}))
        targets += resp.get("Targets") or []
        token = resp.get("NextToken")
        if not token:
            break
    out["Targets"] = [take(t, "Id Arn RoleArn") for t in targets]
    out["Tags"] = tags(ctx.call("events", region, "list_tags_for_resource", ResourceARN=r["Arn"]).get("Tags"))
    return out


# --- logs --------------------------------------------------------------------------------------
@reader("logs", "DescribeLogGroups", "ListTagsForResource", "DescribeIndexPolicies", "DescribeResourcePolicies")
def log_group(ctx, region: str, name: str) -> dict[str, Any]:
    """AWS::Logs::LogGroup: the group, its tags, and the policies it may have
    (a data protection policy, field index policies, a resource policy):
    Cloud Control shows an empty one of the first two when there is none."""
    groups = ctx.call("logs", region, "describe_log_groups", logGroupNamePrefix=name, limit=1).get("logGroups")
    g = only([x for x in groups or [] if x.get("logGroupName") == name], name)  # the name itself sorts first
    out = take(g, rename={"logGroupName": "LogGroupName", "arn": "Arn", "logGroupClass": "LogGroupClass",
                          "retentionInDays": "RetentionInDays",  # (a group with a KMS key: kmsKeyId, not named)
                          "deletionProtectionEnabled": "DeletionProtectionEnabled",
                          "bearerTokenAuthenticationEnabled": "BearerTokenAuthenticationEnabled"},
               skip="creationTime metricFilterCount storedBytes logGroupArn")
    listed = ctx.call("logs", region, "list_tags_for_resource", resourceArn=g["logGroupArn"]).get("tags")
    if listed:
        out["Tags"] = tags(listed)
    if ctx.call("logs", region, "describe_index_policies", logGroupIdentifiers=[name]).get("indexPolicies"):
        raise Unsure("a log group with a field index policy")
    if ctx.call("logs", region, "describe_resource_policies", resourceArn=g["logGroupArn"],
                policyScope="RESOURCE").get("resourcePolicies"):
        raise Unsure("a log group with a resource policy")
    out.update(DataProtectionPolicy={}, FieldIndexPolicies=[])  # a group with a data protection policy: dataProtectionStatus, not named
    return out


# --- iam: users, roles -------------------------------------------------------------------------
def _attached(ctx, region: str, operation: str, **who: str) -> list[str]:
    return [p.get("PolicyArn") for p in _all(ctx, region, "iam", operation, "AttachedPolicies", **who)]


def _inline(ctx, region: str, kind: str, **who: str) -> list[dict[str, Any]]:
    """The inline policies of a user or a role (`kind`), each with its document as an object."""
    names = _all(ctx, region, "iam", f"list_{kind}_policies", "PolicyNames", **who)
    return [{"PolicyName": n, "PolicyDocument": ctx.call("iam", region, f"get_{kind}_policy", PolicyName=n, **who)
             ["PolicyDocument"]} for n in names]


@reader("iam", "GetUser", "ListUserPolicies", "GetUserPolicy", "ListGroupsForUser", "ListAttachedUserPolicies",
        "GetLoginProfile")
def iam_user(ctx, region: str, name: str) -> dict[str, Any]:
    """AWS::IAM::User: the user, the groups it is in by name, its managed
    policies by ARN, whether it has a password (LoginProfile), its tags.
    Groups, LoginProfile and Tags are there only when the user has any."""
    u = ctx.call("iam", region, "get_user", UserName=name)["User"]
    out = take(u, "UserName Path Arn", skip="UserId CreateDate PasswordLastUsed Tags")
    policies = _inline(ctx, region, "user", UserName=name)
    if policies:
        out["Policies"] = policies
    groups = [g.get("GroupName") for g in _all(ctx, region, "iam", "list_groups_for_user", "Groups", UserName=name)]
    if groups:
        out["Groups"] = groups
    attached = _attached(ctx, region, "list_attached_user_policies", UserName=name)
    if attached:
        out["ManagedPolicyArns"] = attached
    try:
        profile = ctx.call("iam", region, "get_login_profile", UserName=name)["LoginProfile"]
    except NodeError as exc:
        if exc.code != "NoSuchEntity":  # no password is no login profile
            raise
    else:
        out["LoginProfile"] = take(profile, "PasswordResetRequired", skip="UserName CreateDate")
    if u.get("Tags"):
        out["Tags"] = tags(u["Tags"])
    return out


@reader("iam", "GetRole", "ListRolePolicies", "GetRolePolicy", "ListAttachedRolePolicies")
def iam_role(ctx, region: str, name: str) -> dict[str, Any]:
    """AWS::IAM::Role: the role with its trust policy as an object, its
    inline policies, its managed policies by ARN and its tags, each only
    when it has any. (IAM gives the principals of a trust policy in another
    order on every call, to Cloud Control as to us: no two reads of such a
    role are alike, whoever is asked.)"""
    role = ctx.call("iam", region, "get_role", RoleName=name)["Role"]
    out = take(role, "RoleName RoleId Arn Path Description MaxSessionDuration AssumeRolePolicyDocument",
               skip="CreateDate RoleLastUsed Tags")
    policies = _inline(ctx, region, "role", RoleName=name)
    if policies:
        out["Policies"] = policies
    attached = _attached(ctx, region, "list_attached_role_policies", RoleName=name)
    if attached:  # like Policies and Tags: there only when the role has any
        out["ManagedPolicyArns"] = attached
    if role.get("Tags"):
        out["Tags"] = tags(role["Tags"])
    return out


# --- ec2: volumes ------------------------------------------------------------------------------
@reader("ec2", "DescribeVolumes", "DescribeVolumeAttribute")
def ebs_volume(ctx, region: str, volume_id: str) -> dict[str, Any]:
    """AWS::EC2::Volume: the volume, and AutoEnableIO, which is an attribute read of its own."""
    v = only(ctx.call("ec2", region, "describe_volumes", VolumeIds=[volume_id]).get("Volumes"), volume_id)
    out = take(v, "VolumeId VolumeType Size Iops Encrypted MultiAttachEnabled AvailabilityZone AvailabilityZoneId "
                  "SnapshotId Throughput", skip="Attachments CreateTime State Operator OwnerId VolumeArn Tags FastRestored")
    if v.get("FastRestored"):
        raise Unsure("a volume restored fast from a snapshot")
    if not out.get("SnapshotId"):  # a volume made empty: DescribeVolumes says "", the record has no SnapshotId
        out.pop("SnapshotId", None)
    auto = ctx.call("ec2", region, "describe_volume_attribute", VolumeId=volume_id, Attribute="autoEnableIO")
    out["AutoEnableIO"] = (auto.get("AutoEnableIO") or {}).get("Value")
    out["Tags"] = tags(v.get("Tags"))
    return out


# --- ec2: instances ----------------------------------------------------------------------------
# What DescribeInstances answers about an instance that its record does not have, and what the reader converts.
INSTANCE_NOT_IN_RECORD = ("AmiLaunchIndex Architecture BootMode CapacityReservationSpecification ClientToken "
                          "CurrentInstanceBootMode EnaSupport Hypervisor LaunchTime MaintenanceOptions "
                          "NetworkPerformanceOptions Operator PlatformDetails ProductCodes RootDeviceName RootDeviceType "
                          "StateReason StateTransitionReason UsageOperation UsageOperationUpdateTime VirtualizationType")
INSTANCE_CONVERTED = ("BlockDeviceMappings CpuOptions EnclaveOptions HibernationOptions MetadataOptions Monitoring "
                      "NetworkInterfaces Placement PrivateDnsNameOptions SecondaryInterfaces SecurityGroups State Tags")
INSTANCE_STATES = {"running", "stopped"}
MONITORING = {"disabled": False, "enabled": True}


def _instance_interface(n: dict[str, Any]) -> dict[str, Any]:
    """The instance's network interface as Cloud Control lists it: its device
    index as text, AssociatePublicIpAddress when it has a public address
    (none when stopped), counts of its secondary and IPv6 addresses."""
    check(n, "Association Attachment Description Groups Ipv6Addresses MacAddress NetworkInterfaceId OwnerId "
             "PrivateDnsName PrivateIpAddress PrivateIpAddresses SourceDestCheck Status SubnetId VpcId InterfaceType "
             "Operator Ipv4Prefixes Ipv6Prefixes")  # (the prefixes: the emulator's, always there and empty)
    if n.get("Description") or n.get("Ipv6Addresses") or n.get("InterfaceType") != "interface" \
            or n.get("Ipv4Prefixes") or n.get("Ipv6Prefixes"):
        raise Unsure("a network interface with a description, an IPv6 address, a prefix or of another kind")
    attachment = n.get("Attachment") or {}
    check(attachment, "AttachTime AttachmentId DeleteOnTermination DeviceIndex Status NetworkCardIndex")
    public = n.get("Association")
    if public is not None:
        check(public, "IpOwnerId PublicDnsName PublicIp")
        if public.get("IpOwnerId") != "amazon":
            raise Unsure("an Elastic IP address")
    ips = n.get("PrivateIpAddresses") or []
    if len(ips) != 1:
        raise Unsure("secondary private IP addresses")
    for ip in ips:
        check(ip, "Association Primary PrivateDnsName PrivateIpAddress")
    for g in n.get("Groups") or []:
        check(g, "GroupId GroupName")
    return {
        "AssociateCarrierIpAddress": False, "PrivateIpAddress": n.get("PrivateIpAddress"),
        "PrivateIpAddresses": [{"PrivateIpAddress": ip.get("PrivateIpAddress"), "Primary": ip.get("Primary")}
                               for ip in ips],
        "SecondaryPrivateIpAddressCount": len(ips) - 1, "DeviceIndex": str(attachment.get("DeviceIndex")),
        "Ipv6AddressCount": 0, "GroupSet": [g.get("GroupId") for g in n.get("Groups") or []], "Ipv6Addresses": [],
        "SubnetId": n.get("SubnetId"), "AssociatePublicIpAddress": public is not None,
        "NetworkInterfaceId": n.get("NetworkInterfaceId"), "DeleteOnTermination": attachment.get("DeleteOnTermination"),
    }


def _instance(ctx, region: str, instance_id: str) -> dict[str, Any]:
    """AWS::EC2::Instance: DescribeInstances, and what Cloud Control adds
    from four other reads: the root volume's snapshot, type, size and IOPS
    (DescribeVolumes), whether the instance may be terminated through the
    API and what it does at shutdown (DescribeInstanceAttribute, which also
    says whether it has user data), its CPU credits (for every type: a type
    that is not burstable is "standard"), and whether an SSM association
    names it. Its state's Code is text, its placement goes to the top
    (AvailabilityZone, Tenancy, PlacementGroupName, "" without one), its
    groups by name and by id, PrivateIp twice, PublicIp only while it has
    one, Monitoring a boolean, Tags [] without any.

    Supports running and stopped instances with one network interface,
    one unencrypted EBS volume and none of user data, an instance profile,
    an IPv6 or Elastic IP address or an SSM association: any other is read
    from Cloud Control."""
    resp = ctx.call("ec2", region, "describe_instances", InstanceIds=[instance_id])
    i = only([x for r in resp.get("Reservations") or [] for x in r.get("Instances") or []], instance_id)
    out = take(i, "InstanceId ImageId InstanceType KeyName SubnetId VpcId PrivateDnsName PublicDnsName "
                  "PrivateIpAddress EbsOptimized SourceDestCheck", rename={"PublicIpAddress": "PublicIp"},
               skip=f"{INSTANCE_NOT_IN_RECORD} {INSTANCE_CONVERTED}")
    state = take(i.get("State") or {}, "Code Name")
    if state.get("Name") not in INSTANCE_STATES:
        raise Unsure(f"an instance {state.get('Name')}")
    if i.get("SecondaryInterfaces"):
        raise Unsure("secondary interfaces")
    monitoring = take(i.get("Monitoring") or {}, "State").get("State")
    if monitoring not in MONITORING:
        raise Unsure(f"monitoring {monitoring}")
    for g in i.get("SecurityGroups") or []:
        check(g, "GroupId GroupName")
    enis, devices = i.get("NetworkInterfaces") or [], i.get("BlockDeviceMappings") or []
    if len(enis) != 1 or len(devices) != 1 or not devices[0].get("Ebs"):
        raise Unsure("an instance with other than one network interface and one EBS volume")
    device = devices[0]
    check(device, "DeviceName Ebs")
    check(device["Ebs"], "AttachTime DeleteOnTermination EbsCardIndex Status VolumeId Operator")
    out.update(
        take(i.get("Placement") or {}, "AvailabilityZone Tenancy", rename={"GroupName": "PlacementGroupName"},
             skip="AvailabilityZoneId"),
        PrivateIp=i.get("PrivateIpAddress"), State={"Code": str(state.get("Code")), "Name": state.get("Name")},
        Monitoring=MONITORING[monitoring], Tags=tags(i.get("Tags")),
        SecurityGroups=[g.get("GroupName") for g in i.get("SecurityGroups") or []],
        SecurityGroupIds=[g.get("GroupId") for g in i.get("SecurityGroups") or []],
        CpuOptions=take(i.get("CpuOptions") or {}, "CoreCount ThreadsPerCore"),
        MetadataOptions=take(i.get("MetadataOptions") or {}, "HttpTokens HttpPutResponseHopLimit HttpEndpoint "
                                                             "HttpProtocolIpv6 InstanceMetadataTags", skip="State"),
        HibernationOptions=take(i.get("HibernationOptions") or {}, "Configured"),
        EnclaveOptions=take(i.get("EnclaveOptions") or {}, "Enabled"),
        PrivateDnsNameOptions=take(i.get("PrivateDnsNameOptions") or {},
                                   "HostnameType EnableResourceNameDnsARecord EnableResourceNameDnsAAAARecord"),
        NetworkInterfaces=[_instance_interface(enis[0])],
    )

    def attribute(name: str, key: str) -> Any:
        resp = ctx.call("ec2", region, "describe_instance_attribute", InstanceId=instance_id, Attribute=name)
        return (resp.get(key) or {}).get("Value")

    if attribute("userData", "UserData") is not None:
        raise Unsure("user data")
    associations = ctx.call("ssm", region, "list_associations",
                            AssociationFilterList=[{"key": "InstanceId", "value": instance_id}])
    if associations.get("Associations"):
        raise Unsure("an SSM association")
    volume_id = device["Ebs"]["VolumeId"]
    v = only(ctx.call("ec2", region, "describe_volumes", VolumeIds=[volume_id]).get("Volumes"), volume_id)
    ebs = take(v, "SnapshotId VolumeType Encrypted Iops", rename={"Size": "VolumeSize"},
               skip="Attachments AvailabilityZone AvailabilityZoneId CreateTime MultiAttachEnabled Operator OwnerId "
                    "State Throughput VolumeArn VolumeId Tags FastRestored")  # (its tags are the volume's record's)
    if ebs.get("Encrypted") is not False or not ebs.get("SnapshotId") or v.get("FastRestored"):
        raise Unsure("an encrypted volume, one made from no snapshot, or one restored fast")
    ebs["DeleteOnTermination"] = device["Ebs"].get("DeleteOnTermination")
    out["BlockDeviceMappings"] = [{"Ebs": ebs, "DeviceName": device.get("DeviceName")}]
    out["Volumes"] = [{"VolumeId": volume_id, "Device": device.get("DeviceName")}]
    out["DisableApiTermination"] = attribute("disableApiTermination", "DisableApiTermination")
    out["InstanceInitiatedShutdownBehavior"] = attribute("instanceInitiatedShutdownBehavior",
                                                         "InstanceInitiatedShutdownBehavior")
    credits = only(ctx.call("ec2", region, "describe_instance_credit_specifications", InstanceIds=[instance_id])
                   .get("InstanceCreditSpecifications"), instance_id)
    out["CreditSpecification"] = {"CPUCredits": take(credits, "InstanceId CpuCredits")["CpuCredits"]}
    return out


# The one reader of two services: the SSM request is one of seven, and the scheduler counts it as EC2's.
# Break hash ties by property name to preserve the EC2 record order.
ec2_instance = Reader(_instance, frozenset(
    {("ec2", op) for op in ("DescribeInstances", "DescribeInstanceAttribute", "DescribeVolumes",
                            "DescribeInstanceCreditSpecifications")} | {("ssm", "ListAssociations")}), by_name=True)


# --- ec2: security groups ----------------------------------------------------------------------
def _rules(permissions: Any, side: str) -> list[dict[str, Any]]:
    """A group's rules as Cloud Control lists them: one rule for each source
    (`side` "Source") or destination ("Destination") of each permission, an
    address range or another group. All ports of a protocol are -1 to -1."""
    out = []
    for p in permissions or []:
        check(p, "IpProtocol FromPort ToPort IpRanges Ipv6Ranges PrefixListIds UserIdGroupPairs")
        if p.get("Ipv6Ranges") or p.get("PrefixListIds"):
            raise Unsure("a rule for an IPv6 range or a prefix list")
        ports = {"IpProtocol": p.get("IpProtocol"), "FromPort": p.get("FromPort", -1), "ToPort": p.get("ToPort", -1)}
        for cidr in p.get("IpRanges") or []:
            out.append({**ports, **take(cidr, "CidrIp Description")})
        for pair in p.get("UserIdGroupPairs") or []:
            check(pair, "GroupId UserId")
            other = {f"{side}SecurityGroupId": pair.get("GroupId")}
            if side == "Source":
                other["SourceSecurityGroupOwnerId"] = pair.get("UserId")
            out.append({**ports, **other})
    return out


@reader("ec2", "DescribeSecurityGroups")
def security_group(ctx, region: str, group_id: str) -> dict[str, Any]:
    """AWS::EC2::SecurityGroup: the group (its id twice, as Id and GroupId),
    its rules, one for each source, and its tags."""
    g = only(ctx.call("ec2", region, "describe_security_groups", GroupIds=[group_id]).get("SecurityGroups"), group_id)
    out = take(g, "GroupId GroupName VpcId", rename={"Description": "GroupDescription"},
               skip="IpPermissions IpPermissionsEgress OwnerId SecurityGroupArn Tags")
    out.update(Id=g.get("GroupId"), SecurityGroupIngress=_rules(g.get("IpPermissions"), "Source"),
               SecurityGroupEgress=_rules(g.get("IpPermissionsEgress"), "Destination"),
               Tags=tags(g.get("Tags")))
    return {k: v for k, v in out.items() if v != []}  # no rules one way, no tags: no such property
