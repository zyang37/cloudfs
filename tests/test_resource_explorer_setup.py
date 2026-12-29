"""Exercise the standalone Resource Explorer setup with offline SDK responses."""

import json
import runpy
from pathlib import Path
from unittest.mock import Mock

import boto3
import pytest
from fakes import client_error

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "enable_resource_explorer.py"
TASK = "12345678-1234-1234-1234-123456789abc"


@pytest.fixture
def sdk(monkeypatch):
    ec2 = Mock()
    ec2.describe_regions.return_value = {"Regions": [
        {"RegionName": "us-west-2", "OptInStatus": "opt-in-not-required"},
        {"RegionName": "us-east-2", "OptInStatus": "opt-in-not-required"},
        {"RegionName": "ap-east-1", "OptInStatus": "not-opted-in"},
        {"RegionName": "us-east-8", "OptInStatus": "opt-in-not-required"},
    ]}
    explorer = Mock()
    explorer.get_paginator.return_value.paginate.return_value = []
    explorer.create_resource_explorer_setup.return_value = {"TaskId": TASK}
    session = Mock(region_name="us-east-2")
    clients = {"ec2": ec2, "resource-explorer-2": explorer}
    session.client.side_effect = lambda service, *, region_name: clients[service]
    session.get_partition_for_region.return_value = "aws"
    session.get_available_regions.return_value = ["us-west-2", "us-east-2", "ap-east-1"]
    session_factory = Mock(return_value=session)
    monkeypatch.setattr(boto3, "Session", session_factory)
    return runpy.run_path(str(SCRIPT))["main"], session_factory, explorer


def test_default_mode_previews_only_enabled_supported_regions(sdk, capsys):
    main, session_factory, explorer = sdk
    assert main(["--profile", "example"]) == 0
    session_factory.assert_called_once_with(profile_name="example")
    output = capsys.readouterr()
    assert "Create indexes and views in: us-east-2, us-west-2." in output.out
    assert "Preview only" in output.out
    assert "us-east-8" in output.err
    explorer.create_resource_explorer_setup.assert_not_called()
    explorer.update_index_type.assert_not_called()


def test_apply_sets_up_all_enabled_supported_regions_in_a_new_account(sdk, capsys):
    main, _, explorer = sdk
    assert main(["--apply"]) == 0
    explorer.create_resource_explorer_setup.assert_called_once_with(
        RegionList=["us-east-2", "us-west-2"], AggregatorRegions=["us-east-2"], ViewName="CloudFS",
    )
    assert TASK in capsys.readouterr().out


def test_apply_keeps_existing_aggregator_and_adds_only_missing_indexes(sdk):
    main, _, explorer = sdk
    explorer.get_paginator.return_value.paginate.return_value = [
        {"Indexes": []}, {"Indexes": [{"Region": "us-west-2", "Type": "AGGREGATOR"}]},
    ]
    assert main(["--apply"]) == 0
    explorer.create_resource_explorer_setup.assert_called_once_with(RegionList=["us-east-2"], ViewName="CloudFS")
    explorer.update_index_type.assert_not_called()


def test_apply_reports_when_all_indexes_already_exist(sdk, capsys):
    main, _, explorer = sdk
    explorer.get_paginator.return_value.paginate.return_value = [
        {"Indexes": [{"Region": "us-east-2", "Type": "AGGREGATOR"}]},
        {"Indexes": [{"Region": "us-west-2", "Type": "LOCAL"}]},
    ]
    assert main(["--apply"]) == 0
    assert "already enabled" in capsys.readouterr().out
    explorer.create_resource_explorer_setup.assert_not_called()
    explorer.update_index_type.assert_not_called()


def test_apply_can_promote_an_existing_local_index(sdk):
    main, _, explorer = sdk
    arn = "arn:aws:resource-explorer-2:us-east-2:123456789012:index/example"
    explorer.get_paginator.return_value.paginate.return_value = [
        {"Indexes": [{"Region": "us-east-2", "Type": "LOCAL", "Arn": arn}]},
    ]
    explorer.update_index_type.return_value = {"State": "UPDATING"}
    assert main(["--apply"]) == 0
    explorer.update_index_type.assert_called_once_with(Arn=arn, Type="AGGREGATOR")
    explorer.create_resource_explorer_setup.assert_called_once_with(RegionList=["us-west-2"], ViewName="CloudFS")


def test_setup_rejection_reports_the_aws_error(sdk, capsys):
    main, _, explorer = sdk
    explorer.create_resource_explorer_setup.side_effect = client_error(
        "AccessDeniedException", "setup requires permissions", "CreateResourceExplorerSetup", 403,
    )
    assert main(["--apply"]) == 1
    assert "setup requires permissions" in capsys.readouterr().err


def test_status_reports_every_page_of_the_setup_task(sdk, capsys):
    main, _, explorer = sdk
    regions = [{"Region": "us-east-2"}, {"Region": "us-west-2"}]
    paginator = explorer.get_paginator.return_value
    paginator.paginate.return_value = [{"Regions": [region]} for region in regions]
    assert main(["--status", TASK]) == 0
    assert json.loads(capsys.readouterr().out) == regions
    explorer.get_paginator.assert_called_once_with("get_resource_explorer_setup")
    paginator.paginate.assert_called_once_with(TaskId=TASK)
