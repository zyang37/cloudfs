"""The write engine end to end against a fake Cloud Control (fakes.FakeCloudControl):
paths to targets, planning, checking, push and what follows it."""

from __future__ import annotations

import json

import pytest

from schema_examples import example
from cloudfs.guard import BudgetExceeded
from cloudfs.model import NotFound
from cloudfs.write import target
from cloudfs.write.store import Store
from fakes import ACCOUNT, client_error, make_write_shell

R = "us-east-1"
Q = "AWS::SQS::Queue"


def url(name: str, region: str = R) -> str:
    return f"https://sqs.{region}.amazonaws.com/{ACCOUNT}/{name}"


def queue(name: str, region: str = R, **more):
    return {(region, Q, url(name, region)): {"QueueName": name, "QueueUrl": url(name, region),
                                              "Arn": f"arn:aws:sqs:{region}:{ACCOUNT}:{name}",
                                              "VisibilityTimeout": 30, **more}}


def session(tmp_path, resources=None, **kw):
    sh, cloud, out = make_write_shell(tmp_path, resources, **kw)
    return sh, cloud, sh.write.engine, sh.write.store


def plan_rm(sh, engine, path: str):
    return engine.plan_remove(target.named(sh.vfs, sh.abs_path(path)))


# --- paths to targets ----------------------------------------------------------
def test_a_path_names_a_type_directory_or_a_resource_without_a_request(tmp_path):
    sh, cloud, _, _ = session(tmp_path, catalog=True)
    t = target.named(sh.vfs, "/us-east-1/logs/log-groups")
    assert (t.kind, t.region, t.type_name, t.name) == ("type", R, "AWS::Logs::LogGroup", None)
    t = target.named(sh.vfs, "/us-east-1/logs/log-groups/app%2Fweb")
    assert (t.kind, t.name, t.path, t.type_dir()) == ("resource", "app/web", "/us-east-1/logs/log-groups/app%2Fweb",
                                                       "/us-east-1/logs/log-groups")
    t = target.named(sh.vfs, "/eu-west-1/sqs/orders")   # a flat service: the queue sits in the service directory
    assert (t.kind, t.region, t.type_name, t.type_dir()) == ("resource", "eu-west-1", Q, "/eu-west-1/sqs")
    assert target.named(sh.vfs, "/eu-west-1/sqs").kind == "type"
    t = target.named(sh.vfs, "/global/iam/roles/deploy")
    assert (t.scope, t.region, t.type_name, t.place()) == ("global", R, "AWS::IAM::Role",
                                                            "global; requests go to us-east-1")
    assert cloud.f.calls == []


def test_directories_that_are_no_type_are_refused_with_a_way_forward(tmp_path):
    sh, _, _, _ = session(tmp_path, catalog=True)
    for p in ("/", "/us-east-1"):
        with pytest.raises(target.NoTarget, match="name a type directory or a resource"):
            target.named(sh.vfs, p)
    with pytest.raises(target.NoTarget, match=r"/us-east-1/logs has \d+ resource types: name one \(/us-east-1/logs/"):
        target.named(sh.vfs, "/us-east-1/logs")


def test_inside_a_resource_only_its_own_file_stands_for_it_and_only_when_allowed(tmp_path):
    sh, _, _, _ = session(tmp_path, queue("orders"))
    with pytest.raises(target.Refused, match="is inside the resource /us-east-1/sqs/orders: name /us-east-1/sqs/orders"):
        target.named(sh.vfs, "/us-east-1/sqs/orders/metadata.json")
    t = target.named(sh.vfs, "/us-east-1/sqs/orders/metadata.json", inside_ok=True)
    assert (t.kind, t.path) == ("resource", "/us-east-1/sqs/orders")


def test_with_no_path_the_working_directory_is_climbed(tmp_path):
    sh, _, _, _ = session(tmp_path, queue("orders"))
    assert target.here(sh.vfs, "/us-east-1/sqs").kind == "type"
    t = target.here(sh.vfs, "/us-east-1/sqs/orders")
    assert (t.kind, t.name) == ("resource", "orders")
    assert target.here(sh.vfs, "/us-east-1/sqs/orders/metrics").path == "/us-east-1/sqs/orders"   # deeper inside
    for cwd in ("/", "/us-east-1"):
        with pytest.raises(target.NoTarget):
            target.here(sh.vfs, cwd)


# --- planning a delete ---------------------------------------------------------
def test_rm_plans_a_valid_action_and_writes_what_will_go(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("old", Tags=[{"Key": "team", "Value": "a"}]))
    a = plan_rm(sh, engine, "sqs/old")
    assert (a.id, a.verb, a.op, a.state, a.path) == (1, "rm", "delete", "valid", "/us-east-1/sqs/old")
    assert (a.account, a.profile, a.region, a.type_name, a.identifier) == (ACCOUNT, "test", R, Q, url("old"))
    assert a.schema == {"source": "DescribeType in us-east-1", "hash": a.schema["hash"]} and a.findings == []
    text = (store.dir / "001-rm-sqs-old.yaml").read_text()
    assert "# action: delete" in text and '#   QueueName: "old"' in text and '#       Value: "a"' in text
    assert store.get_side(1, "base.json")["QueueName"] == "old"
    assert cloud.writes() == []                              # planning sends nothing
    assert [c[2] for c in cloud.f.calls] == ["DescribeType", "GetCallerIdentity", "GetResource"]


def test_a_missing_resource_a_directory_and_an_unwritable_type_are_refused_when_planned(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("old"), catalog=True)
    with pytest.raises(NotFound, match="no such resource: /us-east-1/sqs/nope"):
        plan_rm(sh, engine, "sqs/nope")
    rbin = target.named(sh.vfs, "/us-east-1/rbin/images/ami-1")   # not a CloudFormation type at all
    with pytest.raises(target.Refused, match="so write mode cannot change it"):
        engine.plan_remove(rbin)
    keypair = target.named(sh.vfs, "/us-east-1/ec2/key-pairs/k")  # a type with no update handler
    with pytest.raises(target.Refused, match="AWS::EC2::KeyPair has no update handler in Cloud Control "
                                             r"\(to change one, cp it to a new resource and rm this one\)"):
        engine.writable(keypair, "update")
    assert store.actions() == [] and cloud.writes() == []


# --- push ------------------------------------------------------------------------
def test_push_deletes_waits_reads_back_and_forgets_the_cache(tmp_path):
    sh, cloud, engine, store = session(tmp_path, {**queue("old"), **queue("keep")}, polls=3)
    cloud.f.on("sqs", "ListQueues", lambda r, p: {"QueueUrls": [i for (_, _, i) in cloud.resources]})
    sh.run("ls sqs")
    assert sh.ctx.index.get_entries("/us-east-1/sqs") != []
    a = plan_rm(sh, engine, "sqs/old")
    said = []
    with sh.ctx.scope(None, "write", writes=True):
        results = engine.push(report=lambda action, text: said.append(f"{action.label}: {text}"))
    a = store.get(a.id)
    assert a.state == "succeeded" and a.operation_status == "SUCCESS" and a.attempts == 1 and a.note is None
    assert said == ["[1] rm /us-east-1/sqs/old: succeeded in 0 s"]
    assert [(r["id"], r["ok"], r["state"]) for r in results] == [(1, True, "succeeded")]
    assert list(cloud.resources) == list(queue("keep"))
    (sent,) = cloud.sent
    assert sent["Operation"] == "DELETE" and sent["Identifier"] == url("old") and sent["ClientToken"] == a.client_token
    assert [e["OperationStatus"] for e in store.events(1)] == ["IN_PROGRESS", "SUCCESS"]
    assert store.get_side(1, "request.json") == {"operation": "cloudcontrol:DeleteResource", "region": R,
                                                 "TypeName": Q, "Identifier": url("old"),
                                                 "ClientToken": a.client_token}
    assert (store.done / a.file).exists() and not (store.dir / a.file).exists()
    assert sh.ctx.index.get_entries("/us-east-1/sqs") == []          # Ctx.changed: the next ls reads afresh
    assert [x["what"] for x in store.journal_lines()] == ["planned", "state", "sending", "accepted", "succeeded"]
    writes = [r for r in sh.ctx.aws.factory.requests if r.operation == "DeleteResource"]
    assert [(r.phase, r.sent) for r in writes] == [("write", True)]


