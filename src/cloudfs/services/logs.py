"""logs/: CloudWatch Logs.

/<region>/logs/
    log-groups/<name>/metadata.json     Cloud Control's model
    metric-filters/ destinations/ deliveries/    Cloud Control (catalog.py)

Cloud Control lists ten log groups per page. In a large directory the
request budget can run out before a listing reaches a match for `app-*`.
Globs and `find -name` use ResourceDef.search to pass the name prefix to
`DescribeLogGroups`, which returns up to fifty matches per request.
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
