"""rbin/: the Recycle Bin, its retention rules and what it holds (native APIs).

/<region>/rbin/
    rules/<id>/metadata.json         GetRule (rbin)
    images/<ami-id>/metadata.json    ListImagesInRecycleBin (ec2)
    snapshots/<snap-id>/metadata.json  ListSnapshotsInRecycleBin (ec2)
    volumes/<vol-id>/metadata.json   ListVolumesInRecycleBin (ec2)

A retention rule catches the AMIs, EBS snapshots or EBS volumes it covers as
they are deregistered or deleted: they leave ec2's listings but stay in the
bin, intact, restorable by anyone with access and (volumes, snapshots) still
billed, until the retention period runs out. So "deleted" is true only if
the item is not in images/, snapshots/ or volumes/ here either; the rule that
catches it is in rules/ (delete it first, then restore and delete, or the
item is caught again).

Cloud Control lists AWS::Rbin::Rule only for one resource type at a time
(its list handler requires ResourceType), and the items in the bin are not
Cloud Control resources at all, so all four are listed natively: rules/ is
one ListRules per resource type (three requests).
"""

from __future__ import annotations

from typing import Any

from ..model import NotFound, Page
from ..nodes import ResourceDef, ServiceDef, metadata_file
from .jsonable import jsonable

OPERATIONS = frozenset({
    ("rbin", "ListRules"), ("rbin", "GetRule"),
    ("ec2", "ListImagesInRecycleBin"), ("ec2", "ListSnapshotsInRecycleBin"), ("ec2", "ListVolumesInRecycleBin"),
})
RESOURCE_TYPES = ("EBS_VOLUME", "EBS_SNAPSHOT", "EC2_IMAGE")  # rbin.ListRules.ResourceType
NOTE_MAX = 60


def _until(summary: dict[str, Any]) -> str | None:
    """When the item leaves the bin for good, to the minute."""
    t = summary.get("RecycleBinExitTime")
    return f"until {t[:16].replace('T', ' ')}" if isinstance(t, str) and len(t) >= 16 else None


def _join(*parts: Any) -> str | None:
    return "; ".join(str(p) for p in parts if p not in (None, "")) or None


def _short(text: str | None) -> str | None:
    if text and len(text) > NOTE_MAX:
        return text[:NOTE_MAX - 3].rstrip() + "..."
    return text


# --------------------------------------------------------------------------
# rules/
# --------------------------------------------------------------------------
def list_rules(ctx, region: str, token: str | None) -> Page:
    entries = []
    for rtype in RESOURCE_TYPES:
        next_token = None
        while True:
            kwargs: dict[str, Any] = {"ResourceType": rtype, "MaxResults": 1000}
            if next_token:
                kwargs["NextToken"] = next_token
            resp = ctx.call("rbin", region, "list_rules", **kwargs)
            for rule in resp.get("Rules", []):
                if rule.get("Identifier"):
                    entries.append(RULES.entry_for(ctx, region, rule["Identifier"],
                                                   jsonable({**rule, "ResourceType": rtype})))
            next_token = resp.get("NextToken")
            if not next_token:
                break
    return Page(entries)


def get_rule(ctx, region: str, identifier: str) -> dict[str, Any]:
    return jsonable(ctx.call("rbin", region, "get_rule", Identifier=identifier))


def rule_summary(props: dict[str, Any] | None) -> dict[str, Any]:
    p = props or {}
    out = {k: p[k] for k in ("ResourceType", "RetentionPeriod", "LockState", "Status", "Description") if p.get(k)}
    return out


def rule_note(s: dict[str, Any]) -> str | None:
    """`ls -l`: what it retains, for how long, whether it is locked, and why."""
    period = s.get("RetentionPeriod") or {}
    value, unit = period.get("RetentionPeriodValue"), str(period.get("RetentionPeriodUnit") or "").lower()
    kept = f"{value} {unit[:-1] if value == 1 and unit.endswith('s') else unit}".strip() if value else None
    lock = s.get("LockState") if s.get("LockState") not in (None, "unlocked") else None
    return _join(s.get("ResourceType"), kept, lock, _short(s.get("Description")))


def rule_arn(ctx, region: str, name: str, props: dict[str, Any] | None) -> str:
    return (props or {}).get("RuleArn") or f"arn:aws:rbin:{region}:{ctx.account()}:rule/{name}"