def test_a_write_cannot_leave_the_engine_outside_the_write_scope(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("old"))
    plan_rm(sh, engine, "sqs/old")
    from cloudfs.guard import OperationNotAllowed

    with pytest.raises(OperationNotAllowed, match="only push may send it"):
        engine.push()                                    # called as an ordinary command would call it
    a = store.get(1)
    assert a.state == "valid" and a.client_token and cloud.writes() == [] and list(cloud.resources) == list(queue("old"))


def push(sh, engine, *args, **kw):
    with sh.ctx.scope(sh.guard.budget, "write", writes=True):
        return engine.push(*args, **kw)


def test_refused_at_once_is_rejected_and_a_new_attempt_gets_a_new_token(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("old"))
    cloud.script.append(("refuse", "ValidationException", "Model validation failed (#: bad)"))
    a = plan_rm(sh, engine, "sqs/old")
    (r,) = push(sh, engine)
    a = store.get(1)
    assert (a.state, a.error_code, a.request_token) == ("rejected", "ValidationException", None)
    assert r["ok"] is False and r["message"] == "rejected: Invalid argument (ValidationException: Model validation failed (#: bad))"
    assert list(cloud.resources) == list(queue("old"))
    first = a.client_token
    (r,) = push(sh, engine, [1])                              # as it is, it is not sent again
    assert "rejected, not sent again as it is (edit 1 makes it a new attempt)" in r["message"] and len(cloud.sent) == 1
    a = engine.check(store.get(1))                            # what `edit 1` does
    assert a.state == "valid" and a.client_token is None
    (r,) = push(sh, engine)
    a = store.get(1)
    assert a.state == "succeeded" and a.attempts == 2 and a.client_token != first
    assert [s["ClientToken"] for s in cloud.sent] == [first, a.client_token]


def test_accepted_then_failed(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("old"))
    cloud.script.append(("fail", "GeneralServiceException", "DependencyViolation: still in use"))
    plan_rm(sh, engine, "sqs/old")
    (r,) = push(sh, engine)
    a = store.get(1)
    assert (a.state, a.error_code, a.operation_status) == ("failed", "GeneralServiceException", "FAILED")
    assert a.request_token == "req-1" and r["message"] == (
        "failed: Directory not empty (GeneralServiceException: DependencyViolation: still in use)")
    assert (store.dir / a.file).exists() and list(cloud.resources) == list(queue("old"))


def test_retry_sends_a_failed_action_again_as_a_new_request_under_its_own_number(tmp_path):
    sh, cloud, engine, store = session(tmp_path, {**queue("old"), **queue("next")})
    cloud.script += [("fail", "GeneralServiceException", "DependencyViolation: still in use"), "ok", "ok"]
    plan_rm(sh, engine, "sqs/old")
    plan_rm(sh, engine, "sqs/next")
    (_, held) = push(sh, engine)
    first = store.get(1).client_token
    assert store.get(1).state == "failed" and held["ok"] is None
    (r,) = push(sh, engine, [1])                              # as it is, it is not sent again
    assert r["message"] == ("failed, not sent again as it is (push --retry 1 sends it again; edit 1 to change "
                            "it first)") and len(cloud.sent) == 1
    with pytest.raises(target.Refused, match=r"^2 is valid: --retry sends only a failed action again \(push 2 sends it\)$"):
        push(sh, engine, [1, 2], retry=True)                  # all or nothing: 1 is not retried either
    assert store.get(1).state == "failed" and len(cloud.sent) == 1
    (r,) = push(sh, engine, [1], retry=True)
    a = store.get(1)
    assert r["ok"] and a.state == "succeeded" and a.attempts == 2 and a.client_token != first
    assert [s["ClientToken"] for s in cloud.sent] == [first, a.client_token]
    assert store.get(2).state == "valid"                      # a retry sends only what it names
    assert [(e["attempt"], e["state"], e["code"]) for e in store.ended(1)] == [(1, "failed", "GeneralServiceException")]
    assert [x["what"] for x in store.journal_lines() if x.get("id") == 1].count("retry") == 1


def test_retry_refuses_what_has_not_failed_and_says_where_it_goes(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("old"))
    cloud.script.append(("refuse", "ValidationException", "bad"))
    plan_rm(sh, engine, "sqs/old")
    push(sh, engine)
    with pytest.raises(target.Refused, match=r"^1 is rejected: --retry sends only a failed action again \(Cloud Control "
                                      r"refused it: fix the file and push 1, or edit 1 to send it as it is\)$"):
        push(sh, engine, [1], retry=True)
    with pytest.raises(target.Refused, match="--retry takes the numbers of failed actions"):
        push(sh, engine, None, retry=True)
    assert push(sh, engine, [9], retry=True) == [{"id": 9, "verb": None, "path": None, "state": None, "ok": False,
                                                  "message": "no action 9", "identifier": None, "result": None}]
    assert len(cloud.sent) == 1


def test_a_retried_create_that_left_a_resource_behind_keeps_the_note_in_the_journal(tmp_path):
    sh, cloud, engine, store = session(tmp_path)
    cloud.script += [("fail-after", "GeneralServiceException", "tagging failed")]
    plan_new(sh, engine, "sqs/half")
    push(sh, engine)
    note = store.get(1).note
    assert note.startswith("left behind: /us-east-1/sqs/half exists")
    (e,) = store.ended(1)
    assert (e["attempt"], e["state"], e["note"]) == (1, "failed", note)


def test_a_request_that_does_not_end_stays_accepted_and_status_follows_it(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("old"))
    cloud.script.append("hang")
    plan_rm(sh, engine, "sqs/old")
    (r,) = push(sh, engine, timeout=0)
    a = store.get(1)
    assert a.state == "accepted" and a.request_token == "req-1" and r["ok"] is False
    assert "still running after 0 s (nothing is cancelled; status 1 follows it, push 1 waits again)" in r["message"]
    assert push(sh, engine) == []                             # a bare push sends valid actions only
    assert [x.state for x in engine.refresh()] == ["accepted"]
    cloud.requests["req-1"]["outcome"] = "ok"                 # Cloud Control finishes meanwhile
    (a,) = engine.refresh()                                   # `status`: one question, outside the write scope
    assert a.state == "succeeded" and a.seconds is None and list(cloud.resources) == []
    assert cloud.writes() == ["DELETE"]


def test_push_n_waits_again_for_an_accepted_request(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("old"), polls=4)
    plan_rm(sh, engine, "sqs/old")
    (r,) = push(sh, engine, wait=False)
    assert store.get(1).state == "accepted" and r["ok"] is True and r["message"] == "accepted (status 1 follows it)"
    (r,) = push(sh, engine, [1])
    assert store.get(1).state == "succeeded" and r["message"].startswith("succeeded in") and cloud.writes() == ["DELETE"]
    (r,) = push(sh, engine, [1])
    assert r["ok"] is True and r["message"] == "already succeeded" and cloud.writes() == ["DELETE"]


def test_a_throttle_leaves_it_valid_and_the_retry_is_the_same_request(tmp_path):
    """The saved client token: what makes a push that never heard back safe to repeat."""
    sh, cloud, engine, store = session(tmp_path, queue("old"))
    real = cloud.f.handlers[("cloudcontrol", "DeleteResource")]
    seen = []

    def throttled(region, p):
        seen.append(p["ClientToken"])
        raise client_error("ThrottlingException", "Rate exceeded", "DeleteResource")

    cloud.f.on("cloudcontrol", "DeleteResource", throttled)
    plan_rm(sh, engine, "sqs/old")
    (r,) = push(sh, engine)
    a = store.get(1)
    assert a.state == "valid" and a.client_token == seen[0] and a.attempts == 1
    assert r["message"] == "not sent: ThrottlingException: Rate exceeded. It is still valid: push again"
    cloud.f.on("cloudcontrol", "DeleteResource", real)
    push(sh, engine)
    a = store.get(1)
    assert a.state == "succeeded" and a.attempts == 1 and cloud.sent[0]["ClientToken"] == seen[0]


