"""ec2/: instances, volumes, security groups, and VPC networking.

Identity and properties come from Cloud Control (AWS::EC2::Instance,
AWS::EC2::Volume, AWS::EC2::SecurityGroup). The EC2 API fills what the
resource models leave out, and those observations are kept apart from the
property model (under OBSERVED in the resource record, never in metadata.json):

- instances: the model carries `Volumes` (every attached EBS volume, root
  included) and `SecurityGroupIds` / `NetworkInterfaces[].GroupSet`, so one
  get_resource gives exact link counts. Only if a model comes back without them
  does the instance read add one `DescribeInstances`.
- volumes: the model has no state and no attachments, so a volume read adds one
  `DescribeVolumes`, and a listing page adds one batched `DescribeVolumes` for
  size/type/state/AZ (Cloud Control lists only VolumeId).
- security groups: a listing page adds one batched `DescribeSecurityGroups` for
  names, VPC, rule counts and Name/Role tags (Cloud Control lists only Id).
  `rules.json` comes from the group's property model; no extra call.

Calls per visit (first visit in a region also pays one DescribeType per type):
  instances/            ListResources
  volumes/              ListResources + DescribeVolumes
  security-groups/      ListResources + DescribeSecurityGroups
  instances/<id>/       GetResource
  volumes/<id>/         GetResource + DescribeVolumes
  security-groups/<id>/ GetResource
Link collections under a resource are derived from its cached record: 0 calls.
Native scans return resource observations with their Page; a VPC read returns
ResourceRead with related records. The read engine commits them to SQLite,
preserving free metadata reads after a listing without adapter-side writes.

With --service-apis, instances, volumes and security groups are listed and
read from EC2 itself instead of Cloud Control (their `native_list` and
`native_read`): an instances/ listing is one DescribeInstances, an instance's
record seven requests to EC2 and SSM (services/readers.py: ec2_instance).
"""

from __future__ import annotations

from typing import Any

from collections import Counter

from ..guard import GuardError
from ..model import Entry, NodeError, NotFound, Page, ResourceRead, ResourceRecord, Status
from ..native import Lister
from ..nodes import FileDef, LinkDef, LinksDef, ResourceDef, ServiceDef, resource_page
from . import catalog, readers
from .jsonable import jsonable
from .metrics import MetricTable

OBSERVED = "_observed"  # key for EC2 API observations inside a resource record
FILTER_CHUNK = 200      # values per EC2 filter

OPERATIONS = frozenset({("ec2", op) for op in (
    "DescribeInstances", "DescribeVolumes", "DescribeSecurityGroups",
    "DescribeVpcs", "DescribeSubnets", "DescribeRouteTables", "DescribeVpcPeeringConnections",
    "DescribeInternetGateways", "DescribeNatGateways", "DescribeNetworkAcls", "DescribeNetworkInterfaces",
    "DescribeVpcEndpoints",
)})

# Units of the metrics cloudwatch/metrics/ shows for EC2 and EBS (no metrics/
# directory under instances or volumes yet).
EC2_METRICS = MetricTable.units("AWS/EC2", CPUUtilization="Percent", NetworkIn="Bytes", NetworkOut="Bytes",
                                StatusCheckFailed="Count")
EBS_METRICS = MetricTable.units("AWS/EBS", VolumeReadBytes="Bytes", VolumeWriteBytes="Bytes",
                                VolumeReadOps="Count", VolumeWriteOps="Count", VolumeIdleTime="Seconds")


# --------------------------------------------------------------------------
# Shared helpers
# --------------------------------------------------------------------------
def _cc_get(ctx, region: str, type_name: str, identifier: str) -> dict[str, Any]:
    """Cloud Control's record of a resource, through the session's read path (ctx.reads)."""
    return ctx.reads.get(region, type_name, identifier, check=True)


def _cc_page(ctx, rdef: ResourceDef, region: str, token: str | None) -> tuple[list[Entry], str | None]:
    """The generic Cloud Control listing (what CategoryNode does by default)."""
    page = resource_page(ctx, rdef, region, token)
    return page.entries, page.next_token


def _batched(ctx, region: str, op: str, key: str, filter_name: str, ids: list[str]) -> dict[str, dict]:
    """One describe call per FILTER_CHUNK ids, using a filter so an id deleted
    since the listing is simply absent instead of failing the whole call."""
    out: dict[str, dict] = {}
    for i in range(0, len(ids), FILTER_CHUNK):
        chunk = ids[i:i + FILTER_CHUNK]
        resp = ctx.call("ec2", region, op, Filters=[{"Name": filter_name, "Values": chunk}])
        for item in resp.get(key, []):
            out[item.get("VolumeId") or item.get("GroupId")] = item
    return out


def _enrich(ctx, region: str, entries: list[Entry], op: str, key: str, filter_name: str, apply) -> str | None:
    """Fill listing summaries from one batched describe; a failure keeps the
    identifiers and says so (never pretends the details are empty)."""
    ids = [e.identifier for e in entries if e.identifier]
    if not ids:
        return None
    try:
        found = _batched(ctx, region, op, key, filter_name, ids)
    except (NodeError, GuardError) as exc:
        return f"details not loaded ({op}: {exc}); ls --refresh"
    for e in entries:
        item = found.get(e.identifier or "")
        if item is not None:
            apply(e, item)
    return None


def _tags(tags: list[dict[str, Any]] | None) -> dict[str, str]:
    return {t.get("Key"): t.get("Value") for t in tags or [] if t.get("Key")}


def _small_tags(tags: list[dict[str, Any]] | None) -> dict[str, str]:
    t = _tags(tags)
    return {k: t[k] for k in ("Name", "Role") if k in t}


def _strip_observed(ctx, node, opts) -> dict[str, Any]:
    """metadata.json: the Cloud Control property model only."""
    return {k: v for k, v in node.props(ctx).items() if k != OBSERVED}


METADATA = FileDef("metadata.json", _strip_observed, source="resource")


def _arn(kind: str):
    return lambda ctx, region, name, props: f"arn:aws:ec2:{region}:{ctx.account()}:{kind}/{name}"


def _join(*parts: Any) -> str:
    return "; ".join(str(p) for p in parts if p not in (None, ""))


# --------------------------------------------------------------------------
# instances/
# --------------------------------------------------------------------------
def instance_summary(props: dict[str, Any] | None) -> dict[str, Any]:
    p = props or {}
    state = p.get("State")
    out = {
        "State": state.get("Name") if isinstance(state, dict) else state,
        "InstanceType": p.get("InstanceType"),
        "AvailabilityZone": p.get("AvailabilityZone"),
        "Tags": _small_tags(p.get("Tags")) or None,
    }
    return {k: v for k, v in out.items() if v is not None}


def instance_note(s: dict[str, Any]) -> str:
    return _join(s.get("State"), s.get("InstanceType"), (s.get("Tags") or {}).get("Name"))


def get_instance(ctx, region: str, identifier: str) -> dict[str, Any]:
    props = _cc_get(ctx, region, "AWS::EC2::Instance", identifier)
    if "Volumes" in props and ("SecurityGroupIds" in props or "NetworkInterfaces" in props):
        return props
    # The model came back without its attachments: observe them directly.
    resp = ctx.call("ec2", region, "describe_instances", InstanceIds=[identifier])
    inst = next((i for r in resp.get("Reservations", []) for i in r.get("Instances", [])), None)
    if inst is None:
        raise NotFound(f"no such instance: {identifier}")
    groups = [g["GroupId"] for g in inst.get("SecurityGroups", []) if g.get("GroupId")]
    for eni in inst.get("NetworkInterfaces", []):
        groups += [g["GroupId"] for g in eni.get("Groups", []) if g.get("GroupId")]
    props[OBSERVED] = {
        "source": "DescribeInstances",
        "Volumes": [{"VolumeId": m["Ebs"]["VolumeId"], "Device": m.get("DeviceName")}
                    for m in inst.get("BlockDeviceMappings", []) if (m.get("Ebs") or {}).get("VolumeId")],
        "SecurityGroupIds": sorted(set(groups)),
    }
    return props


