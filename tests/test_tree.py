"""tree: what is below PATH as a tree (commands/tree.py), on the fake EC2 account of test_ec2."""

from __future__ import annotations

import json

import pytest

from test_ec2 import World, ops_since, shell


@pytest.fixture
def world():
    return World()


def test_a_type_is_drawn_three_levels_deep_with_details_and_links_not_followed(world):
    sh, f = shell(world, start="/")
    n = len(f.calls)
    res = sh.run("tree /us-east-1/ec2/instances")
    assert res.ok, res.error
    assert res.text == "\n".join([
        "/us-east-1/ec2/instances",
        "└── i-0aaa/  stopped; t3.nano; web-1",
        "    ├── metadata.json",
        "    ├── volumes/",
        "    │   ├── vol-0data -> /us-east-1/ec2/volumes/vol-0data",
        "    │   └── vol-0root -> /us-east-1/ec2/volumes/vol-0root",
        "    ├── security-groups/",
        "    │   └── sg-0web -> /us-east-1/ec2/security-groups/sg-0web",
        "    └── network-interfaces/",
        "",
        "4 directories, 1 file, 3 links"])
    # The listing, and the record of the one resource opened (its links come from it): the volumes
    # the links point to are not read.
    assert ops_since(f, n) == ["DescribeType", "ListResources", "GetResource"]
    n = len(f.calls)
    assert sh.run("tree /us-east-1/ec2/instances").text == res.text and ops_since(f, n) == []  # from the cache


def test_L_sets_the_depth_and_a_directory_not_opened_shows_its_count(world):
    sh, _ = shell(world, start="/")
    res = sh.run("tree -L 2 /us-east-1/ec2")
    assert res.ok, res.error
    assert res.text.splitlines() == [
        "/us-east-1/ec2",
        "├── instances/",
        "│   └── i-0aaa/  stopped; t3.nano; web-1",
        "├── volumes/",
        "│   ├── vol-0root/  8 GiB gp3; in-use; us-east-1f",
        "│   ├── vol-0data/  1 GiB gp3; in-use; us-east-1f",
        "│   └── vol-0loose/  1 GiB gp3; available; us-east-1a; loose",
        "└── security-groups/",
        "    └── sg-0web/  app-db; vpc-1; 1 in / 1 out rules; used by no interface; Role=web",
        "",
        "8 directories, 0 files"]  # the types with nothing in them are left out, as in ls
    one = sh.run("tree -L 1 /us-east-1/ec2").text.splitlines()
    assert one[1:4] == ["├── instances/  1 item", "├── volumes/  3 items", "└── security-groups/  1 item"]
    two = sh.run("tree -L 2 /us-east-1/ec2/instances").text
    assert "├── volumes/  2 items" in two and "vol-0root" not in two


def test_the_default_depth_from_a_region_stops_at_the_resources_names(world):
    sh, f = shell(world, start="/")
    n = len(f.calls)
    res = sh.run("tree /us-east-1")
    assert res.ok, res.error
    lines = res.text.splitlines()
    assert lines[:3] == ["/us-east-1", "└── ec2/", "    ├── instances/"]
    assert "    │   └── i-0aaa/  stopped; t3.nano; web-1" in lines and "metadata.json" not in res.text
    assert "GetResource" not in ops_since(f, n)  # no resource is opened: no record is read


def test_a_long_directory_shows_its_first_entries_and_only_those_are_opened(world):
    for i in range(25):
        world.volumes[f"vol-1{i:03d}"] = {"VolumeId": f"vol-1{i:03d}", "Size": 1, "VolumeType": "gp3"}
    sh, f = shell(world, start="/")
    n = len(f.calls)
    res = sh.run("tree /us-east-1/ec2/volumes")
    assert res.ok, res.error
    lines = res.text.splitlines()
    assert sum(1 for line in lines if line.startswith(("├── vol-", "└── vol-"))) == 20
    assert "└── … 8 more" in lines  # 28 volumes
    assert lines[-1] == "(long directories are cut at 20 entries: --limit N for more, ls DIR for all)"
    assert ops_since(f, n).count("GetResource") == 20  # the eight not shown are not opened
    assert sh.run("tree --limit 2 -L 1 /us-east-1/ec2/volumes").text.splitlines()[1:4] == [
        "├── vol-0root/  8 GiB gp3; in-use; us-east-1f", "├── vol-0data/  1 GiB gp3; in-use; us-east-1f", "└── … 26 more"]
    everything = sh.run("tree --limit 0 -L 1 /us-east-1/ec2/volumes").text
    assert "more" not in everything and everything.splitlines()[-1] == "28 directories, 0 files"


