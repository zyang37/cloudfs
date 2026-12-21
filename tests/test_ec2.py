"""EC2 service: instances, volumes, security groups, and the links between them.

Cloud Control lists instances with full properties (Volumes,
SecurityGroupIds, State, Tags) but volumes and security groups with their
identifier only. The Volume model has no state or attachments.
"""

from __future__ import annotations

import copy
import json

import pytest
from fakes import ACCOUNT, cached_view, cc_schema, client_error, make_shell, names, status

PRIMARY = {"AWS::EC2::Instance": "InstanceId", "AWS::EC2::Volume": "VolumeId", "AWS::EC2::SecurityGroup": "Id"}


class World:
    """A tiny mutable EC2 account in us-east-1."""

    def __init__(self):
        self.instances = {
            "i-0aaa": {
                "InstanceId": "i-0aaa", "InstanceType": "t3.nano", "State": {"Code": "80", "Name": "stopped"},
                "AvailabilityZone": "us-east-1f", "SecurityGroupIds": ["sg-0web"],
                "NetworkInterfaces": [{"DeviceIndex": "0", "GroupSet": ["sg-0web"]}],
                "Volumes": [{"VolumeId": "vol-0root", "Device": "/dev/xvda"},
                            {"VolumeId": "vol-0data", "Device": "/dev/sdf"}],
                "Tags": [{"Key": "Name", "Value": "web-1"}, {"Key": "team", "Value": "x"}],
            },
        }
        self.volumes = {
            "vol-0root": {"VolumeId": "vol-0root", "Size": 8, "VolumeType": "gp3", "AvailabilityZone": "us-east-1f"},
            "vol-0data": {"VolumeId": "vol-0data", "Size": 1, "VolumeType": "gp3", "AvailabilityZone": "us-east-1f"},
            "vol-0loose": {"VolumeId": "vol-0loose", "Size": 1, "VolumeType": "gp3", "AvailabilityZone": "us-east-1a",
                           "Tags": [{"Key": "Name", "Value": "loose"}]},
        }
        self.attachments = {"vol-0root": ("i-0aaa", "/dev/xvda"), "vol-0data": ("i-0aaa", "/dev/sdf")}
        self.groups = {
            "sg-0web": {"Id": "sg-0web", "GroupId": "sg-0web", "GroupName": "app-db", "VpcId": "vpc-1",
                        "GroupDescription": "d",
                        "SecurityGroupIngress": [{"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443,
                                                  "CidrIp": "10.0.0.0/8"}],
                        "SecurityGroupEgress": [{"IpProtocol": "-1", "CidrIp": "0.0.0.0/0"}],
                        "Tags": [{"Key": "Role", "Value": "web"}]},
        }
        self.describe_volumes_denied = False

    def detach(self, vol: str) -> None:
        iid, _ = self.attachments.pop(vol)
        inst = self.instances[iid]
        inst["Volumes"] = [v for v in inst["Volumes"] if v["VolumeId"] != vol]

    # --- fake API --------------------------------------------------------
    def setup(self, f):
        f.on("cloudformation", "DescribeType", lambda r, p: cc_schema(PRIMARY[p["TypeName"]]))
        f.on("cloudcontrol", "ListResources", self.list_resources)
        f.on("cloudcontrol", "GetResource", self.get_resource)
        f.on("ec2", "DescribeVolumes", self.describe_volumes)
        f.on("ec2", "DescribeSecurityGroups", self.describe_security_groups)
        f.on("ec2", "DescribeInstances", self.describe_instances)

    def list_resources(self, region, p):
        t = p["TypeName"]
        if region != "us-east-1":
            return {"ResourceDescriptions": []}
        if t == "AWS::EC2::Instance":
            items = [(i, json.dumps(props)) for i, props in self.instances.items()]
        elif t == "AWS::EC2::Volume":
            items = [(v, json.dumps({"VolumeId": v})) for v in self.volumes]
        else:
            items = [(g, json.dumps({"Id": g})) for g in self.groups]
        return {"ResourceDescriptions": [{"Identifier": i, "Properties": s} for i, s in items]}

    def get_resource(self, region, p):
        t, ident = p["TypeName"], p["Identifier"]
        store = {"AWS::EC2::Instance": self.instances, "AWS::EC2::Volume": self.volumes,
                 "AWS::EC2::SecurityGroup": self.groups}[t]
        if region != "us-east-1" or ident not in store:
            if t == "AWS::EC2::Volume":
                raise client_error("ResourceNotFoundException", "not found", "GetResource")
            raise client_error("InvalidRequestException",
                               f'{t} Handler returned status FAILED: Invalid id: "{ident}"', "GetResource")
        return {"ResourceDescription": {"Identifier": ident, "Properties": json.dumps(store[ident])}}

    def _filter_values(self, p, name):
        for flt in p.get("Filters", []):
            if flt["Name"] == name:
                return flt["Values"]
        return None

    def describe_volumes(self, region, p):
        if self.describe_volumes_denied:
            raise client_error("UnauthorizedOperation", "You are not authorized", "DescribeVolumes")
        ids = self._filter_values(p, "volume-id") or list(self.volumes)
        out = []
        for vid in ids:
            v = self.volumes.get(vid)
            if v is None or region != "us-east-1":
                continue
            att = self.attachments.get(vid)
            out.append({**copy.deepcopy(v), "State": "in-use" if att else "available",
                        "Attachments": [{"InstanceId": att[0], "Device": att[1], "State": "attached",
                                         "DeleteOnTermination": True}] if att else []})
        return {"Volumes": out}

    def describe_security_groups(self, region, p):
        ids = self._filter_values(p, "group-id") or list(self.groups)
        out = []
        for gid in ids:
            g = self.groups.get(gid)
            if g is None:
                continue
            perm = lambda rules: [{"IpProtocol": r["IpProtocol"], "IpRanges": [{"CidrIp": r["CidrIp"]}]}
                                  for r in rules]
            out.append({"GroupId": gid, "GroupName": g["GroupName"], "VpcId": g["VpcId"], "Tags": g.get("Tags", []),
                        "IpPermissions": perm(g["SecurityGroupIngress"]),
                        "IpPermissionsEgress": perm(g["SecurityGroupEgress"])})
        return {"SecurityGroups": out}

    def describe_instances(self, region, p):
        out = []
        for iid in p.get("InstanceIds", []):
            inst = self.instances.get(iid)
            if inst is None:
                raise client_error("InvalidInstanceID.NotFound", f"The instance ID '{iid}' does not exist")
            out.append({"InstanceId": iid,
                        "BlockDeviceMappings": [{"DeviceName": v["Device"], "Ebs": {"VolumeId": v["VolumeId"]}}
                                                for v in inst.get("Volumes", [])],
                        "SecurityGroups": [{"GroupId": g} for g in inst.get("SecurityGroupIds", [])],
                        "NetworkInterfaces": []})
        return {"Reservations": [{"Instances": out}]}