def instance_volumes(ctx, node, props) -> list[tuple[str, str, dict[str, Any]]]:
    vols = props["Volumes"] if "Volumes" in props else (props.get(OBSERVED) or {}).get("Volumes", [])
    out = {}
    for v in vols or []:
        vid = v.get("VolumeId")
        if vid:
            out[vid] = {"Device": v.get("Device")} if v.get("Device") else {}
    order = sorted(out, key=lambda vid: (out[vid].get("Device") or "", vid))
    return [(vid, ctx.resource_path(node.region, "ec2", "volumes", vid), out[vid]) for vid in order]


def instance_groups(ctx, node, props) -> list[tuple[str, str, dict[str, Any]]]:
    groups = set(props.get("SecurityGroupIds") or [])
    for eni in props.get("NetworkInterfaces") or []:
        groups.update(eni.get("GroupSet") or [])
    groups.update((props.get(OBSERVED) or {}).get("SecurityGroupIds", []))
    return [(g, ctx.resource_path(node.region, "ec2", "security-groups", g), {}) for g in sorted(groups)]


def instance_subnet(ctx, node, props) -> str | None:
    return _path(ctx, node.region, "subnets", props["SubnetId"]) if props.get("SubnetId") else None


def instance_vpc(ctx, node, props) -> str | None:
    return _path(ctx, node.region, "vpcs", props["VpcId"]) if props.get("VpcId") else None


def instance_profile(ctx, node, props) -> str | None:
    """The instance profile, as a link to /global/iam/instance-profiles/<name>
    (the model gives an ARN or a name); absent when the instance has none."""
    v = props.get("IamInstanceProfile")
    if isinstance(v, dict):
        v = v.get("Arn") or v.get("Name")
    if not isinstance(v, str) or not v:
        return None
    name = v.rsplit("/", 1)[-1] if v.startswith("arn:") else v
    return ctx.resource_path(node.region, "iam", "instance-profiles", name)


def instance_enis(ctx, node, props) -> list[tuple]:
    ids = sorted({n.get("NetworkInterfaceId") for n in props.get("NetworkInterfaces") or [] if n.get("NetworkInterfaceId")})
    return [(i, _path(ctx, node.region, "network-interfaces", i), {}) for i in ids]


INSTANCES = ResourceDef(
    service="ec2", category="instances", type_name="AWS::EC2::Instance",
    children=[METADATA, LinksDef("volumes", instance_volumes), LinksDef("security-groups", instance_groups),
              LinksDef("network-interfaces", instance_enis), LinkDef("subnet", instance_subnet),
              LinkDef("vpc", instance_vpc), LinkDef("instance-profile", instance_profile)],
    summarize=instance_summary, note_of=instance_note, get=get_instance, arn_of=_arn("instance"),
    # What the listing and get_instance read of Cloud Control (the ids and what an entry shows, the record),
    # from EC2 itself with --service-apis.
    native_list=Lister("ec2", "DescribeInstances", "Reservations[].Instances", "InstanceId",
                       also={"State": "State", "InstanceType": "InstanceType",
                             "AvailabilityZone": "Placement.AvailabilityZone", "Tags": "Tags"}, confirmed=True),
    native_read=readers.ec2_instance,
)


# --------------------------------------------------------------------------
# volumes/
# --------------------------------------------------------------------------
def _volume_facts(v: dict[str, Any]) -> dict[str, Any]:
    out = {
        "Size": v.get("Size"), "VolumeType": v.get("VolumeType"), "State": v.get("State"),
        "AvailabilityZone": v.get("AvailabilityZone"),
        "Attachments": [a.get("InstanceId") for a in v.get("Attachments", []) if a.get("InstanceId")],
        "Tags": _small_tags(v.get("Tags")) or None,
    }
    return {k: v for k, v in out.items() if v is not None}


def volume_note(s: dict[str, Any]) -> str:
    size = f"{s['Size']} GiB" if s.get("Size") is not None else None
    sized = " ".join(x for x in (size, s.get("VolumeType")) if x)
    return _join(sized, s.get("State"), s.get("AvailabilityZone"), (s.get("Tags") or {}).get("Name"))


def list_volumes(ctx, region: str, token: str | None) -> Page:
    entries, next_token = _cc_page(ctx, VOLUMES, region, token)

    def apply(e: Entry, v: dict[str, Any]) -> None:
        e.summary = _volume_facts(v)
        e.note = volume_note(e.summary)

    note = _enrich(ctx, region, entries, "describe_volumes", "Volumes", "volume-id", apply)
    return Page(entries, next_token, note=note)


def get_volume(ctx, region: str, identifier: str) -> dict[str, Any]:
    props = _cc_get(ctx, region, "AWS::EC2::Volume", identifier)
    resp = ctx.call("ec2", region, "describe_volumes", Filters=[{"Name": "volume-id", "Values": [identifier]}])
    vol = next(iter(resp.get("Volumes", [])), None)
    if vol is None:
        raise NotFound(f"no such volume: {identifier}")
    props[OBSERVED] = {
        "source": "DescribeVolumes",
        "State": vol.get("State"),
        "Attachments": [
            {k: (str(a[k]) if k == "AttachTime" else a[k])
             for k in ("InstanceId", "Device", "State", "AttachTime", "DeleteOnTermination") if k in a}
            for a in vol.get("Attachments", [])
        ],
    }
    return props


def volume_attachments(ctx, node, props) -> list[tuple[str, str, dict[str, Any]]]:
    atts = (props.get(OBSERVED) or {}).get("Attachments", [])
    out = []
    for a in sorted(atts, key=lambda a: a.get("InstanceId", "")):
        iid = a.get("InstanceId")
        if iid:
            summary = {k: a[k] for k in ("Device", "State", "AttachTime") if k in a}
            out.append((iid, ctx.resource_path(node.region, "ec2", "instances", iid), summary))
    return out


VOLUMES = ResourceDef(
    scan_calls=2, schema=True,  # ListResources, then one DescribeVolumes for the page
    service="ec2", category="volumes", type_name="AWS::EC2::Volume",
    children=[METADATA, LinksDef("attachments", volume_attachments)],
    list_page=list_volumes, get=get_volume, arn_of=_arn("volume"),
    # What list_volumes and get_volume read of Cloud Control (the ids, the record), from EC2 itself with --service-apis.
    native_list=Lister("ec2", "DescribeVolumes", "Volumes", "VolumeId", confirmed=True),
    native_read=readers.ebs_volume,
    note_of=lambda s: volume_note(s) if s else "",
)


# --------------------------------------------------------------------------
# security-groups/
# --------------------------------------------------------------------------
def _rule_count(perms: list[dict[str, Any]] | None) -> int:
    """Individual rules, as DescribeSecurityGroupRules would count them."""
    n = 0
    for p in perms or []:
        targets = sum(len(p.get(k) or []) for k in ("IpRanges", "Ipv6Ranges", "PrefixListIds", "UserIdGroupPairs"))
        n += max(1, targets)
    return n


def _group_facts(g: dict[str, Any]) -> dict[str, Any]:
    out = {
        "GroupName": g.get("GroupName"), "VpcId": g.get("VpcId"),
        "IngressRules": _rule_count(g.get("IpPermissions")),
        "EgressRules": _rule_count(g.get("IpPermissionsEgress")),
        "Tags": _small_tags(g.get("Tags")) or None,
    }
    return {k: v for k, v in out.items() if v is not None}