def test_a_process_that_died_after_sending_is_resumed_by_the_token_on_disk(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("old"), polls=2)
    plan_rm(sh, engine, "sqs/old")
    a = store.get(1)
    a.client_token, a.attempts = "11111111-2222-3333-4444-555555555555", 1
    store.save(a)                                             # the token was saved ...
    cloud.write("DELETE", R, {"TypeName": Q, "Identifier": url("old"), "ClientToken": a.client_token})  # ... and sent
    other, _, engine2, store2 = session(tmp_path, None)       # another process, the same directory
    other.write.engine.ctx.aws.factory.handlers.update(cloud.f.handlers)
    (r,) = push(other, engine2)
    assert store2.get(1).state == "succeeded" and len(cloud.requests) == 1   # one request, not two
    assert [s["ClientToken"] for s in cloud.sent] == [a.client_token] * 2


def test_another_account_is_refused(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("old"))
    plan_rm(sh, engine, "sqs/old")
    a = store.get(1)
    a.account = "999999999999"
    store.save(a)
    (r,) = push(sh, engine)
    assert r["ok"] is False and cloud.writes() == []
    assert r["message"] == f"not sent: planned for account 999999999999, and these credentials are for {ACCOUNT}"


def test_push_stops_at_the_first_that_does_not_succeed_unless_told_to_keep_going(tmp_path):
    res = {**queue("a"), **queue("b"), **queue("c")}
    sh, cloud, engine, store = session(tmp_path, res)
    cloud.script += ["ok", ("fail", "InvalidRequest", "no"), "ok"]
    for name in "abc":
        plan_rm(sh, engine, f"sqs/{name}")
    results = push(sh, engine)
    assert [(r["id"], r["ok"]) for r in results] == [(1, True), (2, False), (3, None)]
    assert [a.state for a in store.actions()] == ["succeeded", "failed", "valid"] and cloud.writes() == ["DELETE"] * 2
    engine.check(store.get(2))
    cloud.script[:] = [("fail", "InvalidRequest", "no"), "ok"]
    results = push(sh, engine, keep_going=True)
    assert [(r["id"], r["ok"]) for r in results] == [(2, False), (3, True)]
    assert [a.state for a in store.actions()] == ["succeeded", "failed", "succeeded"]


def test_named_actions_are_pushed_in_id_order_and_an_unknown_one_is_said(tmp_path):
    sh, cloud, engine, store = session(tmp_path, {**queue("a"), **queue("b"), **queue("c")})
    for name in "abc":
        plan_rm(sh, engine, f"sqs/{name}")
    results = push(sh, engine, [3, 9, 1])
    assert [(r["id"], r["ok"], r["message"][:12]) for r in results] == [(9, False, "no action 9"), (1, True, "succeeded in"),
                                                                        (3, True, "succeeded in")]
    assert [s["Identifier"] for s in cloud.sent] == [url("a"), url("c")] and store.get(2).state == "valid"


# --- the file is the plan ---------------------------------------------------------
def test_a_delete_whose_file_sets_something_is_a_draft_until_it_is_put_right(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("old"))
    a = plan_rm(sh, engine, "sqs/old")
    f = store.dir / a.file
    original = f.read_text()
    f.write_text(original + "VisibilityTimeout: 45\n")
    (a,) = engine.refresh()
    assert a.state == "draft" and a.errors[0]["message"].startswith("a delete sets nothing: remove VisibilityTimeout")
    (r,) = push(sh, engine, [1])
    assert r["message"] == "draft, not sent (status 1 says why)" and cloud.writes() == []
    f.write_text("Queue: [unclosed\n")
    (a,) = engine.refresh()
    assert a.state == "draft" and a.errors[0]["at"] == "(file)" and a.errors[0]["line"] == 2
    f.write_text(original)
    (a,) = engine.refresh()
    assert a.state == "valid" and a.findings == []


def test_a_file_edited_between_status_and_push_is_checked_by_push(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("old"))
    a = plan_rm(sh, engine, "sqs/old")
    (store.dir / a.file).write_text("Oops: 1\n")              # no status in between
    assert push(sh, engine) == [] and store.get(1).state == "draft" and cloud.writes() == []


def test_a_deleted_file_holds_the_action_back_and_only_drop_removes_it(tmp_path):
    sh, cloud, engine, store = session(tmp_path, {**queue("a"), **queue("b"), **queue("c")})
    a, b, c = (plan_rm(sh, engine, f"sqs/{n}") for n in "abc")
    text = (store.dir / a.file).read_text()
    (store.dir / a.file).unlink()
    engine.drop(b)
    first, last = engine.refresh()
    assert (first.id, first.state, last.id) == (1, "draft", 3) and not (store.dir / b.file).exists()
    assert messages(first) == [f"error: (file): {a.file} is gone: put it back, or drop 1"]
    cloud.script.append("hang")
    push(sh, engine, timeout=0)
    with pytest.raises(target.Refused, match="an accepted request cannot be taken back"):
        engine.drop(store.get(3))
    assert cloud.writes() == ["DELETE"]                       # only c was ever sent
    (store.dir / a.file).write_text(text)                     # back (a stash popped): the action is as it was
    assert engine.refresh()[0].state == "valid"


def test_push_runs_under_the_commands_budget(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("old"))
    cloud.script.append("hang")
    plan_rm(sh, engine, "sqs/old")
    from cloudfs.guard import Budget

    with sh.ctx.scope(Budget(6), "write", writes=True):
        with pytest.raises(BudgetExceeded):
            engine.push(timeout=30)                           # polls until the budget, not the timeout, ends it
    a = store.get(1)
    assert a.state == "accepted" and a.request_token == "req-1"   # on disk: the next status resumes it


def test_two_sessions_on_one_directory_see_each_others_actions(tmp_path):
    sh, cloud, engine, store = session(tmp_path, {**queue("a"), **queue("b")})
    plan_rm(sh, engine, "sqs/a")
    again = Store(store.dir)
    assert [a.path for a in again.actions()] == ["/us-east-1/sqs/a"]
    assert json.loads((store.state / "001" / "action.json").read_text())["state"] == "valid"


# --- new: planning and checking a create -------------------------------------------
def plan_new(sh, engine, path: str):
    return engine.plan_new(target.named(sh.vfs, sh.abs_path(path)))


def edit(store, action, old: str, new: str) -> None:
    f = store.dir / action.file
    text = f.read_text()
    assert old in text, old
    f.write_text(text.replace(old, new))


def messages(action) -> list[str]:
    return [f"{f['level']}: {f['at']}: {f['message']}" for f in action.findings]


def test_new_writes_a_template_and_does_not_judge_it(tmp_path):
    sh, cloud, engine, store = session(tmp_path)
    a = plan_new(sh, engine, "sqs/orders")
    assert (a.verb, a.op, a.state, a.name, a.path, a.identifier) == ("new", "create", "draft", "orders",
                                                                      "/us-east-1/sqs/orders", None)
    assert a.file == "001-new-sqs-orders.yaml" and a.file_hash is None and a.findings == []
    text = (store.dir / a.file).read_text()
    assert text.startswith("# type: AWS::SQS::Queue\n# action: create\n# in: /us-east-1/sqs (us-east-1)\n")
    assert 'QueueName: "orders"' in text and '\nVisibilityTimeout: "<integer>"' in text
    assert [c[2] for c in cloud.f.calls] == ["DescribeType", "GetCallerIdentity"]   # the schema and the account: no read
    (a,) = engine.refresh()                                   # the first status checks it
    assert a.state == "valid" and a.file_hash and a.findings == []   # a name from the path, and nothing else required


def test_a_create_that_sets_nothing_is_never_valid(tmp_path):
    """No required property does not mean an empty create is fine: AWS would
    name a queue and create it, and an instance still needs an image."""
    sh, cloud, engine, store = session(tmp_path)
    q, i = plan_new(sh, engine, "sqs"), plan_new(sh, engine, "ec2/instances")
    q, i = engine.refresh()
    for a in (q, i):
        assert a.state == "draft" and messages(a) == [
            'error: (file): nothing is set: replace the "<...>" of the settings the new resource needs']
    edit(store, i, 'InstanceType: "<string>"', 'InstanceType: "t3.micro"')
    (_, i) = engine.refresh()
    assert i.state == "valid"          # what EC2 itself still needs (an image) only push can tell
    edit(store, q, 'DelaySeconds: "<integer>"', "DelaySeconds: 5")
    (q, _) = engine.refresh()
    assert q.state == "valid"          # no name: AWS names the queue; something was set, so it was meant


