"""What a resource is used by, and what it uses: roles and
instance profiles under /global/iam with `used-by/` and RoleLastUsed, KMS
keys listed natively so the ones pending deletion show, Lambda functions
linked to their role and VPC."""

from __future__ import annotations

import json

from fakes import ACCOUNT, client_error, make_shell

ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/app-ops-agent"
OTHER_ARN = f"arn:aws:iam::{ACCOUNT}:role/night-shift"
PROFILE_ARN = f"arn:aws:iam::{ACCOUNT}:instance-profile/web-profile"
POLICY_ARN = "arn:aws:iam::aws:policy/ReadOnlyAccess"
KEYS = {
    "11111111-1111-1111-1111-111111111111": {"KeyState": "Enabled", "KeyManager": "AWS", "Description": "Default key for ACM"},
    "22222222-2222-2222-2222-222222222222": {"KeyState": "PendingDeletion", "KeyManager": "CUSTOMER",
                                             "DeletionDate": "2026-11-16T00:00:00+00:00", "Description": "store key"},
}
ALIASES = [{"AliasName": "alias/aws/acm", "TargetKeyId": "11111111-1111-1111-1111-111111111111"},
           {"AliasName": "alias/store", "TargetKeyId": "22222222-2222-2222-2222-222222222222"},
           {"AliasName": "alias/aws/ebs"}]  # an AWS alias with no key yet
FUNCTIONS = {
    "us-east-1": {"orders-api": {"Role": ROLE_ARN, "VpcConfig": {"SecurityGroupIds": ["sg-prod"], "SubnetIds": ["subnet-pa"]},
                                 "LoggingConfig": {"LogGroup": "/custom/orders"}},
                  "nightly-report": {"Role": OTHER_ARN}},
    "us-west-2": {},
}


def world(f):
    def lst(r, p):
        t = p["TypeName"]
        if t == "AWS::Lambda::Function":
            return {"ResourceDescriptions": [{"Identifier": n, "Properties": json.dumps({"FunctionName": n, **v})}
                                             for n, v in FUNCTIONS.get(r, {}).items()]}
        if t == "AWS::IAM::Role":
            return {"ResourceDescriptions": [{"Identifier": n, "Properties": json.dumps({"RoleName": n})}
                                             for n in ("app-ops-agent", "night-shift")]}
        if t == "AWS::IAM::InstanceProfile":
            return {"ResourceDescriptions": [{"Identifier": "web-profile", "Properties": json.dumps({"InstanceProfileName": "web-profile"})}]}
        return {"ResourceDescriptions": []}

    def get(r, p):
        t, i = p["TypeName"], p["Identifier"]
        if t == "AWS::Lambda::Function" and i in FUNCTIONS.get(r, {}):
            return {"ResourceDescription": {"Identifier": i, "Properties": json.dumps({"FunctionName": i, **FUNCTIONS[r][i]})}}
        if t == "AWS::IAM::Role" and i in ("app-ops-agent", "night-shift"):
            props = {"RoleName": i, "Arn": f"arn:aws:iam::{ACCOUNT}:role/{i}", "Path": "/",
                     "ManagedPolicyArns": [POLICY_ARN], "Policies": [{"PolicyName": "inline", "PolicyDocument": {}}]}
            return {"ResourceDescription": {"Identifier": i, "Properties": json.dumps(props)}}
        if t == "AWS::IAM::InstanceProfile" and i == "web-profile":
            props = {"InstanceProfileName": i, "Arn": PROFILE_ARN, "Path": "/", "Roles": ["app-ops-agent"]}
            return {"ResourceDescription": {"Identifier": i, "Properties": json.dumps(props)}}
        raise client_error("ResourceNotFoundException", f"{i} not found", "GetResource")

    f.on("cloudcontrol", "ListResources", lst)
    f.on("cloudcontrol", "GetResource", get)
    f.on("iam", "GetRole", lambda r, p: {"Role": {
        "RoleName": p["RoleName"],
        "RoleLastUsed": {"LastUsedDate": "2026-11-01T10:00:00+00:00", "Region": "us-east-1"}
        if p["RoleName"] == "night-shift" else {}}})
    f.on("iam", "ListInstanceProfilesForRole", lambda r, p: {"InstanceProfiles": [
        {"InstanceProfileName": "web-profile", "Arn": PROFILE_ARN}] if p["RoleName"] == "app-ops-agent" else []})

    def describe_instances(r, p):
        arns = [v for flt in p.get("Filters", []) if flt["Name"] == "iam-instance-profile.arn" for v in flt["Values"]]
        if r == "us-east-1" and PROFILE_ARN in arns:
            return {"Reservations": [{"Instances": [{"InstanceId": "i-0aaa", "State": {"Name": "running"}}]}]}
        return {"Reservations": []}

    f.on("ec2", "DescribeInstances", describe_instances)
    f.on("kms", "ListKeys", lambda r, p: {"Keys": [{"KeyId": k, "KeyArn": f"arn:aws:kms:{r}:{ACCOUNT}:key/{k}"} for k in KEYS]
                                          if r == "us-east-1" else []})
    f.on("kms", "ListAliases", lambda r, p: {"Aliases": [a for a in ALIASES if not p.get("KeyId") or a.get("TargetKeyId") == p["KeyId"]]})

    def describe_key(r, p):
        k = p["KeyId"]
        if k not in KEYS:
            raise client_error("NotFoundException", f"Key '{k}' does not exist", "DescribeKey")
        return {"KeyMetadata": {"KeyId": k, "Arn": f"arn:aws:kms:{r}:{ACCOUNT}:key/{k}", **KEYS[k]}}

    f.on("kms", "DescribeKey", describe_key)
    f.on("kms", "GetKeyPolicy", lambda r, p: {"Policy": json.dumps({"Version": "2012-10-17", "Statement": []})})
    f.on("kms", "ListGrants", lambda r, p: {"Grants": [{"GrantId": "g1", "GranteePrincipal": "rds.us-east-1.amazonaws.com",
                                                        "Operations": ["Decrypt"]}]})


