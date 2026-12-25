"""undo: the reverse of a completed action, planned as ordinary actions (write/undo.py),
from the journal read as a history (write/history.py) and the identities in it (write/identity.py).

The cloud is fakes.FakeCloudControl with `shaped` ids (a resource made again gets another id)
and `strict` references (a create that names what is gone fails, and so does a delete of what
is still named), so an order that would not work on AWS does not work here either. Each test
checks what the cloud holds afterwards, not only that the requests succeeded."""

from __future__ import annotations

import json

from fakes import ACCOUNT, make_shell, make_write_shell
from schema_examples import example

from cloudfs.write import template as tpl
from cloudfs.write.history import ASSOCIATION, ATTRIBUTE, LIFECYCLE, REFERENCE, RELEASE, Edge

R = "us-east-1"
VPC, SUBNET, GROUP, INSTANCE, QUEUE = ("AWS::EC2::VPC", "AWS::EC2::Subnet", "AWS::EC2::SecurityGroup",
                                       "AWS::EC2::Instance", "AWS::SQS::Queue")


GONE = object()   # in `changed`: take the setting away


def world(tmp_path, resources=None, **kw):
    sh, cloud, out = make_write_shell(tmp_path, resources, **kw)
    cloud.shaped = cloud.strict = True
    return sh, cloud, out


def restarted(tmp_path, cloud, **kw):
    """Another cloudfs process: the same plan on disk, the same cloud, nothing in memory."""
    sh, again, out = make_write_shell(tmp_path, **kw)
    for name in ("resources", "requests", "by_client_token", "issued", "script", "sent", "shaped", "strict", "polls"):
        setattr(again, name, getattr(cloud, name))
    return sh, again, out


def say(sh, out, line: str) -> str:
    out.truncate(0)
    out.seek(0)
    sh.emit(sh.run(line))
    return out.getvalue()


def dump(settings: dict) -> str:
    return "".join(f"{k}: {json.dumps(v)}\n" for k, v in settings.items())


def planned(sh, line: str) -> dict:
    res = sh.run(f"{line} --json")
    assert res.ok, res.error
    return res.output["action"] if "action" in res.output else res.output["actions"][0]


def made(sh, where: str, **settings) -> str:
    """Plan a create at `where` with these settings, push it, and return the new resource's id."""
    action = planned(sh, f"new {where}")
    (sh.write.store.dir / action["file"]).write_text(dump(settings))
    return pushed(sh, action["id"])


def edited(sh, path: str, **settings) -> int:
    """Plan an update of `path` that sets these (GONE: takes one away); the action's number."""
    action = planned(sh, f"update {path}")
    store = sh.write.store
    f = store.dir / action["file"]
    now, _ = tpl.fill(tpl.parse(f.read_text()), store.get_side(action["id"], "base.json"))
    f.write_text(dump({k: v for k, v in {**now, **settings}.items() if v is not GONE}))
    return action["id"]


def changed(sh, path: str, **settings) -> int:
    number = edited(sh, path, **settings)
    pushed(sh, number)
    return number


def removed(sh, path: str) -> int:
    number = planned(sh, f"rm {path}")["id"]
    pushed(sh, number)
    return number


def pushed(sh, *numbers: int) -> str:
    """Push (the named actions, or every valid one), all of which must succeed; the last one's identifier."""
    res = sh.run("push " + " ".join(map(str, numbers)))
    assert res.ok, (res.error, res.output)
    return sh.write.store.get(res.output["results"][-1]["id"]).identifier


def undo(sh, number: int) -> list[dict]:
    """`undo N`: the steps it staged."""
    res = sh.run(f"undo {number} --json")
    assert res.ok, res.error
    return res.output["steps"]


def refused(sh, number: int) -> str:
    """`undo N`, which must be refused and must stage nothing: why."""
    before = [a.id for a in sh.write.store.actions()]
    res = sh.run(f"undo {number}")
    assert not res.ok and [a.id for a in sh.write.store.actions()] == before
    return res.error


def shape(steps: list[dict]) -> list[tuple]:
    return [(s["action"]["id"], s["kind"], s["undoes"]) for s in steps]


def has(cloud, type_name: str) -> dict[str, dict]:
    """What the cloud holds of a type: identifier -> properties."""
    return {i: props for (_, t, i), props in cloud.resources.items() if t == type_name}


def url(name: str) -> str:
    return f"https://sqs.{R}.amazonaws.com/{ACCOUNT}/{name}"


def queue(name: str, **more):
    return {(R, QUEUE, url(name)): {"QueueName": name, "QueueUrl": url(name), "Arn": f"arn:aws:sqs:{R}:{ACCOUNT}:{name}",
                                    "VisibilityTimeout": 30, **more}}


def network(sh):
    """Actions 1 to 4: a VPC, a subnet and a security group in it, an instance in both."""
    vpc = made(sh, "ec2/vpcs", CidrBlock="10.0.0.0/16")
    subnet = made(sh, "ec2/subnets", VpcId=vpc, CidrBlock="10.0.1.0/24")
    group = made(sh, "ec2/security-groups", GroupDescription="web", VpcId=vpc)
    instance = made(sh, "ec2/instances", ImageId="ami-12345678", SubnetId=subnet, SecurityGroupIds=[group])
    return vpc, subnet, group, instance


# --- one operation, one reverse ---------------------------------------------------
def test_a_create_is_undone_by_a_delete(tmp_path):
    sh, cloud, out = world(tmp_path, queue("keep"))
    made(sh, "sqs/orders", VisibilityTimeout=45)
    text = say(sh, out, "undo 1")
    assert text == ("Compensation plan for [1] new /us-east-1/sqs/orders:\n\n"
                    "  [2]  DELETE  /us-east-1/sqs/orders  undoes 1\n\n"
                    "1 action staged (status lists them; push sends them, in this order).\n")
    a = sh.write.store.get(2)
    assert (a.verb, a.op, a.state, a.undoes, a.needs, a.identifier) == ("rm", "delete", "valid", [1], [], url("orders"))
    assert "# undoes: action 1" in (sh.write.store.dir / a.file).read_text()
    assert sh.write.store.journal_lines()[-1].items() >= {"what": "undo", "id": 1, "staged": [2]}.items()
    assert cloud.writes() == ["CREATE"]                      # undo plans; only push sends
    pushed(sh)
    assert list(has(cloud, QUEUE)) == [url("keep")]          # the queue it made is gone, the other is untouched


