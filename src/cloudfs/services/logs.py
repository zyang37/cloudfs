"""logs/: CloudWatch Logs.

/<region>/logs/
    log-groups/<name>/metadata.json     Cloud Control's model
    metric-filters/ destinations/ deliveries/    Cloud Control (catalog.py)

Cloud Control lists and reads everything here. The module adds one thing: a
name search for log groups. An account can hold tens of thousands of them
(the lab account: 18,004 in one region) and Cloud Control lists ten a page,
so a listing never reaches most of them and a pattern such as `app-*` matched
against it found nothing. `DescribeLogGroups` filters by name prefix on the
service's side, one request for up to fifty matches, wherever in the
directory they are (globs and `find -name` use it: ResourceDef.search).
"""

from __future__ import annotations

from ..model import Page
from ..native import Lister
from ..nodes import ServiceDef
from . import catalog, readers

OPERATIONS = frozenset({("logs", "DescribeLogGroups")})
SEARCH_PAGES = 4  # of fifty names each: what one pattern may bring back


def search_log_groups(ctx, region: str, prefix: str) -> Page:
    """The log groups whose name starts with `prefix`. A page with a
    next_token says there are more than were fetched."""
    entries, token = [], None
    for _ in range(SEARCH_PAGES):
        kwargs = {"logGroupNamePrefix": prefix, "limit": 50}
        if token:
            kwargs["nextToken"] = token
        resp = ctx.call("logs", region, "describe_log_groups", **kwargs)
        entries += [LOG_GROUPS.entry_for(ctx, region, g["logGroupName"], None) for g in resp.get("logGroups", [])]
        token = resp.get("nextToken")
        if not token:
            break
    return Page(entries, token)


LOG_GROUPS = catalog.resource(
    "logs", "log-groups", "AWS::Logs::LogGroup", search=search_log_groups,
    # limit: Cloud Control lists log groups ten a page (DescribeLogGroups gives fifty unasked), and
    # `ls` reads a fixed number of pages: with longer ones it would show more of a long directory.
    native_list=Lister("logs", "DescribeLogGroups", "logGroups", "logGroupName", key="LogGroupName",
                       args={"limit": 10}, confirmed=True),
    native_read=readers.log_group)

SERVICE = ServiceDef("logs", [LOG_GROUPS, *catalog.categories("logs")], operations=OPERATIONS)

__all__ = ["SERVICE", "LOG_GROUPS"]
