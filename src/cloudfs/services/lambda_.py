"""lambda/: functions with links to what they run as and in.

/<region>/lambda/
    functions/<name>/
        metadata.json      Cloud Control's model
        role               -> /global/iam/roles/<execution role>
        log-group          -> logs/log-groups/<its log group>
        security-groups/   links to the VPC configuration's groups
        subnets/           links to its subnets
    event-source-mappings/ Cloud Control (catalog.py)

Everything here is derived from the function's model: no calls beyond Cloud
Control's.
"""

from __future__ import annotations

from ..native import Lister
from ..nodes import LinkDef, LinksDef, ServiceDef, metadata_file
from . import catalog, readers


def function_role(ctx, node, props) -> str | None:
    arn = props.get("Role")
    if not isinstance(arn, str) or "/" not in arn:
        return None
    return ctx.resource_path(node.region, "iam", "roles", arn.rsplit("/", 1)[-1])


def function_log_group(ctx, node, props) -> str | None:
    name = (props.get("LoggingConfig") or {}).get("LogGroup") or f"/aws/lambda/{props.get('FunctionName') or node.display_name}"
    return ctx.resource_path(node.region, "logs", "log-groups", name)


def _vpc_ids(key: str, category: str):
    def targets(ctx, node, props) -> list[tuple]:
        ids = sorted({i for i in (props.get("VpcConfig") or {}).get(key) or [] if i})
        return [(i, ctx.resource_path(node.region, "ec2", category, i), {}) for i in ids]

    return targets


FUNCTIONS = catalog.resource(
    "lambda", "functions", "AWS::Lambda::Function",
    native_list=Lister("lambda", "ListFunctions", "Functions", "FunctionName", confirmed=True),
    native_read=readers.lambda_function,
    children=[metadata_file(), LinkDef("role", function_role), LinkDef("log-group", function_log_group),
              LinksDef("security-groups", _vpc_ids("SecurityGroupIds", "security-groups")),
              LinksDef("subnets", _vpc_ids("SubnetIds", "subnets"))],
)

SERVICE = ServiceDef("lambda", [FUNCTIONS, *catalog.categories("lambda")])

__all__ = ["SERVICE", "FUNCTIONS"]
