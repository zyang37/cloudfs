"""backup/: the catalog's Backup inventories, and the region's Backup settings.

/<region>/backup/
    backup-plans/ backup-selections/ backup-vaults/    Cloud Control (catalog.py)
    region-settings.json                               DescribeRegionSettings

region-settings.json says which resource types AWS Backup may back up in this
region (ResourceTypeOptInPreference) and which it manages fully
(ResourceTypeManagementPreference). A type that is not opted in is refused by
every backup job, so a plan whose selection covers an EFS file system protects
nothing while "EFS" is false here, and no plan, selection or vault shows it.
Cloud Control has no type for these settings.

The file is in backup/ whenever backup/ is shown, that is, while the region
has a plan, a selection or a vault; it does not make backup/ appear by itself.
Its path reads in any region, like any deep path (`cat
/<region>/backup/region-settings.json` before the first plan is made).
"""

from __future__ import annotations

from typing import Any

from ..nodes import FileDef, ServiceDef
from . import catalog

OPERATIONS = frozenset({("backup", "DescribeRegionSettings")})


def read_region_settings(ctx, node, opts) -> dict[str, Any]:
    resp = ctx.call("backup", node.region, "describe_region_settings")
    return {k: resp[k] for k in ("ResourceTypeOptInPreference", "ResourceTypeManagementPreference") if k in resp}


SERVICE = ServiceDef("backup", catalog.categories("backup"), operations=OPERATIONS,
                     files=[FileDef("region-settings.json", read_region_settings)])
