"""backup/region-settings.json: in backup/ whenever backup/ is shown (offline)."""

from __future__ import annotations

import json

import pytest

from fakes import ACCOUNT, make_shell

PLAN = "plan-1111"
SETTINGS = {"ResourceTypeOptInPreference": {"EFS": False, "EBS": True, "DynamoDB": True},
            "ResourceTypeManagementPreference": {"EFS": True, "DynamoDB": False}}


def world(f):
    def lst(r, p):
        if p["TypeName"] == "AWS::Backup::BackupPlan" and r == "us-east-1":
            arn = f"arn:aws:backup:us-east-1:{ACCOUNT}:backup-plan:{PLAN}"
            return {"ResourceDescriptions": [{"Identifier": PLAN, "Properties": json.dumps(
                {"BackupPlanId": PLAN, "BackupPlanArn": arn})}]}
        return {"ResourceDescriptions": []}

    def get(r, p):
        props = {"BackupPlanId": PLAN, "BackupPlan": {"BackupPlanName": "nightly", "Rules": []}}
        return {"ResourceDescription": {"Identifier": p["Identifier"], "Properties": json.dumps(props)}}

    f.on("cloudcontrol", "ListResources", lst)
    f.on("cloudcontrol", "GetResource", get)
    f.on("backup", "DescribeRegionSettings", lambda r, p: {**SETTINGS, "ResponseMetadata": {}})


def shell(parallel: int = 1):
    sh, f, _ = make_shell(world, start="/us-east-1", budget=300, catalog=True, parallel=parallel)
    sh.startup()
    return sh, f


def test_region_settings_sit_next_to_the_plans():
    sh, f = shell()
    assert sh.run("ls backup").text.splitlines() == ["backup-plans/", "region-settings.json"]
    res = sh.run("cat backup/region-settings.json")
    assert res.ok, res.error
    assert res.output == SETTINGS


@pytest.mark.parametrize("parallel", [1, 8])
def test_the_settings_file_does_not_make_an_empty_backup_appear(parallel):
    sh, f = shell(parallel)
    assert "backup/" in sh.run("ls").text.splitlines()
    assert "backup/" not in (sh.run("ls /us-west-2").text or "").splitlines()
    assert sh.run("ls /us-west-2/backup").text == "region-settings.json"  # hidden, not absent: the file is there
    found = sh.run("find / -name region-settings.json")
    assert found.text.splitlines() == ["/us-east-1/backup/region-settings.json"], found.text
    assert not [c for c in f.calls if c[1] == "us-west-2" and c[2] == "DescribeRegionSettings"]


@pytest.mark.parametrize("parallel", [1, 8])
def test_grep_reads_the_settings_only_where_backup_is_shown(parallel):
    sh, f = shell(parallel)
    res = sh.run("grep -r EFS /us-east-1/backup")
    assert res.ok, res.error
    assert res.text.startswith("/us-east-1/backup/region-settings.json:")
    res = sh.run("grep -rl EFS /")
    assert res.text == "/us-east-1/backup/region-settings.json", res.text
