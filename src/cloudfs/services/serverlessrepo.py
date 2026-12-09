"""serverlessrepo/: Serverless Application Repository applications (native API).

/<region>/serverlessrepo/applications/<name>/
    metadata.json      GetApplication
    policy.json        GetApplicationPolicy: who the application is shared with

An application is shared through its policy alone: a statement whose
Principals hold "*" makes it public, account IDs share it with those
accounts, PrincipalOrgIDs with an organization. GetApplication says nothing
about sharing, so policy.json is the only place a public application shows.

Listed with ListApplications. Cloud Control does not support
AWS::ServerlessRepo::Application (its list handler answers "Too Many
Requests"), and its schema has no policy either. The service is not in every
region: where botocore's endpoint data does not offer it, the listing is
unavailable without a request (a request there fails to connect after some
3 s); either way the directory is not shown there.
"""

from __future__ import annotations

from typing import Any

from ..model import Page, Unavailable
from ..nodes import FileDef, ResourceDef, ServiceDef
from .jsonable import jsonable

OPERATIONS = frozenset({("serverlessrepo", "ListApplications"), ("serverlessrepo", "GetApplication"),
                        ("serverlessrepo", "GetApplicationPolicy")})
NOTE_MAX = 60


def application_arn(ctx, region: str, name: str) -> str:
    return f"arn:aws:serverlessrepo:{region}:{ctx.account()}:applications/{name}"


def list_applications(ctx, region: str, token: str | None) -> Page:
    offered = ctx.service_regions("serverlessrepo")
    if offered is not None and region not in offered:
        raise Unavailable(f"the Serverless Application Repository is not offered in {region}")
    kwargs: dict[str, Any] = {"MaxItems": 100}
    if token:
        kwargs["NextToken"] = token
    resp = ctx.call("serverlessrepo", region, "list_applications", **kwargs)
    entries = [APPLICATIONS.entry_for(ctx, region, a["ApplicationId"], a)
               for a in resp.get("Applications", []) if a.get("ApplicationId")]
    return Page(entries, resp.get("NextToken"))


def get_application(ctx, region: str, identifier: str) -> dict[str, Any]:
    return jsonable(ctx.call("serverlessrepo", region, "get_application", ApplicationId=identifier))


def read_policy(ctx, node, opts) -> dict[str, Any]:
    ident = node.identifier(ctx)
    return jsonable(ctx.call("serverlessrepo", node.region, "get_application_policy", ApplicationId=ident))


def summarize(props: dict[str, Any] | None) -> dict[str, Any]:
    keep = ("Name", "Author", "Description", "CreationTime")
    return {k: props[k] for k in keep if (props or {}).get(k)}


def note_of(summary: dict[str, Any]) -> str | None:
    """`ls -l`: the author and the start of the description."""
    desc = summary.get("Description") or ""
    if len(desc) > NOTE_MAX:
        desc = desc[:NOTE_MAX - 3].rstrip() + "..."
    return "; ".join(x for x in (summary.get("Author"), desc) if x) or None


APPLICATIONS = ResourceDef(
    service="serverlessrepo", category="applications", type_name="AWS::ServerlessRepo::Application",
    children=[FileDef("metadata.json", lambda ctx, node, opts: node.props(ctx), source="resource"),
              FileDef("policy.json", read_policy)],
    name_of=lambda identifier, props: (props or {}).get("Name") or identifier.rsplit("/", 1)[-1],
    identifier_of=application_arn,
    arn_of=lambda ctx, region, name, props: (props or {}).get("ApplicationId") or application_arn(ctx, region, name),
    summarize=summarize,
    note_of=note_of,
    list_page=list_applications,
    get=get_application,
    type_check=False,
    # Reserve the low ListApplications quota for foreground requests.
    lookahead=False,
)

SERVICE = ServiceDef("serverlessrepo", [APPLICATIONS], operations=OPERATIONS)