def test_the_limit_cuts_what_can_be_any_length_and_never_what_a_definition_fixes(world):
    sh, _ = shell(world, start="/")
    res = sh.run("tree --limit 1 /us-east-1/ec2/instances")
    assert res.text.splitlines()[:8] == [
        "/us-east-1/ec2/instances",
        "└── i-0aaa/  stopped; t3.nano; web-1",
        "    ├── metadata.json",            # the resource's own children: all four
        "    ├── volumes/",
        "    │   ├── vol-0data -> /us-east-1/ec2/volumes/vol-0data",
        "    │   └── … 1 more",             # a link collection is cut
        "    ├── security-groups/",
        "    │   └── sg-0web -> /us-east-1/ec2/security-groups/sg-0web"]
    assert sh.run("tree --limit 1 -L 1 /").text.splitlines()[1:3] == ["├── us-east-1/", "└── us-west-2/"]  # regions: all
    assert len([x for x in sh.run("tree --limit 1 -L 1 /us-east-1/ec2").text.splitlines() if "── " in x]) == 3


def test_only_the_pages_that_hold_the_entries_shown_are_read(world):
    """`ls` reads ten pages of a directory; tree reads until it has --limit entries."""
    for i in range(9):
        world.volumes[f"vol-1{i:03d}"] = {"VolumeId": f"vol-1{i:03d}", "Size": 1, "VolumeType": "gp3"}
    ids = list(world.volumes)  # twelve, two a page

    def paged(region, p):
        if p["TypeName"] != "AWS::EC2::Volume" or region != "us-east-1":
            return world.list_resources(region, p)
        at = int(p.get("NextToken") or 0)
        out = {"ResourceDescriptions": [{"Identifier": v, "Properties": json.dumps({"VolumeId": v})}
                                        for v in ids[at:at + 2]]}
        if at + 2 < len(ids):
            out["NextToken"] = str(at + 2)
        return out

    sh, f = shell(world, start="/")
    f.on("cloudcontrol", "ListResources", paged)
    n = len(f.calls)
    res = sh.run("tree --limit 3 -L 1 /us-east-1/ec2/volumes")
    assert res.ok, res.error
    assert ops_since(f, n).count("ListResources") == 2  # two pages hold three entries; four more pages are not read
    lines = res.text.splitlines()
    assert len([x for x in lines if "── vol-" in x]) == 3 and "└── … more" in lines  # how many more: not known


def test_a_collection_that_takes_requests_to_look_up_is_shown_and_not_opened(world):
    sh, f = shell(world, start="/")
    n = len(f.calls)
    res = sh.run("tree /us-east-1/ec2/security-groups")
    assert res.ok, res.error
    assert res.text.splitlines()[1:5] == [
        "└── sg-0web/  app-db; vpc-1; 1 in / 1 out rules; used by no interface; Role=web",
        "    ├── metadata.json", "    ├── rules.json", "    └── used-by/  not looked up yet"]
    # One DescribeNetworkInterfaces, the listing's own ("used by no interface"): the lookup would be another.
    assert ops_since(f, n) == ["DescribeType", "ListResources", "DescribeSecurityGroups", "DescribeNetworkInterfaces",
                               "GetResource"]
    assert sh.run("tree /us-east-1/ec2/security-groups/sg-0web/used-by").ok  # named, it is listed


def test_d_draws_directories_only_and_json_is_the_same_tree(world):
    sh, _ = shell(world, start="/")
    res = sh.run("tree -d /us-east-1/ec2/instances")
    assert res.text.splitlines() == [
        "/us-east-1/ec2/instances", "└── i-0aaa/  stopped; t3.nano; web-1", "    ├── volumes/",
        "    ├── security-groups/", "    └── network-interfaces/", "", "4 directories, 0 files"]
    out = sh.run("tree --json /us-east-1/ec2/instances").output
    assert (out["path"], out["depth"], out["limit"]) == ("/us-east-1/ec2/instances", 3, 20)
    assert (out["directories"], out["files"], out["links"], out["complete"], out["stopped"]) == (4, 1, 3, True, None)
    inst = out["children"][0]
    assert (inst["name"], inst["kind"], inst["detail"]) == ("i-0aaa", "resource", "stopped; t3.nano; web-1")
    vols = next(c for c in inst["children"] if c["name"] == "volumes")
    assert vols["path"] == "/us-east-1/ec2/instances/i-0aaa/volumes" and "detail" not in vols  # opened: its children say
    assert [(c["kind"], c["target"]) for c in vols["children"]] == [
        ("link", "/us-east-1/ec2/volumes/vol-0data"), ("link", "/us-east-1/ec2/volumes/vol-0root")]
    cut = sh.run("tree --json --limit 1 -L 1 /us-east-1/ec2/volumes").output
    assert cut["more"] == {"count": 2, "exact": True} and len(cut["children"]) == 1