def test_a_delete_is_undone_by_a_create_from_the_reading_taken_before_it(tmp_path):
    tags = [{"Key": "team", "Value": "a"}]
    sh, cloud, out = world(tmp_path, queue("old", VisibilityTimeout=45, Tags=tags))
    removed(sh, "sqs/old")
    assert has(cloud, QUEUE) == {}
    (step,) = undo(sh, 1)
    a = sh.write.store.get(2)
    assert (step["kind"], a.verb, a.op, a.state, a.undoes) == ("create", "new", "create", "valid", [1])
    assert a.path == "/us-east-1/sqs"                         # planned in the type's directory, as `new sqs`
    assert tpl.fill(tpl.parse((sh.write.store.dir / a.file).read_text()))[0] == {
        "QueueName": "old", "VisibilityTimeout": 45, "Tags": tags}   # what it had, without what AWS set
    pushed(sh)
    assert has(cloud, QUEUE)[url("old")] == {"QueueName": "old", "VisibilityTimeout": 45, "Tags": tags,
                                             "QueueUrl": url("old"), "Arn": f"arn:aws:sqs:{R}:{ACCOUNT}:old"}
    assert sh.write.store.get(2).path == "/us-east-1/sqs/old"


def test_an_update_is_undone_by_putting_the_values_back(tmp_path):
    sh, cloud, out = world(tmp_path, queue("orders", Tags=[{"Key": "team", "Value": "a"}]))
    changed(sh, "sqs/orders", VisibilityTimeout=45, DelaySeconds=5, Tags=GONE)   # replaced, added, removed
    text = say(sh, out, "undo 1")
    assert "[2]  UPDATE  /us-east-1/sqs/orders  undoes 1" in text
    for line in ("replace /VisibilityTimeout: 45 -> 30 (in place)", "remove /DelaySeconds (was 5) (in place)",
                 'add /Tags: [{"Key": "team", "Value": "a"}] (in place)'):
        assert line in text
    pushed(sh)
    assert has(cloud, QUEUE)[url("orders")] == queue("orders", Tags=[{"Key": "team", "Value": "a"}])[(R, QUEUE, url("orders"))]


def test_undo_takes_one_succeeded_action_by_its_number(tmp_path):
    sh, cloud, out = world(tmp_path, queue("orders"))
    planned(sh, "rm sqs/orders")
    assert say(sh, out, "undo") == "undo: usage: undo N\n" and say(sh, out, "undo 1 2") == "undo: usage: undo N\n"
    assert say(sh, out, "undo x") == "undo: x: not an action's number (status lists them)\n"
    assert say(sh, out, "undo 9") == "undo: no action 9 (status lists them)\n"
    assert say(sh, out, "undo 1") == ("undo: 1 is valid: undo reverses a change that was made, and only a succeeded "
                                      "action made one (drop 1 takes it out of the plan)\n")
    pushed(sh)
    assert say(sh, out, "undo op-001").startswith("Compensation plan for [1] rm /us-east-1/sqs/orders:")
    assert cloud.writes() == ["DELETE"]


# --- what depends on it goes with it ------------------------------------------------
def test_everything_built_on_a_resource_is_deleted_before_it_in_an_order_that_works(tmp_path):
    sh, cloud, out = world(tmp_path, queue("unrelated"))
    vpc, subnet, group, instance = network(sh)
    made(sh, "ec2/vpcs", CidrBlock="10.1.0.0/16")             # 5: another VPC, nothing to do with the first
    text = say(sh, out, "undo 1")
    lines = text.splitlines()
    assert lines[0] == f"Compensation plan for [1] new /us-east-1/ec2/vpcs/{vpc}:" and lines[1] == ""
    assert [line.split() for line in lines[2:6]] == [                       # each after what refers to it
        ["[6]", "DELETE", f"/us-east-1/ec2/instances/{instance}", "undoes", "4"],
        ["[7]", "DELETE", f"/us-east-1/ec2/security-groups/{group}", "undoes", "3"],
        ["[8]", "DELETE", f"/us-east-1/ec2/subnets/{subnet}", "undoes", "2"],
        ["[9]", "DELETE", f"/us-east-1/ec2/vpcs/{vpc}", "undoes", "1"]]
    assert lines[6:] == ["", "4 actions staged (status lists them; push sends them, in this order)."]
    assert [sh.write.store.get(n).needs for n in (6, 7, 8, 9)] == [[], [6], [6], [7, 8]]
    pushed(sh)                                                # the strict cloud refuses any other order
    assert [s["Operation"] for s in cloud.sent[5:]] == ["DELETE"] * 4
    assert len(has(cloud, VPC)) == 1 and vpc not in has(cloud, VPC)   # the other VPC and the queue are untouched
    assert not has(cloud, SUBNET) and not has(cloud, GROUP) and not has(cloud, INSTANCE) and has(cloud, QUEUE)


def test_only_what_refers_to_the_resource_goes_not_everything_made_after_it(tmp_path):
    sh, cloud, out = world(tmp_path)
    vpc, subnet, group, instance = network(sh)
    assert shape(undo(sh, 3)) == [(5, "delete", [4]), (6, "delete", [3])]    # the group: the instance uses it
    pushed(sh)
    assert list(has(cloud, VPC)) == [vpc] and list(has(cloud, SUBNET)) == [subnet]   # the subnet does not
    assert not has(cloud, GROUP) and not has(cloud, INSTANCE)