def group_note(s: dict[str, Any]) -> str:
    if not s:
        return ""
    tags = s.get("Tags") or {}
    rules = (f"{s['IngressRules']} in / {s['EgressRules']} out rules"
             if "IngressRules" in s and "EgressRules" in s else None)
    n = s.get("Interfaces")
    used = None if n is None else (f"used by {n} {'interface' if n == 1 else 'interfaces'}" if n else "used by no interface")
    name_tag = tags.get("Name") if tags.get("Name") != s.get("GroupName") else None
    return _join(s.get("GroupName"), s.get("VpcId"), rules, used,
                 f"Name={name_tag}" if name_tag else None, f"Role={tags['Role']}" if "Role" in tags else None)


def list_groups(ctx, region: str, token: str | None) -> Page:
    """Cloud Control's ids, DescribeSecurityGroups for names and rules, and
    DescribeNetworkInterfaces for how many interfaces carry each group (one
    request per 200 groups and 1000 interfaces)."""
    entries, next_token = _cc_page(ctx, SECURITY_GROUPS, region, token)

    def apply(e: Entry, g: dict[str, Any]) -> None:
        e.summary = _group_facts(g)
        e.note = group_note(e.summary)

    note = _enrich(ctx, region, entries, "describe_security_groups", "SecurityGroups", "group-id", apply)
    ids = [e.identifier for e in entries if e.identifier]
    if ids:
        try:
            counts: Counter[str] = Counter()
            for i in range(0, len(ids), FILTER_CHUNK):
                for eni in _enis(ctx, region, "group-id", ids[i:i + FILTER_CHUNK]):
                    for g in eni.get("Groups") or []:
                        counts[g.get("GroupId")] += 1
            for e in entries:
                e.summary["Interfaces"] = counts.get(e.identifier or "", 0)
                e.note = group_note(e.summary)
        except (NodeError, GuardError) as exc:
            usage = f"usage not counted (DescribeNetworkInterfaces: {exc}); ls --refresh"
            note = f"{note}; {usage}" if note else usage
    return Page(entries, next_token, note=note)


def group_used_by(ctx, node, props) -> list[tuple]:
    """What would feel a change to the group: the network interfaces that
    carry it (named by what owns them: an instance, a Lambda function, a load
    balancer, a mount target...) and the groups whose rules refer to it.
    Three requests, when the collection is listed."""
    gid = props.get("GroupId") or props.get("Id") or node.display_name
    region = node.region
    enis = _enis(ctx, region, "group-id", [gid])
    rows = _owner_rows(ctx, region, enis)
    refs: dict[str, tuple[str | None, list[str]]] = {}
    for flt, how in (("ip-permission.group-id", "ingress"), ("egress.ip-permission.group-id", "egress")):
        for g in _describe_all(ctx, region, "describe_security_groups", "SecurityGroups",
                               [{"Name": flt, "Values": [gid]}]):
            if g.get("GroupId") and g["GroupId"] != gid:
                refs.setdefault(g["GroupId"], (g.get("GroupName"), []))[1].append(how)
    for other, (name, hows) in sorted(refs.items()):
        rows.append((other, _path(ctx, region, "security-groups", other), {"GroupName": name, "Rules": hows},
                     _join("security group", name, f"refers to it in {' and '.join(hows)} rules")))
    loose = sum(1 for e in enis if e.get("Status") == "available" and not e.get("Attachment"))
    n = len(enis)
    summary = (f"{n} {'interface carries' if n == 1 else 'interfaces carry'} the group"
               + (f", {loose} of them not attached to anything" if loose else "")
               + f"; {len(refs)} other {'group refers' if len(refs) == 1 else 'groups refer'} to it in rules")
    return rows, f"{summary}. {GROUP_USED_BY_NOTE}"


GROUP_USED_BY_NOTE = ("Interfaces are named by what owns them; anything in a VPC has one, so this is what a change "
                      "would reach")


def get_group(ctx, region: str, identifier: str) -> dict[str, Any]:
    return _cc_get(ctx, region, "AWS::EC2::SecurityGroup", identifier)


def group_rules(ctx, node, opts) -> dict[str, Any]:
    p = node.props(ctx)
    return {
        "GroupId": p.get("GroupId") or p.get("Id"), "GroupName": p.get("GroupName"), "VpcId": p.get("VpcId"),
        "Ingress": p.get("SecurityGroupIngress") or [], "Egress": p.get("SecurityGroupEgress") or [],
    }


SECURITY_GROUPS = ResourceDef(
    scan_calls=3, schema=True,  # ListResources, then one DescribeSecurityGroups and one DescribeNetworkInterfaces
    service="ec2", category="security-groups", type_name="AWS::EC2::SecurityGroup",
    children=[METADATA, FileDef("rules.json", group_rules, source="resource"),
              LinksDef("used-by", group_used_by, lazy=True, note=GROUP_USED_BY_NOTE)],
    list_page=list_groups, get=get_group, arn_of=_arn("security-group"), note_of=group_note,
    # What list_groups and get_group read of Cloud Control (the ids, the record), from EC2 itself with --service-apis.
    native_list=Lister("ec2", "DescribeSecurityGroups", "SecurityGroups", "GroupId", key="Id", confirmed=True),
    native_read=readers.security_group,
)

# --------------------------------------------------------------------------
# Networking: vpcs/, subnets/, route-tables/, peering-connections/
#
# Listed and read with the EC2 API itself (Cloud Control lists ids only and
# lags new resources), so a resource record is the describe_* item and
# metadata.json is exactly what EC2 reports. Relationships are observed once
# per read and kept under OBSERVED, so link counts are exact and a revisit makes
# no calls.
#
#   vpcs/                     DescribeVpcs (1 per page)
#   vpcs/<id>/                DescribeVpcs + DescribeSubnets + DescribeRouteTables
#                             + DescribeSecurityGroups + 2 DescribeVpcPeeringConnections
#   subnets/                  DescribeSubnets + DescribeRouteTables (associations)
#   subnets/<id>/             DescribeSubnets + DescribeRouteTables
#   route-tables/             DescribeRouteTables (1 per page)
#   route-tables/<id>/        DescribeRouteTables
#   peering-connections/      DescribeVpcPeeringConnections (1 per page)
#   peering-connections/<id>/ DescribeVpcPeeringConnections
# --------------------------------------------------------------------------
FILTER_PARAM = {"describe_nat_gateways": "Filter"}  # the one describe whose filter parameter is singular


def _describe_page(ctx, region: str, op: str, key: str, token: str | None, max_results: int,
                   **kwargs) -> tuple[list[dict[str, Any]], str | None]:
    kw: dict[str, Any] = {"MaxResults": max_results, **kwargs}
    if token:
        kw["NextToken"] = token
    resp = ctx.call("ec2", region, op, **kw)
    return [jsonable(i) for i in resp.get(key, [])], resp.get("NextToken")


def _describe_all(ctx, region: str, op: str, key: str, filters: list[dict[str, Any]],
                  max_results: int = 1000, max_pages: int = 5) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    token = None
    for _ in range(max_pages):
        items, token = _describe_page(ctx, region, op, key, token, max_results,
                                      **{FILTER_PARAM.get(op, "Filters"): filters})
        out += items
        if not token:
            break
    return out


def _one(ctx, region: str, op: str, key: str, filter_name: str, identifier: str, what: str) -> dict[str, Any]:
    """A single describe by filter: a missing (or malformed) id is simply not
    found, rather than an InvalidXxxID error."""
    resp = ctx.call("ec2", region, op, **{FILTER_PARAM.get(op, "Filters"): [{"Name": filter_name, "Values": [identifier]}]})
    item = next(iter(resp.get(key, [])), None)
    if item is None:
        raise NotFound(f"no such {what}: {identifier}")
    return jsonable(item)