@pytest.fixture
def world():
    return World()


def shell(world, start="/us-east-1/ec2", **kw):
    """A session sitting in `start` with nothing scanned yet (startup in the
    region, then a resume: cd into ec2/ would already check its categories).
    The budget covers a VPC read (eleven describes) and ec2/'s twelve types."""
    kw.setdefault("budget", 40)
    sh, f, out = make_shell(world.setup, start="/us-east-1", **kw)
    sh.startup()
    sh.restore(start)
    return sh, f


def ops_since(f, n):
    return [o for _, _, o, _ in f.calls[n:]]


row = status  # what the view says about one entry of the working directory


# --- listings -------------------------------------------------------------
def test_instance_listing_note_from_list_properties(world):
    sh, f = shell(world)
    n = len(f.calls)
    assert sh.run("cd instances").ok
    assert ops_since(f, n) == ["DescribeType", "ListResources"]
    assert "stopped; t3.nano; web-1" in row(sh, "i-0aaa")
    e = cached_view(sh)["entries"][0]
    assert e["arn"] == f"arn:aws:ec2:us-east-1:{ACCOUNT}:instance/i-0aaa"
    assert e["summary"]["Tags"] == {"Name": "web-1"}  # small: Name/Role only


def test_volume_listing_is_enriched_by_one_batched_describe(world):
    sh, f = shell(world)
    n = len(f.calls)
    assert sh.run("cd volumes").ok
    assert ops_since(f, n) == ["DescribeType", "ListResources", "DescribeVolumes"]
    assert "8 GiB gp3; in-use; us-east-1f" in row(sh, "vol-0root")
    assert "1 GiB gp3; available; us-east-1a; loose" in row(sh, "vol-0loose")
    filters = f.calls[-1][3]["Filters"]
    assert filters == [{"Name": "volume-id", "Values": ["vol-0root", "vol-0data", "vol-0loose"]}]


def test_security_group_listing_shows_name_vpc_rules_and_role(world):
    sh, f = shell(world)
    assert sh.run("cd security-groups").ok
    line = row(sh, "sg-0web")
    assert "app-db; vpc-1; 1 in / 1 out rules; used by no interface; Role=web" in line


def test_enrichment_failure_keeps_ids_and_says_so(world):
    world.describe_volumes_denied = True
    sh, f = shell(world)
    res = sh.run("cd volumes")
    assert res.ok
    assert names(sh) == ["vol-0root", "vol-0data", "vol-0loose"]
    assert any("details not loaded" in n for n in cached_view(sh)["notes"])


# --- an instance and its links -----------------------------------------------
def test_instance_jump_one_get_gives_exact_link_counts(world):
    sh, f = shell(world, start="/")
    n = len(f.calls)
    res = sh.run("cd /us-east-1/ec2/instances/i-0aaa")
    assert res.ok, res.error
    assert ops_since(f, n) == ["DescribeType", "GetResource"]  # instances/ itself not listed
    assert "file; cached" in row(sh, "metadata.json")
    assert "2 links" in row(sh, "volumes")
    assert "1 link" in row(sh, "security-groups")
    n = len(f.calls)
    res = sh.run("cd volumes")
    assert ops_since(f, n) == []  # derived from the cached record
    assert {e["name"]: e["target"] for e in cached_view(sh)["entries"]} == {
        "vol-0root": "/us-east-1/ec2/volumes/vol-0root", "vol-0data": "/us-east-1/ec2/volumes/vol-0data"}
    assert row(sh, "vol-0root") == "link; target not scanned"
    res = sh.run("ls ../security-groups")
    assert "sg-0web -> /us-east-1/ec2/security-groups/sg-0web" in res.text


def test_deep_jump_through_a_link_reaches_the_canonical_volume(world):
    sh, f = shell(world, start="/")
    n = len(f.calls)
    res = sh.run("cd /us-east-1/ec2/instances/i-0aaa/volumes/vol-0data")
    assert res.ok, res.error
    # The link is checked against the instance's record; the volume is read once.
    assert ops_since(f, n) == ["DescribeType", "GetResource", "DescribeType", "GetResource", "DescribeVolumes"]
    # Through a link you land on the target, like cd -P.
    assert sh.cwd == "/us-east-1/ec2/volumes/vol-0data"
    assert "1 link" in row(sh, "attachments")
    assert sh.run("pwd").output == {"path": "/us-east-1/ec2/volumes/vol-0data"}
    res = sh.run("readlink /us-east-1/ec2/instances/i-0aaa/volumes/vol-0data")
    assert res.output == "/us-east-1/ec2/volumes/vol-0data"
    assert sh.run("cd ..").ok and sh.cwd == "/us-east-1/ec2/volumes"   # the target's parent
    n = len(f.calls)
    # The same volume through its canonical path: the record is shared, no calls.
    res = sh.run("cat /us-east-1/ec2/volumes/vol-0data/metadata.json")
    assert ops_since(f, n) == []
    assert res.output["Size"] == 1 and "_observed" not in res.output