def test_a_resource_path_for_a_type_aws_names_is_refused_with_the_way_to_do_it(tmp_path):
    sh, cloud, engine, store = session(tmp_path)
    with pytest.raises(target.Refused, match=r"/us-east-1/ec2/instances/web: AWS assigns the id of a new "
                       r"AWS::EC2::Instance, and the type has no name to set from a path: use "
                       r"`new /us-east-1/ec2/instances` and set a Name tag in the file"):
        plan_new(sh, engine, "ec2/instances/web")
    assert store.actions() == []


def test_what_the_checks_find_in_a_create(tmp_path):
    sh, cloud, engine, store = session(tmp_path)
    a = plan_new(sh, engine, "sqs/orders")
    f = store.dir / a.file

    def with_lines(*lines: str):
        f.write_text('QueueName: "orders"\n' + "".join(line + "\n" for line in lines))
        (b,) = engine.refresh()
        return b.state, messages(b)

    assert with_lines('VisibilityTimeout: "<integer>"') == ("valid", [])       # left as its placeholder: not set
    assert with_lines("Tags:", '  - Key: "<string>"', '    Value: "<string>"') == ("valid", [])
    assert with_lines('VisibilityTimeout: "<todo>"') == ("draft", ["error: VisibilityTimeout: placeholder left: <todo>"])
    assert with_lines("Tags:") == ("draft", ["error: Tags: nothing is set under it: give it a value, or delete the line"])
    assert with_lines('VisibilityTimeout: "45"') == ("draft", ["error: DesiredState/VisibilityTimeout: '45' is not of "
                                                               "type 'integer'"])
    assert with_lines("VisibilityTimeOut: 45") == ("draft", ["error: DesiredState: not a property here: "
                                                             "'VisibilityTimeOut' (did you mean VisibilityTimeout?)"])
    assert with_lines("Tags:", '  - Key: "team"') == ("draft", ["error: DesiredState/Tags/0: 'Value' is a required property"])
    assert with_lines("VisibilityTimeout: 45", "VisibilityTimeout: 50")[1][0].startswith(
        "error: (file): duplicate key 'VisibilityTimeout' (also on line 2)")
    state, found = with_lines('Arn: "arn:aws:sqs:us-east-1:1:x"')      # a warning does not block
    assert state == "valid" and found[0].startswith("warning: DesiredState/Arn: read-only: AWS sets it")
    f.write_text('QueueName: "other"\n')
    (b,) = engine.refresh()
    assert b.state == "draft" and messages(b)[0].startswith(
        "error: QueueName: the file says 'other' and the path it was planned at says 'orders'")
    f.write_text("VisibilityTimeout: 45\n")                             # the name line deleted: the path still names it
    (b,) = engine.refresh()
    assert b.state == "valid" and engine.settings(b, {"VisibilityTimeout": 45}, engine.schema(R, Q)) == {
        "QueueName": "orders", "VisibilityTimeout": 45}


# --- new: push ------------------------------------------------------------------------
def test_push_creates_reads_back_and_says_where_the_resource_is(tmp_path):
    sh, cloud, engine, store = session(tmp_path, polls=2)
    a = plan_new(sh, engine, "sqs/orders")
    edit(store, a, 'VisibilityTimeout: "<integer>"', "VisibilityTimeout: 45")
    edit(store, a, '  - Key: "<string>"', '  - Key: "team"')
    edit(store, a, '    Value: "<string>"', '    Value: "a"')
    (r,) = push(sh, engine)
    a = store.get(1)
    assert r["ok"] and r["message"] == "succeeded in 0 s" and a.state == "succeeded"
    (sent,) = cloud.sent
    assert sent["Operation"] == "CREATE" and json.loads(sent["DesiredState"]) == {
        "QueueName": "orders", "VisibilityTimeout": 45, "Tags": [{"Key": "team", "Value": "a"}]}
    assert (a.identifier, a.result_path, a.path) == (url("orders"), "/us-east-1/sqs/orders", "/us-east-1/sqs/orders")
    assert store.get_side(1, "result.json")["Arn"] == f"arn:aws:sqs:us-east-1:{ACCOUNT}:orders"   # as read back
    assert store.get_side(1, "request.json")["DesiredState"]["VisibilityTimeout"] == 45
    assert (store.done / a.file).exists()
    assert cloud.resources[(R, Q, url("orders"))]["VisibilityTimeout"] == 45


def test_a_create_whose_id_aws_assigns_is_found_at_its_real_path(tmp_path):
    sh, cloud, engine, store = session(tmp_path)
    a = plan_new(sh, engine, "ec2/volumes")
    assert a.path == "/us-east-1/ec2/volumes" and a.name is None
    edit(store, a, 'AvailabilityZone: "<string>"', 'AvailabilityZone: "us-east-1a"')
    edit(store, a, 'Size: "<integer>"', "Size: 1")
    said = []
    with sh.ctx.scope(sh.guard.budget, "write", writes=True):
        engine.push(report=lambda action, text: said.append(f"{action.label}: {text}"))
    a = store.get(1)
    assert a.identifier == "volume-0001" and a.path == a.result_path == "/us-east-1/ec2/volumes/volume-0001"
    assert said == ["[1] new /us-east-1/ec2/volumes/volume-0001: succeeded in 0 s"]   # the line names where it is


def test_a_name_already_taken_fails_and_leaves_nothing_of_ours(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("orders"))
    plan_new(sh, engine, "sqs/orders")
    (r,) = push(sh, engine)
    a = store.get(1)
    assert a.state == "failed" and a.error_code == "AlreadyExists" and a.note is None
    assert r["message"].startswith("failed: File exists (AlreadyExists: Resource of type 'AWS::SQS::Queue' with identifier")
    assert (store.dir / a.file).exists() and len(cloud.resources) == 1


def test_a_failed_create_that_left_a_resource_behind_says_so(tmp_path):
    sh, cloud, engine, store = session(tmp_path)
    cloud.script.append(("fail-after", "GeneralServiceException", "tagging failed"))
    plan_new(sh, engine, "sqs/half")
    (r,) = push(sh, engine)
    a = store.get(1)
    assert a.state == "failed" and a.note == ("left behind: /us-east-1/sqs/half exists (rm it, or fix the file and "
                                              "push again)")
    assert r["message"] == f"failed: GeneralServiceException: tagging failed; {a.note}"


def test_a_send_that_got_no_answer_keeps_its_token_so_the_retry_is_the_same_request(tmp_path):
    """Cloud Control took the create and the answer was lost. Had the action
    become `rejected`, the next attempt would have had a new token and been a
    second request."""
    sh, cloud, engine, store = session(tmp_path)
    plan_new(sh, engine, "sqs/orders")
    cloud.script.append("lost")
    (r,) = push(sh, engine)
    a = store.get(1)
    assert (a.state, r["ok"], a.attempts) == ("valid", False, 1) and a.client_token
    assert r["message"].startswith("no answer from Cloud Control (InternalFailure: the answer was lost): it may or "
                                   "may not have taken the request. Push again")
    (r,) = push(sh, engine)
    b = store.get(1)
    assert (b.state, b.client_token, b.attempts, b.request_token) == ("succeeded", a.client_token, 1, "req-1")
    assert cloud.writes() == ["CREATE", "CREATE"] and len(cloud.requests) == 1   # sent twice, one request
    assert [x["what"] for x in store.journal_lines() if x["id"] == 1][-4:] == ["no answer", "sending", "accepted",
                                                                               "succeeded"]


def test_an_edit_after_a_lost_answer_follows_the_request_that_exists(tmp_path):
    """The same token with other arguments is a ClientTokenConflictException
    that names the request: the earlier send was accepted,
    and a new token would make a second resource."""
    sh, cloud, engine, store = session(tmp_path)
    a = plan_new(sh, engine, "sqs/orders")
    cloud.script.append("lost")
    push(sh, engine)
    edit(store, a, 'DelaySeconds: "<integer>"', "DelaySeconds: 5")
    assert engine.refresh()[0].client_token == store.get(1).client_token is not None   # an edit does not drop it
    (r,) = push(sh, engine)
    a = store.get(1)
    assert (a.state, a.request_token, a.attempts) == ("succeeded", "req-1", 1) and len(cloud.requests) == 1
    assert a.note == ("an earlier send of this action had been accepted, and that is what ran: what the file says "
                      "now was not sent") and r["ok"] and r["message"].endswith(f": {a.note}")
    (made,) = cloud.resources.values()
    assert "DelaySeconds" not in made and "DelaySeconds" not in store.get_side(1, "request.json")["DesiredState"]


