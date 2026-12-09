"""iam/ (under /global/): roles and instance profiles with what uses them.

/global/iam/
    roles/<name>/
        metadata.json        Cloud Control's model (policies attached and inline, the
                             trust policy, tags), plus RoleLastUsed from GetRole:
                             {} when the role was never used, which Cloud Control
                             does not report
        managed-policies/    links to the attached managed policies (iam/policies/)
        used-by/             what runs as the role, looked up when listed: the
                             instance profiles that hold it (ListInstanceProfilesForRole)
                             and the Lambda functions whose execution role it is, in
                             every region that has functions (Cloud Control's listing
                             carries each function's Role). What it did not search
                             (ECS task definitions, EventBridge targets, Step Functions,
                             CodeBuild) the listing's note names, with the grep for it.
    instance-profiles/<name>/
        metadata.json        Cloud Control's model (Roles, Path, Arn)
        roles/               links to its roles
        used-by/             the instances launched with it, in every region that
                             has instances (DescribeInstances by iam-instance-profile.arn)
    groups/ policies/ users/ Cloud Control (catalog.py)

Each enabled region is searched up to LAMBDA_PAGES pages for functions.
"""

from __future__ import annotations

from typing import Any

from ..guard import GuardError
from ..model import NodeError
from ..native import Lister
from ..nodes import LinksDef, ServiceDef, metadata_file
from . import catalog, readers
from .jsonable import jsonable

OPERATIONS = frozenset({("iam", "GetRole"), ("iam", "ListInstanceProfilesForRole"), ("ec2", "DescribeInstances")})
LAMBDA_TYPE = "AWS::Lambda::Function"
LAMBDA_PAGES = 10  # Cloud Control pages of functions searched per region for a role's used-by
NOT_SEARCHED = ("ECS task definitions", "EventBridge rule targets", "Step Functions state machines",
                "CodeBuild projects")


def _role_arn(ctx, props: dict[str, Any], name: str) -> str:
    return props.get("Arn") or f"arn:aws:iam::{ctx.account()}:role/{props.get('RoleName') or name}"


# --- roles/ --------------------------------------------------------------------------
def get_role(ctx, region: str, identifier: str) -> dict[str, Any]:
    props = ctx.reads.get(region, "AWS::IAM::Role", identifier)  # a catalog type: its committed schema has the read handler
    try:
        role = ctx.call("iam", region, "get_role", RoleName=identifier).get("Role") or {}
        props["RoleLastUsed"] = jsonable(role.get("RoleLastUsed") or {})  # {}: never used
    except GuardError:
        raise
    except NodeError as exc:  # denied, say: the rest of the model stands, and the gap is named
        props["RoleLastUsed"] = {"unavailable": str(exc)}
    return props


def role_record_note(props: dict[str, Any]) -> str | None:
    last = props.get("RoleLastUsed")
    if last == {}:
        return "never used"
    if isinstance(last, dict) and last.get("LastUsedDate"):
        when = str(last["LastUsedDate"])[:10]
        return f"last used {when}" + (f" in {last['Region']}" if last.get("Region") else "")
    return None


def role_policies(ctx, node, props) -> list[tuple]:
    out = []
    for arn in sorted(set(props.get("ManagedPolicyArns") or [])):
        out.append((arn.rsplit("/", 1)[-1], ctx.resource_path(node.region, "iam", "policies", arn), {"Arn": arn},
                    "AWS managed" if ":iam::aws:" in arn else "customer managed"))
    return out