def shell(**kw):
    kw.setdefault("start", "/us-east-1")
    kw.setdefault("budget", 300)
    sh, f, out = make_shell(world, catalog=True, **kw)
    sh.startup()
    return sh, f


def ops(f, since=0):
    return [(s, r, op) for s, r, op, _ in f.calls[since:]]


# --- roles -------------------------------------------------------------------------------
def test_a_role_says_when_it_was_last_used_and_links_its_policies():
    sh, f = shell()
    doc = sh.run("cat /global/iam/roles/app-ops-agent/metadata.json").output
    assert doc["RoleLastUsed"] == {} and doc["ManagedPolicyArns"] == [POLICY_ARN]
    sh.run("cat /global/iam/roles/night-shift/metadata.json")
    rows = sh.run("ls -l /global/iam/roles").text.splitlines()[1:]
    w = len("last used 2026-11-01 in us-east-1")  # the names line up after the longest detail
    assert rows == [f"{'never used'.ljust(w)}  app-ops-agent/", "last used 2026-11-01 in us-east-1  night-shift/"]
    assert sh.run("ls -l /global/iam/roles/app-ops-agent/managed-policies").text.splitlines() == [
        "total 1", f"AWS managed  ReadOnlyAccess -> /global/iam/policies/{POLICY_ARN.replace('/', '%2F')}"]