def test_a_throttled_or_failed_send_is_not_a_rejection(tmp_path):
    sh, cloud, engine, store = session(tmp_path)
    a = plan_new(sh, engine, "sqs/orders")
    cloud.script += [("error", "ThrottlingException", "Rate exceeded", 400),
                     ("error", "ServiceUnavailableException", "try later", 503)]
    (r,) = push(sh, engine)
    first = store.get(1)
    assert first.state == "valid" and r["message"] == ("not sent: ThrottlingException: Rate exceeded. It is still "
                                                       "valid: push again")
    (r,) = push(sh, engine)
    assert store.get(1).state == "valid" and r["message"].startswith("no answer from Cloud Control")
    edit(store, a, 'DelaySeconds: "<integer>"', "DelaySeconds: 5")   # nothing exists under the token: the edit is sent
    (r,) = push(sh, engine)
    a = store.get(1)
    assert (a.state, a.client_token, a.attempts) == ("succeeded", first.client_token, 1)
    assert json.loads(cloud.sent[-1]["DesiredState"]) == {"QueueName": "orders", "DelaySeconds": 5}
    assert len(cloud.requests) == 1


def test_a_write_only_value_is_sent_but_never_kept_or_shown(tmp_path):
    sh, cloud, engine, store = session(tmp_path, catalog=True)
    a = plan_new(sh, engine, "ssm/parameters/cfg")
    f = store.dir / a.file
    f.write_text('Name: "cfg"\nType: "String"\nValue: "v"\nDescription: "hunter2-secret-words"\n')
    (r,) = push(sh, engine)
    a = store.get(1)
    assert a.state == "succeeded" and "write-only, so not readable to confirm: Description" in a.note
    assert json.loads(cloud.sent[0]["DesiredState"])["Description"] == "hunter2-secret-words"   # sent as written
    kept = store.get_side(1, "request.json")
    assert kept["DesiredState"] == {"Name": "cfg", "Type": "String", "Value": "v",
                                    "Description": "<write-only, not shown>"}
    for file in store.state.rglob("*"):
        if file.is_file():
            assert "hunter2" not in file.read_text(), file
    assert not [r for r in sh.ctx.aws.factory.requests if "hunter2" in json.dumps(r.params)]
    assert "hunter2" in (store.done / a.file).read_text()     # only the file the user wrote still has it
    assert engine.request_of(a)["DesiredState"]["Description"] == "<write-only, not shown>"


# --- update ---------------------------------------------------------------------------
def plan_update(sh, engine, path: str):
    return engine.plan_update(target.named(sh.vfs, sh.abs_path(path), inside_ok=True))


TAGGED = dict(Tags=[{"Key": "team", "Value": "a"}])


def test_update_writes_the_current_settings_and_keeps_the_reading_as_its_base(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("orders", **TAGGED))
    a = plan_update(sh, engine, "sqs/orders/metadata.json")       # the resource's own file names the resource
    assert (a.verb, a.op, a.state, a.path, a.identifier) == ("update", "update", "draft", "/us-east-1/sqs/orders",
                                                             url("orders"))
    assert a.base_hash and store.get_side(1, "base.json") == cloud.resources[(R, Q, url("orders"))]
    text = (store.dir / a.file).read_text()
    assert "# action: update" in text and "VisibilityTimeout: 30 " in text and '# Arn: "arn:aws:sqs' in text
    (a,) = engine.refresh()
    assert a.state == "draft" and messages(a) == [
        "error: (file): no change: the file says what the resource already is (edit a value, or drop 1)"]
    assert cloud.writes() == []


def test_an_edit_becomes_a_guarded_patch_and_push_reads_the_result_back(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("orders", **TAGGED), polls=2)
    a = plan_update(sh, engine, "sqs/orders")
    edit(store, a, "VisibilityTimeout: 30 ", "VisibilityTimeout: 45 ")
    edit(store, a, 'DelaySeconds: "<integer>"', "DelaySeconds: 5")
    (a,) = engine.refresh()
    assert a.state == "valid" and a.findings == []
    assert [(c["op"]["op"], c["op"]["path"], c["was"], c["verdict"]) for c in a.changes] == [
        ("replace", "/VisibilityTimeout", 30, "in place"), ("add", "/DelaySeconds", None, "in place")]
    (r,) = push(sh, engine)
    a = store.get(1)
    assert r["ok"] and a.state == "succeeded" and a.note is None
    (sent,) = cloud.sent
    assert sent["Operation"] == "UPDATE" and sent["Identifier"] == url("orders")
    assert json.loads(sent["PatchDocument"]) == [
        {"op": "test", "path": "/VisibilityTimeout", "value": 30},      # fails the update if it moved meanwhile
        {"op": "replace", "path": "/VisibilityTimeout", "value": 45},
        {"op": "add", "path": "/DelaySeconds", "value": 5}]
    now = cloud.resources[(R, Q, url("orders"))]
    assert (now["VisibilityTimeout"], now["DelaySeconds"], now["Tags"]) == (45, 5, TAGGED["Tags"])
    assert store.get_side(1, "result.json")["VisibilityTimeout"] == 45
    gets = [c for c in cloud.f.calls if c[2] == "GetResource"]
    assert len(gets) == 3                                             # planned, re-read before sending, read back


def test_removing_a_line_removes_the_property_and_a_list_is_replaced_whole(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("orders", DelaySeconds=5, **TAGGED))
    a = plan_update(sh, engine, "sqs/orders")
    edit(store, a, "DelaySeconds: 5", "# DelaySeconds: 5")
    edit(store, a, '    Value: "a"', '    Value: "a"\n  - Key: "env"\n    Value: "dev"')
    push(sh, engine)
    patch = json.loads(cloud.sent[0]["PatchDocument"])
    assert {"op": "remove", "path": "/DelaySeconds"} in patch and {"op": "test", "path": "/DelaySeconds", "value": 5} in patch
    assert {"op": "replace", "path": "/Tags", "value": [{"Key": "env", "Value": "dev"}, {"Key": "team", "Value": "a"}]} in patch
    assert not [op for op in patch if op["op"] == "test" and op["path"] == "/Tags"]   # a list is never tested


def test_a_create_only_or_read_only_change_is_a_draft_with_the_way_forward(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("orders"))
    a = plan_update(sh, engine, "sqs/orders")
    edit(store, a, '# QueueName: "orders"', 'QueueName: "orders-v2"')    # fixed at creation: shown commented out
    (a,) = engine.refresh()
    assert a.state == "draft" and messages(a) == [
        "error: QueueName: create-only: Cloud Control only updates in place. To change it, cp this resource to a new "
        "one with the value you want, then rm this one (what it holds does not move)"]
    edit(store, a, 'QueueName: "orders-v2"', 'QueueName: "orders"\nArn: "arn:aws:sqs:us-east-1:1:other"')
    (a,) = engine.refresh()
    assert a.state == "draft" and messages(a) == ["error: Arn: read-only: AWS sets it, a write cannot"]
    assert push(sh, engine) == [] and cloud.writes() == []


def test_a_type_without_an_update_handler_is_refused_when_planned(tmp_path):
    key = {(R, "AWS::EC2::KeyPair", "k"): {"KeyName": "k", "KeyType": "rsa", "KeyPairId": "key-1"}}
    sh, cloud, engine, store = session(tmp_path, key, catalog=True)
    with pytest.raises(target.Refused, match="AWS::EC2::KeyPair has no update handler in Cloud Control"):
        plan_update(sh, engine, "ec2/key-pairs/k")
    assert store.actions() == []


def test_a_resource_that_changed_since_the_file_was_written_is_stale_and_not_sent(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("orders"))
    a = plan_update(sh, engine, "sqs/orders")
    edit(store, a, "VisibilityTimeout: 30 ", "VisibilityTimeout: 45 ")
    cloud.resources[(R, Q, url("orders"))]["DelaySeconds"] = 9          # somebody else, meanwhile
    (r,) = push(sh, engine)
    a = store.get(1)
    assert a.state == "draft" and cloud.writes() == [] and r["ok"] is False
    assert messages(a) == ["error: (file): stale: the resource changed since this file was written, so its "
                           "differences would also undo those changes. Plan the update again "
                           "(update /us-east-1/sqs/orders) and redo the edit"]
    assert r["message"].startswith("draft, not sent: stale: the resource changed")
    assert [x.state for x in engine.refresh()] == ["draft"]             # it stays a draft: the file did not change
    cloud.resources[(R, Q, url("orders"))]["Arn"] = "arn:other"         # a read-only value moving is not staleness
    del cloud.resources[(R, Q, url("orders"))]["DelaySeconds"]
    engine.check(store.get(1))
    (r,) = push(sh, engine)
    assert r["ok"] and store.get(1).state == "succeeded"


