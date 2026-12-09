"""serverlessrepo/: SAR applications, and who their policy shares them with (offline)."""

from __future__ import annotations

from botocore.exceptions import EndpointConnectionError

from fakes import ACCOUNT, client_error, make_shell

APP = f"arn:aws:serverlessrepo:us-east-1:{ACCOUNT}:applications/vera3-bridge-179413935210573"
SUMMARY = {"ApplicationId": APP, "Name": "vera3-bridge-179413935210573", "Author": "vera3",
           "Description": "Bridges vendor webhooks into the event bus", "CreationTime": "2026-11-08T17:00:00.000Z"}
PUBLIC = {"Statements": [{"StatementId": "public", "Principals": ["*"], "Actions": ["Deploy"],
                          "PrincipalOrgIDs": []}]}


def world(f):
    def list_apps(r, p):
        if r == "us-west-2":
            raise EndpointConnectionError(endpoint_url="https://serverlessrepo.us-west-2.amazonaws.com/")
        return {"Applications": [SUMMARY]}

    def get_app(r, p):
        if p["ApplicationId"] != APP:
            raise client_error("NotFoundException", "no such application", "GetApplication", 404)
        return {**SUMMARY, "Version": {"SemanticVersion": "1.0.0"}, "ResponseMetadata": {}}

    f.on("serverlessrepo", "ListApplications", list_apps)
    f.on("serverlessrepo", "GetApplication", get_app)
    f.on("serverlessrepo", "GetApplicationPolicy", lambda r, p: {**PUBLIC, "ResponseMetadata": {}})
    f.on("cloudcontrol", "ListResources", lambda r, p: {"ResourceDescriptions": []})


def shell():
    sh, f, _ = make_shell(world, start="/us-east-1", budget=300, catalog=True)
    sh.startup()
    return sh, f


def test_an_application_is_listed_by_name_with_its_policy():
    sh, f = shell()
    assert "serverlessrepo/" in sh.run("ls").text.splitlines()
    res = sh.run("ls -l serverlessrepo/applications")
    assert res.ok, res.error
    assert "vera3-bridge-179413935210573" in res.text and "vera3; Bridges vendor webhooks" in res.text
    assert sh.run("ls serverlessrepo/applications/vera3-bridge-179413935210573").text.splitlines() == [
        "metadata.json", "policy.json"]
    pol = sh.run("cat serverlessrepo/applications/vera3-bridge-179413935210573/policy.json")
    assert pol.ok, pol.error
    assert pol.output == PUBLIC
    meta = sh.run("cat serverlessrepo/applications/vera3-bridge-179413935210573/metadata.json")
    assert meta.output["Version"] == {"SemanticVersion": "1.0.0"} and "ResponseMetadata" not in meta.output


def test_a_public_application_is_found_by_grep_and_by_its_arn():
    sh, f = shell()
    res = sh.run("grep -rl '\"\\*\"' /us-east-1/serverlessrepo")
    assert res.ok, res.error
    assert res.text == "/us-east-1/serverlessrepo/applications/vera3-bridge-179413935210573/policy.json"
    res = sh.run("find / -name 'vera3-*'")
    assert "/us-east-1/serverlessrepo/applications/vera3-bridge-179413935210573" in res.text.splitlines()


def test_a_region_without_the_service_hides_its_directory():
    sh, f = shell()
    assert "serverlessrepo/" not in (sh.run("ls /us-west-2").text or "").splitlines()
    assert "serverlessrepo/" in sh.run("ls -a /us-west-2").text.splitlines()
    res = sh.run("ls /us-west-2/serverlessrepo")
    assert res.ok and res.text is None, (res.error, res.text)