def test_a_role_lists_what_runs_as_it_when_asked():
    """used-by/ is looked up when listed: the instance profiles holding the
    role, and the Lambda functions whose role it is, one listing per region
    (Cloud Control's function listing carries the role); the note says what
    was searched and how to grep for the rest."""
    sh, f = shell()
    assert sh.run("cd /global/iam/roles/app-ops-agent").ok
    n = len(f.calls)
    assert "not looked up yet  used-by/" in sh.run("ls -l").text
    assert ops(f, n) == []
    res = sh.run("ls -l used-by")
    assert res.ok, res.error
    lines = res.text.splitlines()
    assert lines[:3] == ["total 2",
                         "instance profile              web-profile -> /global/iam/instance-profiles/web-profile",
                         "Lambda function in us-east-1  orders-api -> /us-east-1/lambda/functions/orders-api"]
    assert lines[3] == ("(searched: instance profiles, and Lambda functions in all 2 regions. Not searched: "
                        "ECS task definitions, EventBridge rule targets, Step Functions state machines, "
                        "CodeBuild projects (grep -r the role ARN there))")
    assert [c for c in ops(f, n) if c[2] != "DescribeRegions"] == [
        ("iam", "us-east-1", "ListInstanceProfilesForRole"),
        ("cloudcontrol", "us-east-1", "ListResources"), ("cloudcontrol", "us-west-2", "ListResources")]
    assert "2 items  used-by/" in sh.run("ls -l").text
    assert sh.run("ls -l /global/iam/roles/night-shift/used-by").text.splitlines()[1] == \
        "Lambda function in us-east-1  nightly-report -> /us-east-1/lambda/functions/nightly-report"


    sh, f = shell()
    n = len(f.calls)
    res = sh.run("ls -l /global/iam/roles/app-ops-agent/used-by")
    assert res.ok and "Lambda functions in all 2 regions" in res.text
    listed = [r for s, r, op in ops(f, n) if s == "cloudcontrol" and op == "ListResources"]
    assert sorted(listed) == ["us-east-1", "us-west-2"]


# --- instance profiles --------------------------------------------------------------------
def test_an_instance_profile_links_its_roles_and_finds_its_instances():
    sh, f = shell()
    assert sh.run("ls /global/iam/instance-profiles/web-profile/roles").text == \
        "app-ops-agent -> /global/iam/roles/app-ops-agent"
    res = sh.run("ls -l /global/iam/instance-profiles/web-profile/used-by")
    assert res.ok, res.error
    assert res.text.splitlines() == ["total 1", "instance in us-east-1; running  i-0aaa -> /us-east-1/ec2/instances/i-0aaa",
                                     "(searched: instances in all 2 regions)"]
    filters = [p["Filters"] for s, _, op, p in f.calls if op == "DescribeInstances"]
    assert filters == [[{"Name": "iam-instance-profile.arn", "Values": [PROFILE_ARN]}]] * 2
    assert sh.run("readlink /us-east-1/lambda/functions/orders-api/role").text == "/global/iam/roles/app-ops-agent"


# --- kms ---------------------------------------------------------------------------------
def test_kms_lists_every_key_with_its_aliases_and_state():
    """ListKeys lists the keys pending deletion that Cloud Control leaves out;
    `ls -l` shows aliases from the listing and the state once a key was read."""
    sh, f = shell()
    n = len(f.calls)
    res = sh.run("ls -l kms/keys")
    assert ops(f, n) == [("kms", "us-east-1", "ListKeys"), ("kms", "us-east-1", "ListAliases")]  # every key has an alias
    assert res.text.splitlines() == ["total 2", "alias/aws/acm  11111111-1111-1111-1111-111111111111/",
                                     "alias/store    22222222-2222-2222-2222-222222222222/"]
    doc = sh.run("cat kms/keys/22222222-2222-2222-2222-222222222222/metadata.json").output
    assert doc["KeyState"] == "PendingDeletion" and doc["Aliases"] == ["alias/store"]
    rows = sh.run("ls -l kms/keys").text.splitlines()[1:]
    assert rows[1].startswith("alias/store; PendingDeletion on 2026-11-16; customer managed  2222")
    assert rows[0].split()[:1] == ["alias/aws/acm"] and rows[0].endswith("11111111-1111-1111-1111-111111111111/")  # not read yet: the listing's note
    assert sh.run("cat kms/keys/22222222-2222-2222-2222-222222222222/policy.json").output == {"Version": "2012-10-17", "Statement": []}
    grants = sh.run("cat kms/keys/22222222-2222-2222-2222-222222222222/grants.json").output
    assert grants["Grants"][0]["GranteePrincipal"] == "rds.us-east-1.amazonaws.com"
    assert "kms/" not in (sh.run("ls /us-west-2").text or "") and "kms/" in sh.run("ls").text
    res = sh.run("cat kms/keys/33333333-3333-3333-3333-333333333333/metadata.json")
    assert not res.ok and "No such file or directory" in res.error


