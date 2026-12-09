"""Directory discovery from direct listings."""

import json
import re

import pytest

from fakes import cached_view, cc_schema, make_shell, status
from test_backup import SETTINGS, world as backup_world
from test_core import queues_setup


def cloud(f, listings: dict[tuple[str, str], list[str]] | None = None) -> None:
    """Cloud Control that lists `listings` ((region, type) -> identifiers) and
    nothing else. Native listings without a fake fail as unavailable, which
    reads as empty."""
    listings = listings or {}

    def list_resources(r, p):
        return {"ResourceDescriptions": [{"Identifier": i, "Properties": json.dumps({"Name": i})}
                                         for i in listings.get((r, p["TypeName"]), [])]}

    f.on("cloudcontrol", "ListResources", list_resources)
    f.on("cloudformation", "DescribeType", lambda r, p: cc_schema("Name"))


def cc_types_listed(f) -> list[str]:
    return [p["TypeName"] for s, _, op, p in f.calls if s == "cloudcontrol" and op == "ListResources"]


def shown(res) -> list[str]:
    """The names `ls` printed (directories end in a slash)."""
    return [t.rstrip("/") for t in (res.text or "").split()]


def rows(text: str | None) -> dict[str, str]:
    """`ls -l` lines as {name: detail} ("" when the detail column is blank)."""
    out = {}
    for line in (text or "").splitlines()[1:]:  # past "total N"
        if line.startswith("("):
            continue  # a footer note
        parts = re.split(r"\s{2,}", line.strip(), maxsplit=1)
        out[parts[-1]] = parts[0] if len(parts) == 2 else ""
    return out


def with_rule(f):
    cloud(f)
    f.on("rbin", "ListRules", lambda r, p: {"Rules": [{"Identifier": "rule-1", "Description": "keep"}]
                                           if r == "us-east-1" and p["ResourceType"] == "EBS_SNAPSHOT" else []})
    f.on("rbin", "GetRule", lambda r, p: {"Identifier": p["Identifier"], "ResourceType": "EBS_SNAPSHOT"})



def test_find_reuses_listings_from_regional_discovery():
    sh, f, _ = make_shell(with_rule, catalog=True, start="/us-east-1", budget=400)
    sh.startup()
    assert "rbin" in shown(sh.run("ls"))
    n = len(f.calls)
    res = sh.run("find /us-east-1 -maxdepth 2 -name rules")
    assert res.ok and res.text == "/us-east-1/rbin/rules", (res.error, res.text)
    assert not [op for s, _, op, _ in f.calls[n:] if s == "rbin" and op == "ListRules"]
    assert "rbin" in shown(sh.run("ls /us-east-1"))


def test_ls_R_enters_a_populated_service():
    sh, f, _ = make_shell(with_rule, catalog=True, start="/us-east-1", budget=400)
    sh.startup()
    res = sh.run("ls -R rbin")
    assert res.ok, res.error
    assert res.text == ("/us-east-1/rbin:\nrules/\n\n/us-east-1/rbin/rules:\nrule-1/\n\n"
                        "/us-east-1/rbin/rules/rule-1:\nmetadata.json")
    assert "/us-east-1/rbin/rules:" in sh.run("ls -R /us-east-1").text


def test_a_literal_glob_segment_matches_hidden_directories_and_a_pattern_does_not():
    """A literal path includes empty services; a wildcard shows only populated ones."""
    sh, f, _ = make_shell(with_rule, catalog=True, start="/us-east-1", budget=400)
    sh.startup()
    n = len(f.calls)
    res = sh.run("ls -d '/*/rbin'")
    assert res.ok and res.text == "/us-east-1/rbin/\n/us-west-2/rbin/", (res.error, res.text)
    # The wildcard checks both regional catalogs under the walk budget.
    sh.walk_budget = 400
    res = sh.run("ls -d '/*/rb*'")
    assert res.ok and res.text == "/us-east-1/rbin/"
    res = sh.run("ls '/*/rbin/rules'")
    assert res.ok, res.error
    assert "/us-east-1/rbin/rules:\nrule-1/" in res.text and "/us-west-2/rbin/rules:" in res.text
    assert sorted({r for s, r, op, _ in f.calls[n:] if s == "rbin"}) == ["us-east-1", "us-west-2"]


@pytest.mark.parametrize("parallel", [1, 4])
def test_cold_region_is_checked_by_listing(parallel):
    sh, f, _ = make_shell(cloud, catalog=True, start="/us-east-1", budget=400, parallel=parallel)
    sh.startup()
    res = sh.run("ls")
    assert res.ok, res.error
    assert cc_types_listed(f)
    assert all(service != "resource-explorer-2" for service, _, _, _ in f.calls)
    assert status(sh, "mediaconvert") == "empty"


def test_empty_region_hides_all_checked_services():
    sh, f, _ = make_shell(queues_setup(per_page=0), start="/us-east-1", budget=30)
    sh.startup()
    res = sh.run("ls")
    assert res.ok and res.text is None, (res.error, res.text)
    assert any(op == "ListResources" for _, _, op, _ in f.calls)
    assert {e["status"] for e in cached_view(sh)["entries"]} == {"empty"}


def test_a_check_the_budget_cut_short_leaves_the_directory_visible():
    sh, f, _ = make_shell(queues_setup(), start="/us-east-1", budget=1)
    sh.startup()  # GetCallerIdentity takes the one request
    res = sh.run("ls -l")
    assert not res.ok and res.error == ("/us-east-1: not every directory could be checked "
                                        "(request budget of 1 used up); run it again")
    assert [n.rstrip("/") for n in rows(res.text)] == ["ec2", "s3", "sqs", "sns", "cloudwatch", "acm"]  # shown: a failure never reads as "none"
    assert "not checked" in set(rows(res.text).values())  # the row says why there is no count
    assert {e["status"] for e in cached_view(sh)["entries"]} == {"not scanned"}  # and the index knows nothing yet


def test_a_settings_file_is_served_inside_a_hidden_service():
    sh, f, _ = make_shell(backup_world, catalog=True, start="/us-east-1", budget=400)
    sh.startup()
    assert "backup" in shown(sh.run("ls")) and "backup" not in shown(sh.run("ls /us-west-2"))
    assert "backup" in shown(sh.run("ls -a /us-west-2"))
    assert rows(sh.run("ls -l -a /us-west-2/backup").text) == {
        "backup-plans/": "empty", "backup-selections/": "empty", "backup-vaults/": "empty",
        "region-settings.json": ""}
    res = sh.run("cat /us-west-2/backup/region-settings.json")
    assert res.ok and res.output == SETTINGS
    assert sh.run("find /us-west-2 -name region-settings.json").text is None  # the service is empty: not found below it
