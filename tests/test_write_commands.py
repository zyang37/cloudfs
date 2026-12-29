"""The commands of write mode through the shell: what they print, as text
and as JSON, and what they refuse."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fakes import ACCOUNT, make_write_shell

from cloudfs.commands import WRITE_NAMES

R = "us-east-1"
Q = "AWS::SQS::Queue"
CLOCK = r"\d\d:\d\d:\d\d"


def url(name: str) -> str:
    return f"https://sqs.{R}.amazonaws.com/{ACCOUNT}/{name}"


def queues(*names: str, **more):
    return {(R, Q, url(n)): {"QueueName": n, "QueueUrl": url(n), "Arn": f"arn:aws:sqs:{R}:{ACCOUNT}:{n}",
                             "VisibilityTimeout": 30, **more} for n in names}


def back(name: str, **settings) -> str:
    """The lines push prints under a queue it made or changed: what AWS returned."""
    props = {"QueueName": name, **settings, "QueueUrl": url(name), "Arn": f"arn:aws:sqs:{R}:{ACCOUNT}:{name}"}
    return json.dumps(props)


def say(sh, out, line: str) -> str:
    """Run a line and return what the terminal would show."""
    out.truncate(0)
    out.seek(0)
    sh.emit(sh.run(line))
    return out.getvalue()


# --- new, edit --------------------------------------------------------------
def test_new_prints_the_action_as_a_draft_and_the_file_to_edit(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path)
    plan = tmp_path / "actions"
    assert say(sh, out, "new sqs/orders") == (f"[1] new /us-east-1/sqs/orders (AWS::SQS::Queue): draft\n"
                                              f"    {plan}/001-new-sqs-orders.yaml\n")
    res = sh.run("new /us-east-1/sqs --json")
    assert res.ok and res.output["action"]["state"] == "draft" and res.output["file"] == f"{plan}/002-new-sqs.yaml"
    assert res.output["directory"] == str(plan)
    lines = say(sh, out, "status").splitlines()
    assert lines[1].split()[:4] == ["1", "new", "/us-east-1/sqs/orders", "valid"]   # named by its path: nothing else needed
    assert lines[2].split()[:4] == ["2", "new", "/us-east-1/sqs", "draft"] and cloud.writes() == []


def test_new_with_no_path_takes_the_type_from_where_you_are(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("orders"), start="/us-east-1/sqs")
    assert say(sh, out, "new").startswith("[1] new /us-east-1/sqs (AWS::SQS::Queue): draft\n")
    assert say(sh, out, "new audit").startswith("[2] new /us-east-1/sqs/audit (AWS::SQS::Queue): draft\n")
    inside, _, out2 = make_write_shell(tmp_path / "b", queues("orders"), start="/us-east-1/sqs/orders")
    assert say(inside, out2, "new").startswith("[1] new /us-east-1/sqs (AWS::SQS::Queue): draft\n")   # another of its type
    region, _, out3 = make_write_shell(tmp_path / "c", catalog=True)
    assert say(region, out3, "new") == ("new: /us-east-1: name a type directory or a resource (such as /us-east-1/sqs "
                                        "or /us-east-1/logs/log-groups/app)\n")
    assert say(region, out3, "new logs").startswith("new: /us-east-1/logs has 6 resource types: name one (/us-east-1/logs/log-groups, ")
    assert say(region, out3, "new /").startswith("new: /: name a type directory or a resource")
    assert say(region, out3, "new a b") == "new: usage: new [PATH]\n"
    assert say(region, out3, "new 'sq*'") == "new: sq*: new takes one path, not a pattern\n"
    assert say(region, out3, "new rbin/images").startswith("new: /us-east-1/rbin/images: ") and "cannot change it" in out3.getvalue()
    assert say(region, out3, "new ec2/instances/web").startswith("new: /us-east-1/ec2/instances/web: AWS assigns the id")


def test_edit_without_a_terminal_checks_the_file_and_makes_a_new_attempt(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path)
    plan = tmp_path / "actions"
    sh.run("new sqs")
    assert say(sh, out, "edit 1") == f"[1] new /us-east-1/sqs: draft (1 error; status 1)\n    {plan}/001-new-sqs.yaml\n"
    (plan / "001-new-sqs.yaml").write_text('QueueName: "orders"\nVisibilityTimeout: 45\n')
    assert say(sh, out, "edit 1") == f"[1] new /us-east-1/sqs: valid\n    {plan}/001-new-sqs.yaml\n"
    cloud.script.append(("refuse", "ValidationException", "no"))
    assert "rejected: Invalid argument (ValidationException: no)" in say(sh, out, "push")
    assert "[1] new /us-east-1/sqs: rejected, not sent again as it is (edit 1 makes it a new attempt)" in say(sh, out, "push 1")
    assert say(sh, out, "edit 1").startswith(                                         # unchanged, and meant again
        "[1] new /us-east-1/sqs: valid (it was rejected: push sends it as a new attempt)\n")
    assert say(sh, out, "push").splitlines()[0] == "[1] new /us-east-1/sqs/orders: succeeded in 0 s"
    assert say(sh, out, "edit 1") == "edit: 1 is succeeded: there is nothing left to edit\n"
    assert say(sh, out, "edit") == "edit: usage: edit N\n" and say(sh, out, "edit 5") == "edit: no action 5 (status lists them)\n"
    assert cloud.writes() == ["CREATE", "CREATE"]


def test_an_edit_outside_cloudfs_is_seen_by_the_next_status_even_after_a_rejection(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path)
    plan = tmp_path / "actions"
    sh.run("new sqs/orders")
    cloud.script.append(("refuse", "ValidationException", "bad delay"))
    sh.run("push")
    assert say(sh, out, "status").splitlines()[1].split()[3] == "rejected"
    f = plan / "001-new-sqs-orders.yaml"
    f.write_text(f.read_text() + "DelaySeconds: 5\n")          # an agent fixes the file with its own tools
    assert say(sh, out, "status").splitlines()[1].split()[3] == "valid"
    assert say(sh, out, "push") == ("[1] new /us-east-1/sqs/orders: succeeded in 0 s\n"
                                    f"  identifier  {url('orders')}\n"
                                    f"  read back   {back('orders', DelaySeconds=5)}\n")


# --- update, cp ---------------------------------------------------------------
def test_update_prints_a_draft_and_status_shows_each_change(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("orders"))
    plan = tmp_path / "actions"
    assert say(sh, out, "update sqs/orders") == (f"[1] update /us-east-1/sqs/orders: draft\n"
                                                 f"    {plan}/001-update-sqs-orders.yaml\n")
    f = plan / "001-update-sqs-orders.yaml"
    f.write_text(f.read_text().replace("VisibilityTimeout: 30 ", "VisibilityTimeout: 45 "))
    assert say(sh, out, "edit 1").splitlines()[0] == "[1] update /us-east-1/sqs/orders: valid (1 change, in place)"
    text = say(sh, out, "status 1")
    assert "  change      replace /VisibilityTimeout: 30 -> 45 (in place)" in text.splitlines()
    assert '"PatchDocument": [{"op": "test", "path": "/VisibilityTimeout", "value": 30}, {"op": "replace", ' in text
    assert "  needs IAM   sqs:SetQueueAttributes, " in text
    res = sh.run("status 1 --json")
    assert res.output["changes"][0]["verdict"] == "in place" and res.output["request"]["Identifier"] == url("orders")
    after = {**queues("orders")[(R, Q, url("orders"))], "VisibilityTimeout": 45}
    assert say(sh, out, "push") == ("[1] update /us-east-1/sqs/orders: succeeded in 0 s\n"   # no new identifier
                                    f"  read back  {json.dumps(after)}\n")
    assert cloud.resources[(R, Q, url("orders"))]["VisibilityTimeout"] == 45


def test_update_and_cp_take_the_resource_you_are_in_or_name(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("orders"), start="/us-east-1/sqs/orders")
    assert say(sh, out, "update").startswith("[1] update /us-east-1/sqs/orders: draft\n")
    assert say(sh, out, "cp").startswith("[2] cp /us-east-1/sqs/orders (AWS::SQS::Queue): draft\n")
    assert say(sh, out, "update metadata.json").startswith("[3] update /us-east-1/sqs/orders: draft\n")
    up, _, out2 = make_write_shell(tmp_path / "b", queues("orders"), start="/us-east-1/sqs", catalog=True)
    for name in ("update", "cp"):
        assert say(up, out2, name) == f"{name}: name a resource\n"
        assert say(up, out2, f"{name} /us-east-1/sqs") == (f"{name}: /us-east-1/sqs is a directory of AWS::SQS::Queue: "
                                                          "name one resource in it\n")
        assert say(up, out2, f"{name} nope") == f"{name}: /us-east-1/sqs/nope: No such file or directory\n"
        assert say(up, out2, f"{name} 'o*'") == f"{name}: o*: {name} takes one resource path at a time, not a pattern\n"
    assert say(up, out2, "cp orders/metadata.json").startswith("cp: /us-east-1/sqs/orders/metadata.json is inside the resource")
    assert say(up, out2, "cp orders orders-2") == ("cp: usage: cp [SRC] (no destination: the copy is created beside SRC, "
                                                   "and its file names it)\n")
    assert say(up, out2, "update a b") == "update: usage: update [PATH]\n"
    assert say(up, out2, "update /us-east-1/ec2/key-pairs/k").startswith(
        "update: /us-east-1/ec2/key-pairs/k: AWS::EC2::KeyPair has no update handler in Cloud Control")
    assert say(up, out2, "status") == "no planned actions (new, update, cp and rm plan one)\n"


def test_a_link_is_refused_and_the_message_names_its_target(tmp_path):
    from cloudfs.model import Entry, Kind
    from cloudfs.nodes import LinkNode
    from cloudfs.write import target

    sh, cloud, out = make_write_shell(tmp_path, queues("orders"))
    real = sh.vfs.resolve

    def resolve(logical, want="any", follow_last=True):
        if logical == "/us-east-1/sqs/orders/dead-letter" and not follow_last:
            return LinkNode(logical, "/us-east-1/sqs/dlq", Entry(name="dead-letter", kind=Kind.LINK))
        return real(logical, want, follow_last)

    sh.vfs.resolve = resolve
    for name in ("update", "cp", "rm"):
        assert say(sh, out, f"{name} sqs/orders/dead-letter") == (
            f"{name}: /us-east-1/sqs/orders/dead-letter is a link to /us-east-1/sqs/dlq: name that path\n")
    assert target.Refused.__mro__[1].__name__ == "UsageError"


def test_cp_plans_a_copy_that_is_named_in_its_file(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("orders"))
    plan = tmp_path / "actions"
    assert say(sh, out, "cp sqs/orders") == (f"[1] cp /us-east-1/sqs/orders (AWS::SQS::Queue): draft\n"
                                             f"    {plan}/001-cp-sqs-orders.yaml\n")
    text = say(sh, out, "status 1")
    assert text.splitlines()[0] == "[1] cp /us-east-1/sqs/orders: draft (1 error; status 1)"
    assert re.search(rf"^  copy of +{re.escape(url('orders'))}$", text, re.M)
    assert re.search(r"^  error +QueueName: placeholder left: <CHANGE: was orders>$", text, re.M)
    f = plan / "001-cp-sqs-orders.yaml"
    f.write_text(f.read_text().replace('"<CHANGE: was orders>"', '"orders-2"'))
    assert say(sh, out, "push").splitlines()[:2] == ["[1] cp /us-east-1/sqs/orders-2: succeeded in 0 s",
                                                     f"  identifier  {url('orders-2')}"]
    text = say(sh, out, "status 1")
    assert re.search(rf"^  identifier +{re.escape(url('orders-2'))}$", text, re.M)
    assert "now at /us-east-1/sqs/orders-2" in text
    assert sorted(i for (_, _, i) in cloud.resources) == [url("orders"), url("orders-2")]


# --- rm ---------------------------------------------------------------------
def test_rm_plans_and_prints_the_action(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("old", "older"))
    assert say(sh, out, "rm sqs/old") == "[1] rm /us-east-1/sqs/old: valid\n"   # nothing to edit: no file line
    assert (tmp_path / "actions" / "001-rm-sqs-old.yaml").exists()              # the plan's directory still shows it
    res = sh.run("rm /us-east-1/sqs/older --json")
    (a,) = res.output["actions"]
    assert res.ok and (a["id"], a["state"], a["identifier"]) == (2, "valid", url("older"))
    assert res.output["directory"] == f"{tmp_path}/actions" and cloud.writes() == []


def test_rm_with_no_path_is_the_resource_you_are_in(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("old"), start="/us-east-1/sqs/old")
    assert say(sh, out, "rm").startswith("[1] rm /us-east-1/sqs/old: valid\n")
    sh2, _, out2 = make_write_shell(tmp_path / "b", queues("old"), start="/us-east-1/sqs")
    assert say(sh2, out2, "rm") == "rm: name a resource\n"
    sh3, _, out3 = make_write_shell(tmp_path / "c", queues("old"), start="/us-east-1")
    assert say(sh3, out3, "rm") == "rm: name a resource\n"


def test_rm_refuses_what_is_not_one_resource(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("old"), catalog=True)
    assert say(sh, out, "rm sqs") == ("rm: /us-east-1/sqs is a directory of AWS::SQS::Queue: name one resource in it\n")
    assert say(sh, out, "rm 'sqs/o*'") == "rm: sqs/o*: rm takes one resource path at a time, not a pattern\n"
    assert say(sh, out, "rm sqs/old/metadata.json") == (
        "rm: /us-east-1/sqs/old/metadata.json is inside the resource /us-east-1/sqs/old: name /us-east-1/sqs/old\n")
    assert say(sh, out, "rm /") == ("rm: /: name a type directory or a resource (such as /us-east-1/sqs or "
                                    "/us-east-1/logs/log-groups/app)\n")
    assert say(sh, out, "rm sqs/nope") == "rm: /us-east-1/sqs/nope: No such file or directory\n"
    assert say(sh, out, "rm -f sqs/nope") == ""            # as rm(1): a missing path is not an error
    assert say(sh, out, "rm -r sqs/old") == "rm: invalid option -- 'r'\n"
    assert say(sh, out, "status") == "no planned actions (new, update, cp and rm plan one)\n" and cloud.writes() == []


def test_rm_of_several_paths_plans_what_it_can_and_reports_the_rest(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("a", "c"))
    res = sh.run("rm sqs/a sqs/b sqs/c")
    assert not res.ok and res.error == "/us-east-1/sqs/b: No such file or directory"
    assert [x["path"] for x in res.output["actions"]] == ["/us-east-1/sqs/a", "/us-east-1/sqs/c"]


# --- status ---------------------------------------------------------------------
def test_status_is_a_table_with_a_time_and_a_closing_line(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("old", "older", "oldest"))
    for n in ("old", "older", "oldest"):
        sh.run(f"rm sqs/{n}")
    plan = tmp_path / "actions"
    (plan / "002-rm-sqs-older.yaml").write_text("Nope: 1\n")
    lines = say(sh, out, "status").splitlines()
    assert re.fullmatch(r"  #  ACTION  PATH                   STATE  TIME", lines[0])
    assert re.fullmatch(rf"  1  rm      /us-east-1/sqs/old     valid  {CLOCK}", lines[1])
    assert re.fullmatch(rf"  2  rm      /us-east-1/sqs/older   draft  {CLOCK}", lines[2])
    assert lines[4] == "2 valid (push sends them), 1 draft (status 2 says why)"
    res = sh.run("status --json")
    assert [(a["id"], a["state"]) for a in res.output["actions"]] == [(1, "valid"), (2, "draft"), (3, "valid")]
    assert res.output["directory"] == str(plan)


def test_status_n_is_one_action_in_full(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("old"))
    sh.run("rm sqs/old")
    text = say(sh, out, "status 1")
    assert text.splitlines()[0] == "[1] rm /us-east-1/sqs/old: valid"
    for row in ("  type        AWS::SQS::Queue in us-east-1", f"  identifier  {url('old')}",
                f"  file        {tmp_path}/actions/001-rm-sqs-old.yaml",
                '  request     {"operation": "cloudcontrol:DeleteResource", "region": "us-east-1", "TypeName": '
                f'"AWS::SQS::Queue", "Identifier": "{url("old")}"}}',
                "  needs IAM   sqs:DeleteQueue, sqs:GetQueueAttributes"):
        assert row in text.splitlines(), row
    (tmp_path / "actions" / "001-rm-sqs-old.yaml").write_text("A: 1\nB: [\n")
    text = say(sh, out, "status 1")
    assert text.splitlines()[0] == "[1] rm /us-east-1/sqs/old: draft (1 error; status 1)"
    assert re.search(r"  error +\(file\) \(line \d\): ", text) and "request" not in text
    assert say(sh, out, "status 7") == "status: no action 7 (status lists them)\n"
    assert say(sh, out, "status x") == "status: x: not an action's number (status lists them)\n"


def test_status_n_after_a_push_shows_the_request_the_events_and_the_result(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("old", "stuck"), polls=2)
    cloud.script += ["ok", ("fail", "GeneralServiceException", "DependencyViolation: in use")]
    sh.run("rm sqs/old")
    sh.run("rm sqs/stuck")
    sh.run("push -k")
    done, failed = say(sh, out, "status 1"), say(sh, out, "status 2")
    assert done.splitlines()[0] == "[1] rm /us-east-1/sqs/old: succeeded"
    assert re.search(rf"  sent +{CLOCK}, attempt 1, request token req-1", done)
    assert re.search(rf"  events +IN_PROGRESS {CLOCK} -> SUCCESS {CLOCK}", done)
    assert re.search(r"  result +in 0 s", done) and f"{tmp_path}/actions/done/001-rm-sqs-old.yaml" in done
    assert '"ClientToken": "' in done
    assert failed.splitlines()[0] == "[2] rm /us-east-1/sqs/stuck: failed"
    assert re.search(r"  failed +GeneralServiceException: DependencyViolation: in use", failed)
    res = sh.run("status 1 --json")
    assert res.output["state"] == "succeeded" and res.output["request"]["Identifier"] == url("old")
    assert [e["OperationStatus"] for e in res.output["events"]] == ["IN_PROGRESS", "SUCCESS"]


# --- push -----------------------------------------------------------------------
def test_push_says_how_each_action_went(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("a", "b"))
    sh.run("rm sqs/a")
    sh.run("rm sqs/b")
    assert say(sh, out, "push") == ("[1] rm /us-east-1/sqs/a: succeeded in 0 s\n"
                                    "[2] rm /us-east-1/sqs/b: succeeded in 0 s\n")
    assert cloud.writes() == ["DELETE", "DELETE"] and cloud.resources == {}
    assert say(sh, out, "push") == "nothing to push: no valid action\n"
    lines = say(sh, out, "status").splitlines()
    assert lines[-1] == "2 succeeded" and "succeeded" in lines[1]


def test_push_that_does_not_all_succeed_exits_2_and_says_what_was_held_back(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("a", "b", "c"))
    cloud.script += ["ok", ("refuse", "ValidationException", "bad identifier")]
    for n in "abc":
        sh.run(f"rm sqs/{n}")
    out.truncate(0)
    out.seek(0)
    res = sh.run("push")
    assert not res.ok and res.status == 2 and res.error == "1 of 2 did not succeed"
    assert out.getvalue().splitlines() == [                       # said as each action ended, before the command returned
        "[1] rm /us-east-1/sqs/a: succeeded in 0 s",
        "[2] rm /us-east-1/sqs/b: rejected: Invalid argument (ValidationException: bad identifier)"]
    assert res.text == "1 not sent (3): push stopped at the first that did not succeed (-k keeps going)"
    assert res.output["lines"] == [*out.getvalue().splitlines(), res.text]
    assert [(r["id"], r["ok"], r["state"]) for r in res.output["results"]] == [
        (1, True, "succeeded"), (2, False, "rejected"), (3, None, "valid")]
    out.truncate(0)
    out.seek(0)
    res = sh.run("push 3 --json")
    assert res.ok and res.status == 0 and res.json and res.output["results"][0]["state"] == "succeeded"
    assert out.getvalue() == "" and res.output["lines"] == ["[3] rm /us-east-1/sqs/c: succeeded in 0 s"]   # JSON: nothing streamed


def test_push_prints_what_aws_returned_and_gives_it_as_data(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("old"))
    sh.run("new sqs/orders")
    sh.run("rm sqs/old")
    out.truncate(0)
    out.seek(0)
    res = sh.run("push")
    made = {"QueueName": "orders", "QueueUrl": url("orders"), "Arn": f"arn:aws:sqs:{R}:{ACCOUNT}:orders"}
    assert out.getvalue().splitlines() == res.output["lines"] == [
        "[1] new /us-east-1/sqs/orders: succeeded in 0 s",
        f"  identifier  {url('orders')}",
        f"  read back   {json.dumps(made)}",
        "[2] rm /us-east-1/sqs/old: succeeded in 0 s"]              # a delete returns nothing to show
    assert [(r["identifier"], r["result"]) for r in res.output["results"]] == [(url("orders"), made),
                                                                               (url("old"), None)]
    assert say(sh, out, "push 1").splitlines()[0] == "[1] new /us-east-1/sqs/orders: already succeeded"


def test_a_failed_push_returns_no_result(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path)
    cloud.script.append(("fail", "AlreadyExists", "a queue named orders exists"))
    sh.run("new sqs/orders")
    res = sh.run("push")
    assert not res.ok and [(r["state"], r["result"]) for r in res.output["results"]] == [("failed", None)]
    assert len(res.output["lines"]) == 1 and "a queue named orders exists" in res.output["lines"][0]


def test_a_scripted_push_always_waits(tmp_path):
    """--no-wait is the shell's: an agent's one call must be the one that says how the write ended."""
    sh, cloud, out = make_write_shell(tmp_path, queues("a"))
    sh.run("rm sqs/a")
    assert say(sh, out, "push --no-wait") == "push: unknown option --no-wait\n"
    assert "--no-wait" not in say(sh, out, "push --help") and cloud.writes() == []
    assert say(sh, out, "push") == "[1] rm /us-east-1/sqs/a: succeeded in 0 s\n"
    shell, _, out2 = make_write_shell(tmp_path / "shell", interactive=True)
    assert "--no-wait" in say(shell, out2, "push --help")


def test_push_options(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("a", "b"), interactive=True)
    cloud.script += ["hang"]
    sh.run("rm sqs/a")
    sh.run("rm sqs/b")
    assert say(sh, out, "push 1 --no-wait") == "[1] rm /us-east-1/sqs/a: accepted (status 1 follows it)\n"
    text = say(sh, out, "push 1 --timeout 0")
    assert text.startswith("[1] rm /us-east-1/sqs/a: accepted, still running after 0 s") and "push: 1 of 1 did not" in text
    assert "1 valid (push sends it), 1 accepted (still running: status asks again)" in say(sh, out, "status")
    assert say(sh, out, "push x") == "push: x: not an action's number (status lists them)\n"
    assert say(sh, out, "push --timeout soon") == "push: --timeout takes seconds\n"
    assert say(sh, out, "push 9") == "no action 9\npush: 1 of 1 did not succeed\n"
    assert say(sh, out, "push --force") == "push: unknown option --force\n"
    assert cloud.writes() == ["DELETE"]


def test_push_retry_sends_a_failed_action_again_and_status_keeps_the_earlier_attempt(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("stuck"))
    cloud.script += [("fail", "GeneralServiceException", "DependencyViolation: in use"), "ok"]
    sh.run("rm sqs/stuck")
    sh.run("push")
    assert say(sh, out, "push 1").startswith("[1] rm /us-east-1/sqs/stuck: failed, not sent again as it is "
                                             "(push --retry 1 sends it again; edit 1 to change it first)\n")
    assert say(sh, out, "push --retry") == "push: --retry takes the numbers of failed actions (status lists them)\n"
    assert say(sh, out, "push --retry 1") == "[1] rm /us-east-1/sqs/stuck: succeeded in 0 s\n"
    assert say(sh, out, "push --retry 1") == ("push: 1 is succeeded: --retry sends only a failed action again "
                                              "(it is done)\n")
    text = say(sh, out, "status 1")
    assert re.search(rf"  attempt 1 +failed {CLOCK}: GeneralServiceException: DependencyViolation: in use", text)
    assert re.search(rf"  sent +{CLOCK}, attempt 2, request token req-2", text) and not re.search(r"^  failed ", text, re.M)
    res = sh.run("status 1 --json")
    assert [(e["attempt"], e["state"]) for e in res.output["earlier"]] == [(1, "failed")]
    assert cloud.writes() == ["DELETE", "DELETE"]


def test_status_of_a_failed_action_does_not_list_its_own_failure_as_earlier(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("stuck"))
    cloud.script += [("fail", "GeneralServiceException", "one"), ("fail", "GeneralServiceException", "two")]
    sh.run("rm sqs/stuck")
    sh.run("push")
    sh.run("push --retry 1")
    text = say(sh, out, "status 1")
    assert re.search(r"  attempt 1 +failed .*: GeneralServiceException: one", text) and "attempt 2 " not in text
    assert re.search(r"  failed +GeneralServiceException: two", text)


def test_push_with_only_drafts_says_so(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("a"))
    sh.run("rm sqs/a")
    (tmp_path / "actions" / "001-rm-sqs-a.yaml").write_text("X: 1\n")
    assert say(sh, out, "push") == "nothing to push: no valid action (1 draft: status says why)\n"
    assert say(sh, out, "push 1") == "[1] rm /us-east-1/sqs/a: draft, not sent (status 1 says why)\npush: 1 of 1 did not succeed\n"


def test_push_is_the_only_command_that_sends_and_it_sends_from_the_write_phase(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("a"))
    for line in ("rm sqs/a", "status", "status 1", "drop 1", "rm sqs/a", "status"):
        sh.run(line)
    assert cloud.writes() == [] and not [r for r in sh.ctx.aws.factory.requests if r.phase == "write"]
    sh.run("push")
    phases = {(r.operation, r.phase) for r in sh.ctx.aws.factory.requests if r.phase == "write"}
    assert ("DeleteResource", "write") in phases and cloud.writes() == ["DELETE"]


# --- drop -----------------------------------------------------------------------
def test_drop_takes_an_action_out_of_the_plan(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("a", "b"))
    sh.run("rm sqs/a")
    sh.run("rm sqs/b")
    assert say(sh, out, "drop 1") == "[1] rm /us-east-1/sqs/a: dropped\n"
    assert not (tmp_path / "actions" / "001-rm-sqs-a.yaml").exists()
    lines = say(sh, out, "status").splitlines()
    assert len(lines) == 3 and lines[1].lstrip().startswith("2  rm")
    assert say(sh, out, "drop 1") == "drop: no action 1 (status lists them)\n"
    assert say(sh, out, "drop") == "drop: usage: drop N...\n"
    journal = [json.loads(x) for x in (tmp_path / "actions" / ".state" / "journal.jsonl").read_text().splitlines()]
    assert [(x["what"], x["id"]) for x in journal if x["what"] == "dropped"] == [("dropped", 1)]
    sh.run("push")
    assert list(cloud.resources) == list(queues("a"))                 # the dropped delete was never sent
    assert say(sh, out, "drop 2").startswith("drop: 2 has succeeded")   # what was sent stays on the list


@pytest.mark.parametrize("blocked", ["record", "file"])
def test_drop_preserves_the_draft_when_removal_fails(tmp_path, monkeypatch, blocked):
    sh, cloud, _ = make_write_shell(tmp_path)
    assert sh.run("new sqs").ok
    draft, = sh.run("status").output["actions"]
    assert draft["state"] == "draft"
    store = sh.write.store
    editable = store.dir / draft["file"]
    record = store.state / "001"
    text = editable.read_text()
    original_rename, original_unlink = Path.rename, Path.unlink

    def rename(path, target):
        if blocked == "record" and path == record:
            raise PermissionError("cannot move action record")
        return original_rename(path, target)

    def unlink(path, *args, **kwargs):
        if blocked == "file" and path == editable:
            raise PermissionError("cannot remove action file")
        return original_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", rename)
        patch.setattr(Path, "unlink", unlink)
        result = sh.run("drop 1")

    assert not result.ok and "could not drop action 1" in result.error
    assert editable.read_text() == text
    assert sh.run("status").output["actions"] == [draft]
    assert all(line["what"] != "dropped" for line in store.journal_lines())

    assert sh.run("drop 1").ok
    assert sh.run("status").output["actions"] == []
    assert not editable.exists() and not record.exists()
    assert cloud.writes() == []


# --- the session ----------------------------------------------------------------
def test_the_banner_names_the_directory_and_leaving_with_work_left_says_how_to_resume(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("a", "b"))
    plan = tmp_path / "actions"
    assert sh.write.banner() == ("Write mode: new, update, cp and rm plan changes; push sends them. "
                                 f"Planned actions are YAML files in {plan}.")
    assert sh.write.closing() is None
    sh.run("rm sqs/a")
    cloud.script.append("hang")
    sh.run("rm sqs/b")
    sh.run("push 2 --timeout 0")
    assert sh.write.closing() == (f"cloudfs: 1 valid, 1 accepted left in {plan} "
                                  "(a --write session on that directory carries on)")
    again, cloud2, out2 = make_write_shell(tmp_path, queues("a", "b"))     # the same directory: the plan is there
    cloud2.requests = cloud.requests                                   # (and the same cloud: it knows the request)
    assert again.write.banner().endswith(f"Planned actions are YAML files in {plan} (2 there already: status).")
    assert [x.split()[:4] for x in say(again, out2, "status").splitlines()[1:3]] == [
        ["1", "rm", "/us-east-1/sqs/a", "valid"], ["2", "rm", "/us-east-1/sqs/b", "accepted"]]


def test_the_plan_is_kept_in_action_state_where_cloudfs_was_started(tmp_path, monkeypatch):
    """So an agent sees and edits the action files beside its own work, and
    the next run started there (each `exec` is its own process) finds them."""
    from fakes import make_shell

    from cloudfs import write as write_mode
    from cloudfs.cli import _action_state

    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    assert _action_state(True, None) is None                       # the session's own default
    assert _action_state(True, str(tmp_path / "elsewhere")) == tmp_path / "elsewhere"
    assert _action_state(False, None) is None and not (work / "action-state").exists()   # read-only: nothing is made
    sh, _, _ = make_shell()
    session = write_mode.Session(sh.vfs)                          # no directory given
    assert session.store.dir == (work / "action-state").resolve() and (work / "action-state" / ".state").is_dir()
    assert str(session.store.dir) in session.banner()


@pytest.mark.parametrize("name", list(WRITE_NAMES))
def test_every_write_command_answers_help_and_rejects_an_unknown_option(tmp_path, name):
    sh, cloud, out = make_write_shell(tmp_path)
    res = sh.run(f"{name} --help")
    command = next(c for c in sh.write.commands if c.name == name)
    assert res.ok and res.text.startswith(command.usage) and res.text.endswith("help lists every command.")
    res = sh.run(f"{name} --no-such-option")
    assert not res.ok and "unknown option --no-such-option" in res.error
    assert cloud.f.calls == []


def test_the_session_has_exactly_the_eight_write_commands_and_help_lists_them(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path)
    assert tuple(c.name for c in sh.write.commands) == WRITE_NAMES
    assert [c.name for c in sh.write.commands if c.mutates] == ["push"]
    text = sh.run("help").text
    for c in sh.write.commands:
        assert f"  {c.usage}" in text, c.name


def test_the_write_mode_page_has_a_row_for_every_write_command(tmp_path):
    page = Path(__file__).resolve().parent.parent / "docs" / "write-mode" / "index.md"
    table = [line for line in page.read_text().splitlines() if line.startswith("| `")]
    documented = {re.match(r"\| `([^\s`]+)", line).group(1) for line in table}
    sh, _, _ = make_write_shell(tmp_path)
    assert {c.name for c in sh.write.commands} <= documented
    for c in sh.write.commands:      # and the row shows the usage `help` prints
        assert any(line.startswith(f"| `{c.usage}") for line in table) or c.name == "push", c.usage
    assert any(line.startswith("| `push [N...] [--timeout S] [--no-wait] [-k]`") for line in table)


def test_drop_takes_back_only_what_is_still_planned(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("a", "b"))
    sh.run("rm sqs/a")
    sh.run("push")
    assert say(sh, out, "drop 1") == ("drop: 1 has succeeded: there is nothing left to drop (it stays listed for "
                                      "the session)\n")
    cloud.script.append("hang")
    sh.run("rm sqs/b")
    sh.run("push --timeout 0")
    assert say(sh, out, "drop 2") == ("drop: 2: Cloud Control is working on it; an accepted request cannot be "
                                      "taken back\n")
    assert [x.split()[3] for x in say(sh, out, "status").splitlines()[1:3]] == ["succeeded", "accepted"]


def test_update_takes_a_resources_configuration_file_and_no_other_file_inside_it(tmp_path):
    sh, cloud, out = make_write_shell(tmp_path, queues("orders"))
    assert say(sh, out, "update sqs/orders/metadata.json").startswith("[1] update /us-east-1/sqs/orders: draft\n")
    assert say(sh, out, "update sqs/orders/attributes.json") == (
        "update: /us-east-1/sqs/orders/attributes.json is inside the resource /us-east-1/sqs/orders: "
        "name /us-east-1/sqs/orders\n")


def test_action_state_requires_write_mode(tmp_path):
    from typer.testing import CliRunner

    from cloudfs.cli import app

    run = CliRunner().invoke
    r = run(app, ["exec", "--action-state", str(tmp_path / "plan"), "pwd"])
    assert r.exit_code == 2 and "--action-state needs --write" in r.output
    assert not (tmp_path / "plan").exists() and not (tmp_path / "action-state").exists()


def test_push_in_plain_text_says_once_that_a_slow_write_is_still_going(tmp_path, monkeypatch):
    """Report progress while AWS processes a write."""
    from cloudfs.write import commands as write_commands

    monkeypatch.setattr(write_commands, "SLOW", 0.0)
    sh, cloud, out = make_write_shell(tmp_path, queues("a"), polls=3)
    sh.run("rm sqs/a")
    assert say(sh, out, "push").splitlines() == [
        "[1] rm /us-east-1/sqs/a: accepted, AWS is still working on it (some writes take a minute or two)",
        "[1] rm /us-east-1/sqs/a: succeeded in 0 s"]
    monkeypatch.setattr(write_commands, "SLOW", 5.0)
    sh2, cloud2, out2 = make_write_shell(tmp_path / "b", queues("a"), polls=3)       # a quick one says nothing extra
    sh2.run("rm sqs/a")
    assert say(sh2, out2, "push") == "[1] rm /us-east-1/sqs/a: succeeded in 0 s\n"
    assert sh2.run("status --json").output["actions"][0]["state"] == "succeeded"


# --- a push nobody waited for to the end -----------------------------------------
def test_status_says_how_a_request_ended_with_what_aws_returned(tmp_path):
    """A push that stopped waiting (^C, --timeout) never said the outcome: the status that sees it end does."""
    sh, cloud, out = make_write_shell(tmp_path, polls=1)
    sh.run("new sqs/orders")
    assert "accepted, still running after 0 s" in say(sh, out, "push --timeout 0")
    made = {"QueueName": "orders", "QueueUrl": url("orders"), "Arn": f"arn:aws:sqs:{R}:{ACCOUNT}:orders"}
    res = sh.run("status")
    assert res.output["ended"] == res.text.splitlines()[:3] == [
        "[1] new /us-east-1/sqs/orders: succeeded",
        f"  identifier  {url('orders')}",
        f"  read back   {json.dumps(made)}"]
    assert res.text.splitlines()[-1] == "1 succeeded"
    again = sh.run("status")                                         # said once: after that the table, and status N
    assert again.output["ended"] == [] and again.text.splitlines()[0].split()[:2] == ["#", "ACTION"]
    assert f"  read back   {json.dumps(made)}" in say(sh, out, "status 1").splitlines()


def test_ctrl_c_at_the_shell_leaves_the_wait_and_says_the_request_goes_on(tmp_path, monkeypatch):
    from cloudfs.write import cloudcontrol as cc

    def interrupted(*a, **kw):
        raise KeyboardInterrupt

    monkeypatch.setattr(cc, "wait", interrupted)
    sh, cloud, out = make_write_shell(tmp_path, queues("a"), polls=3, interactive=True)
    sh.run("rm sqs/a")
    assert say(sh, out, "push") == ("[1] rm /us-east-1/sqs/a: accepted, still running at AWS (nothing is cancelled; "
                                    "status says how it ended, push 1 waits again)\npush: stopped waiting\n")
    assert cloud.writes() == ["DELETE"] and sh.write.store.actions()[0].state == "accepted"
    script, _, _ = make_write_shell(tmp_path / "exec", queues("a"), polls=3)      # a scripted run is ended by ^C
    script.run("rm sqs/a")
    with pytest.raises(KeyboardInterrupt):
        script.run("push")


def test_the_wait_reports_progress_every_second_between_polls(monkeypatch):
    """Polls are up to ten seconds apart: a progress line that only moved then looked like a hang."""
    from cloudfs.write import cloudcontrol as cc

    clock = [0.0]
    monkeypatch.setattr(cc.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cc.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(cc, "status", lambda ctx, region, token: {"RequestToken": token, "OperationStatus": "SUCCESS"})
    seen: list[float] = []
    event = cc.wait(None, R, {"RequestToken": "t", "OperationStatus": "IN_PROGRESS"}, deadline=60, poll=4.0,
                    progress=lambda e, s: seen.append(s))
    assert event["OperationStatus"] == "SUCCESS" and seen == [0.0, 1.0, 2.0, 3.0] and clock[0] == 4.0
