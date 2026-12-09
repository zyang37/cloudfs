"""A directory too large for its listing to reach the end.

A pattern or a search over such a directory never answers "none" from the
part that was listed: where the service can search by name prefix
(ResourceDef.search: log groups) it is asked, one request, and the name is
found wherever it is; elsewhere the command says how much it looked at."""

from __future__ import annotations

import json

import pytest

from cloudfs.services import all_services, logs
from fakes import client_error, make_shell

LOG_GROUP, FUNCTION = "AWS::Logs::LogGroup", "AWS::Lambda::Function"
GROUPS = [f"/aws/lambda/fleet-{i:04d}" for i in range(250)] + ["zz-app-api", "zz-app-worker", "zz-batch"]
FUNCTIONS = [f"fn-{i:04d}" for i in range(250)] + ["zz-report"]
HOW = "ls --next lists on, and an exact name always works"


def world(groups=GROUPS, functions=FUNCTIONS, per=10):
    """Cloud Control lists `per` names a page; DescribeLogGroups filters by prefix."""
    def setup(f):
        names = {LOG_GROUP: groups, FUNCTION: functions}

        def list_resources(r, p):
            all_ = names.get(p["TypeName"], [])
            start = int(p.get("NextToken") or 0)
            out = {"ResourceDescriptions": [{"Identifier": n, "Properties": json.dumps({"Name": n})}
                                            for n in all_[start:start + per]]}
            if start + per < len(all_):
                out["NextToken"] = str(start + per)
            return out

        def describe_log_groups(r, p):
            hits = sorted(g for g in groups if g.startswith(p["logGroupNamePrefix"]))
            start, limit = int(p.get("nextToken") or 0), p.get("limit", 50)
            out = {"logGroups": [{"logGroupName": g} for g in hits[start:start + limit]]}
            if start + limit < len(hits):
                out["nextToken"] = str(start + limit)
            return out

        def get_resource(r, p):
            if p["Identifier"] not in names.get(p["TypeName"], []):
                raise client_error("ResourceNotFoundException", "not found", "GetResource")
            return {"ResourceDescription": {"Identifier": p["Identifier"],
                                            "Properties": json.dumps({"Name": p["Identifier"]})}}

        f.on("cloudcontrol", "ListResources", list_resources)
        f.on("cloudcontrol", "GetResource", get_resource)
        f.on("logs", "DescribeLogGroups", describe_log_groups)

    sh, f, out = make_shell(setup, catalog=True, start="/us-east-1", budget=60)
    sh.restore("/us-east-1")
    return sh, f


def searches(f) -> list[str]:
    return [p["logGroupNamePrefix"] for s, _, op, p in f.calls if (s, op) == ("logs", "DescribeLogGroups")]


def test_the_listing_of_a_large_directory_stops_short_and_says_so():
    sh, f = world()
    res = sh.run("ls logs/log-groups")
    assert res.text.splitlines()[-1] == "… more entries not loaded (showing the first 100; ls --next for more)"
    assert "zz-app-api/" not in res.text and searches(f) == []


def test_a_pattern_finds_a_name_the_listing_never_reached():
    """A literal log-group prefix can match beyond the first page."""
    sh, f = world()
    res = sh.run("ls -d 'logs/log-groups/zz-app-*'")
    assert res.ok and res.text.splitlines() == ["logs/log-groups/zz-app-api/", "logs/log-groups/zz-app-worker/"]
    assert searches(f) == ["zz-app-"]                       # one request, by the pattern's literal start
    res = sh.run("ls -d '/us-east-1/logs/log-groups/%2Faws%2Flambda%2Ffleet-024?'")   # an escaped name: unescaped to ask
    assert res.ok and len(res.text.splitlines()) == 10 and searches(f)[-1] == "/aws/lambda/fleet-024"
    res = sh.run("cat 'logs/log-groups/zz-b*/metadata.json'")                           # any command that takes a glob
    assert res.path == "/us-east-1/logs/log-groups/zz-batch/metadata.json"


def test_no_match_after_the_service_was_asked_is_no_such_file():
    sh, f = world()
    res = sh.run("ls -d 'logs/log-groups/nothing-*'")
    assert not res.ok and res.error == "/us-east-1/logs/log-groups/nothing-*: No such file or directory"
    assert searches(f) == ["nothing-"]                      # asked, and the answer covers the whole directory


def test_a_pattern_with_no_literal_start_is_matched_against_what_was_listed_and_says_so():
    sh, f = world()
    res = sh.run("ls -d 'logs/log-groups/*fleet-000?'")
    assert len(res.text.splitlines()) == 10 and not res.ok and res.status == 2
    assert res.error == ("/us-east-1/logs/log-groups: the pattern was matched against its first 100 entries only; "
                         f"it has more that were not listed ({HOW})")
    res = sh.run("ls -d 'logs/log-groups/*-worker'")         # it exists, beyond what was listed
    assert not res.ok and res.text is None
    assert res.error == ("logs/log-groups/*-worker: no match in the first 100 entries of /us-east-1/logs/log-groups, "
                         f"and it has more that were not listed ({HOW})")
    assert "No such file" not in res.error and searches(f) == []