def test_a_reference_an_update_made_is_taken_back_and_the_resource_stays(tmp_path):
    old, inst = "sg-0aaaaaaaaaaaaaaa1", "i-0bbbbbbbbbbbbbbb2"
    sh, cloud, out = world(tmp_path, {
        (R, GROUP, old): {"GroupDescription": "old", "Id": old, "GroupId": old},
        (R, INSTANCE, inst): {"InstanceId": inst, "ImageId": "ami-12345678", "InstanceType": "t3.micro",
                              "SecurityGroupIds": [old]}})
    group = made(sh, "ec2/security-groups", GroupDescription="new")           # 1
    changed(sh, f"ec2/instances/{inst}", SecurityGroupIds=[group])            # 2: an instance that was there before
    text = say(sh, out, "undo 1")
    assert f"  [3]  UPDATE  /us-east-1/ec2/instances/{inst}" in text and "undoes 2" in text
    assert f'replace /SecurityGroupIds: ["{group}"] -> ["{old}"] (maybe re-create)' in text   # the schema's word for it
    assert f"  [4]  DELETE  /us-east-1/ec2/security-groups/{group}  undoes 1" in text
    assert sh.write.store.get(4).needs == [3]
    pushed(sh)
    assert has(cloud, INSTANCE) == {inst: {"InstanceId": inst, "ImageId": "ami-12345678", "InstanceType": "t3.micro",
                                           "SecurityGroupIds": [old]}}        # as it was, and still there
    assert list(has(cloud, GROUP)) == [old]


def test_only_the_properties_that_made_the_reference_are_put_back(tmp_path):
    old, inst = "sg-0aaaaaaaaaaaaaaa1", "i-0bbbbbbbbbbbbbbb2"
    sh, cloud, out = world(tmp_path, {
        (R, GROUP, old): {"GroupDescription": "old", "Id": old, "GroupId": old},
        (R, INSTANCE, inst): {"InstanceId": inst, "ImageId": "ami-12345678", "InstanceType": "t3.micro",
                              "SecurityGroupIds": [old]}})
    group = made(sh, "ec2/security-groups", GroupDescription="new")
    changed(sh, f"ec2/instances/{inst}", SecurityGroupIds=[group], InstanceType="t3.large")   # one action, two changes
    undo(sh, 1)
    pushed(sh)
    assert has(cloud, INSTANCE)[inst]["SecurityGroupIds"] == [old]
    assert has(cloud, INSTANCE)[inst]["InstanceType"] == "t3.large"           # not what tied it to the group


def test_a_reference_nothing_in_the_journal_made_is_a_conflict(tmp_path):
    old, inst = "sg-0aaaaaaaaaaaaaaa1", "i-0bbbbbbbbbbbbbbb2"
    sh, cloud, out = world(tmp_path, {
        (R, GROUP, old): {"GroupDescription": "old", "Id": old, "GroupId": old},
        (R, INSTANCE, inst): {"InstanceId": inst, "ImageId": "ami-12345678", "SecurityGroupIds": [old]}})
    group = made(sh, "ec2/security-groups", GroupDescription="new")
    changed(sh, f"ec2/instances/{inst}", SecurityGroupIds=[group])            # 2
    changed(sh, f"ec2/instances/{inst}", SecurityGroupIds=[old])              # 3: moved back
    cloud.resources[(R, INSTANCE, inst)]["SecurityGroupIds"] = [group]        # and moved again by someone else
    why = refused(sh, 1)
    assert why == (f"/us-east-1/ec2/instances/{inst} refers to /us-east-1/ec2/security-groups/{group} (in "
                   "SecurityGroupIds), and no action in this journal made that reference, so undo cannot tell what "
                   "to put back there. Change it there first")


def test_a_tag_that_names_a_resource_is_a_label_not_a_dependency(tmp_path):
    sh, cloud, out = world(tmp_path)
    vpc = made(sh, "ec2/vpcs", CidrBlock="10.0.0.0/16")
    made(sh, "sqs/orders", Tags=[{"Key": "vpc", "Value": vpc}])
    assert Edge(2, 1, ASSOCIATION, ("Tags", "Value")) in sh.write.engine.history().edges
    assert shape(undo(sh, 1)) == [(3, "delete", [1])]                         # the queue is not touched
    pushed(sh)
    assert not has(cloud, VPC) and has(cloud, QUEUE)[url("orders")]["Tags"] == [{"Key": "vpc", "Value": vpc}]


def test_a_reference_from_outside_the_journal_that_the_cache_knows_is_said(tmp_path):
    point = "fsap-0aaaaaaaaaaaaaaa1"
    sh, cloud, out = world(tmp_path, catalog=True)
    fs = made(sh, "efs/file-systems", Encrypted=True)
    cloud.resources[(R, "AWS::EFS::AccessPoint", point)] = {"AccessPointId": point, "FileSystemId": fs}   # not by cloudfs
    for path in (f"efs/file-systems/{fs}", f"efs/access-points/{point}"):
        assert sh.run(f"cat {path}/metadata.json").ok          # read once: now in the cache `rel` works from
    text = say(sh, out, "undo 1")
    assert f"[2]  DELETE  /us-east-1/efs/file-systems/{fs}  undoes 1" in text
    assert (f"note: the cache also shows /us-east-1/efs/access-points/{point} referring to it, by no action of this "
            "journal: unless AWS removes that with it, the delete fails and changes nothing") in text
    assert "failed: Directory not empty" in say(sh, out, "push")   # and so it does: nothing is changed
    assert list(has(cloud, "AWS::EFS::FileSystem")) == [fs]


def test_two_resources_that_refer_to_each_other_are_reported_not_untangled(tmp_path):
    sh, cloud, out = world(tmp_path)
    a = made(sh, "ec2/security-groups", GroupDescription="a")
    b = made(sh, "ec2/security-groups", GroupDescription="b",
             SecurityGroupIngress=[{"IpProtocol": "tcp", "SourceSecurityGroupId": a}])
    changed(sh, f"ec2/security-groups/{a}", SecurityGroupIngress=[{"IpProtocol": "tcp", "SourceSecurityGroupId": b}])
    why = refused(sh, 1)
    assert why.startswith("these depend on each other, and undo does not break a cycle: ") and a in why and b in why


