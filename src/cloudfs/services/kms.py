"""kms/: every key, including the ones pending deletion.

/<region>/kms/
    keys/<key-id>/
        metadata.json   DescribeKey: state (Enabled, PendingDeletion with its date,
                        Disabled...), who manages it (AWS or the customer), spec,
                        usage, origin; plus Aliases
        policy.json     GetKeyPolicy (the "default" policy)
        grants.json     ListGrants: who may use the key and for what (an EBS volume,
                        an RDS instance or a Secrets Manager secret encrypted with a
                        customer key holds a grant for its service)
    aliases/            Cloud Control (catalog.py)

Listed with ListKeys and ListAliases (one request each per page, plus one
DescribeKey per key without an alias: a customer key, whose state is the
point) rather than
Cloud Control: its listing leaves out keys scheduled for deletion, and its
read cannot see them at all. `ls -l` shows a key's aliases from
the listing and, once it was read, its state and who manages it. DescribeKey
observations accompany the Page and are committed by the shared read engine,
not written to the index by this adapter.
"""

from __future__ import annotations

import json
from typing import Any

from .. import paths
from ..guard import GuardError
from ..model import Entry, Kind, NodeError, Page, ResourceRecord, Status
from ..nodes import FileDef, ResourceDef, ServiceDef, metadata_file
from . import catalog
from .jsonable import jsonable

TYPE = "AWS::KMS::Key"
OPERATIONS = frozenset({("kms", "ListKeys"), ("kms", "ListAliases"), ("kms", "DescribeKey"), ("kms", "GetKeyPolicy"),
                        ("kms", "ListGrants")})


def _aliases(ctx, region: str, key_id: str | None = None) -> dict[str, list[str]]:
    """Key id -> alias names (every alias, or one key's)."""
    out: dict[str, list[str]] = {}
    marker = None
    while True:
        kw: dict[str, Any] = {"Limit": 100}
        if key_id:
            kw["KeyId"] = key_id
        if marker:
            kw["Marker"] = marker
        resp = ctx.call("kms", region, "list_aliases", **kw)
        for a in resp.get("Aliases") or []:
            if a.get("TargetKeyId") and a.get("AliasName"):
                out.setdefault(a["TargetKeyId"], []).append(a["AliasName"])
        marker = resp.get("NextMarker") if resp.get("Truncated") else None
        if not marker:
            break
    return out


def list_keys(ctx, region: str, token: str | None) -> Page:
    kw: dict[str, Any] = {"Limit": 1000}
    if token:
        kw["Marker"] = token
    resp = ctx.call("kms", region, "list_keys", **kw)
    keys = resp.get("Keys") or []
    aliases = _aliases(ctx, region) if keys else {}
    entries, records = [], []
    for k in keys:
        kid = k.get("KeyId")
        if not kid:
            continue
        names = sorted(aliases.get(kid, []))
        summary: dict[str, Any] = {"Aliases": names} if names else {}
        note = ", ".join(names) or None
        if not names:
            # No alias: an AWS-managed key always has one, so this is a
            # customer key, and the one thing to know about it is its state

            # One DescribeKey, remembered as the key's record.
            try:
                meta = jsonable(ctx.call("kms", region, "describe_key", KeyId=kid).get("KeyMetadata") or {})
            except GuardError:
                raise
            except NodeError:
                meta = None
            if meta is not None:
                meta["Aliases"] = []
                summary.update({"KeyState": meta.get("KeyState"), "KeyManager": meta.get("KeyManager")})
                note = key_record_note(meta)
                records.append(ResourceRecord(ctx.resource_path(region, "kms", "keys", kid), TYPE, kid, region,
                                              meta.get("Arn"), meta, ctx.now(), Status.OK, None))
        entries.append(Entry(name=paths.escape(kid), kind=Kind.RESOURCE, resource_type=TYPE, identifier=kid,
                             arn=k.get("KeyArn"), summary=summary, note=note))
    return Page(entries, resp.get("NextMarker") if resp.get("Truncated") else None, resources=records)


def get_key(ctx, region: str, identifier: str) -> dict[str, Any]:
    meta = jsonable(ctx.call("kms", region, "describe_key", KeyId=identifier).get("KeyMetadata") or {})
    meta["Aliases"] = sorted(_aliases(ctx, region, identifier).get(meta.get("KeyId") or identifier, []))
    return meta


def key_record_note(props: dict[str, Any]) -> str | None:
    state = props.get("KeyState")
    if state == "PendingDeletion" and props.get("DeletionDate"):
        state = f"PendingDeletion on {str(props['DeletionDate'])[:10]}"
    manager = {"AWS": "AWS managed", "CUSTOMER": "customer managed"}.get(props.get("KeyManager") or "")
    parts = [", ".join(props.get("Aliases") or []) or None, state, manager]
    return "; ".join(p for p in parts if p) or None


def key_policy(ctx, node, opts) -> Any:
    resp = ctx.call("kms", node.region, "get_key_policy", KeyId=node.identifier(ctx), PolicyName="default")
    text = resp.get("Policy") or "{}"
    try:
        return json.loads(text)
    except ValueError:
        return {"Policy": text}


def key_grants(ctx, node, opts) -> dict[str, Any]:
    grants: list[dict[str, Any]] = []
    marker = None
    while True:
        kw: dict[str, Any] = {"KeyId": node.identifier(ctx), "Limit": 100}
        if marker:
            kw["Marker"] = marker
        resp = ctx.call("kms", node.region, "list_grants", **kw)
        grants += [jsonable(g) for g in resp.get("Grants") or []]
        marker = resp.get("NextMarker") if resp.get("Truncated") else None
        if not marker:
            break
    return {"KeyId": node.identifier(ctx), "Grants": grants}


KEYS = ResourceDef(
    scan_calls=2,  # ListKeys, then ListAliases for the names
    service="kms", category="keys", type_name=TYPE,
    children=[metadata_file(), FileDef("policy.json", key_policy), FileDef("grants.json", key_grants)],
    list_page=list_keys, get=get_key, record_note=key_record_note,
    arn_of=lambda ctx, region, name, props: (props or {}).get("Arn") or f"arn:aws:kms:{region}:{ctx.account()}:key/{name}",
)

SERVICE = ServiceDef("kms", [KEYS, *catalog.categories("kms")], operations=OPERATIONS)

__all__ = ["SERVICE", "KEYS"]