def test_a_change_between_our_re_read_and_cloud_controls_fails_the_patchs_test(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("orders"))
    a = plan_update(sh, engine, "sqs/orders")
    edit(store, a, "VisibilityTimeout: 30 ", "VisibilityTimeout: 45 ")
    cloud.script.append(("refuse", "ValidationException", "[TEST Operation] value mismatch"))
    (r,) = push(sh, engine)
    a = store.get(1)
    assert (a.state, a.error_code) == ("rejected", "ValidationException") and "TEST Operation" in r["message"]
    assert cloud.resources[(R, Q, url("orders"))]["VisibilityTimeout"] == 30    # nothing changed


def test_a_failed_update_says_what_it_changed(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("orders"))
    a = plan_update(sh, engine, "sqs/orders")
    edit(store, a, "VisibilityTimeout: 30 ", "VisibilityTimeout: 45 ")
    cloud.script.append(("fail", "InvalidRequest", "Invalid value for the parameter VisibilityTimeout."))
    (r,) = push(sh, engine)
    a = store.get(1)
    assert a.state == "failed" and a.note == "nothing was changed"
    assert r["message"] == ("failed: Invalid argument (InvalidRequest: Invalid value for the parameter "
                            "VisibilityTimeout.); nothing was changed")
    engine.check(a)
    cloud.script.append(("fail", "GeneralServiceException", "tagging failed"))
    real = cloud._end

    def half(req):                                                      # the handler changed one thing, then failed
        cloud.resources[(R, Q, url("orders"))]["VisibilityTimeout"] = 45
        real(req)

    cloud._end = half
    (r,) = push(sh, engine)
    assert store.get(1).note == "not rolled back; changed before it failed: VisibilityTimeout"


def test_what_reads_back_differently_from_the_file_is_said(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("orders"))
    a = plan_update(sh, engine, "sqs/orders")
    edit(store, a, "VisibilityTimeout: 30 ", "VisibilityTimeout: 45 ")
    real = cloud._end

    def rounds(req):                                                    # AWS stores another value than was asked
        real(req)
        cloud.resources[(R, Q, url("orders"))]["VisibilityTimeout"] = 60

    cloud._end = rounds
    (r,) = push(sh, engine)
    assert r["ok"] and store.get(1).note == "read back differently from the file: VisibilityTimeout"
    assert r["message"] == "succeeded in 0 s: read back differently from the file: VisibilityTimeout"


def test_a_complaint_the_resource_already_earned_does_not_hold_an_edit_back(tmp_path):
    """Cloud Control can return a value its own schema would refuse; the
    result of the patch is checked whole, so that would block every update."""
    sh, cloud, engine, store = session(tmp_path, queue("orders", MaximumMessageSize="262144"))   # a string, not an integer
    a = plan_update(sh, engine, "sqs/orders")
    edit(store, a, "VisibilityTimeout: 30 ", "VisibilityTimeout: 45 ")
    (a,) = engine.refresh()
    assert a.state == "valid" and [f["level"] for f in a.findings] == ["warning"]
    assert a.findings[0]["message"].endswith("(the resource is already so; not this edit's doing)")
    edit(store, a, "VisibilityTimeout: 45 ", 'VisibilityTimeout: "soon" ')
    (a,) = engine.refresh()
    assert a.state == "draft" and "'soon' is not of type 'integer'" in a.errors[0]["message"]   # this edit's own is an error


def test_a_write_only_value_in_a_patch_is_masked_where_it_is_kept(tmp_path):
    param = {(R, "AWS::SSM::Parameter", "cfg"): {"Name": "cfg", "Type": "String", "Value": "v"}}
    sh, cloud, engine, store = session(tmp_path, param, catalog=True)
    a = plan_update(sh, engine, "ssm/parameters/cfg")
    edit(store, a, 'Description: "<string>"', 'Description: "hunter2-secret-words"')
    (r,) = push(sh, engine)
    a = store.get(1)
    assert a.state == "succeeded" and json.loads(cloud.sent[0]["PatchDocument"])[-1]["value"] == "hunter2-secret-words"
    assert store.get_side(1, "request.json")["PatchDocument"] == [
        {"op": "add", "path": "/Description", "value": "<write-only, not shown>"}]
    for file in store.state.rglob("*"):
        if file.is_file():
            assert "hunter2" not in file.read_text(), file
    assert store.get(1).changes == [{"op": {"op": "add", "path": "/Description", "value": "<write-only, not shown>"},
                                    "was": "<write-only, not shown>", "verdict": "in place", "why": ""}]


def test_a_refused_write_only_value_is_not_quoted_in_the_findings(tmp_path):
    sh, cloud, engine, store = session(tmp_path, catalog=True)
    a = plan_new(sh, engine, "ssm/parameters/cfg")
    (store.dir / a.file).write_text('Name: "cfg"\nType: "String"\nValue: "v"\nTier: "hunter2-not-a-tier"\n')
    (a,) = engine.refresh()
    assert a.state == "draft" and "hunter2" not in json.dumps(a.to_json())
    assert a.errors[0]["at"] == "DesiredState/Tier" and a.errors[0]["message"] == (
        'the value does not satisfy enum: ["Standard", "Advanced", "Intelligent-Tiering"] (it is, or holds, a '
        "write-only value, so it is not quoted)")


# --- cp ---------------------------------------------------------------------------------
def plan_copy(sh, engine, path: str):
    return engine.plan_copy(target.named(sh.vfs, sh.abs_path(path)))


def test_cp_is_a_create_filled_in_from_the_source_and_a_draft_until_it_is_named(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("orders", **TAGGED))
    a = plan_copy(sh, engine, "sqs/orders")
    assert (a.verb, a.op, a.state, a.path, a.identifier, a.name) == ("cp", "create", "draft", "/us-east-1/sqs/orders",
                                                                      url("orders"), None)
    assert a.file == "001-cp-sqs-orders.yaml"
    text = (store.dir / a.file).read_text()
    assert 'QueueName: "<CHANGE: was orders>"' in text and "# copy-of: /us-east-1/sqs/orders (us-east-1)" in text
    assert "Arn" not in text.split("\n\n", 1)[1].split("# ---")[0]      # what AWS assigned is not copied
    (a,) = engine.refresh()
    assert a.state == "draft" and messages(a) == ["error: QueueName: placeholder left: <CHANGE: was orders>"]
    edit(store, a, '"<CHANGE: was orders>"', '"orders"')
    (a,) = engine.refresh()
    assert a.state == "draft" and messages(a) == ["error: QueueName: still the source's name ('orders'): a copy "
                                                  "needs its own"]
    edit(store, a, 'QueueName: "orders"', 'QueueName: "orders-2"')
    (a,) = engine.refresh()
    assert a.state == "valid"
    said = []
    with sh.ctx.scope(sh.guard.budget, "write", writes=True):
        engine.push(report=lambda action, text: said.append(f"{action.label}: {text}"))
    a = store.get(1)
    assert said == ["[1] cp /us-east-1/sqs/orders-2: succeeded in 0 s"]
    assert (a.identifier, a.path, a.result_path) == (url("orders-2"), "/us-east-1/sqs/orders-2", "/us-east-1/sqs/orders-2")
    copy = cloud.resources[(R, Q, url("orders-2"))]
    assert (copy["VisibilityTimeout"], copy["Tags"]) == (30, TAGGED["Tags"])
    assert json.loads(cloud.sent[0]["DesiredState"]) == {"QueueName": "orders-2", "Tags": TAGGED["Tags"],
                                                         "VisibilityTimeout": 30}
    assert cloud.resources[(R, Q, url("orders"))]["QueueName"] == "orders"          # the source is untouched