# --- other changes are kept, or reversed with it, or in the way ---------------------
def test_a_later_change_to_another_property_is_kept(tmp_path):
    sh, cloud, out = world(tmp_path, queue("orders"))
    changed(sh, "sqs/orders", VisibilityTimeout=60)          # 1
    changed(sh, "sqs/orders", DelaySeconds=5)                 # 2
    assert shape(undo(sh, 1)) == [(3, "update", [1])]
    assert [c["op"] for c in sh.write.store.get(3).changes] == [{"op": "replace", "path": "/VisibilityTimeout", "value": 30}]
    pushed(sh)
    props = has(cloud, QUEUE)[url("orders")]
    assert (props["VisibilityTimeout"], props["DelaySeconds"]) == (30, 5)


def test_a_later_change_to_the_same_property_is_reversed_with_it(tmp_path):
    sh, cloud, out = world(tmp_path, queue("orders"))
    changed(sh, "sqs/orders", VisibilityTimeout=60, DelaySeconds=5)    # 1
    changed(sh, "sqs/orders", VisibilityTimeout=90)                    # 2: built on what 1 set
    assert Edge(2, 1, ATTRIBUTE, ("VisibilityTimeout",)) in sh.write.engine.history().edges
    text = say(sh, out, "undo 1")
    assert "[3]  UPDATE  /us-east-1/sqs/orders  undoes 1, 2" in text
    assert "replace /VisibilityTimeout: 90 -> 30 (in place)" in text and "remove /DelaySeconds (was 5)" in text
    pushed(sh)
    assert has(cloud, QUEUE)[url("orders")] == queue("orders")[(R, QUEUE, url("orders"))]


def test_undoing_the_later_change_alone_goes_back_one_step(tmp_path):
    sh, cloud, out = world(tmp_path, queue("orders"))
    changed(sh, "sqs/orders", VisibilityTimeout=60)
    changed(sh, "sqs/orders", VisibilityTimeout=90)
    assert shape(undo(sh, 2)) == [(3, "update", [2])]
    pushed(sh)
    assert has(cloud, QUEUE)[url("orders")]["VisibilityTimeout"] == 60
    assert shape(undo(sh, 1)) == [(4, "update", [1])]         # 2 is reversed already: only 1 is left
    pushed(sh)
    assert has(cloud, QUEUE)[url("orders")]["VisibilityTimeout"] == 30


def test_a_value_the_journal_does_not_explain_is_a_conflict(tmp_path):
    sh, cloud, out = world(tmp_path, queue("orders"))
    changed(sh, "sqs/orders", VisibilityTimeout=60)
    cloud.resources[(R, QUEUE, url("orders"))]["VisibilityTimeout"] = 120     # changed outside cloudfs
    assert refused(sh, 1) == ("/us-east-1/sqs/orders: VisibilityTimeout is not what action 1 left it as. Something "
                              "outside this journal changed it since, so undo cannot tell what to put back")
    assert has(cloud, QUEUE)[url("orders")]["VisibilityTimeout"] == 120


def test_an_action_still_planned_or_running_on_the_same_resources_is_in_the_way(tmp_path):
    sh, cloud, out = world(tmp_path)
    vpc, subnet, group, instance = network(sh)
    edited(sh, f"ec2/instances/{instance}", InstanceType="t3.large")          # 5: planned, not pushed
    sh.run("status")
    assert refused(sh, 1) == (f"in the way: [5] update /us-east-1/ec2/instances/{instance} is valid. Finish them "
                              "first (push, or push --retry for a failed one; an accepted one is still running at "
                              "AWS), or drop them")
    cloud.script.append("hang")
    assert not sh.run("push --timeout 0").ok
    assert "is accepted" in refused(sh, 1)                    # running at AWS: its outcome is not known yet


def test_the_same_undo_is_not_planned_twice(tmp_path):
    sh, cloud, out = world(tmp_path, queue("orders"))
    changed(sh, "sqs/orders", VisibilityTimeout=60)
    undo(sh, 1)
    assert refused(sh, 1) == ("already planned: [2] update /us-east-1/sqs/orders is valid. push sends them; drop 2 "
                              "to plan it again")
    sh.run("drop 2")
    assert shape(undo(sh, 1)) == [(3, "update", [1])]


# --- a resource made again has another id --------------------------------------------
def test_a_resource_made_again_keeps_its_identity_under_a_new_id(tmp_path):
    sh, cloud, out = world(tmp_path)
    vpc = made(sh, "ec2/vpcs", CidrBlock="10.0.0.0/16", Tags=[{"Key": "Name", "Value": "main"}])
    removed(sh, f"ec2/vpcs/{vpc}")
    undo(sh, 2)
    again = pushed(sh)
    assert again != vpc and has(cloud, VPC) == {again: {"CidrBlock": "10.0.0.0/16", "VpcId": again,
                                                        "Tags": [{"Key": "Name", "Value": "main"}]}}
    ids = sh.write.engine.history().identities
    (resource,) = ids.resources.values()
    assert (resource.key, resource.ids, resource.current.identifier) == ("R1", [vpc, again], again)
    assert [(life.made_by, life.ended_by) for life in resource.lives] == [(1, 2), (3, None)]
    assert "resource    R1: " + f"{vpc} -> {again}" in say(sh, out, "status 1")


def test_what_referred_to_the_old_id_is_made_again_referring_to_the_new_one(tmp_path):
    sh, cloud, out = world(tmp_path)
    vpc = made(sh, "ec2/vpcs", CidrBlock="10.0.0.0/16")                       # 1
    subnet = made(sh, "ec2/subnets", VpcId=vpc, CidrBlock="10.0.1.0/24")      # 2
    removed(sh, f"ec2/subnets/{subnet}")                                      # 3
    removed(sh, f"ec2/vpcs/{vpc}")                                            # 4
    assert shape(undo(sh, 4)) == [(5, "create", [4])]
    vpc2 = pushed(sh)                                                         # the VPC again: another id
    assert shape(undo(sh, 3)) == [(6, "create", [3])]                         # a second undo command, later
    assert f'VpcId: "{vpc}"' in (sh.write.store.dir / sh.write.store.get(6).file).read_text()   # as the journal has it
    assert sh.write.engine.request_of(sh.write.store.get(6))["DesiredState"]["VpcId"] == vpc2   # as it is sent
    subnet2 = pushed(sh)
    assert has(cloud, SUBNET) == {subnet2: {"VpcId": vpc2, "CidrBlock": "10.0.1.0/24", "SubnetId": subnet2}}
    assert json.loads(cloud.sent[-1]["DesiredState"])["VpcId"] == vpc2