def test_a_budget_that_runs_out_marks_what_was_not_read_and_exits_2(world):
    for i in range(6):
        world.instances[f"i-1{i:03d}"] = {**world.instances["i-0aaa"], "InstanceId": f"i-1{i:03d}"}
    sh, _ = shell(world, start="/")
    assert sh.run("ls /us-east-1/ec2/instances").ok   # the listing is cached; each record is a request
    sh.walk_budget = 3
    res = sh.run("tree /us-east-1/ec2/instances")
    assert not res.ok and res.status == 2
    assert "stopped early: request budget of 3 used up; listed to -L 1" in res.error and "[not listed]" in res.error
    lines = res.text.splitlines()
    assert len([x for x in lines if x.endswith("[not listed]")]) >= 3   # the instances whose turn never came
    assert lines[1:4] == ["├── i-0aaa/  stopped; t3.nano; web-1", "│   ├── metadata.json",   # read before the cut
                          "│   ├── volumes/  2 items  [not listed]"]
    assert lines[-3] == "└── i-1005/  stopped; t3.nano; web-1  [not listed]"
    assert all(f"i-1{i:03d}/" in res.text for i in range(6))             # every name of the level that was listed
    out = sh.run("tree --json /us-east-1/ec2/instances").output
    assert out["complete"] is False and out["stopped"] and any(c.get("not_listed") for c in out["children"])
    sh.walk_budget = 200
    assert sh.run("tree /us-east-1/ec2/instances").ok


def test_usage_errors_a_file_and_several_paths(world):
    sh, _ = shell(world, start="/")
    for line in ("tree -L 0 /", "tree -L deep /", "tree --limit -1 /"):
        res = sh.run(line)
        assert not res.ok and "needs a number" in res.error
    assert "Not a directory" in sh.run("tree /us-east-1/ec2/instances/i-0aaa/metadata.json").error
    assert "No such file or directory" in sh.run("tree /us-east-1/ec2/instances/i-none").error
    res = sh.run("tree -L 1 /us-east-1/ec2/instances /us-east-1/ec2/nope /us-east-1/ec2/volumes")
    assert not res.ok and "nope: No such file or directory" in res.error  # said, and the others are drawn
    assert res.text.count("\n\n/us-east-1/ec2/volumes\n") == 1 and res.text.startswith("/us-east-1/ec2/instances\n")
    assert "tree [-L LEVELS]" in sh.run("help").text
    sh.run("cd /us-east-1/ec2/instances/i-0aaa")
    assert sh.run("tree").text.splitlines()[:2] == ["/us-east-1/ec2/instances/i-0aaa", "├── metadata.json"]


def test_an_opened_resource_says_what_it_is_and_not_how_many_things_are_in_it(world):
    world.instances["i-0bare"] = {"InstanceId": "i-0bare", "Volumes": [], "SecurityGroupIds": []}  # nothing to say of it
    sh, _ = shell(world, start="/")
    lines = sh.run("tree /us-east-1/ec2/instances").text.splitlines()
    assert "└── i-0bare/" in lines and "    ├── metadata.json" in lines  # no "4 items" beside the name
    assert sh.run("ls -l /us-east-1/ec2/instances").text.splitlines()[2].split() == ["4", "items", "i-0bare/"]


def test_a_directory_that_cannot_be_listed_is_marked_and_the_rest_is_drawn(world):
    from fakes import client_error

    def denied(region, p):
        if p["TypeName"] == "AWS::EC2::Volume":
            raise client_error("AccessDeniedException", "not authorized to perform cloudformation:ListResources",
                               "ListResources")
        return world.list_resources(region, p)

    sh, f = shell(world, start="/")
    f.on("cloudcontrol", "ListResources", denied)
    res = sh.run("tree -L 2 /us-east-1/ec2")
    lines = res.text.splitlines()
    assert "├── volumes/  [could not list]" in lines
    assert "│   └── i-0aaa/  stopped; t3.nano; web-1" in lines and "    └── sg-0web/" in res.text  # the others
    assert not res.ok and res.status == 2 and res.error.startswith("/us-east-1/ec2/volumes: ")
    out = sh.run("tree --json -L 2 /us-east-1/ec2").output
    assert out["complete"] is False and [s["path"] for s in out["skipped"]] == ["/us-east-1/ec2/volumes"]
    res = sh.run("tree /us-east-1/ec2/volumes")  # PATH itself
    assert res.text.splitlines()[0] == "/us-east-1/ec2/volumes  [could not list]" and not res.ok