def _records(ctx, rdef: ResourceDef, region: str, items: list[dict[str, Any]],
             id_key: str) -> list[ResourceRecord]:
    """Return describe items as resource observations, without storing them.
    Committing these with the listing makes later cat/grep/stat free (round
    15's 800-interface grep previously cost 800 GetResource calls)."""
    now = ctx.now()
    records = []
    for it in items:
        ident = it.get(id_key)
        if not ident:
            continue
        arn = rdef.arn_of(ctx, region, ident, it) if rdef.arn_of else None
        records.append(ResourceRecord(_path(ctx, region, rdef.category, ident), rdef.type_name, ident, region,
                                      arn, it, now, Status.OK, None))
    return records


def _enis(ctx, region: str, filter_name: str, values: list[str]) -> list[dict[str, Any]]:
    """Every network interface matching one filter (1000 a request, up to ten)."""
    return _describe_all(ctx, region, "describe_network_interfaces", "NetworkInterfaces",
                         [{"Name": filter_name, "Values": values}], max_results=1000, max_pages=10)


LAMBDA_ENI = "AWS Lambda VPC ENI-"


def eni_owner(ctx, region: str, eni: dict[str, Any]) -> tuple[str, str | None, str]:
    """What a network interface belongs to: (name, its CloudFS path when there
    is one, what it is), from the attachment and from EC2's description
    conventions for the interfaces AWS services create. The interface's own
    id and description when nothing is known."""
    att = eni.get("Attachment") or {}
    desc = eni.get("Description") or ""
    words = desc.split()
    eid = eni.get("NetworkInterfaceId") or eni.get("Id") or ""
    if att.get("InstanceId"):
        return att["InstanceId"], _path(ctx, region, "instances", att["InstanceId"]), "instance"
    if desc.startswith(LAMBDA_ENI):
        name = desc[len(LAMBDA_ENI):].rsplit("-", 5)[0]  # ...-<a uuid of five groups>
        return name, ctx.resource_path(region, "lambda", "functions", name), "Lambda function"
    if desc.startswith("Interface for NAT Gateway ") and words:
        return words[-1], _path(ctx, region, "nat-gateways", words[-1]), "NAT gateway"
    if desc.startswith("VPC Endpoint Interface ") and words:
        return words[-1], _path(ctx, region, "vpc-endpoints", words[-1]), "VPC endpoint"
    if desc.startswith(("ELB app/", "ELB net/", "ELB gwy/")):
        tail = desc[4:]  # app/<name>/<id>: the load balancer's ARN ends with it
        arn = f"arn:aws:elasticloadbalancing:{region}:{ctx.account()}:loadbalancer/{tail}"
        return tail.split("/")[1], ctx.resource_path(region, "elbv2", "load-balancers", arn), "load balancer"
    if desc.startswith("ELB "):
        return desc[4:], None, "classic load balancer"
    if desc.startswith("EFS mount target for ") and len(words) > 4:
        return words[4], ctx.resource_path(region, "efs", "file-systems", words[4]), "EFS mount target"
    if desc.startswith("Amazon EKS "):
        name = desc[len("Amazon EKS "):]
        return name, ctx.resource_path(region, "eks", "clusters", name), "EKS cluster"
    if desc == "RDSNetworkInterface" or att.get("InstanceOwnerId") == "amazon-rds":
        return eid, None, "RDS"
    if desc.startswith("ElastiCache"):
        return eid, None, "ElastiCache"
    if desc.startswith("arn:aws:ecs:"):
        return desc.rsplit("/", 1)[-1], None, "ECS task"
    if desc.startswith("DMSNetworkInterface"):
        return eid, None, "DMS"
    if desc.startswith("Created by Amazon Redshift") or desc.startswith("RedshiftNetworkInterface"):
        return eid, None, "Redshift"
    what = desc or eni.get("InterfaceType") or "interface"
    if eni.get("Status") == "available" and not att:
        what += ", not attached"  # a leftover, or waiting for something
    return eid, None, what


def _owner_rows(ctx, region: str, enis: list[dict[str, Any]]) -> list[tuple]:
    """Link rows for `used-by/`: one per owner (an instance with two interfaces
    is one row), the interface itself when the owner is unknown."""
    groups: dict[tuple[str, str | None, str], list[str]] = {}
    for eni in enis:
        name, path, what = eni_owner(ctx, region, eni)
        groups.setdefault((name, path, what), []).append(eni.get("NetworkInterfaceId") or "")
    rows = []
    for (name, path, what), ids in sorted(groups.items(), key=lambda kv: (kv[0][2], kv[0][0])):
        target = path or _path(ctx, region, "network-interfaces", ids[0])
        n = len(ids)
        note = what if n == 1 else f"{what}; {n} interfaces"
        rows.append((name, target, {"Kind": what, "Interfaces": ids[:20]}, note))
    return rows


def _name(item: dict[str, Any]) -> str | None:
    return _tags(item.get("Tags")).get("Name")


def _cidrs(vpc: dict[str, Any]) -> list[str]:
    assoc = [a.get("CidrBlock") for a in vpc.get("CidrBlockAssociationSet") or []
             if (a.get("CidrBlockState") or {}).get("State", "associated") == "associated" and a.get("CidrBlock")]
    return assoc or ([vpc["CidrBlock"]] if vpc.get("CidrBlock") else [])


def _page(rdef: ResourceDef, ctx, region: str, items: list[dict[str, Any]], id_key: str,
          token: str | None, remember: bool = False) -> Page:
    records = _records(ctx, rdef, region, items, id_key) if remember else []
    return Page([rdef.entry_for(ctx, region, it[id_key], it) for it in items if it.get(id_key)], token,
                resources=records)


def _path(ctx, region: str, category: str, ident: str) -> str:
    return ctx.resource_path(region, "ec2", category, ident)


# --- vpcs/ ------------------------------------------------------------------
def vpc_summary(p: dict[str, Any] | None) -> dict[str, Any]:
    p = p or {}
    out = {"Name": _name(p), "Cidrs": _cidrs(p) or None, "IsDefault": p.get("IsDefault") or None,
           "State": p.get("State")}
    return {k: v for k, v in out.items() if v is not None}


def vpc_note(s: dict[str, Any]) -> str:
    return _join(s.get("Name"), ", ".join(s.get("Cidrs") or []), "default" if s.get("IsDefault") else None)


def list_vpcs(ctx, region: str, token: str | None) -> Page:
    items, nxt = _describe_page(ctx, region, "describe_vpcs", "Vpcs", token, 1000)
    return _page(VPCS, ctx, region, items, "VpcId", nxt)