RULES = ResourceDef(
    service="rbin", category="rules", type_name="AWS::Rbin::Rule",
    children=[metadata_file()],
    arn_of=rule_arn, summarize=rule_summary, note_of=rule_note,
    list_page=list_rules, get=get_rule,
    scan_calls=len(RESOURCE_TYPES), type_check=False,
)


# --------------------------------------------------------------------------
# images/, snapshots/, volumes/: what the bin holds
# --------------------------------------------------------------------------
def _bin(rdef_of, op: str, key: str, id_key: str, ids_param: str, max_results: int, what: str):
    """list_page and get for one kind of item in the bin."""

    def list_page(ctx, region: str, token: str | None) -> Page:
        kwargs: dict[str, Any] = {"MaxResults": max_results}
        if token:
            kwargs["NextToken"] = token
        resp = ctx.call("ec2", region, op, **kwargs)
        rdef = rdef_of()
        entries = [rdef.entry_for(ctx, region, item[id_key], jsonable(item))
                   for item in resp.get(key, []) if item.get(id_key)]
        return Page(entries, resp.get("NextToken"))

    def get(ctx, region: str, identifier: str) -> dict[str, Any]:
        resp = ctx.call("ec2", region, op, **{ids_param: [identifier]})
        item = next((i for i in resp.get(key, []) if i.get(id_key) == identifier), None)
        if item is None:
            raise NotFound(f"no such {what} in the Recycle Bin: {identifier}")
        return jsonable(item)

    return list_page, get


def image_note(s: dict[str, Any]) -> str | None:
    return _join(s.get("Name"), _until(s))


def snapshot_note(s: dict[str, Any]) -> str | None:
    return _join(f"from {s['VolumeId']}" if s.get("VolumeId") else None, _until(s), _short(s.get("Description")))


def volume_note(s: dict[str, Any]) -> str | None:
    size = f"{s['Size']} GiB" if s.get("Size") is not None else None
    sized = " ".join(x for x in (size, s.get("VolumeType")) if x)
    return _join(sized, s.get("AvailabilityZone"), _until(s))


def _keep(*keys: str):
    return lambda props: {k: props[k] for k in keys if (props or {}).get(k) is not None}


_images = _bin(lambda: IMAGES, "list_images_in_recycle_bin", "Images", "ImageId", "ImageIds", 1000, "image")
_snapshots = _bin(lambda: SNAPSHOTS, "list_snapshots_in_recycle_bin", "Snapshots", "SnapshotId", "SnapshotIds",
                  1000, "snapshot")
_volumes = _bin(lambda: VOLUMES, "list_volumes_in_recycle_bin", "Volumes", "VolumeId", "VolumeIds", 500, "volume")
_EXIT = ("RecycleBinEnterTime", "RecycleBinExitTime")

IMAGES = ResourceDef(
    service="rbin", category="images", type_name="AWS::EC2::Image",
    children=[metadata_file()],
    arn_of=lambda ctx, region, name, props: f"arn:aws:ec2:{region}::image/{name}",
    summarize=_keep("Name", "Description", *_EXIT), note_of=image_note,
    list_page=_images[0], get=_images[1], type_check=False,
)

SNAPSHOTS = ResourceDef(
    service="rbin", category="snapshots", type_name="AWS::EC2::Snapshot",
    children=[metadata_file()],
    arn_of=lambda ctx, region, name, props: f"arn:aws:ec2:{region}::snapshot/{name}",
    summarize=_keep("VolumeId", "Description", *_EXIT), note_of=snapshot_note,
    list_page=_snapshots[0], get=_snapshots[1], type_check=False,
)

VOLUMES = ResourceDef(
    service="rbin", category="volumes", type_name="AWS::EC2::Volume",
    children=[metadata_file()],
    arn_of=lambda ctx, region, name, props: f"arn:aws:ec2:{region}:{ctx.account()}:volume/{name}",
    summarize=_keep("Size", "VolumeType", "AvailabilityZone", "SourceVolumeId", *_EXIT), note_of=volume_note,
    list_page=_volumes[0], get=_volumes[1], type_check=False,
)

SERVICE = ServiceDef("rbin", [RULES, IMAGES, SNAPSHOTS, VOLUMES], operations=OPERATIONS)
