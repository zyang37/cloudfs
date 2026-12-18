"""Service definitions: the directory tree under each region.

Each module exports SERVICE (a nodes.ServiceDef). Order here is display order.

To add a service (or a resource type to one):

0. If the resource needs nothing but `metadata.json`, add one line to
   catalog.py's CATALOG (`"dynamodb": [("tables", "AWS::DynamoDB::Table")]`)
   and stop here. Everything below is for a service with its own files, links,
   metrics or native listing.
1. A `ResourceDef` per resource type: its Cloud Control type name, how a
   listing entry is named and summarized, and its children (`metadata_file()`,
   `FileDef`s read with `ctx.call`, `LinkDef`/`LinksDef` to related resources,
   `metrics.metrics_dir(table, dimensions_of)`). Give `list_page`/`get` only
   where Cloud Control lags or lacks what the listing needs (see sqs, ec2),
   and `search` where the directory can outgrow any listing and the service
   filters by name prefix (see logs): patterns then reach all of it.
2. A `ServiceDef` naming the service directory, its categories (`flat=True`
   when the resources sit directly in it), `files=` (settings of the service
   in a region, as files in its directory), `operations=` (every boto3
   operation its code calls: the guard refuses anything else) and
   `metric_tables=` (units for cloudwatch/metrics/).
3. List it in `all_services()` (and drop it from the catalog), add a row to the table in docs/usage/filesystem.md,
   and a test next to the service's (tests/test_<service>.py, with fakes.py).
   tests/test_services.py checks the declaration itself.
"""

from __future__ import annotations

from ..nodes import ServiceDef


def all_services() -> list[ServiceDef]:
    """Return the service directories, including resource types from the catalog."""

    from . import (
        acm,
        backup,
        batch,
        catalog,
        cloudwatch,
        ec2,
        iam,
        kms,
        lambda_,
        logs,
        rbin,
        s3,
        serverlessrepo,
        sns,
        sqs,
    )

    modules = [ec2.SERVICE, s3.SERVICE, sqs.SERVICE, sns.SERVICE, cloudwatch.SERVICE, acm.SERVICE]
    coverage = [backup.SERVICE, batch.SERVICE, rbin.SERVICE, serverlessrepo.SERVICE, iam.SERVICE, kms.SERVICE,
                lambda_.SERVICE, logs.SERVICE]
    rest = coverage + catalog.services(exclude={s.name for s in modules + coverage})
    return modules + sorted(rest, key=lambda s: s.name)