def get_vpc(ctx, region: str, identifier: str) -> ResourceRead:
    props = _one(ctx, region, "describe_vpcs", "Vpcs", "vpc-id", identifier, "vpc")
    by_vpc = [{"Name": "vpc-id", "Values": [identifier]}]
    subnets = _describe_all(ctx, region, "describe_subnets", "Subnets", by_vpc)
    tables = _describe_all(ctx, region, "describe_route_tables", "RouteTables", by_vpc, max_results=100)
    groups = _describe_all(ctx, region, "describe_security_groups", "SecurityGroups", by_vpc)
    peerings: dict[str, str | None] = {}
    for side in ("requester-vpc-info.vpc-id", "accepter-vpc-info.vpc-id"):
        for pc in _describe_all(ctx, region, "describe_vpc_peering_connections", "VpcPeeringConnections",
                                [{"Name": side, "Values": [identifier]}]):
            peerings[pc["VpcPeeringConnectionId"]] = (pc.get("Status") or {}).get("Code")
    # Everything else attached to or inside the VPC; each item is remembered as its record.
    igws = _describe_all(ctx, region, "describe_internet_gateways", "InternetGateways",
                         [{"Name": "attachment.vpc-id", "Values": [identifier]}])
    nats = _describe_all(ctx, region, "describe_nat_gateways", "NatGateways", by_vpc)
    acls = _describe_all(ctx, region, "describe_network_acls", "NetworkAcls", by_vpc)
    endpoints = _describe_all(ctx, region, "describe_vpc_endpoints", "VpcEndpoints", by_vpc)
    enis = _enis(ctx, region, "vpc-id", [identifier])
    instances: dict[str, str | None] = {}
    for r in _describe_all(ctx, region, "describe_instances", "Reservations", by_vpc):
        for inst in r.get("Instances") or []:
            if inst.get("InstanceId"):
                instances[inst["InstanceId"]] = (inst.get("State") or {}).get("Name")
    records = []
    for rdef, items, key in ((INTERNET_GATEWAYS, igws, "InternetGatewayId"), (NAT_GATEWAYS, nats, "NatGatewayId"),
                             (NETWORK_ACLS, acls, "NetworkAclId"), (VPC_ENDPOINTS, endpoints, "VpcEndpointId"),
                             (NETWORK_INTERFACES, [_with_owner(ctx, region, e) for e in enis], "NetworkInterfaceId")):
        records.extend(_records(ctx, rdef, region, items, key))
    props[OBSERVED] = {
        "source": "DescribeSubnets, DescribeRouteTables, DescribeSecurityGroups, DescribeVpcPeeringConnections, "
                  "DescribeInternetGateways, DescribeNatGateways, DescribeNetworkAcls, DescribeVpcEndpoints, "
                  "DescribeNetworkInterfaces, DescribeInstances",
        "Subnets": sorted(s["SubnetId"] for s in subnets),
        "RouteTables": sorted(t["RouteTableId"] for t in tables),
        "SecurityGroups": sorted(g["GroupId"] for g in groups),
        "PeeringConnections": {k: peerings[k] for k in sorted(peerings)},
        "InternetGateways": sorted(g["InternetGatewayId"] for g in igws),
        "NatGateways": {n["NatGatewayId"]: n.get("State") for n in sorted(nats, key=lambda n: n["NatGatewayId"])},
        "NetworkAcls": {a["NetworkAclId"]: ("default" if a.get("IsDefault") else None)
                        for a in sorted(acls, key=lambda a: a["NetworkAclId"])},
        "VpcEndpoints": {e["VpcEndpointId"]: _short_service(e.get("ServiceName"))
                         for e in sorted(endpoints, key=lambda e: e["VpcEndpointId"])},
        "NetworkInterfaces": {e["NetworkInterfaceId"]: _owner_text(ctx, region, e)
                              for e in sorted(enis, key=lambda e: e["NetworkInterfaceId"])},
        "Instances": {i: instances[i] for i in sorted(instances)},
    }
    return ResourceRead(props, records)


def _observed_links(key: str, category: str):
    """Links to the ids observed under `key`: a list of ids, or a dict of id
    -> a word for the `ls -l` column (a peering's status, a NAT gateway's
    state, what owns a network interface)."""
    def targets(ctx, node, props) -> list[tuple]:
        ids = (props.get(OBSERVED) or {}).get(key) or []
        notes = ids if isinstance(ids, dict) else {}
        return [(i, _path(ctx, node.region, category, i), {"Status": notes[i]} if notes.get(i) else {}, notes.get(i))
                for i in ids]

    return targets


VPCS = ResourceDef(
    service="ec2", category="vpcs", type_name="AWS::EC2::VPC",
    children=[METADATA, LinksDef("subnets", _observed_links("Subnets", "subnets")),
              LinksDef("route-tables", _observed_links("RouteTables", "route-tables")),
              LinksDef("security-groups", _observed_links("SecurityGroups", "security-groups")),
              LinksDef("peering-connections", _observed_links("PeeringConnections", "peering-connections")),
              LinksDef("internet-gateways", _observed_links("InternetGateways", "internet-gateways")),
              LinksDef("nat-gateways", _observed_links("NatGateways", "nat-gateways")),
              LinksDef("network-acls", _observed_links("NetworkAcls", "network-acls")),
              LinksDef("vpc-endpoints", _observed_links("VpcEndpoints", "vpc-endpoints")),
              LinksDef("network-interfaces", _observed_links("NetworkInterfaces", "network-interfaces")),
              LinksDef("instances", _observed_links("Instances", "instances"))],
    list_page=list_vpcs, get=get_vpc, summarize=vpc_summary, note_of=vpc_note, arn_of=_arn("vpc"),
)


# --- subnets/ -----------------------------------------------------------------
def _association(subnet_id: str, vpc_id: str | None, tables: list[dict[str, Any]]) -> tuple[str | None, str | None]:
    """The route table a subnet uses: its explicit association, else its VPC's main table."""
    main = None
    for t in tables:
        for a in t.get("Associations") or []:
            if a.get("SubnetId") == subnet_id:
                return t["RouteTableId"], "explicit"
            if a.get("Main") and t.get("VpcId") == vpc_id:
                main = t["RouteTableId"]
    return (main, "main") if main else (None, None)


def _acl_of(subnet_id: str, acls: list[dict[str, Any]]) -> str | None:
    """The network ACL associated with a subnet (every subnet has exactly one)."""
    for a in acls:
        if any(x.get("SubnetId") == subnet_id for x in a.get("Associations") or []):
            return a["NetworkAclId"]
    return None


def subnet_summary(p: dict[str, Any] | None) -> dict[str, Any]:
    p = p or {}
    out = {"Name": _name(p), "CidrBlock": p.get("CidrBlock"), "AvailabilityZone": p.get("AvailabilityZone"),
           "VpcId": p.get("VpcId"), "RouteTableId": p.get("_RouteTableId"), "Association": p.get("_Association"),
           "NetworkAclId": p.get("_NetworkAclId")}
    return {k: v for k, v in out.items() if v is not None}


def subnet_note(s: dict[str, Any]) -> str:
    rt = f"{s['RouteTableId']} ({s['Association']})" if s.get("RouteTableId") else None
    return _join(s.get("Name"), s.get("CidrBlock"), s.get("AvailabilityZone"), rt)


def list_subnets(ctx, region: str, token: str | None) -> Page:
    items, nxt = _describe_page(ctx, region, "describe_subnets", "Subnets", token, 1000)
    vpcs = sorted({s["VpcId"] for s in items if s.get("VpcId")})
    note = None
    tables: list[dict[str, Any]] = []
    if vpcs:
        try:
            for i in range(0, len(vpcs), FILTER_CHUNK):
                tables += _describe_all(ctx, region, "describe_route_tables", "RouteTables",
                                        [{"Name": "vpc-id", "Values": vpcs[i:i + FILTER_CHUNK]}], max_results=100)
        except (NodeError, GuardError) as exc:
            note = f"route tables not loaded (DescribeRouteTables: {exc}); ls --refresh"
    acls: list[dict[str, Any]] = []
    if vpcs:
        try:
            for i in range(0, len(vpcs), FILTER_CHUNK):
                acls += _describe_all(ctx, region, "describe_network_acls", "NetworkAcls",
                                      [{"Name": "vpc-id", "Values": vpcs[i:i + FILTER_CHUNK]}])
        except (NodeError, GuardError) as exc:
            more = f"network ACLs not loaded (DescribeNetworkAcls: {exc}); ls --refresh"
            note = f"{note}; {more}" if note else more
    rows = []
    for s in items:
        row = dict(s)
        if tables:
            rt, how = _association(s["SubnetId"], s.get("VpcId"), tables)
            row["_RouteTableId"], row["_Association"] = rt, how
        if acls:
            row["_NetworkAclId"] = _acl_of(s["SubnetId"], acls)
        rows.append(row)
    page = _page(SUBNETS, ctx, region, rows, "SubnetId", nxt)
    page.note = note
    return page


