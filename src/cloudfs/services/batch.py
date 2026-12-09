"""batch/: job definitions, the deregistered ones included.

/<region>/batch/
    job-definitions/<name>:<revision>/metadata.json   DescribeJobDefinitions
    compute-environments/ job-queues/                  Cloud Control (catalog.py)

Cloud Control lists only ACTIVE job definitions. A deregistered one stays
INACTIVE until AWS removes it (up to 180 days). The
listing is one DescribeJobDefinitions per 100 definitions, every status;
`ls -l` says ACTIVE or INACTIVE.
"""

from __future__ import annotations

from typing import Any

from .. import paths
from ..model import Entry, Kind, NotFound, Page
from ..nodes import ResourceDef, ServiceDef, metadata_file
from . import catalog
from .jsonable import jsonable

TYPE = "AWS::Batch::JobDefinition"
OPERATIONS = frozenset({("batch", "DescribeJobDefinitions")})


def _name(d: dict[str, Any]) -> str:
    return f"{d.get('jobDefinitionName')}:{d.get('revision')}"


INACTIVE_NOTE = "INACTIVE: deregistered; AWS removes it within 180 days, and it still counts until then"


def _note(d: dict[str, Any]) -> str:
    return "; ".join(p for p in (d.get("status"), d.get("type")) if p)


def list_job_definitions(ctx, region: str, token: str | None) -> Page:
    kw: dict[str, Any] = {"maxResults": 100}
    if token:
        kw["nextToken"] = token
    resp = ctx.call("batch", region, "describe_job_definitions", **kw)
    entries = []
    for d in resp.get("jobDefinitions") or []:
        arn = d.get("jobDefinitionArn")
        if not arn:
            continue
        entries.append(Entry(name=paths.escape(_name(d)), kind=Kind.RESOURCE, resource_type=TYPE, identifier=arn,
                             arn=arn, summary={"status": d.get("status"), "type": d.get("type")}, note=_note(d)))
    inactive = any(e.summary.get("status") == "INACTIVE" for e in entries)
    return Page(entries, resp.get("nextToken"), note=INACTIVE_NOTE if inactive else None)


def get_job_definition(ctx, region: str, identifier: str) -> dict[str, Any]:
    resp = ctx.call("batch", region, "describe_job_definitions", jobDefinitions=[identifier])
    item = next(iter(resp.get("jobDefinitions") or []), None)
    if item is None:
        raise NotFound(f"no such job definition: {identifier}")
    return jsonable(item)


def _identifier(ctx, region: str, name: str) -> str:
    """name:revision -> the ARN a deep jump reads."""
    return f"arn:aws:batch:{region}:{ctx.account()}:job-definition/{name}"


JOB_DEFINITIONS = ResourceDef(
    service="batch", category="job-definitions", type_name=TYPE, children=[metadata_file()],
    list_page=list_job_definitions, get=get_job_definition, identifier_of=_identifier,
    name_of=lambda identifier, props: identifier.rsplit("/", 1)[-1],
    record_note=lambda props: _note(props) or None,
    arn_of=lambda ctx, region, name, props: (props or {}).get("jobDefinitionArn") or _identifier(ctx, region, name),
)

SERVICE = ServiceDef("batch", [*[c for c in catalog.categories("batch")], JOB_DEFINITIONS], operations=OPERATIONS)

__all__ = ["SERVICE", "JOB_DEFINITIONS"]