def test_a_type_without_a_name_search_never_answers_none_from_a_partial_listing():
    sh, f = world()
    res = sh.run("ls -d 'lambda/functions/zz-*'")
    assert res.error == ("lambda/functions/zz-*: no match in the first 100 entries of /us-east-1/lambda/functions, "
                         f"and it has more that were not listed ({HOW})")
    res = sh.run("ls -d 'lambda/functions/fn-000*'")
    assert len(res.text.splitlines()) == 10 and res.error.startswith(
        "/us-east-1/lambda/functions: the pattern was matched against its first 100 entries only")
    for _ in range(3):                                       # `ls --next` lists on, and the pattern sees more
        sh.run("ls --next lambda/functions")
    res = sh.run("ls -d 'lambda/functions/fn-012*'")
    assert len(res.text.splitlines()) == 10


def test_a_directory_listed_to_its_end_is_matched_as_before():
    sh, f = world(groups=["a-1", "a-2", "b-1"], functions=["f1"])
    res = sh.run("ls -d 'logs/log-groups/a-*'")
    assert res.ok and res.text.splitlines() == ["logs/log-groups/a-1/", "logs/log-groups/a-2/"] and searches(f) == []
    res = sh.run("ls -d 'logs/log-groups/c-*'")
    assert res.error == "/us-east-1/logs/log-groups/c-*: No such file or directory" and searches(f) == []


def test_find_by_name_reaches_the_whole_directory_where_the_service_can_search():
    sh, f = world()
    res = sh.run("find logs/log-groups -name 'zz-app-*'")
    assert res.ok and res.text.splitlines() == ["logs/log-groups/zz-app-api", "logs/log-groups/zz-app-worker"]
    assert res.output["complete"] is True and res.output["partial"] == [] and searches(f) == ["zz-app-"]
    res = sh.run("find logs/log-groups -name 'nothing-*'")
    assert res.ok and res.text is None and res.output["complete"] is True      # asked: there is none
    res = sh.run("find logs/log-groups -name '/aws/lambda/fleet-000*'")          # some listed, the search finds the same
    assert res.ok and len(res.text.splitlines()) == 10 and len(set(res.text.splitlines())) == 10


def test_find_that_could_not_search_a_whole_directory_says_so_and_exits_2():
    sh, f = world()
    res = sh.run("find logs/log-groups -name '*-worker'")    # no literal start to ask the service with
    assert res.text is None and not res.ok and res.status == 2
    assert res.error == (f"logs/log-groups: only its first 100 entries were searched; it has more that were not "
                         f"listed ({HOW})")
    assert res.output["complete"] is False and res.output["partial"] == [
        {"path": "/us-east-1/logs/log-groups", "searched": 100}]
    res = sh.run("find lambda/functions -name 'zz-*'")       # a type without a name search
    assert res.error.startswith("lambda/functions: only its first 100 entries were searched") and res.status == 2
    res = sh.run("find logs/log-groups -iname 'ZZ-APP-*'")   # -iname cannot be asked of the service either
    assert res.error.startswith("logs/log-groups: only its first 100 entries were searched")


def test_grep_r_over_a_partly_listed_directory_says_so():
    sh, f = world()
    sh.walk_budget = 400
    res = sh.run("grep -rl zz-app logs/log-groups")
    assert not res.ok and res.status == 2
    assert res.error == (f"logs/log-groups: only its first 100 entries were searched; it has more that were not "
                         f"listed ({HOW})")


def test_more_names_than_one_search_brings_back_is_said_too():
    many = [f"svc-{i:04d}" for i in range(260)]
    sh, f = world(groups=many)
    res = sh.run("ls -d 'logs/log-groups/svc-*'")
    assert len(res.text.splitlines()) == logs.SEARCH_PAGES * 50 == 200 and not res.ok
    assert res.error.startswith("/us-east-1/logs/log-groups: the pattern was matched against its first 200 entries only")
    assert len(searches(f)) == logs.SEARCH_PAGES


def test_a_search_that_fails_falls_back_to_the_listing_and_says_it_was_partial():
    sh, f = world()
    f.on("logs", "DescribeLogGroups",
         lambda r, p: (_ for _ in ()).throw(client_error("AccessDeniedException", "no", "DescribeLogGroups", 403)))
    res = sh.run("ls -d 'logs/log-groups/zz-app-*'")
    assert res.error.startswith("logs/log-groups/zz-app-*: no match in the first 100 entries of ")
    res = sh.run("find logs/log-groups -name 'zz-app-*'")
    assert res.error.startswith("logs/log-groups: only its first 100 entries were searched")


def test_the_logs_service_declares_its_one_native_read():
    (svc,) = [s for s in all_services() if s.name == "logs"]
    assert svc.operations == {("logs", "DescribeLogGroups")}
    assert [c.category for c in svc.categories] == ["log-groups", "metric-filters", "destinations", "deliveries",
                                                      "resource-policies", "account-policies"]
    assert svc.category("log-groups").search is logs.search_log_groups
    sh, f = world()
    with pytest.raises(Exception, match="not allowed"):
        sh.ctx.call("logs", "us-east-1", "delete_log_group", logGroupName="x")