def test_link_not_attached_is_not_found(world):
    sh, f = shell(world, start="/us-east-1/ec2/instances/i-0aaa")
    res = sh.run("cd volumes/vol-0loose")
    assert not res.ok and "no such link" in res.why


def test_back_link_from_volume_to_instance(world):
    sh, f = shell(world, start="/us-east-1/ec2/volumes/vol-0root")
    res = sh.run("cd attachments")
    assert ("i-0aaa", "/us-east-1/ec2/instances/i-0aaa") in [(e["name"], e.get("target")) for e in cached_view(sh)["entries"]]
    res = sh.run("cd i-0aaa/security-groups/sg-0web")
    assert res.ok, res.error
    # Two links deep, the working directory is the group's own path.
    assert sh.cwd == sh.cwd_node.path == "/us-east-1/ec2/security-groups/sg-0web"


def test_unattached_volume_keeps_an_empty_attachments_collection(world):
    sh, f = shell(world, start="/us-east-1/ec2/volumes")
    res = sh.run("cd vol-0loose")
    assert "empty" in row(sh, "attachments")
    res = sh.run("cd attachments")
    v = cached_view(sh)
    assert res.ok and v["complete"] and v["count"] == 0 and v["entries"] == []


def test_detached_volume_leaves_the_instance_but_not_the_inventory(world):
    sh, f = shell(world, start="/us-east-1/ec2/volumes")
    sh.run("cd /us-east-1/ec2/instances/i-0aaa/volumes")
    assert sh.run("ls").ok and cached_view(sh)["count"] == 2
    world.detach("vol-0data")
    sh.run("cd ..")
    res = sh.run("refresh")
    assert "1 link" in row(sh, "volumes")
    res = sh.run("cd volumes")
    assert names(sh) == ["vol-0root"]
    # The volume itself is untouched: still in the inventory, still navigable.
    res = sh.run("ls /us-east-1/ec2/volumes")
    assert "vol-0data/" in res.text
    res = sh.run("cd /us-east-1/ec2/volumes/vol-0data/attachments")
    assert res.ok and cached_view(sh)["count"] == 0


def test_revisit_makes_no_calls(world):
    sh, f = shell(world, start="/us-east-1/ec2/instances/i-0aaa")
    sh.run("cd volumes")
    sh.run("cd vol-0root")
    n = len(f.calls)
    for line in ("cd /us-east-1/ec2/instances/i-0aaa", "cd volumes", "cd vol-0root", "cd attachments",
                 "cat ../metadata.json"):
        assert sh.run(line).ok
    assert ops_since(f, n) == []


# --- security groups ----------------------------------------------------------
def test_rules_json_comes_from_the_group_record(world):
    sh, f = shell(world, start="/us-east-1/ec2/security-groups/sg-0web")
    assert sh.run("ls").ok
    assert "file; cached" in row(sh, "rules.json")
    n = len(f.calls)
    res = sh.run("cat rules.json")
    assert ops_since(f, n) == []
    assert res.output["GroupName"] == "app-db"
    assert res.output["Ingress"][0]["FromPort"] == 443
    assert res.output["Egress"][0]["IpProtocol"] == "-1"


# --- errors -------------------------------------------------------------------
@pytest.mark.parametrize("path", ["/us-east-1/ec2/instances/i-0missing", "/us-east-1/ec2/volumes/vol-0missing",
                                  "/us-east-1/ec2/security-groups/sg-0missing"])
def test_missing_resources_are_not_found(world, path):
    sh, f = shell(world)
    res = sh.run(f"cd {path}")
    assert not res.ok and ("no such" in res.why)
    assert sh.cwd == "/us-east-1/ec2"


def test_same_ids_in_another_region_are_not_found(world):
    sh, f = shell(world)
    res = sh.run("cd /us-west-2/ec2/instances/i-0aaa")
    assert not res.ok


def test_denied_volume_read_is_denied_not_empty(world):
    sh, f = shell(world, start="/us-east-1/ec2/volumes")
    world.describe_volumes_denied = True
    res = sh.run("cd vol-0root")
    assert res.ok and cached_view(sh)["status"] == "denied"


# --- fallback when the instance model lacks attachments --------------------------
def test_instance_without_attachment_properties_falls_back_to_describe_instances(world):
    inst = world.instances["i-0aaa"]
    del inst["Volumes"], inst["SecurityGroupIds"], inst["NetworkInterfaces"]
    world.instances["i-0aaa"] = inst
    # describe_instances still knows the attachments
    real = world.describe_instances

    def described(region, p):
        out = real(region, p)
        out["Reservations"][0]["Instances"][0]["BlockDeviceMappings"] = [
            {"DeviceName": "/dev/xvda", "Ebs": {"VolumeId": "vol-0root"}}]
        out["Reservations"][0]["Instances"][0]["SecurityGroups"] = [{"GroupId": "sg-0web"}]
        return out

    world.describe_instances = described
    sh, f = shell(world)
    n = len(f.calls)
    assert sh.run("cd instances/i-0aaa").ok
    assert ops_since(f, n) == ["DescribeType", "GetResource", "DescribeInstances"]
    assert "1 link" in row(sh, "volumes")
    assert "1 link" in row(sh, "security-groups")
    meta = sh.run("cat metadata.json").output
    assert "_observed" not in meta