def test_an_id_not_known_when_the_plan_is_made_is_filled_in_when_it_is_sent(tmp_path):
    sh, cloud, out = world(tmp_path)
    vpc, subnet, group, instance = network(sh)
    undo(sh, 1)
    pushed(sh)                                                                # 5 to 8: all four deleted
    assert cloud.resources == {}
    text = say(sh, out, "undo 5")                                             # the instance: needs all the rest
    assert [line.split()[:2] for line in text.splitlines()[2:6]] == [["[9]", "CREATE"], ["[10]", "CREATE"],
                                                                     ["[11]", "CREATE"], ["[12]", "CREATE"]]
    assert "it gets a new id where AWS assigns one (references to it follow)" in text
    twelve = sh.write.store.get(12)
    assert twelve.undoes == [5] and twelve.needs == [10, 11] and twelve.state == "valid"
    assert [f["level"] for f in twelve.findings] == ["note", "note"]          # two ids it cannot have yet
    assert say(sh, out, "push 12").startswith("[12] new /us-east-1/ec2/instances: not sent: action 10 has to "
                                              "succeed first (it is valid)")
    pushed(sh)
    (vpc2,), (subnet2,), (group2,), (instance2,) = (list(has(cloud, t)) for t in (VPC, SUBNET, GROUP, INSTANCE))
    assert not {vpc2, subnet2, group2, instance2} & {vpc, subnet, group, instance}
    assert has(cloud, SUBNET)[subnet2]["VpcId"] == vpc2 and has(cloud, GROUP)[group2]["VpcId"] == vpc2
    assert has(cloud, INSTANCE)[instance2] == {"ImageId": "ami-12345678", "SubnetId": subnet2,
                                               "SecurityGroupIds": [group2], "InstanceId": instance2}
    assert shape(undo(sh, 1)) == [(13, "delete", [12]), (14, "delete", [11]), (15, "delete", [10]),
                                  (16, "delete", [1, 9])]    # what made each as it is now; and the one asked for


def test_a_reference_to_something_deleted_since_is_restored_with_it(tmp_path):
    old, inst = "sg-0aaaaaaaaaaaaaaa1", "i-0bbbbbbbbbbbbbbb2"
    sh, cloud, out = world(tmp_path, {
        (R, GROUP, old): {"GroupDescription": "old", "Id": old, "GroupId": old},
        (R, INSTANCE, inst): {"InstanceId": inst, "ImageId": "ami-12345678", "SecurityGroupIds": [old]}})
    group = made(sh, "ec2/security-groups", GroupDescription="new")           # 1
    changed(sh, f"ec2/instances/{inst}", SecurityGroupIds=[group])            # 2: moved to the new group
    removed(sh, f"ec2/security-groups/{old}")                                 # 3: the old one, now unused
    assert Edge(3, 2, RELEASE, ("SecurityGroupIds",)) in sh.write.engine.history().edges
    assert shape(undo(sh, 1)) == [(4, "create", [3]), (5, "update", [2]), (6, "delete", [1])]
    assert [sh.write.store.get(n).needs for n in (4, 5, 6)] == [[], [4], [5]]
    pushed(sh)
    (back,) = has(cloud, GROUP)                                               # the old group, under a new id
    assert back not in (old, group) and has(cloud, GROUP)[back]["GroupDescription"] == "old"
    assert has(cloud, INSTANCE)[inst]["SecurityGroupIds"] == [back]


# --- nothing left to reverse ------------------------------------------------------------
def test_a_create_whose_resource_is_gone_needs_nothing(tmp_path):
    sh, cloud, out = world(tmp_path)
    made(sh, "sqs/orders")
    changed(sh, "sqs/orders", VisibilityTimeout=60)
    removed(sh, "sqs/orders")
    assert say(sh, out, "undo 1") == ("nothing to undo for [1] new /us-east-1/sqs/orders:\n"
                                      "  /us-east-1/sqs/orders is already gone (action 3 deleted it)\n")
    assert say(sh, out, "undo 2") == ("nothing to undo for [2] update /us-east-1/sqs/orders:\n"
                                      "  /us-east-1/sqs/orders is gone (action 3 deleted it): nothing of action 2 is "
                                      "left to put back\n")
    assert [a.id for a in sh.write.store.actions()] == [1, 2, 3] and cloud.writes() == ["CREATE", "UPDATE", "DELETE"]


def test_an_undo_already_pushed_is_not_done_again(tmp_path):
    sh, cloud, out = world(tmp_path, queue("orders"))
    removed(sh, "sqs/orders")                                 # 1
    undo(sh, 1)
    pushed(sh)                                                # 2: made again
    assert say(sh, out, "undo 1") == ("nothing to undo for [1] rm /us-east-1/sqs/orders:\n"
                                      "  /us-east-1/sqs/orders exists (action 2 made it again)\n")
    assert "undone by   [2] new /us-east-1/sqs/orders (succeeded)" in say(sh, out, "status 1")
    assert shape(undo(sh, 2)) == [(3, "delete", [2])]         # the undo is an action too: it can be undone
    pushed(sh)
    assert has(cloud, QUEUE) == {}