def role_used_by(ctx, node, props):
    name = props.get("RoleName") or node.display_name
    arn = _role_arn(ctx, props, name)
    rows: list[tuple] = []
    marker = None
    while True:
        kw: dict[str, Any] = {"RoleName": name}
        if marker:
            kw["Marker"] = marker
        resp = ctx.call("iam", node.region, "list_instance_profiles_for_role", **kw)
        for p in resp.get("InstanceProfiles") or []:
            pname = p.get("InstanceProfileName")
            if pname:
                rows.append((pname, ctx.resource_path(node.region, "iam", "instance-profiles", pname), {},
                             "instance profile"))
        marker = resp.get("Marker") if resp.get("IsTruncated") else None
        if not marker:
            break
    regions = ctx.regions()
    partly: list[str] = []
    failed: list[str] = []
    for region in regions:
        token = None
        try:
            for _ in range(LAMBDA_PAGES):
                # Cloud Control itself, not ctx.reads: this reads each function's Role, which only
                # Cloud Control's listing is known to carry.
                items, token = ctx.cc.list_page(region, LAMBDA_TYPE, token)
                for ident, fprops in items:
                    if (fprops or {}).get("Role") == arn:
                        rows.append((ident, ctx.resource_path(region, "lambda", "functions", ident), {"Region": region},
                                     f"Lambda function in {region}"))
                if not token:
                    break
            else:
                if token:
                    partly.append(region)
        except GuardError:
            raise
        except NodeError as exc:
            failed.append(f"{region} ({exc})")
    searched = f"instance profiles, and Lambda functions in all {len(regions)} regions"
    if partly:
        searched += f"; {', '.join(partly)}: only the first {LAMBDA_PAGES * 100} functions"
    if failed:
        searched += f"; could not search {', '.join(failed)}"
    note = f"searched: {searched}. Not searched: {', '.join(NOT_SEARCHED)} (grep -r the role ARN there)"
    return rows, note


ROLES = catalog.resource(
    "iam", "roles", "AWS::IAM::Role",
    native_list=Lister("iam", "ListRoles", "Roles", "RoleName", confirmed=True),
    native_read=readers.iam_role,
    children=[metadata_file(), LinksDef("managed-policies", role_policies),
              LinksDef("used-by", role_used_by, lazy=True)],
    get=get_role, record_note=role_record_note,
)


# --- instance-profiles/ --------------------------------------------------------------------
def profile_roles(ctx, node, props) -> list[tuple]:
    names = sorted({r if isinstance(r, str) else (r.get("RoleName") or "") for r in props.get("Roles") or []})
    return [(n, ctx.resource_path(node.region, "iam", "roles", n), {}) for n in names if n]


def profile_used_by(ctx, node, props):
    arn = props.get("Arn") or f"arn:aws:iam::{ctx.account()}:instance-profile/{props.get('InstanceProfileName') or node.display_name}"
    rows: list[tuple] = []
    regions = ctx.regions()
    failed: list[str] = []
    for region in regions:
        token = None
        try:
            while True:
                kw: dict[str, Any] = {"Filters": [{"Name": "iam-instance-profile.arn", "Values": [arn]}], "MaxResults": 1000}
                if token:
                    kw["NextToken"] = token
                resp = ctx.call("ec2", region, "describe_instances", **kw)
                for r in resp.get("Reservations") or []:
                    for inst in r.get("Instances") or []:
                        iid = inst.get("InstanceId")
                        state = (inst.get("State") or {}).get("Name")
                        if iid:
                            rows.append((iid, ctx.resource_path(region, "ec2", "instances", iid), {"Region": region, "State": state},
                                         f"instance in {region}" + (f"; {state}" if state else "")))
                token = resp.get("NextToken")
                if not token:
                    break
        except GuardError:
            raise
        except NodeError as exc:
            failed.append(f"{region} ({exc})")
    note = f"searched: instances in all {len(regions)} regions"
    if failed:
        note += f"; could not search {', '.join(failed)}"
    return rows, note


INSTANCE_PROFILES = catalog.resource(
    "iam", "instance-profiles", "AWS::IAM::InstanceProfile",
    native_list=Lister("iam", "ListInstanceProfiles", "InstanceProfiles", "InstanceProfileName", confirmed=True),
    native_read=readers.instance_profile,
    children=[metadata_file(), LinksDef("roles", profile_roles), LinksDef("used-by", profile_used_by, lazy=True)],
)

SERVICE = ServiceDef("iam", [ROLES, INSTANCE_PROFILES, *catalog.categories("iam")], operations=OPERATIONS)

__all__ = ["SERVICE", "ROLES", "INSTANCE_PROFILES", "LAMBDA_PAGES"]