# --- networking: vpcs/, subnets/, route-tables/, peering-connections/ --------------
class NetWorld:
    """Two peered VPCs; prod's custom table has a peering route and a blackhole."""

    def __init__(self):
        def tag(n):
            return [{"Key": "Name", "Value": n}]

        self.vpcs = [
            {"VpcId": "vpc-prod", "CidrBlock": "10.0.0.0/16", "State": "available", "IsDefault": False,
             "CidrBlockAssociationSet": [{"CidrBlock": "10.0.0.0/16", "CidrBlockState": {"State": "associated"}}],
             "Tags": tag("prod-vpc")},
            {"VpcId": "vpc-shared", "CidrBlock": "172.16.0.0/16", "State": "available", "IsDefault": False,
             "Tags": tag("shared-vpc")},
        ]
        self.subnets = [
            {"SubnetId": "subnet-pa", "VpcId": "vpc-prod", "CidrBlock": "10.0.1.0/24",
             "AvailabilityZone": "us-east-1a", "Tags": tag("prod-subnet-a")},
            {"SubnetId": "subnet-pb", "VpcId": "vpc-prod", "CidrBlock": "10.0.2.0/24",
             "AvailabilityZone": "us-east-1b", "Tags": tag("prod-subnet-b")},
        ]
        self.tables = [
            {"RouteTableId": "rtb-pmain", "VpcId": "vpc-prod",
             "Associations": [{"Main": True, "RouteTableAssociationId": "a1"}],
             "Routes": [{"DestinationCidrBlock": "10.0.0.0/16", "GatewayId": "local", "State": "active",
                         "Origin": "CreateRouteTable"}]},
            {"RouteTableId": "rtb-pcustom", "VpcId": "vpc-prod", "Tags": tag("prod-custom-rt"),
             "Associations": [{"Main": False, "SubnetId": "subnet-pa"}],
             "Routes": [{"DestinationCidrBlock": "10.0.0.0/16", "GatewayId": "local", "State": "active"},
                        {"DestinationCidrBlock": "172.16.0.0/16", "VpcPeeringConnectionId": "pcx-1",
                         "State": "active"},
                        {"DestinationCidrBlock": "192.168.0.0/16", "InstanceId": "i-gone", "State": "blackhole"}]},
            {"RouteTableId": "rtb-smain", "VpcId": "vpc-shared", "Associations": [{"Main": True}],
             "Routes": [{"DestinationCidrBlock": "172.16.0.0/16", "GatewayId": "local", "State": "active"}]},
        ]
        self.groups = [{"GroupId": "sg-prod", "GroupName": "prod-app", "VpcId": "vpc-prod",
                        "IpPermissions": [], "IpPermissionsEgress": []}]
        self.peerings = [
            {"VpcPeeringConnectionId": "pcx-1", "Status": {"Code": "active", "Message": "Active"},
             "RequesterVpcInfo": {"VpcId": "vpc-prod", "CidrBlock": "10.0.0.0/16", "OwnerId": ACCOUNT,
                                  "Region": "us-east-1"},
             "AccepterVpcInfo": {"VpcId": "vpc-shared", "CidrBlock": "172.16.0.0/16", "OwnerId": ACCOUNT,
                                 "Region": "us-east-1"},
             "Tags": tag("prod-shared-peering")},
        ]

        self.groups.append({"GroupId": "sg-bastion", "GroupName": "bastion", "VpcId": "vpc-prod",
                            "IpPermissions": [{"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22,
                                               "UserIdGroupPairs": [{"GroupId": "sg-prod"}]}],
                            "IpPermissionsEgress": []})
        # Attached to and inside vpc-prod: a gateway, the default ACL, a NAT
        # gateway, an endpoint, and three interfaces (an instance's, a Lambda
        # function's, an EFS mount target's), all carrying sg-prod.
        self.igws = [{"InternetGatewayId": "igw-1", "Attachments": [{"VpcId": "vpc-prod", "State": "available"}],
                      "Tags": tag("prod-igw")}]
        self.acls = [{"NetworkAclId": "acl-1", "VpcId": "vpc-prod", "IsDefault": True,
                      "Entries": [{"RuleNumber": 100, "Egress": False, "Protocol": "-1", "RuleAction": "allow",
                                   "CidrBlock": "0.0.0.0/0"},
                                  {"RuleNumber": 32767, "Egress": False, "Protocol": "-1", "RuleAction": "deny",
                                   "CidrBlock": "0.0.0.0/0"},
                                  {"RuleNumber": 100, "Egress": True, "Protocol": "-1", "RuleAction": "allow",
                                   "CidrBlock": "0.0.0.0/0"}],
                      "Associations": [{"NetworkAclAssociationId": "aclassoc-1", "SubnetId": "subnet-pa"}],
                      "Tags": []}]
        self.nats = [{"NatGatewayId": "nat-1", "VpcId": "vpc-prod", "SubnetId": "subnet-pa", "State": "available",
                      "ConnectivityType": "public", "NatGatewayAddresses": [{"PublicIp": "54.1.2.3"}], "Tags": []}]
        self.endpoints = [{"VpcEndpointId": "vpce-1", "VpcId": "vpc-prod", "ServiceName": "com.amazonaws.us-east-1.s3",
                           "VpcEndpointType": "Gateway", "State": "available", "RouteTableIds": ["rtb-pmain"],
                           "SubnetIds": [], "Groups": [], "Tags": []}]
        self.enis = [
            {"NetworkInterfaceId": "eni-inst", "SubnetId": "subnet-pa", "VpcId": "vpc-prod", "Status": "in-use",
             "InterfaceType": "interface", "Description": "", "Groups": [{"GroupId": "sg-prod", "GroupName": "prod-app"}],
             "Attachment": {"InstanceId": "i-0aaa", "InstanceOwnerId": ACCOUNT, "Status": "attached"}},
            {"NetworkInterfaceId": "eni-fn", "SubnetId": "subnet-pa", "VpcId": "vpc-prod", "Status": "in-use",
             "InterfaceType": "lambda", "Description": "AWS Lambda VPC ENI-orders-api-0c4c0a1b-2d3e-4f50-9a6b-7c8d9e0f1a2b",
             "Groups": [{"GroupId": "sg-prod", "GroupName": "prod-app"}], "RequesterId": "AROA:awslambda",
             "Attachment": {"InstanceOwnerId": "amazon-aws", "Status": "attached"}},
            {"NetworkInterfaceId": "eni-efs", "SubnetId": "subnet-pb", "VpcId": "vpc-prod", "Status": "in-use",
             "InterfaceType": "efs", "Description": "EFS mount target for fs-0abc (fsmt-1)",
             "Groups": [{"GroupId": "sg-prod", "GroupName": "prod-app"}],
             "Attachment": {"InstanceOwnerId": "amazon-aws", "Status": "attached"}},
        ]

    def setup(self, f):
        f.on("cloudformation", "DescribeType", lambda r, p: cc_schema("Id"))
        f.on("cloudcontrol", "ListResources", lambda r, p: {"ResourceDescriptions": [
            {"Identifier": g["GroupId"], "Properties": json.dumps({"Id": g["GroupId"]})} for g in self.groups]
            if p["TypeName"] == "AWS::EC2::SecurityGroup" and r == "us-east-1" else []})

        def get(r, p):
            g = next((g for g in self.groups if g["GroupId"] == p["Identifier"]), None)
            if p["TypeName"] != "AWS::EC2::SecurityGroup" or g is None:
                raise client_error("ResourceNotFoundException", "not found", "GetResource")
            return {"ResourceDescription": {"Identifier": g["GroupId"], "Properties": json.dumps(
                {"Id": g["GroupId"], "GroupId": g["GroupId"], "GroupName": g["GroupName"], "VpcId": g["VpcId"]})}}

        f.on("cloudcontrol", "GetResource", get)
        f.on("ec2", "DescribeVpcs", lambda r, p: {"Vpcs": self._match(self.vpcs, p, {"vpc-id": "VpcId"})})
        f.on("ec2", "DescribeSubnets", lambda r, p: {"Subnets": self._match(
            self.subnets, p, {"subnet-id": "SubnetId", "vpc-id": "VpcId"})})
        f.on("ec2", "DescribeRouteTables", lambda r, p: {"RouteTables": self._match(
            self.tables, p, {"route-table-id": "RouteTableId", "vpc-id": "VpcId"})})
        f.on("ec2", "DescribeSecurityGroups", lambda r, p: {"SecurityGroups": self._match(
            self.groups, p, {"vpc-id": "VpcId", "group-id": "GroupId",
                             "ip-permission.group-id": lambda g: [x["GroupId"] for perm in g["IpPermissions"]
                                                                  for x in perm.get("UserIdGroupPairs", [])],
                             "egress.ip-permission.group-id": lambda g: [x["GroupId"] for perm in g["IpPermissionsEgress"]
                                                                         for x in perm.get("UserIdGroupPairs", [])]})})
        f.on("ec2", "DescribeVpcPeeringConnections", self.describe_peerings)
        f.on("ec2", "DescribeInternetGateways", lambda r, p: {"InternetGateways": self._match(
            self.igws, p, {"internet-gateway-id": "InternetGatewayId",
                           "attachment.vpc-id": lambda g: [a["VpcId"] for a in g["Attachments"]]})})
        f.on("ec2", "DescribeNetworkAcls", lambda r, p: {"NetworkAcls": self._match(
            self.acls, p, {"network-acl-id": "NetworkAclId", "vpc-id": "VpcId",
                           "association.subnet-id": lambda a: [x["SubnetId"] for x in a["Associations"]]})})
        f.on("ec2", "DescribeNatGateways", lambda r, p: {"NatGateways": self._match(
            self.nats, {"Filters": p.get("Filter", [])}, {"nat-gateway-id": "NatGatewayId", "vpc-id": "VpcId"})})
        f.on("ec2", "DescribeVpcEndpoints", lambda r, p: {"VpcEndpoints": self._match(
            self.endpoints, p, {"vpc-endpoint-id": "VpcEndpointId", "vpc-id": "VpcId"})})
        f.on("ec2", "DescribeInstances", lambda r, p: {"Reservations": [{"Instances": self._match(
            [{"InstanceId": "i-0aaa", "VpcId": "vpc-prod", "State": {"Name": "stopped"}}], p, {"vpc-id": "VpcId"})}]})
        f.on("ec2", "DescribeNetworkInterfaces", lambda r, p: {"NetworkInterfaces": self._match(
            self.enis, p, {"network-interface-id": "NetworkInterfaceId", "vpc-id": "VpcId", "subnet-id": "SubnetId",
                           "group-id": lambda e: [g["GroupId"] for g in e["Groups"]]})})

    @staticmethod
    def _match(items, p, keys):
        """Filter by item key, or by a function giving an item's values."""
        out = items
        for flt in p.get("Filters", []):
            k = keys[flt["Name"]]
            get = k if callable(k) else (lambda i, k=k: [i.get(k)])
            out = [i for i in out if set(get(i)) & set(flt["Values"])]
        return copy.deepcopy(out)

    def describe_peerings(self, r, p):
        out = self.peerings
        for flt in p.get("Filters", []):
            if flt["Name"] == "vpc-peering-connection-id":
                out = [x for x in out if x["VpcPeeringConnectionId"] in flt["Values"]]
            else:
                side = "RequesterVpcInfo" if flt["Name"].startswith("requester") else "AccepterVpcInfo"
                out = [x for x in out if x[side]["VpcId"] in flt["Values"]]
        return {"VpcPeeringConnections": copy.deepcopy(out)}