def test_what_was_deleted_or_made_again_outside_the_journal_needs_nothing(tmp_path):
    sh, cloud, out = world(tmp_path, queue("old"))
    made(sh, "sqs/orders")                                    # 1
    removed(sh, "sqs/old")                                    # 2
    del cloud.resources[(R, QUEUE, url("orders"))]
    cloud.resources.update(queue("old"))
    assert "is already gone, though no action in this journal deleted it" in say(sh, out, "undo 1")
    assert "exists again, though no action in this journal made it" in say(sh, out, "undo 2")
    assert [a.id for a in sh.write.store.actions()] == [1, 2]


def test_an_update_whose_value_is_already_back_needs_nothing(tmp_path):
    sh, cloud, out = world(tmp_path, queue("orders"))
    changed(sh, "sqs/orders", VisibilityTimeout=60)
    changed(sh, "sqs/orders", VisibilityTimeout=30)           # put back by hand, through cloudfs
    assert "what action 1 changed is already what it was before" in say(sh, out, "undo 1")
    assert [a.id for a in sh.write.store.actions()] == [1, 2]


# --- what cannot be reversed is said, and nothing is planned -------------------------
def test_what_a_reverse_needs_is_what_the_schema_says():
    queue_type, keypair = example(QUEUE), example("AWS::EC2::KeyPair")
    assert [queue_type.irreversible(op) for op in ("create", "delete", "update")] == [None, None, None]
    assert keypair.irreversible("update") == "AWS::EC2::KeyPair has no update handler in Cloud Control"
    assert queue_type.irreversible("update", [("QueueName",)]) == "QueueName is create-only: an update cannot put it back"
    assert queue_type.irreversible("update", [("Arn",)]) == "Arn is read-only: an update cannot put it back"
    user = example("AWS::IAM::User")
    assert user.irreversible("update", [("LoginProfile", "Password")]) == (
        "LoginProfile/Password is write-only: AWS never returns it, so the value it had is not known")
    assert queue_type.tag_path() == ("Tags",) and example("AWS::EC2::Route").tag_path() is None
    assert queue_type.own_names({"QueueUrl": "u", "Arn": "arn:aws:sqs:x", "QueueName": "q", "KmsMasterKeyId": "arn:k"}) \
        == {"QueueUrl": "u", "Arn": "arn:aws:sqs:x"}          # its own names, not an ARN it was given to use


FUNCTION = "AWS::Lambda::Function"
ROLE = f"arn:aws:iam::{ACCOUNT}:role/run"


def test_a_delete_is_not_reversible_without_a_setting_no_reading_holds(tmp_path):
    sh, cloud, out = world(tmp_path, {(R, FUNCTION, "old"): {"FunctionName": "old", "Role": ROLE, "Runtime": "python3.13",
                                                             "Handler": "index.handler"}}, catalog=True)
    removed(sh, "lambda/functions/old")
    assert refused(sh, 1) == ("/us-east-1/lambda/functions/old cannot be made again as it was: a create requires "
                              "Code, which no reading in the journal holds (write-only: AWS never returns it)")


def test_a_write_only_setting_comes_back_from_the_file_of_the_action_that_set_it(tmp_path):
    sh, cloud, out = world(tmp_path, catalog=True)
    made(sh, "lambda/functions/fn", Role=ROLE, Runtime="python3.13", Handler="index.handler",
         Code={"ZipFile": "def handler(e, c): return 1"})
    removed(sh, "lambda/functions/fn")
    assert sh.write.store.get_side(2, "base.json")["Code"]["ZipFile"] == "<write-only, not shown>"   # no record has it
    undo(sh, 2)
    pushed(sh)
    assert has(cloud, FUNCTION)["fn"]["Code"] == {"ZipFile": "def handler(e, c): return 1"}
    assert "def handler" not in json.dumps([sh.write.store.get_side(3, n) for n in ("request.json", "result.json")])


def test_what_the_journal_made_is_made_again_from_what_it_asked_for_not_all_a_reading_shows(tmp_path):
    sh, cloud, out = world(tmp_path)
    vpc = made(sh, "ec2/vpcs", CidrBlock="10.0.0.0/16")                       # 1
    subnet = made(sh, "ec2/subnets", VpcId=vpc, CidrBlock="10.0.1.0/24")      # 2
    # What AWS fills in on its own. A create refuses these two together, and no schema says so
    # ("Both AvailabilityZone and AvailabilityZoneId cannot be specified").
    cloud.resources[(R, SUBNET, subnet)].update(AvailabilityZone="us-east-1c", AvailabilityZoneId="use1-az3",
                                                MapPublicIpOnLaunch=False, EnableDns64=False)
    changed(sh, f"ec2/subnets/{subnet}", MapPublicIpOnLaunch=True)            # 3: a setting asked for later
    removed(sh, f"ec2/subnets/{subnet}")                                      # 4
    undo(sh, 4)
    pushed(sh)
    assert json.loads(cloud.sent[-1]["DesiredState"]) == {"VpcId": vpc, "CidrBlock": "10.0.1.0/24",
                                                          "MapPublicIpOnLaunch": True}   # asked for, as last read


def test_what_was_there_before_the_journal_is_made_again_from_its_last_reading(tmp_path):
    sh, cloud, out = world(tmp_path, queue("old", NotAProperty="x", DelaySeconds=5))   # a reading can hold more
    removed(sh, "sqs/old")
    text = say(sh, out, "undo 1")
    assert "note: it was there before this journal, which does not hold what it was created with" in text
    assert "note: left out, not a setting in the type's schema: NotAProperty" in text
    pushed(sh)
    assert has(cloud, QUEUE)[url("old")] == queue("old", DelaySeconds=5)[(R, QUEUE, url("old"))]


def test_an_operation_whose_record_lacks_what_a_reverse_needs_is_refused(tmp_path):
    sh, cloud, out = world(tmp_path, queue("old"))
    removed(sh, "sqs/old")
    (sh.write.store.state / "001" / "base.json").unlink()     # a record from before, or one that lost its reading
    assert refused(sh, 1) == "the journal has no reading of /us-east-1/sqs/old from before action 1 deleted it"