def test_cp_of_an_iam_user_with_or_without_a_password(tmp_path):
    """The source's LoginProfile reads back without its Password. Left as
    copied, with the Password not filled in, it is left out: a user with no
    console password, said as a warning. Changed but without a Password, it
    is an error. With one, it is sent (and never shown)."""
    user = {"UserName": "ana", "Path": "/", "Arn": f"arn:aws:iam::{ACCOUNT}:user/ana",
            "LoginProfile": {"PasswordResetRequired": False}}
    sh, cloud, engine, store = session(tmp_path, {(R, "AWS::IAM::User", "ana"): user}, catalog=True)
    a = plan_copy(sh, engine, "/global/iam/users/ana")
    assert '  Password: "<string>"' in (store.dir / a.file).read_text()
    edit(store, a, '"<CHANGE: was ana>"', '"ana-2"')
    (a,) = engine.refresh()
    assert a.state == "valid" and messages(a) == ["warning: LoginProfile: left out of the copy: Password not filled in "
                                                  "(fill in to keep LoginProfile)"]
    assert "LoginProfile" not in engine.desired(a)
    assert "LoginProfile" not in engine.request_of(a)["DesiredState"]
    edit(store, a, "PasswordResetRequired: false", "PasswordResetRequired: true")
    (a,) = engine.refresh()
    assert a.state == "draft" and messages(a) == ['error: LoginProfile/Password: required: replace its "<...>" '
                                                  'with a value']
    edit(store, a, 'Password: "<string>"', 'Password: "Pw-not-shown-1"')
    (a,) = engine.refresh()
    assert a.state == "valid" and messages(a) == []
    assert "Pw-not-shown" not in json.dumps(a.to_json())
    with sh.ctx.scope(sh.guard.budget, "write", writes=True):
        engine.push(report=lambda action, text: None)
    assert json.loads(cloud.sent[0]["DesiredState"])["LoginProfile"] == {"PasswordResetRequired": True,
                                                                          "Password": "Pw-not-shown-1"}


def test_cp_without_a_password_sends_no_login_profile(tmp_path):
    user = {"UserName": "ana", "Path": "/", "LoginProfile": {"PasswordResetRequired": False}}
    sh, cloud, engine, store = session(tmp_path, {(R, "AWS::IAM::User", "ana"): user}, catalog=True)
    a = plan_copy(sh, engine, "/global/iam/users/ana")
    edit(store, a, '"<CHANGE: was ana>"', '"ana-2"')
    with sh.ctx.scope(sh.guard.budget, "write", writes=True):
        engine.push(report=lambda action, text: None)
    assert store.get(1).state == "succeeded"
    assert json.loads(cloud.sent[0]["DesiredState"]) == {"Path": "/", "UserName": "ana-2"}


def test_cp_of_a_missing_resource_and_of_a_type_that_cannot_be_created(tmp_path):
    sh, cloud, engine, store = session(tmp_path, catalog=True)
    with pytest.raises(NotFound, match="no such resource: /us-east-1/sqs/nope"):
        plan_copy(sh, engine, "sqs/nope")
    with pytest.raises(target.Refused, match="cannot change it"):
        plan_copy(sh, engine, "rbin/images/ami-1")
    assert store.actions() == []


# --- how a refusal is worded ---------------------------------------------------------------
@pytest.mark.parametrize("code, message, words", [
    ("AlreadyExists", "Resource of type 'AWS::SQS::Queue' with identifier 'q' already exists.", "File exists"),
    ("NotFound", "Resource of type 'AWS::SQS::Queue' with identifier 'q' was not found.", "No such file or directory"),
    ("AccessDenied", "User: arn:... is not authorized to perform: sqs:DeleteQueue", "Permission denied"),
    ("GeneralServiceException", "DependencyViolation: resource sg-1 has a dependent object", "Directory not empty"),
    ("ResourceConflict", "The bucket you tried to delete is not empty", "Directory not empty"),
    ("InvalidRequest", "Property ImageId cannot be empty.", "Invalid argument"),
    ("NotStabilized", "Exceeded attempts to wait", None),
    ("ServiceLimitExceeded", "You have reached the limit of queues", None),
])
def test_a_failed_request_reads_like_a_file_system_error_and_keeps_the_apis_words(code, message, words):
    from cloudfs.write import cloudcontrol as cc

    line = cc.explain(cc.failure({"Operation": "DELETE", "OperationStatus": "FAILED", "ErrorCode": code,
                                  "StatusMessage": message}))
    assert line == (f"{words} ({code}: {message})" if words else f"{code}: {message}")


def test_a_call_refused_at_once_is_worded_the_same_way(tmp_path):
    from cloudfs.errors import classify
    from cloudfs.write import cloudcontrol as cc

    def said(code, message, status=400):
        return cc.explain(cc.refused(classify(client_error(code, message, "UpdateResource", status))))

    assert said("NotUpdatableException", "Invalid patch update: createOnlyProperties [/properties/QueueName] cannot "
                "be updated") == ("Invalid argument (NotUpdatableException: Invalid patch update: "
                                  "createOnlyProperties [/properties/QueueName] cannot be updated)")
    assert said("AccessDeniedException", "not authorized", 403) == "Permission denied (AccessDeniedException: not authorized)"
    assert said("UnsupportedActionException", "no update handler") == ("Not available here (UnsupportedActionException: "
                                                                       "no update handler)")
    assert said("ConcurrentOperationException", "another operation is in flight") == (
        "Device or resource busy (ConcurrentOperationException: another operation is in flight)")
    assert said("TypeNotFoundOrSomethingNew", "x") == "TypeNotFoundOrSomethingNew: x"


def test_an_update_of_a_resource_that_is_gone_or_cannot_be_re_read_is_not_sent(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("orders"))
    a = plan_update(sh, engine, "sqs/orders")
    edit(store, a, "VisibilityTimeout: 30 ", "VisibilityTimeout: 45 ")
    real = cloud.f.handlers[("cloudcontrol", "GetResource")]
    cloud.f.on("cloudcontrol", "GetResource",
               lambda r, p: (_ for _ in ()).throw(client_error("ThrottlingException", "Rate exceeded", "GetResource")))
    (r,) = push(sh, engine)
    assert store.get(1).state == "valid" and cloud.writes() == []
    assert r["message"] == ("not sent: the resource could not be read again (ThrottlingException: Rate exceeded). "
                            "It is still valid: push again")
    cloud.f.on("cloudcontrol", "GetResource", real)
    del cloud.resources[(R, Q, url("orders"))]
    (r,) = push(sh, engine)
    assert store.get(1).state == "draft" and cloud.writes() == []
    assert r["message"] == "draft, not sent: stale: the resource no longer exists (drop 1)"


def test_created_resource_directory_is_visible(tmp_path):
    sh, cloud, engine, store = session(tmp_path, catalog=True, budget=300)
    assert sh.run("ls logs").text is None                                           # hidden: empty
    a = plan_new(sh, engine, "logs/log-groups/app")
    push(sh, engine)
    assert store.get(1).state == "succeeded"
    assert sh.run("ls logs").text == "log-groups/"                                  # shown: its own listing decides
    assert "logs/" in sh.run("ls").text.split()
    assert sh.run("ls logs/log-groups").text == "app/"


def test_just_after_a_create_a_listing_that_does_not_show_it_yet_is_not_believed(tmp_path, monkeypatch):
    now = [2_000_000.0]
    monkeypatch.setattr("time.time", lambda: now[0])
    sh, cloud, engine, store = session(tmp_path, catalog=True, budget=300)
    plan_new(sh, engine, "logs/log-groups/app")
    push(sh, engine)
    cloud.f.on("cloudcontrol", "ListResources", lambda r, p: {"ResourceDescriptions": []})   # the listing trails the create
    assert sh.run("ls logs").text == "log-groups/"
    now[0] += 30 * 60                                # half an hour on, still nothing listed: then it is empty
    assert sh.run("ls logs").text is None


# --- the file is a form: what is left as its placeholder is not set ------------------------------
def test_a_required_setting_left_as_its_placeholder_is_named(tmp_path):
    sh, cloud, engine, store = session(tmp_path, catalog=True)
    a = plan_new(sh, engine, "ssm/parameters/cfg")
    (a,) = engine.refresh()
    assert a.state == "draft" and sorted(messages(a)) == [
        'error: Type: required: replace its "<...>" with a value',
        'error: Value: required: replace its "<...>" with a value']
    edit(store, a, '\nType: "<choose one>"', '\nType: "String"')      # not DataType, which ends the same way
    edit(store, a, '\nValue: "<string>"', '\nValue: "v"')
    (a,) = engine.refresh()
    assert a.state == "valid" and a.findings == []         # every optional line still holds its placeholder
    push(sh, engine)
    assert json.loads(cloud.sent[0]["DesiredState"]) == {"Name": "cfg", "Type": "String", "Value": "v"}