@pytest.fixture
def net():
    return NetWorld()


def test_network_categories_listed_and_empty_compute_left_out(net):
    sh, f = shell(net)  # this world has networking only: no instances, volumes or groups
    assert sh.run("ls").text.splitlines() == ["security-groups/", "vpcs/", "subnets/", "route-tables/", "internet-gateways/",
                                              "nat-gateways/", "network-acls/", "network-interfaces/", "vpc-endpoints/",
                                              "peering-connections/"]


def test_vpc_listing_notes_name_and_cidr(net):
    sh, f = shell(net)
    n = len(f.calls)
    text = sh.run("ls -l vpcs").text
    assert ops_since(f, n) == ["DescribeVpcs"]
    rows = {line.split()[-1]: " ".join(line.split()[:-1]) for line in text.splitlines()[1:]}
    assert rows == {"vpc-prod/": "prod-vpc; 10.0.0.0/16", "vpc-shared/": "shared-vpc; 172.16.0.0/16"}


def test_vpc_links_subnets_tables_groups_peerings(net):
    sh, f = shell(net)
    res = sh.run("cd vpcs/vpc-prod")
    assert res.ok, res.error
    names = {e["name"]: e for e in cached_view(sh)["entries"]}
    assert names["subnets"]["count"] == 2 and names["route-tables"]["count"] == 2
    assert names["security-groups"]["count"] == 2 and names["peering-connections"]["count"] == 1
    assert sh.run("ls subnets").text == ("subnet-pa -> /us-east-1/ec2/subnets/subnet-pa\n"
                                         "subnet-pb -> /us-east-1/ec2/subnets/subnet-pb")
    # Following a link lands on its target; cd - goes back; readlink prints the target.
    assert sh.run("cd peering-connections/pcx-1").ok
    assert sh.run("pwd").text == "/us-east-1/ec2/peering-connections/pcx-1"
    assert sh.run("pwd -P").text == "/us-east-1/ec2/peering-connections/pcx-1"
    assert sh.run("readlink accepter").text == "/us-east-1/ec2/vpcs/vpc-shared"
    assert sh.run("cd -").ok and sh.cwd == "/us-east-1/ec2/vpcs/vpc-prod"
    assert sh.run("cd peering-connections/pcx-1").ok and sh.run("cd ..").ok
    assert sh.cwd == "/us-east-1/ec2/peering-connections"