def test_a_plan_with_a_step_that_would_not_be_valid_stages_nothing(tmp_path):
    sh, cloud, out = world(tmp_path, {**queue("old", DelaySeconds="soon"), **queue("other")})   # not what the schema takes
    removed(sh, "sqs/old")
    why = refused(sh, 1)
    assert why.startswith("create /us-east-1/sqs/old would not be a valid action (") and "DelaySeconds" in why
    assert why.endswith("so nothing was planned")
    assert [a.id for a in sh.write.store.actions()] == [1] and not list(sh.write.store.dir.glob("002-*"))


# --- the plan is ordinary actions: checked again, held in order, resumed ----------------
def test_a_staged_reverse_is_checked_again_before_it_is_sent(tmp_path):
    sh, cloud, out = world(tmp_path, queue("orders"))
    changed(sh, "sqs/orders", VisibilityTimeout=60)
    undo(sh, 1)
    cloud.resources[(R, QUEUE, url("orders"))]["DelaySeconds"] = 9            # the queue moved after the plan
    text = say(sh, out, "push")
    assert "[2] update /us-east-1/sqs/orders: draft, not sent: stale: the resource changed since this file" in text
    assert has(cloud, QUEUE)[url("orders")]["VisibilityTimeout"] == 60 and cloud.writes() == ["UPDATE"]


def test_a_recreate_is_stale_once_the_resource_exists_again(tmp_path):
    sh, cloud, out = world(tmp_path, queue("orders"))
    removed(sh, "sqs/orders")                                 # 1
    undo(sh, 1)                                               # 2: staged
    made(sh, "sqs/orders")                                    # 3: made again by hand, under the same name
    text = say(sh, out, "push 2")
    assert "[2] new /us-east-1/sqs: draft, not sent: stale: what it would make again exists (action 3 made" in text
    assert cloud.writes() == ["DELETE", "CREATE"]


def test_a_step_is_not_sent_before_the_steps_it_comes_after(tmp_path):
    sh, cloud, out = world(tmp_path)
    vpc, subnet, group, instance = network(sh)
    undo(sh, 1)                                               # 5 instance, 6 group, 7 subnet, 8 vpc
    assert say(sh, out, "push 8").startswith(f"[8] rm /us-east-1/ec2/vpcs/{vpc}: not sent: action 6 has to succeed "
                                             "first (it is valid)")
    assert "after       [6] rm" in say(sh, out, "status 8") and len(cloud.resources) == 4
    sh.run("drop 6")
    pushed(sh, 5, 7)
    assert say(sh, out, "push").startswith(f"[8] rm /us-east-1/ec2/vpcs/{vpc}: not sent: action 6, which it comes "
                                           "after, was dropped: drop 8 and plan the undo again")
    assert list(has(cloud, VPC)) == [vpc] and list(has(cloud, GROUP)) == [group]
    sh.run("drop 8")
    assert shape(undo(sh, 1)) == [(9, "delete", [3]), (10, "delete", [1])]    # what is left of it
    pushed(sh)
    assert cloud.resources == {}


def test_an_interrupted_undo_is_carried_on_by_the_next_process(tmp_path):
    sh, cloud, out = world(tmp_path)
    vpc, subnet, group, instance = network(sh)
    undo(sh, 1)
    cloud.script += ["ok", "hang"]
    assert not sh.run("push --timeout 0.2").ok                # the process stops here: 5 done, 6 at AWS, 7 and 8 not sent
    assert [sh.write.store.get(n).state for n in (5, 6, 7, 8)] == ["succeeded", "accepted", "valid", "valid"]

    sh2, cloud2, out2 = restarted(tmp_path, cloud)
    assert "8 there already" in sh2.write.banner()
    text = say(sh2, out2, "push")                             # 6 is still running at AWS
    assert f"[7] rm /us-east-1/ec2/subnets/{subnet}: succeeded" in text      # it does not wait on 6: sent
    assert f"[8] rm /us-east-1/ec2/vpcs/{vpc}: not sent: action 6 has to succeed first (it is accepted)" in text
    assert list(has(cloud2, VPC)) == [vpc] and list(has(cloud2, GROUP)) == [group]
    next(iter(r for r in cloud2.requests.values() if r["outcome"] == "hang"))["outcome"] = "ok"   # AWS finishes it
    assert f"[6] rm /us-east-1/ec2/security-groups/{group}: succeeded" in say(sh2, out2, "status")
    pushed(sh2)
    assert cloud2.resources == {} and [s["Operation"] for s in cloud2.sent[4:]] == ["DELETE"] * 4   # each sent once


def test_ids_are_resolved_from_the_journal_on_disk_after_a_restart(tmp_path):
    sh, cloud, out = world(tmp_path)
    vpc = made(sh, "ec2/vpcs", CidrBlock="10.0.0.0/16")
    subnet = made(sh, "ec2/subnets", VpcId=vpc, CidrBlock="10.0.1.0/24")
    removed(sh, f"ec2/subnets/{subnet}")
    removed(sh, f"ec2/vpcs/{vpc}")
    assert shape(undo(sh, 3)) == [(5, "create", [4]), (6, "create", [3])]     # the subnet needs its VPC back
    vpc2 = pushed(sh, 5)                                                      # ... and the process ends here
    sh2, cloud2, out2 = restarted(tmp_path, cloud)
    subnet2 = pushed(sh2)
    assert has(cloud2, SUBNET) == {subnet2: {"VpcId": vpc2, "CidrBlock": "10.0.1.0/24", "SubnetId": subnet2}}


def test_a_failed_step_stops_the_plan_and_a_retry_carries_it_on(tmp_path):
    sh, cloud, out = world(tmp_path)
    vpc, subnet, group, instance = network(sh)
    undo(sh, 1)
    cloud.script += ["ok", ("fail", "GeneralServiceException", "DependencyViolation: in use")]
    text = say(sh, out, "push")
    assert "[6] rm" in text and "failed: Directory not empty" in text and "2 not sent (7, 8)" in text
    assert "in the way: [6] rm" in refused(sh, 1)             # the failed step is unfinished business
    assert sh.run("push --retry 6").ok
    pushed(sh)
    assert cloud.resources == {}