def test_an_untouched_update_form_changes_nothing_and_a_filled_line_is_added(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("orders"))
    a = plan_update(sh, engine, "sqs/orders")
    text = (store.dir / a.file).read_text()
    assert '\nDelaySeconds: "<integer>"' in text and "\n# DelaySeconds" not in text   # live, to fill in
    (a,) = engine.refresh()
    assert a.state == "draft" and messages(a)[0].startswith("error: (file): no change")
    edit(store, a, 'DelaySeconds: "<integer>"', "DelaySeconds: 5")
    push(sh, engine)
    assert json.loads(cloud.sent[0]["PatchDocument"]) == [{"op": "add", "path": "/DelaySeconds", "value": 5}]


def test_a_tag_filled_in_half_is_caught(tmp_path):
    sh, cloud, engine, store = session(tmp_path)
    a = plan_new(sh, engine, "sqs/orders")
    edit(store, a, '  - Key: "<string>"', '  - Key: "team"')        # its Value left as the placeholder
    (a,) = engine.refresh()
    assert a.state == "draft" and messages(a) == ['error: Tags/Value: required: replace its "<...>" with a value']
    edit(store, a, '    Value: "<string>"', '')                    # the line deleted: the schema still says so
    (a,) = engine.refresh()
    assert a.state == "draft" and messages(a) == ["error: DesiredState/Tags/0: 'Value' is a required property"]


# --- one plan, several processes; answers that never came; secrets below the top level ---------
def test_a_stale_copy_of_an_action_never_undoes_what_another_process_sent(tmp_path):
    """Each `exec` is a process. One that read the plan before another's push
    must not save its older copy back: the action would be valid again, and
    the next push would send it a second time."""
    sh, cloud, engine, store = session(tmp_path, queue("old"))
    plan_rm(sh, engine, "sqs/old")
    old = store.get(1)                                        # what the other process still holds
    cloud.script.append("hang")
    push(sh, engine, wait=False)
    assert store.get(1).state == "accepted"
    assert engine.check(old).state == "accepted" and store.get(1).request_token == "req-1"
    with pytest.raises(target.Refused, match="an accepted request cannot be taken back"):
        engine.drop(old)
    (r,) = push(sh, engine, [1], timeout=0)                   # and a push of it takes the request up, sends nothing
    assert r["state"] == "accepted" and cloud.writes() == ["DELETE"]


def test_a_delete_is_not_sent_once_the_resource_is_no_longer_what_the_file_shows(tmp_path):
    sh, cloud, engine, store = session(tmp_path, {**queue("a"), **queue("b")})
    plan_rm(sh, engine, "sqs/a")
    plan_rm(sh, engine, "sqs/b")
    cloud.resources[(R, Q, url("a"))]["VisibilityTimeout"] = 99      # changed since it was reviewed
    del cloud.resources[(R, Q, url("b"))]                            # deleted by someone else
    first, second = push(sh, engine, keep_going=True)
    assert cloud.writes() == [] and [store.get(i).state for i in (1, 2)] == ["draft", "draft"]
    assert first["message"] == ("draft, not sent: stale: the resource changed since this file was written, so the "
                                "file no longer shows what would be deleted. Plan it again (rm /us-east-1/sqs/a)")
    assert second["message"] == "draft, not sent: stale: the resource no longer exists (drop 2)"


def test_a_value_of_the_resource_that_reads_like_a_placeholder_is_not_taken_for_one(tmp_path):
    """An update file holds the resource's own values. One that happens to be
    "<string>" is a value: leaving it out would have removed it from the resource."""
    sh, cloud, engine, store = session(tmp_path, queue("q", Tags=[{"Key": "note", "Value": "<string>"}]))
    a = plan_update(sh, engine, "sqs/q")
    assert engine.refresh()[0].errors[0]["message"].startswith("no change")     # not "remove /Tags"
    edit(store, a, "VisibilityTimeout: 30", "VisibilityTimeout: 45")
    push(sh, engine)
    assert store.get(1).state == "succeeded"
    assert [op["path"] for op in json.loads(cloud.sent[0]["PatchDocument"]) if op["op"] != "test"] == [
        "/VisibilityTimeout"]
    assert cloud.resources[(R, Q, url("q"))]["Tags"] == [{"Key": "note", "Value": "<string>"}]


def test_an_accepted_request_cloud_control_has_forgotten_ends_as_failed_and_can_be_dropped(tmp_path):
    sh, cloud, engine, store = session(tmp_path, queue("old"))
    plan_rm(sh, engine, "sqs/old")
    cloud.script.append("hang")
    push(sh, engine, wait=False)
    kept, cloud.requests = cloud.requests, {}                  # a status is kept seven days
    real = sh.ctx.account
    sh.ctx.account = lambda: "999999999999"                    # other credentials: not theirs to ask about
    assert engine.refresh()[0].state == "accepted"
    sh.ctx.account = real
    (a,) = engine.refresh()
    assert a.state == "failed" and a.status_message == (
        "Cloud Control no longer knows this request (it keeps a request's status for seven days): read the resource "
        "to see what became of it")
    assert [(e["attempt"], e["state"], e["code"]) for e in store.ended(1)] == [(1, "failed", "Unknown")]
    engine.drop(a)
    assert store.actions() == [] and kept


def test_a_check_that_could_not_read_the_schema_judges_nothing(tmp_path):
    """Out of requests is not a verdict on the file: the record stays as it
    was, and the next status checks again."""
    import shutil

    from cloudfs.guard import Budget
    from cloudfs.write.schema import cache_dir

    sh, cloud, engine, store = session(tmp_path)
    a = plan_new(sh, engine, "sqs/orders")
    assert engine.refresh()[0].state == "valid"
    before = store.get(1)
    again, _, engine2, store2 = session(tmp_path)              # another process: no schema in memory
    shutil.rmtree(cache_dir())                                 # and none on disk
    edit(store, a, 'DelaySeconds: "<integer>"', 'DelaySeconds: "soon"')
    with again.ctx.scope(Budget(0), "command"):
        with pytest.raises(BudgetExceeded):
            engine2.refresh()
    assert store2.get(1).to_json() == before.to_json()
    (a,) = engine2.refresh()
    assert a.state == "draft" and a.errors[0]["at"] == "DesiredState/DelaySeconds"


def test_a_write_only_value_below_the_top_level_is_masked_wherever_it_is_shown():
    """A patch may replace a whole object, and a schema error may be about the
    object a password sits in: neither may carry the password to disk."""
    from cloudfs.write import validate as val
    from cloudfs.write.engine import Engine, mask

    s = example("AWS::AppStream::DirectoryConfig")
    hidden = "<write-only, not shown>"
    creds = {"AccountName": "svc", "AccountPassword": "hunter2-secret"}
    assert mask(s, {"DirectoryName": "corp", "ServiceAccountCredentials": creds}) == {
        "DirectoryName": "corp", "ServiceAccountCredentials": {"AccountName": "svc", "AccountPassword": hidden}}
    assert Engine._shown_op(s, {"op": "replace", "path": "/ServiceAccountCredentials", "value": creds}) == {
        "op": "replace", "path": "/ServiceAccountCredentials", "value": {"AccountName": "svc",
                                                                         "AccountPassword": hidden}}
    assert Engine._shown_op(s, {"op": "add", "path": "/ServiceAccountCredentials/AccountPassword",
                                "value": "hunter2-secret"})["value"] == hidden
    desired = {"DirectoryName": "corp", "OrganizationalUnitDistinguishedNames": ["OU=a"],
               "ServiceAccountCredentials": "hunter2-secret"}             # a string where the object goes
    found = val.findings("create", {"TypeName": s.type_name, "DesiredState": json.dumps(desired)}, schema=s)
    assert found and "hunter2" not in json.dumps(found)
    assert [f["at"] for f in found] == ["DesiredState/ServiceAccountCredentials"]