def test_subnet_route_table_explicit_or_main(net):
    sh, f = shell(net)
    text = sh.run("ls -l subnets").text
    assert "prod-subnet-a; 10.0.1.0/24; us-east-1a; rtb-pcustom (explicit)  subnet-pa/" in text
    assert "prod-subnet-b; 10.0.2.0/24; us-east-1b; rtb-pmain (main)" in text
    assert sh.run("readlink subnets/subnet-pb/route-table").text == "/us-east-1/ec2/route-tables/rtb-pmain"
    assert sh.run("readlink subnets/subnet-pa/vpc").text == "/us-east-1/ec2/vpcs/vpc-prod"


def test_routes_json_shows_peering_target_and_blackhole(net):
    sh, f = shell(net)
    text = sh.run("ls -l route-tables").text
    assert "prod-custom-rt; 3 routes; 1 blackhole; vpc-prod  rtb-pcustom/" in text
    assert "main; 1 route; vpc-prod" in text
    doc = sh.run("cat route-tables/rtb-pcustom/routes.json").output
    peer = [r for r in doc["Routes"] if r["Destination"] == "172.16.0.0/16"][0]
    assert peer["Target"] == "pcx-1" and peer["TargetType"] == "VpcPeeringConnection"
    assert peer["TargetPath"] == "/us-east-1/ec2/peering-connections/pcx-1"
    hole = [r for r in doc["Routes"] if r["State"] == "blackhole"][0]
    assert hole["Target"] == "i-gone"
    assert sh.run("ls route-tables/rtb-pcustom/subnets").text == "subnet-pa -> /us-east-1/ec2/subnets/subnet-pa"


def test_peering_listing_note(net):
    sh, f = shell(net)
    text = sh.run("ls -l peering-connections").text
    assert "active; 10.0.0.0/16 -> 172.16.0.0/16; prod-shared-peering  pcx-1/" in text


def test_network_revisit_is_free(net):
    sh, f = shell(net)
    for line in ("cd vpcs/vpc-prod", "cat /us-east-1/ec2/route-tables/rtb-pcustom/routes.json",
                 "ls -l /us-east-1/ec2/subnets"):
        assert sh.run(line).ok, line
    n = len(f.calls)
    for line in ("cd /us-east-1/ec2/vpcs/vpc-prod", "ls subnets",
                 "cat /us-east-1/ec2/route-tables/rtb-pcustom/routes.json", "ls -l /us-east-1/ec2/subnets",
                 "cat metadata.json"):
        assert sh.run(line).ok, line
    assert len(f.calls) == n


def test_missing_network_ids_are_not_found(net):
    sh, f = shell(net)
    for path in ("vpcs/vpc-nope", "subnets/subnet-nope", "route-tables/rtb-nope", "peering-connections/pcx-nope"):
        res = sh.run(f"cd {path}")
        assert not res.ok and res.error.endswith("No such file or directory"), (path, res.error)
        assert "no such" in res.why


# --- what Cloud Control's models leave out: attachments, owners, rules ---------
def test_network_interfaces_list_with_their_owner_and_are_remembered(net):
    """One DescribeNetworkInterfaces lists the region's interfaces with what
    owns each (an instance, a Lambda function, an EFS mount target) and
    leaves every interface's record behind, so cat and grep on them cost
    nothing."""
    sh, f = shell(net)
    n = len(f.calls)
    text = sh.run("ls -l network-interfaces").text
    assert ops_since(f, n) == ["DescribeNetworkInterfaces"]
    rows = {line.split()[-1]: " ".join(line.split()[:-1]) for line in text.splitlines()[1:]}
    assert rows == {"eni-inst/": "in-use; instance i-0aaa; subnet-pa",
                    "eni-fn/": "in-use; Lambda function orders-api; subnet-pa",
                    "eni-efs/": "in-use; EFS mount target fs-0abc; subnet-pb"}
    n = len(f.calls)
    doc = sh.run("cat network-interfaces/eni-fn/metadata.json").output
    assert doc["Description"].startswith("AWS Lambda VPC ENI-") and "_observed" not in doc
    assert sh.run("readlink network-interfaces/eni-fn/attached-to").text == "/us-east-1/lambda/functions/orders-api"
    assert sh.run("readlink network-interfaces/eni-inst/attached-to").text == "/us-east-1/ec2/instances/i-0aaa"
    assert sh.run("readlink network-interfaces/eni-efs/subnet").text == "/us-east-1/ec2/subnets/subnet-pb"
    assert sh.run("ls network-interfaces/eni-efs/security-groups").text == "sg-prod -> /us-east-1/ec2/security-groups/sg-prod"
    res = sh.run("grep -rl orders-api network-interfaces")
    assert res.ok and res.text == "network-interfaces/eni-fn/metadata.json"
    assert ops_since(f, n) == []  # every read answered from the records the listing left