# --- the journal as a history ---------------------------------------------------------------
def test_the_dependencies_between_operations_are_derived_from_the_records(tmp_path):
    sh, cloud, out = world(tmp_path)
    vpc, subnet, group, instance = network(sh)
    changed(sh, f"ec2/instances/{instance}", InstanceType="t3.large")         # 5
    changed(sh, f"ec2/instances/{instance}", InstanceType="t3.small")         # 6
    removed(sh, f"ec2/instances/{instance}")                                  # 7
    removed(sh, f"ec2/subnets/{subnet}")                                      # 8
    history = sh.write.engine.history()
    assert [op.id for op in history.ops] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert set(history.edges) == {
        Edge(2, 1, REFERENCE, ("VpcId",)), Edge(3, 1, REFERENCE, ("VpcId",)),             # built in the VPC
        Edge(4, 2, REFERENCE, ("SubnetId",)), Edge(4, 3, REFERENCE, ("SecurityGroupIds",)),
        Edge(5, 4, LIFECYCLE), Edge(6, 4, LIFECYCLE), Edge(7, 4, LIFECYCLE), Edge(8, 2, LIFECYCLE),
        Edge(6, 5, ATTRIBUTE, ("InstanceType",)),                                         # the same property
        Edge(8, 7, RELEASE, ("SubnetId",)),                    # the subnet could go only once the instance had
    }
    assert [(e.on, e.kind) for e in history.depends_on(4)] == [(2, REFERENCE), (3, REFERENCE)]
    assert {e.op for e in history.edges if e.on == 1} == {2, 3}   # 4 depends on 1 through them, not directly
    text = say(sh, out, "status 4")
    assert f"depends on  [2] new /us-east-1/ec2/subnets/{subnet} (succeeded): reference SubnetId" in text


def test_the_order_is_the_order_things_happened_in_not_the_order_they_were_planned_in(tmp_path):
    sh, cloud, out = world(tmp_path, queue("orders"))
    first = edited(sh, "sqs/orders", DelaySeconds=5)          # 1, planned first
    sh.run("status")
    second = planned(sh, "new sqs/later")["id"]               # 2
    pushed(sh, second)
    pushed(sh, first)
    assert [op.id for op in sh.write.engine.history().ops] == [2, 1]


def test_a_read_only_session_says_undo_needs_write_mode():
    sh, _, _ = make_shell()
    res = sh.run("undo 1")
    assert not res.ok and res.error == "this session is read-only (start cfs with --write)"


# --- actions made in more than one account ------------------------------------
OTHER = "999999999999"
LOGS = "AWS::Logs::LogGroup"   # identified by its name: the same in every account


def elsewhere(tmp_path, resources=None, account=OTHER):
    """Another session on the same plan, with another account's credentials and resources."""
    sh, cloud, out = world(tmp_path, resources, catalog=True)
    sh.ctx.account = lambda: account
    return sh, cloud, out


def group(kind="STANDARD") -> dict:
    return {(R, LOGS, "app"): {"LogGroupName": "app", "LogGroupClass": kind}}


def refusal(number: int) -> str:
    return f"action {number} was made in account {ACCOUNT}, and these credentials are for {OTHER}"


def test_a_create_is_not_undone_in_another_account(tmp_path):
    sh, cloud, _ = world(tmp_path, catalog=True)
    made(sh, "logs/log-groups", LogGroupName="app")
    sh2, cloud2, _ = elsewhere(tmp_path, group())          # its own log group of the same name
    res = sh2.run("undo 1")
    assert not res.ok and refusal(1) in res.error
    assert [a.id for a in sh2.write.store.actions()] == [1]   # nothing staged for push to send
    sh2.run("push")
    assert cloud2.writes() == [] and (R, LOGS, "app") in cloud2.resources


def test_an_update_is_not_undone_in_another_account(tmp_path):
    sh, cloud, _ = world(tmp_path, group(), catalog=True)
    changed(sh, "logs/log-groups/app", LogGroupClass="INFREQUENT_ACCESS")
    sh2, cloud2, _ = elsewhere(tmp_path, group("INFREQUENT_ACCESS"))
    res = sh2.run("undo 1")
    assert not res.ok and refusal(1) in res.error
    assert cloud2.writes() == [] and [a.id for a in sh2.write.store.actions()] == [1]


def test_a_delete_is_not_undone_in_another_account(tmp_path):
    sh, cloud, _ = world(tmp_path, group(), catalog=True)
    removed(sh, "logs/log-groups/app")
    sh2, cloud2, _ = elsewhere(tmp_path)
    res = sh2.run("undo 1")
    assert not res.ok and refusal(1) in res.error
    assert cloud2.writes() == [] and cloud2.resources == {}


def test_another_accounts_actions_on_the_same_name_do_not_change_an_undo(tmp_path):
    sh, cloud, _ = world(tmp_path, catalog=True)
    made(sh, "logs/log-groups", LogGroupName="app")
    sh2, cloud2, _ = elsewhere(tmp_path, group())
    removed(sh2, "logs/log-groups/app")                                # 2: the other account's log group, not this one
    sh3, cloud3, _ = restarted(tmp_path, cloud, catalog=True)
    res = sh3.run("undo 1")
    assert res.ok and [s["kind"] for s in res.output["steps"]] == ["delete"], (res.error, res.text)
    pushed(sh3)
    assert cloud3.resources == {}


def test_another_accounts_planned_action_does_not_block_an_undo(tmp_path):
    sh, cloud, _ = world(tmp_path, catalog=True)
    made(sh, "logs/log-groups", LogGroupName="app")
    sh2, _, _ = elsewhere(tmp_path, group())
    planned(sh2, "rm logs/log-groups/app")                             # 2: left planned
    sh3, cloud3, _ = restarted(tmp_path, cloud, catalog=True)
    res = sh3.run("undo 1")
    assert res.ok, res.error
    pushed(sh3, res.output["steps"][0]["action"]["id"])
    assert cloud3.resources == {}
