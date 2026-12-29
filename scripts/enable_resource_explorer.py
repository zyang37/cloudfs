"""Set up AWS Resource Explorer across the account's enabled Regions."""

from __future__ import annotations

import argparse
import json
import sys

import boto3
from botocore.exceptions import BotoCoreError, ClientError

SERVICE = "resource-explorer-2"


def setup(session: boto3.Session, region: str, *, apply: bool) -> None:
    partition = session.get_partition_for_region(region)
    supported = set(session.get_available_regions(SERVICE, partition_name=partition))
    if region not in supported:
        raise ValueError(f"Choose a Resource Explorer Region with --region. The SDK has no endpoint for {region}.")

    ec2 = session.client("ec2", region_name=region)
    enabled = {item["RegionName"] for item in ec2.describe_regions()["Regions"]
               if item.get("OptInStatus") in (None, "opt-in-not-required", "opted-in")}
    if region not in enabled:
        raise ValueError(f"{region} is disabled for this account. Choose an enabled Region with --region.")

    explorer = session.client(SERVICE, region_name=region)
    indexes = {index["Region"]: index
               for page in explorer.get_paginator("list_indexes").paginate()
               for index in page.get("Indexes", []) if index["Type"] in ("LOCAL", "AGGREGATOR")}
    aggregator = next((name for name, index in indexes.items() if index["Type"] == "AGGREGATOR"), None)
    regions = enabled & supported
    missing = sorted(regions - indexes.keys())
    skipped = sorted(enabled - supported)
    if skipped:
        print(f"Enabled Regions without an SDK endpoint for Resource Explorer: {', '.join(skipped)}", file=sys.stderr)

    print(f"Existing indexes: {len(regions) - len(missing)} of {len(regions)} supported, enabled Regions.")
    if aggregator:
        print(f"Existing aggregator: {aggregator}.")
    else:
        print(f"Set up the aggregator in {region}.")
    if not missing and aggregator:
        print("Resource Explorer is already enabled in every supported, enabled Region.")
        return
    if missing:
        print(f"Create indexes and views in: {', '.join(missing)}.")
    if not apply:
        print("Preview only. Add --apply to submit the setup.")
        return

    if not aggregator and region in indexes:
        # The bulk setup is for new indexes. Promote the existing local index in place.
        result = explorer.update_index_type(Arn=indexes[region]["Arn"], Type="AGGREGATOR")
        print(f"Aggregator update in {region}: {result['State']}.")
    if missing:
        params = {"RegionList": missing, "ViewName": "CloudFS"}
        if not aggregator and region in missing:
            params["AggregatorRegions"] = [region]
        task = explorer.create_resource_explorer_setup(**params)
        print(f"Setup submitted. Check progress with --status {task['TaskId']}.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", help="AWS profile to use")
    parser.add_argument("--region", help="Region for setup and any new aggregator (default: configured Region)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="submit the setup (default: preview)")
    mode.add_argument("--status", metavar="TASK_ID", help="show progress for a submitted setup in the same Region")
    args = parser.parse_args(argv)

    try:
        session = boto3.Session(profile_name=args.profile)
        region = args.region or session.region_name
        if not region:
            parser.error("specify --region or configure an AWS Region for the profile")
        if args.status:
            explorer = session.client(SERVICE, region_name=region)
            pages = explorer.get_paginator("get_resource_explorer_setup").paginate(TaskId=args.status)
            print(json.dumps([entry for page in pages for entry in page.get("Regions", [])], indent=2, default=str))
        else:
            setup(session, region, apply=args.apply)
    except (BotoCoreError, ClientError, ValueError) as exc:
        print(f"Resource Explorer setup failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