def test_an_interface_owned_by_nothing_else_is_not_named_twice(net):
    """An unattached interface has no separate owner to name."""
    from cloudfs.services import ec2

    sh, _ = shell(net)
    loose = {"NetworkInterfaceId": "eni-loose", "SubnetId": "subnet-pa", "VpcId": "vpc-prod", "Status": "available",
             "InterfaceType": "interface", "Description": "", "Groups": []}
    rds = {"NetworkInterfaceId": "eni-rds", "SubnetId": "subnet-pb", "VpcId": "vpc-prod", "Status": "in-use",
           "InterfaceType": "interface", "Description": "RDSNetworkInterface", "Groups": [],
           "Attachment": {"InstanceOwnerId": "amazon-rds", "Status": "attached"}}
    notes = [ec2.eni_note(ec2.eni_summary(ec2._with_owner(sh.ctx, "us-east-1", e))) for e in (loose, rds)]
    assert notes == ["available; interface, not attached; subnet-pa", "in-use; RDS; subnet-pb"]


def test_security_groups_say_how_many_interfaces_carry_them_and_what_does(net):
    """`ls -l` counts the interfaces carrying each group (one request for the
    page); `used-by/` names what owns them and the groups whose rules refer
    to it, when it is listed, and only then (not on `ls` of the group, not in
    a walk)."""
    sh, f = shell(net)
    text = sh.run("ls -l security-groups").text
    assert "prod-app; vpc-prod; 0 in / 0 out rules; used by 3 interfaces  sg-prod/" in text
    w = len("prod-app; vpc-prod; 0 in / 0 out rules; used by 3 interfaces")  # the names line up
    assert f"{'bastion; vpc-prod; 1 in / 0 out rules; used by no interface'.ljust(w)}  sg-bastion/" in text
    n = len(f.calls)
    assert sh.run("cd security-groups/sg-prod").ok
    assert "not looked up yet  used-by/" in sh.run("ls -l").text
    assert ops_since(f, n) == ["GetResource"]  # nothing looked up on the group's behalf (the schema is cached)
    res = sh.run("ls -l used-by")
    assert res.ok, res.error
    w = len("security group; bastion; refers to it in ingress rules")  # the column fits its longest detail
    assert res.text.splitlines() == [
        "total 4",
        f"{'EFS mount target'.ljust(w)}  fs-0abc -> /us-east-1/efs/file-systems/fs-0abc",
        f"{'Lambda function'.ljust(w)}  orders-api -> /us-east-1/lambda/functions/orders-api",
        f"{'instance'.ljust(w)}  i-0aaa -> /us-east-1/ec2/instances/i-0aaa",
        "security group; bastion; refers to it in ingress rules  sg-bastion -> /us-east-1/ec2/security-groups/sg-bastion",
        "(3 interfaces carry the group; 1 other group refers to it in rules. Interfaces are named by what owns them; "
        "anything in a VPC has one, so this is what a change would reach)"]
    assert ops_since(f, n)[1:] == ["DescribeNetworkInterfaces", "DescribeSecurityGroups", "DescribeSecurityGroups"]
    assert "4 items  used-by/" in sh.run("ls -l").text
    n = len(f.calls)
    assert sh.run("readlink used-by/i-0aaa").text == "/us-east-1/ec2/instances/i-0aaa"
    res = sh.run("find /us-east-1/ec2/security-groups -name used-by")
    assert res.ok and res.text is None  # a lookup of its own: walks do not make it
    assert "DescribeNetworkInterfaces" not in ops_since(f, n)


def test_subnet_has_its_acl_and_what_is_in_it(net):
    sh, f = shell(net)
    assert sh.run("readlink subnets/subnet-pa/network-acl").text == "/us-east-1/ec2/network-acls/acl-1"
    assert "network-acl" not in (sh.run("ls subnets/subnet-pb").text or "")  # no ACL associated in this world
    res = sh.run("ls -l subnets/subnet-pa/used-by")
    assert res.ok and [line.split()[-3] for line in res.text.splitlines()[1:3]] == ["orders-api", "i-0aaa"]
    assert res.text.splitlines()[-1] == "(the network interfaces in the subnet, named by what owns them)"


def test_gateways_acls_and_endpoints_are_listed_natively_with_links(net):
    sh, f = shell(net)
    assert sh.run("ls -l internet-gateways").text.splitlines() == ["total 1", "prod-igw; attached to vpc-prod  igw-1/"]
    assert sh.run("readlink internet-gateways/igw-1/vpc").text == "/us-east-1/ec2/vpcs/vpc-prod"
    assert sh.run("ls -l nat-gateways").text.splitlines() == ["total 1", "available; public; 54.1.2.3; subnet-pa  nat-1/"]
    assert sh.run("readlink nat-gateways/nat-1/subnet").text == "/us-east-1/ec2/subnets/subnet-pa"
    assert sh.run("ls -l network-acls").text.splitlines() == ["total 1", "default; 3 rules; 1 subnet; vpc-prod  acl-1/"]
    rules = sh.run("cat network-acls/acl-1/rules.json").output
    assert [r["RuleNumber"] for r in rules["Inbound"]] == [100, 32767] and len(rules["Outbound"]) == 1
    assert sh.run("ls network-acls/acl-1/subnets").text == "subnet-pa -> /us-east-1/ec2/subnets/subnet-pa"
    assert sh.run("ls -l vpc-endpoints").text.splitlines() == ["total 1", "s3; Gateway; available; vpc-prod  vpce-1/"]
    assert sh.run("ls vpc-endpoints/vpce-1/route-tables").text == "rtb-pmain -> /us-east-1/ec2/route-tables/rtb-pmain"
    n = len(f.calls)
    for path in ("internet-gateways/igw-1", "nat-gateways/nat-1", "network-acls/acl-1", "vpc-endpoints/vpce-1"):
        assert sh.run(f"cat {path}/metadata.json").ok
    assert ops_since(f, n) == []  # remembered from the listings