def get_subnet(ctx, region: str, identifier: str) -> dict[str, Any]:
    props = _one(ctx, region, "describe_subnets", "Subnets", "subnet-id", identifier, "subnet")
    tables = _describe_all(ctx, region, "describe_route_tables", "RouteTables",
                           [{"Name": "vpc-id", "Values": [props["VpcId"]]}], max_results=100)
    rt, how = _association(identifier, props["VpcId"], tables)
    acls = _describe_all(ctx, region, "describe_network_acls", "NetworkAcls",
                         [{"Name": "association.subnet-id", "Values": [identifier]}])
    props[OBSERVED] = {"source": "DescribeRouteTables, DescribeNetworkAcls", "RouteTableId": rt, "Association": how,
                       "NetworkAclId": _acl_of(identifier, acls)}
    return props


def subnet_acl(ctx, node, props) -> str | None:
    acl = (props.get(OBSERVED) or {}).get("NetworkAclId")
    return _path(ctx, node.region, "network-acls", acl) if acl else None


def subnet_used_by(ctx, node, props) -> list[tuple]:
    """The network interfaces in the subnet, named by what owns them."""
    return _owner_rows(ctx, node.region, _enis(ctx, node.region, "subnet-id", [props.get("SubnetId") or node.display_name]))


def subnet_vpc(ctx, node, props) -> str | None:
    return _path(ctx, node.region, "vpcs", props["VpcId"]) if props.get("VpcId") else None


def subnet_route_table(ctx, node, props) -> str | None:
    rt = (props.get(OBSERVED) or {}).get("RouteTableId")
    return _path(ctx, node.region, "route-tables", rt) if rt else None


SUBNETS = ResourceDef(
    scan_calls=3,  # DescribeSubnets, then DescribeRouteTables and DescribeNetworkAcls for the page
    service="ec2", category="subnets", type_name="AWS::EC2::Subnet",
    children=[METADATA, LinkDef("vpc", subnet_vpc), LinkDef("route-table", subnet_route_table),
              LinkDef("network-acl", subnet_acl),
              LinksDef("used-by", subnet_used_by, lazy=True,
                       note="the network interfaces in the subnet, named by what owns them")],
    list_page=list_subnets, get=get_subnet, summarize=subnet_summary, note_of=subnet_note, arn_of=_arn("subnet"),
)


# --- route-tables/ --------------------------------------------------------------
TARGET_KEYS = (("VpcPeeringConnectionId", "peering-connections"), ("GatewayId", None),
               ("NatGatewayId", "nat-gateways"), ("TransitGatewayId", "transit-gateways"), ("InstanceId", "instances"),
               ("NetworkInterfaceId", "network-interfaces"), ("EgressOnlyInternetGatewayId", None),
               ("LocalGatewayId", None), ("CarrierGatewayId", None), ("CoreNetworkArn", None))
GATEWAY_PREFIXES = {"igw-": "internet-gateways", "vpce-": "vpc-endpoints"}  # GatewayId is also "local" and vgw-


def _target_path(ctx, region: str, key: str, value: str) -> str | None:
    category = dict(TARGET_KEYS).get(key)
    if key == "GatewayId":
        category = next((c for p, c in GATEWAY_PREFIXES.items() if value.startswith(p)), None)
    return _path(ctx, region, category, value) if category else None