def test_a_key_without_an_alias_shows_its_state_in_the_listing():
    def setup(f):
        world(f)
        f.on("kms", "ListAliases", lambda r, p: {"Aliases": [a for a in ALIASES if a["AliasName"] != "alias/store"
                                                            and (not p.get("KeyId") or a.get("TargetKeyId") == p["KeyId"])]})

    sh, f, _ = make_shell(setup, catalog=True, start="/us-east-1", budget=300)
    sh.startup()
    n = len(f.calls)
    res = sh.run("ls -l kms/keys")
    assert ops(f, n) == [("kms", "us-east-1", "ListKeys"), ("kms", "us-east-1", "ListAliases"), ("kms", "us-east-1", "DescribeKey")]
    assert res.text.splitlines()[2].startswith("PendingDeletion on 2026-11-16; customer managed  2222")
    n = len(f.calls)
    assert sh.run("cat kms/keys/22222222-2222-2222-2222-222222222222/metadata.json").output["Aliases"] == []
    assert ops(f, n) == []  # remembered from the listing


# --- batch ---------------------------------------------------------------------------------
def test_batch_lists_deregistered_job_definitions_too():
    """Cloud Control lists ACTIVE job definitions only; DescribeJobDefinitions
    lists the INACTIVE ones AWS has not removed yet."""
    arn = f"arn:aws:batch:us-east-1:{ACCOUNT}:job-definition/meter-export:2"

    def setup(f):
        world(f)
        f.on("batch", "DescribeJobDefinitions", lambda r, p: {"jobDefinitions": [
            {"jobDefinitionName": "meter-export", "revision": 2, "status": "INACTIVE", "type": "container",
             "jobDefinitionArn": arn, "containerProperties": {"image": "x"}}]
            if r == "us-east-1" and (not p.get("jobDefinitions") or arn in p["jobDefinitions"]) else []})

    sh, f, _ = make_shell(setup, catalog=True, start="/us-east-1", budget=300)
    sh.startup()
    assert sh.run("ls -l batch/job-definitions").text.splitlines() == [
        "total 1", "INACTIVE; container  meter-export:2/",
        "(INACTIVE: deregistered; AWS removes it within 180 days, and it still counts until then)"]
    doc = sh.run("cat batch/job-definitions/meter-export:2/metadata.json").output
    assert doc["status"] == "INACTIVE" and doc["jobDefinitionArn"] == arn
    assert "identifier: " + arn in sh.run("stat batch/job-definitions/meter-export:2").text
    assert "batch/" in sh.run("ls").text


# --- lambda --------------------------------------------------------------------------------
def test_a_function_links_its_role_log_group_and_vpc():
    sh, f = shell()
    assert sh.run("cd lambda/functions/orders-api").ok
    assert sh.run("ls").text.splitlines() == ["metadata.json", "role -> /global/iam/roles/app-ops-agent",
                                              "log-group -> /us-east-1/logs/log-groups/%2Fcustom%2Forders",
                                              "security-groups/", "subnets/"]
    assert sh.run("ls security-groups").text == "sg-prod -> /us-east-1/ec2/security-groups/sg-prod"
    assert sh.run("ls subnets").text == "subnet-pa -> /us-east-1/ec2/subnets/subnet-pa"
    assert sh.run("readlink ../nightly-report/log-group").text == "/us-east-1/logs/log-groups/%2Faws%2Flambda%2Fnightly-report"