def test_a_vpc_shows_everything_attached_to_or_inside_it(net):
    sh, f = shell(net)
    n = len(f.calls)
    assert sh.run("cd vpcs/vpc-prod").ok
    counts = {e["name"]: e.get("count") for e in cached_view(sh)["entries"] if e["kind"] == "dir"}
    assert counts == {"subnets": 2, "route-tables": 2, "security-groups": 2, "peering-connections": 1,
                      "internet-gateways": 1, "nat-gateways": 1, "network-acls": 1, "vpc-endpoints": 1,
                      "network-interfaces": 3, "instances": 1}
    assert sh.run("ls -l instances").text.splitlines()[1] == "stopped  i-0aaa -> /us-east-1/ec2/instances/i-0aaa"
    w = len("Lambda function orders-api")
    assert sh.run("ls -l network-interfaces").text.splitlines()[1:] == [
        f"{'EFS mount target fs-0abc'.ljust(w)}  eni-efs -> /us-east-1/ec2/network-interfaces/eni-efs",
        f"{'Lambda function orders-api'.ljust(w)}  eni-fn -> /us-east-1/ec2/network-interfaces/eni-fn",
        f"{'instance i-0aaa'.ljust(w)}  eni-inst -> /us-east-1/ec2/network-interfaces/eni-inst"]
    assert "default  acl-1 -> /us-east-1/ec2/network-acls/acl-1" in sh.run("ls -l network-acls").text
    assert "s3  vpce-1 -> " in sh.run("ls -l vpc-endpoints").text
    n = len(f.calls)
    assert sh.run("cat /us-east-1/ec2/internet-gateways/igw-1/metadata.json").ok
    assert ops_since(f, n) == []  # the VPC read remembered what it found


def test_route_targets_have_paths_where_cloudfs_has_a_directory(net):
    net.tables[0]["Routes"].append({"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "igw-1", "State": "active"})
    sh, f = shell(net)
    doc = sh.run("cat route-tables/rtb-pmain/routes.json").output
    out = [r for r in doc["Routes"] if r["Destination"] == "0.0.0.0/0"][0]
    assert out["TargetPath"] == "/us-east-1/ec2/internet-gateways/igw-1" and out["TargetType"] == "Gateway"
    local = [r for r in doc["Routes"] if r["Target"] == "local"][0]
    assert "TargetPath" not in local


def test_an_instance_links_to_its_subnet_vpc_profile_and_interfaces(world):
    inst = world.instances["i-0aaa"]
    inst.update({"SubnetId": "subnet-pa", "VpcId": "vpc-prod",
                 "IamInstanceProfile": f"arn:aws:iam::{ACCOUNT}:instance-profile/web-profile"})
    inst["NetworkInterfaces"][0]["NetworkInterfaceId"] = "eni-inst"
    sh, f = shell(world, start="/us-east-1/ec2/instances/i-0aaa")
    assert sh.run("readlink subnet").text == "/us-east-1/ec2/subnets/subnet-pa"
    assert sh.run("readlink vpc").text == "/us-east-1/ec2/vpcs/vpc-prod"
    assert sh.run("readlink instance-profile").text == "/global/iam/instance-profiles/web-profile"
    assert sh.run("ls network-interfaces").text == "eni-inst -> /us-east-1/ec2/network-interfaces/eni-inst"
    del inst["IamInstanceProfile"]
    sh, f = shell(world, start="/us-east-1/ec2/instances/i-0aaa")
    assert "instance-profile" not in sh.run("ls").text  # none: no link, like a dead-letter queue that is not set


def test_following_links_in_a_loop_keeps_the_path_short(world):
    """instance -> volume -> attachments -> the same instance: the working
    directory is the real path each time, never .../volumes/x/attachments/y/..."""
    sh, f = shell(world, start="/us-east-1/ec2/instances/i-0aaa")
    for _ in range(3):
        assert sh.run("cd volumes/vol-0data").ok and sh.cwd == "/us-east-1/ec2/volumes/vol-0data"
        assert sh.run("cd attachments/i-0aaa").ok and sh.cwd == "/us-east-1/ec2/instances/i-0aaa"
    assert sh.run("cd /us-east-1/ec2/instances/i-0aaa/volumes/vol-0data/attachments/i-0aaa").ok
    assert sh.cwd == "/us-east-1/ec2/instances/i-0aaa"


def test_ls_l_lines_up_names_after_the_longest_detail_and_lets_only_an_overlong_one_overflow():
    """The details column is as wide as the longest detail up to render.DETAIL_WIDTH, so
    `100 GiB gp2; available; us-east-1b` no longer pushes its name out of line; a detail
    longer than that pushes only its own name."""
    from cloudfs import render

    world = World()
    world.volumes["vol-0big"] = {"VolumeId": "vol-0big", "Size": 100, "VolumeType": "gp2",
                                 "AvailabilityZone": "us-east-1a"}
    world.volumes["vol-0tag"] = {"VolumeId": "vol-0tag", "Size": 1, "VolumeType": "gp3", "AvailabilityZone": "us-east-1a",
                                 "Tags": [{"Key": "Name", "Value": "x" * render.DETAIL_WIDTH}]}
    sh, _ = shell(world)
    rows = dict(reversed(line.rsplit("  ", 1)) for line in sh.run("ls -l volumes").text.splitlines()[1:])
    fitting = [d for d in rows.values() if len(d.rstrip()) <= render.DETAIL_WIDTH]
    assert len({len(d) for d in fitting}) == 1                  # every name that fits starts in one column
    assert len(fitting[0]) == max(len(d.rstrip()) for d in fitting)  # no wider than the longest detail
    assert len(rows["vol-0tag/"]) > render.DETAIL_WIDTH          # the overlong one runs past, unpadded