def _routes(ctx, region: str, props: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for r in props.get("Routes") or []:
        dest = r.get("DestinationCidrBlock") or r.get("DestinationIpv6CidrBlock") or r.get("DestinationPrefixListId")
        row: dict[str, Any] = {"Destination": dest}
        for key, _category in TARGET_KEYS:
            if r.get(key):
                row["Target"] = r[key]
                row["TargetType"] = key[:-2] if key.endswith("Id") else key
                path = _target_path(ctx, region, key, r[key])
                if path:
                    row["TargetPath"] = path
                break
        row["State"] = r.get("State")
        if r.get("Origin"):
            row["Origin"] = r["Origin"]
        out.append(row)
    return out


def route_table_summary(p: dict[str, Any] | None) -> dict[str, Any]:
    p = p or {}
    routes = p.get("Routes") or []
    assoc = p.get("Associations") or []
    out = {"Name": _name(p), "VpcId": p.get("VpcId"), "Main": any(a.get("Main") for a in assoc) or None,
           "Routes": len(routes), "Blackholes": sum(1 for r in routes if r.get("State") == "blackhole") or None,
           "Subnets": sum(1 for a in assoc if a.get("SubnetId"))}
    return {k: v for k, v in out.items() if v is not None}


def route_table_note(s: dict[str, Any]) -> str:
    n = s.get("Routes")
    routes = f"{n} route{'s' if n != 1 else ''}" if n is not None else None
    bh = f"{s['Blackholes']} blackhole" if s.get("Blackholes") else None
    return _join(s.get("Name"), "main" if s.get("Main") else None, routes, bh, s.get("VpcId"))


def list_route_tables(ctx, region: str, token: str | None) -> Page:
    items, nxt = _describe_page(ctx, region, "describe_route_tables", "RouteTables", token, 100)
    return _page(ROUTE_TABLES, ctx, region, items, "RouteTableId", nxt, remember=True)


def get_route_table(ctx, region: str, identifier: str) -> dict[str, Any]:
    return _one(ctx, region, "describe_route_tables", "RouteTables", "route-table-id", identifier, "route table")


def read_routes(ctx, node, opts) -> dict[str, Any]:
    p = node.props(ctx)
    return {"RouteTableId": p.get("RouteTableId"), "VpcId": p.get("VpcId"),
            "Main": any(a.get("Main") for a in p.get("Associations") or []),
            "Routes": _routes(ctx, node.region, p)}


def route_table_vpc(ctx, node, props) -> str | None:
    return _path(ctx, node.region, "vpcs", props["VpcId"]) if props.get("VpcId") else None


def route_table_subnets(ctx, node, props) -> list[tuple[str, str, dict[str, Any]]]:
    ids = sorted({a["SubnetId"] for a in props.get("Associations") or [] if a.get("SubnetId")})
    return [(i, _path(ctx, node.region, "subnets", i), {}) for i in ids]


ROUTE_TABLES = ResourceDef(
    service="ec2", category="route-tables", type_name="AWS::EC2::RouteTable",
    children=[METADATA, FileDef("routes.json", read_routes, source="resource"), LinkDef("vpc", route_table_vpc),
              LinksDef("subnets", route_table_subnets)],
    list_page=list_route_tables, get=get_route_table, summarize=route_table_summary, note_of=route_table_note,
    arn_of=_arn("route-table"),
)


# --- peering-connections/ ---------------------------------------------------------
def peering_summary(p: dict[str, Any] | None) -> dict[str, Any]:
    p = p or {}
    req, acc = p.get("RequesterVpcInfo") or {}, p.get("AccepterVpcInfo") or {}
    out = {"Name": _name(p), "Status": (p.get("Status") or {}).get("Code"),
           "Requester": req.get("VpcId"), "RequesterCidr": req.get("CidrBlock"),
           "Accepter": acc.get("VpcId"), "AccepterCidr": acc.get("CidrBlock")}
    return {k: v for k, v in out.items() if v is not None}


def peering_note(s: dict[str, Any]) -> str:
    if not s:
        return ""
    # Deleted/rejected peerings linger in DescribeVpcPeeringConnections without CIDRs.
    cidrs = (f"{s.get('RequesterCidr', '?')} -> {s.get('AccepterCidr', '?')}"
             if s.get("RequesterCidr") or s.get("AccepterCidr") else None)
    return _join(s.get("Status"), cidrs, s.get("Name"))


def list_peerings(ctx, region: str, token: str | None) -> Page:
    items, nxt = _describe_page(ctx, region, "describe_vpc_peering_connections", "VpcPeeringConnections", token, 1000)
    return _page(PEERING_CONNECTIONS, ctx, region, items, "VpcPeeringConnectionId", nxt, remember=True)


def get_peering(ctx, region: str, identifier: str) -> dict[str, Any]:
    return _one(ctx, region, "describe_vpc_peering_connections", "VpcPeeringConnections",
                "vpc-peering-connection-id", identifier, "peering connection")


def _peer_side(key: str):
    def target(ctx, node, props) -> str | None:
        info = props.get(key) or {}
        vpc, owner = info.get("VpcId"), info.get("OwnerId")
        if not vpc or (owner and owner != ctx.account()):
            return None  # another account's VPC: not browsable here
        return _path(ctx, info.get("Region") or node.region, "vpcs", vpc)

    return target


PEERING_CONNECTIONS = ResourceDef(
    service="ec2", category="peering-connections", type_name="AWS::EC2::VPCPeeringConnection",
    children=[METADATA, LinkDef("requester", _peer_side("RequesterVpcInfo")),
              LinkDef("accepter", _peer_side("AccepterVpcInfo"))],
    list_page=list_peerings, get=get_peering, summarize=peering_summary, note_of=peering_note,
    arn_of=_arn("vpc-peering-connection"),
)

# --------------------------------------------------------------------------
# internet-gateways/, nat-gateways/, network-acls/, network-interfaces/, vpc-endpoints/
#
# Cloud Control's models for these carry no attachments (an internet gateway
# is an id and tags, a network ACL has no entries and no associations, an
# interface no attachment); the EC2 describes have it all, one request per page, and the items
# are remembered as the resources' records (see _remember).
#
#   internet-gateways/        DescribeInternetGateways (1 per page)
#   nat-gateways/             DescribeNatGateways
#   network-acls/             DescribeNetworkAcls
#   network-interfaces/       DescribeNetworkInterfaces (1000 a page)
#   vpc-endpoints/            DescribeVpcEndpoints
#   <any>/<id>/               the same describe, by id filter (0 after the listing)
# --------------------------------------------------------------------------
def _vpc_link(key: str = "VpcId"):
    def target(ctx, node, props) -> str | None:
        v = props.get(key)
        if not v and key == "VpcId":  # an internet gateway: the VPC is in its attachments
            v = next((a.get("VpcId") for a in props.get("Attachments") or [] if a.get("VpcId")), None)
        return _path(ctx, node.region, "vpcs", v) if v else None

    return target


def _id_links(key: str, category: str, sub: str | None = None):
    """Links to the ids listed under `key` (a list of ids, or of dicts with `sub`)."""
    def targets(ctx, node, props) -> list[tuple]:
        raw = props.get(key) or []
        ids = sorted({(x.get(sub) if isinstance(x, dict) else x) for x in raw if (x.get(sub) if isinstance(x, dict) else x)})
        return [(i, _path(ctx, node.region, category, i), {}) for i in ids]

    return targets


# --- internet-gateways/ ---------------------------------------------------------
def igw_summary(p: dict[str, Any] | None) -> dict[str, Any]:
    p = p or {}
    att = next(iter(p.get("Attachments") or []), {})
    out = {"Name": _name(p), "VpcId": att.get("VpcId"), "State": att.get("State")}
    return {k: v for k, v in out.items() if v is not None}


def igw_note(s: dict[str, Any]) -> str:
    return _join(s.get("Name"), f"attached to {s['VpcId']}" if s.get("VpcId") else "detached")


def list_igws(ctx, region: str, token: str | None) -> Page:
    items, nxt = _describe_page(ctx, region, "describe_internet_gateways", "InternetGateways", token, 1000)
    return _page(INTERNET_GATEWAYS, ctx, region, items, "InternetGatewayId", nxt, remember=True)


def get_igw(ctx, region: str, identifier: str) -> dict[str, Any]:
    return _one(ctx, region, "describe_internet_gateways", "InternetGateways", "internet-gateway-id", identifier,
                "internet gateway")


INTERNET_GATEWAYS = ResourceDef(
    service="ec2", category="internet-gateways", type_name="AWS::EC2::InternetGateway",
    children=[METADATA, LinkDef("vpc", _vpc_link())],
    list_page=list_igws, get=get_igw, summarize=igw_summary, note_of=igw_note, arn_of=_arn("internet-gateway"),
)


# --- nat-gateways/ -----------------------------------------------------------------
def nat_summary(p: dict[str, Any] | None) -> dict[str, Any]:
    p = p or {}
    addr = next(iter(p.get("NatGatewayAddresses") or []), {})
    out = {"Name": _name(p), "State": p.get("State"), "ConnectivityType": p.get("ConnectivityType"),
           "PublicIp": addr.get("PublicIp"), "SubnetId": p.get("SubnetId"), "VpcId": p.get("VpcId")}
    return {k: v for k, v in out.items() if v is not None}


def nat_note(s: dict[str, Any]) -> str:
    return _join(s.get("Name"), s.get("State"), s.get("ConnectivityType"), s.get("PublicIp"), s.get("SubnetId"))


def list_nats(ctx, region: str, token: str | None) -> Page:
    items, nxt = _describe_page(ctx, region, "describe_nat_gateways", "NatGateways", token, 1000)
    return _page(NAT_GATEWAYS, ctx, region, items, "NatGatewayId", nxt, remember=True)


def get_nat(ctx, region: str, identifier: str) -> dict[str, Any]:
    return _one(ctx, region, "describe_nat_gateways", "NatGateways", "nat-gateway-id", identifier, "NAT gateway")


def _subnet_link(ctx, node, props) -> str | None:
    return _path(ctx, node.region, "subnets", props["SubnetId"]) if props.get("SubnetId") else None


NAT_GATEWAYS = ResourceDef(
    service="ec2", category="nat-gateways", type_name="AWS::EC2::NatGateway",
    children=[METADATA, LinkDef("vpc", _vpc_link()), LinkDef("subnet", _subnet_link)],
    list_page=list_nats, get=get_nat, summarize=nat_summary, note_of=nat_note, arn_of=_arn("natgateway"),
)


# --- network-acls/ -------------------------------------------------------------------
def acl_summary(p: dict[str, Any] | None) -> dict[str, Any]:
    p = p or {}
    out = {"Name": _name(p), "IsDefault": p.get("IsDefault") or None, "VpcId": p.get("VpcId"),
           "Rules": len(p.get("Entries") or []),
           "Subnets": sum(1 for a in p.get("Associations") or [] if a.get("SubnetId"))}
    return {k: v for k, v in out.items() if v is not None}


def acl_note(s: dict[str, Any]) -> str:
    n, m = s.get("Rules"), s.get("Subnets")
    return _join(s.get("Name"), "default" if s.get("IsDefault") else None,
                 f"{n} {'rule' if n == 1 else 'rules'}" if n is not None else None,
                 f"{m} {'subnet' if m == 1 else 'subnets'}" if m is not None else None, s.get("VpcId"))


def list_acls(ctx, region: str, token: str | None) -> Page:
    items, nxt = _describe_page(ctx, region, "describe_network_acls", "NetworkAcls", token, 1000)
    return _page(NETWORK_ACLS, ctx, region, items, "NetworkAclId", nxt, remember=True)


def get_acl(ctx, region: str, identifier: str) -> dict[str, Any]:
    return _one(ctx, region, "describe_network_acls", "NetworkAcls", "network-acl-id", identifier, "network ACL")


def acl_rules(ctx, node, opts) -> dict[str, Any]:
    """rules.json: the entries in the order EC2 evaluates them (lowest rule
    number first; the * rule, 32767, last), inbound and outbound apart."""
    p = node.props(ctx)
    entries = sorted(p.get("Entries") or [], key=lambda e: (bool(e.get("Egress")), e.get("RuleNumber", 0)))
    return {"NetworkAclId": p.get("NetworkAclId"), "VpcId": p.get("VpcId"), "IsDefault": p.get("IsDefault"),
            "Inbound": [e for e in entries if not e.get("Egress")], "Outbound": [e for e in entries if e.get("Egress")]}


NETWORK_ACLS = ResourceDef(
    service="ec2", category="network-acls", type_name="AWS::EC2::NetworkAcl",
    children=[METADATA, FileDef("rules.json", acl_rules, source="resource"), LinkDef("vpc", _vpc_link()),
              LinksDef("subnets", _id_links("Associations", "subnets", "SubnetId"))],
    list_page=list_acls, get=get_acl, summarize=acl_summary, note_of=acl_note, arn_of=_arn("network-acl"),
)


# --- network-interfaces/ -----------------------------------------------------------
def _owner_text(ctx, region: str, eni: dict[str, Any]) -> str:
    name, path, what = eni_owner(ctx, region, eni)
    return what if name == (eni.get("NetworkInterfaceId") or "") else f"{what} {name}"


def _with_owner(ctx, region: str, eni: dict[str, Any]) -> dict[str, Any]:
    """The describe item with what owns the interface observed under OBSERVED
    (metadata.json leaves it out; the listing and the links use it)."""
    name, path, what = eni_owner(ctx, region, eni)
    out = dict(eni)
    out[OBSERVED] = {"source": "the attachment and description, as DescribeNetworkInterfaces reports them",
                     "Owner": name, "OwnerKind": what, "OwnerPath": path}
    return out


def eni_summary(p: dict[str, Any] | None) -> dict[str, Any]:
    p = p or {}
    obs = p.get(OBSERVED) or {}
    desc = p.get("Description") or ""
    owner = obs.get("Owner")
    if owner == p.get("NetworkInterfaceId"):
        owner = None  # no owner but itself (a loose interface, RDS): its row already says its id
    elif not obs.get("OwnerPath") and obs.get("OwnerKind") in (None, desc, p.get("InterfaceType"), "interface"):
        owner = None
    out = {"Status": p.get("Status"), "InterfaceType": p.get("InterfaceType"),
           "Description": (desc if len(desc) <= 80 else desc[:80] + "…") or None,
           "SubnetId": p.get("SubnetId"), "VpcId": p.get("VpcId"), "Owner": owner, "OwnerKind": obs.get("OwnerKind")}
    return {k: v for k, v in out.items() if v is not None}


def eni_note(s: dict[str, Any]) -> str:
    kind, owner = s.get("OwnerKind"), s.get("Owner")
    what = f"{kind} {owner}" if owner else kind
    return _join(s.get("Status"), what, s.get("SubnetId"))


def list_enis(ctx, region: str, token: str | None) -> Page:
    items, nxt = _describe_page(ctx, region, "describe_network_interfaces", "NetworkInterfaces", token, 1000)
    items = [_with_owner(ctx, region, e) for e in items]
    return _page(NETWORK_INTERFACES, ctx, region, items, "NetworkInterfaceId", nxt, remember=True)


def get_eni(ctx, region: str, identifier: str) -> dict[str, Any]:
    item = _one(ctx, region, "describe_network_interfaces", "NetworkInterfaces", "network-interface-id", identifier,
                "network interface")
    return _with_owner(ctx, region, item)


def eni_attached_to(ctx, node, props) -> str | None:
    return (props.get(OBSERVED) or {}).get("OwnerPath")


NETWORK_INTERFACES = ResourceDef(
    service="ec2", category="network-interfaces", type_name="AWS::EC2::NetworkInterface",
    children=[METADATA, LinkDef("attached-to", eni_attached_to), LinkDef("subnet", _subnet_link),
              LinkDef("vpc", _vpc_link()), LinksDef("security-groups", _id_links("Groups", "security-groups", "GroupId"))],
    list_page=list_enis, get=get_eni, summarize=eni_summary, note_of=eni_note, arn_of=_arn("network-interface"),
)


# --- vpc-endpoints/ ------------------------------------------------------------------
def _short_service(name: str | None) -> str | None:
    """com.amazonaws.us-east-1.s3 -> s3; a partner service name as it is."""
    if not name:
        return None
    parts = name.split(".")
    return ".".join(parts[3:]) if name.startswith("com.amazonaws.") and len(parts) > 3 else name


def vpce_summary(p: dict[str, Any] | None) -> dict[str, Any]:
    p = p or {}
    out = {"Name": _name(p), "Service": _short_service(p.get("ServiceName")), "Type": p.get("VpcEndpointType"),
           "State": p.get("State"), "VpcId": p.get("VpcId")}
    return {k: v for k, v in out.items() if v is not None}


def vpce_note(s: dict[str, Any]) -> str:
    return _join(s.get("Name"), s.get("Service"), s.get("Type"), s.get("State"), s.get("VpcId"))


def list_vpces(ctx, region: str, token: str | None) -> Page:
    items, nxt = _describe_page(ctx, region, "describe_vpc_endpoints", "VpcEndpoints", token, 1000)
    return _page(VPC_ENDPOINTS, ctx, region, items, "VpcEndpointId", nxt, remember=True)


def get_vpce(ctx, region: str, identifier: str) -> dict[str, Any]:
    return _one(ctx, region, "describe_vpc_endpoints", "VpcEndpoints", "vpc-endpoint-id", identifier, "VPC endpoint")


VPC_ENDPOINTS = ResourceDef(
    service="ec2", category="vpc-endpoints", type_name="AWS::EC2::VPCEndpoint",
    children=[METADATA, LinkDef("vpc", _vpc_link()), LinksDef("subnets", _id_links("SubnetIds", "subnets")),
              LinksDef("security-groups", _id_links("Groups", "security-groups", "GroupId")),
              LinksDef("route-tables", _id_links("RouteTableIds", "route-tables"))],
    list_page=list_vpces, get=get_vpce, summarize=vpce_summary, note_of=vpce_note, arn_of=_arn("vpc-endpoint"),
)

SERVICE = ServiceDef("ec2", [INSTANCES, VOLUMES, SECURITY_GROUPS, VPCS, SUBNETS, ROUTE_TABLES, INTERNET_GATEWAYS,
                      NAT_GATEWAYS, NETWORK_ACLS, NETWORK_INTERFACES, VPC_ENDPOINTS, PEERING_CONNECTIONS,
                      *catalog.categories("ec2")],
                     operations=OPERATIONS, metric_tables=[EC2_METRICS, EBS_METRICS])

__all__ = ["SERVICE", "INSTANCES", "VOLUMES", "SECURITY_GROUPS", "VPCS", "SUBNETS", "ROUTE_TABLES",
           "PEERING_CONNECTIONS", "INTERNET_GATEWAYS", "NAT_GATEWAYS", "NETWORK_ACLS", "NETWORK_INTERFACES",
           "VPC_ENDPOINTS", "OBSERVED", "eni_owner"]
