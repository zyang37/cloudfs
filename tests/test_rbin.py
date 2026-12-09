"""rbin/: retention rules and the items held in the Recycle Bin (offline)."""

from __future__ import annotations

from datetime import datetime, timezone

from fakes import ACCOUNT, client_error, make_shell

ENTER = datetime(2026, 11, 8, 17, 5, tzinfo=timezone.utc)
EXIT = datetime(2026, 11, 9, 17, 5, tzinfo=timezone.utc)
RULE = {"Identifier": "a1B2c3D4e5F", "Description": "keep volumes a day",
        "RetentionPeriod": {"RetentionPeriodValue": 1, "RetentionPeriodUnit": "DAYS"}, "LockState": "unlocked",
        "RuleArn": f"arn:aws:rbin:us-east-1:{ACCOUNT}:rule/a1B2c3D4e5F"}
VOLUME = {"VolumeId": "vol-0976a500fb3726057", "VolumeType": "gp3", "State": "available", "Size": 8,
          "AvailabilityZone": "us-east-1a", "CreateTime": ENTER, "RecycleBinEnterTime": ENTER,
          "RecycleBinExitTime": EXIT}
IMAGE = {"ImageId": "ami-0e7d71f29ce0c350f", "Name": "sample-base", "RecycleBinEnterTime": ENTER,
         "RecycleBinExitTime": EXIT}


def world(f):
    def list_rules(r, p):
        return {"Rules": [RULE] if r == "us-east-1" and p["ResourceType"] == "EBS_VOLUME" else []}

    def get_rule(r, p):
        if r != "us-east-1" or p["Identifier"] != RULE["Identifier"]:
            raise client_error("ResourceNotFoundException", "no such rule", "GetRule")
        return {**RULE, "ResourceType": "EBS_VOLUME", "Status": "available", "ResponseMetadata": {}}

    def volumes(r, p):
        if r != "us-east-1":
            return {"Volumes": []}
        if "VolumeIds" in p:
            assert "MaxResults" not in p
            return {"Volumes": [VOLUME] if VOLUME["VolumeId"] in p["VolumeIds"] else []}
        return {"Volumes": [VOLUME]}

    f.on("rbin", "ListRules", list_rules)
    f.on("rbin", "GetRule", get_rule)
    f.on("ec2", "ListVolumesInRecycleBin", volumes)
    f.on("ec2", "ListImagesInRecycleBin", lambda r, p: {"Images": [IMAGE] if r == "us-east-1" else []})
    f.on("cloudcontrol", "ListResources", lambda r, p: {"ResourceDescriptions": []})


def shell():
    sh, f, _ = make_shell(world, start="/us-east-1", budget=300, catalog=True)
    sh.startup()
    return sh, f


def test_the_bin_shows_what_it_holds_and_the_rule_that_caught_it():
    sh, f = shell()
    assert "rbin/" in sh.run("ls").text.splitlines()
    assert sh.run("ls rbin").text.splitlines() == ["rules/", "images/", "volumes/"]  # snapshots/: empty
    res = sh.run("ls -l rbin/rules")
    assert res.ok, res.error
    assert "a1B2c3D4e5F" in res.text and "EBS_VOLUME; 1 day; keep volumes a day" in res.text
    rule_calls = [p["ResourceType"] for s, _, o, p in f.calls if o == "ListRules"]
    assert sorted(rule_calls) == ["EBS_SNAPSHOT", "EBS_VOLUME", "EC2_IMAGE"]  # one per resource type
    res = sh.run("ls -l rbin/volumes")
    assert "vol-0976a500fb3726057" in res.text and "8 GiB gp3; us-east-1a; until 2026-11-09 17:05" in res.text
    assert "sample-base; until 2026-11-09 17:05" in sh.run("ls -l rbin/images").text


def test_metadata_is_the_api_record_as_json():
    sh, f = shell()
    rule = sh.run("cat rbin/rules/a1B2c3D4e5F/metadata.json")
    assert rule.ok, rule.error
    assert rule.output["ResourceType"] == "EBS_VOLUME" and rule.output["Status"] == "available"
    assert "ResponseMetadata" not in rule.output
    vol = sh.run("cat /us-east-1/rbin/volumes/vol-0976a500fb3726057/metadata.json")  # a deep jump: one request
    assert vol.ok, vol.error
    assert vol.output["RecycleBinExitTime"] == "2026-11-09T17:05:00+00:00"
    assert not sh.run("cat rbin/volumes/vol-00000000000000000/metadata.json").ok


def test_find_by_id_reaches_the_bin_and_an_empty_region_has_no_rbin():
    sh, f = shell()
    res = sh.run("find /us-east-1/rbin -name 'vol-0976*'")
    assert res.ok, res.error
    assert res.text == "/us-east-1/rbin/volumes/vol-0976a500fb3726057"
    assert "rbin/" not in (sh.run("ls /us-west-2").text or "").splitlines()
