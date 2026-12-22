"""Core behavior against fake AWS: display, lazy loading, caching, errors, guard."""

from __future__ import annotations

import io
import json
import re

import pytest
from fakes import ACCOUNT, RequestLog, cached_count, cached_view, cc_schema, client_error, make_shell, names, status

from cloudfs import paths
from cloudfs.guard import Budget, BudgetExceeded, Guard, OperationNotAllowed, default_allowlist


def queues_setup(n_pages: int = 1, per_page: int = 2):
    def setup(f):
        f.on("cloudformation", "DescribeType", lambda r, p: cc_schema("QueueUrl"))

        def lst(r, p):
            if p["TypeName"] != "AWS::SQS::Queue":
                return {"ResourceDescriptions": []}
            page = int(p.get("NextToken") or 0)
            items = [{"Identifier": f"https://sqs.{r}.amazonaws.com/{ACCOUNT}/q{page}-{i}",
                      "Properties": json.dumps({"QueueUrl": "u"})} for i in range(per_page)]
            out = {"ResourceDescriptions": items}
            if page + 1 < n_pages:
                out["NextToken"] = str(page + 1)
            return out

        def get(r, p):
            if p["Identifier"].endswith("/missing"):
                raise client_error("ResourceNotFoundException", "gone", "GetResource")
            return {"ResourceDescription": {"Identifier": p["Identifier"],
                                            "Properties": json.dumps({"QueueUrl": p["Identifier"]})}}

        def list_queues(r, p):
            page = int(p.get("NextToken") or 0)
            out = {"QueueUrls": [f"https://sqs.{r}.amazonaws.com/{ACCOUNT}/q{page}-{i}" for i in range(per_page)]}
            if page + 1 < n_pages:
                out["NextToken"] = str(page + 1)
            return out

        f.on("cloudcontrol", "ListResources", lst)
        f.on("cloudcontrol", "GetResource", get)
        f.on("sqs", "ListQueues", list_queues)

    return setup


def run(sh, *lines):
    return [sh.run(line) for line in lines]


# --- paths ------------------------------------------------------------------
@pytest.mark.parametrize("name", ["", "a", "a/b", "%", "50%off", ".", "..", "x\ny", "café", " sp "])
def test_escape_roundtrip(name):
    e = paths.escape(name)
    assert "/" not in e and e not in (".", "..", "")
    assert paths.unescape(e) == name


def test_normalize_is_lexical():
    assert paths.normalize("..", "/a/b/c") == "/a/b"
    assert paths.normalize("../../..", "/a") == "/"
    assert paths.normalize("x//y/./", "/a") == "/a/x/y"
    assert paths.normalize("/abs", "/a") == "/abs"


# --- display after every command ---------------------------------------------
def test_startup_shows_account_path_and_items():
    sh, f, out = make_shell(start="/us-east-1")
    res = sh.startup()
    assert res.output["account"] == ACCOUNT
    assert sh.cwd == "/us-east-1"
    for svc in ("ec2", "s3", "sqs", "cloudwatch"):
        assert svc in names(sh)
    # Starting in a region costs only the account lookup.
    assert f.ops() == ["sts:GetCallerIdentity"]


def test_error_still_shows_cwd():
    sh, f, _ = make_shell(start="/us-east-1")
    sh.startup()
    res = sh.run("cd nosuchservice")
    assert not res.ok and res.error == "/us-east-1/nosuchservice: No such file or directory"
    assert sh.cwd == "/us-east-1"


def test_cat_and_ls_elsewhere_keep_cwd():
    sh, f, _ = make_shell(queues_setup(), start="/us-east-1/sqs", budget=30)
    sh.startup()
    res = sh.run("ls /us-east-1")
    assert res.text == "sqs/"  # the only service with anything in it
    assert sh.cwd == "/us-east-1/sqs"


# --- lazy loading ------------------------------------------------------------
def test_deep_jump_scans_only_destination():
    sh, f, _ = make_shell(queues_setup(), start="/")
    sh.startup()
    before = len(f.calls)
    res = sh.run("cd /us-east-1/sqs/q0-1")
    assert res.ok, res.error
    ops = [c[2] for c in f.calls[before:]]
    assert ops == ["DescribeType", "GetResource"]  # no ListResources for queues/
    assert status(sh, "metadata.json") == "file; cached"


def test_revisit_within_ttl_makes_no_calls():
    sh, f, _ = make_shell(queues_setup(), start="/us-east-1/sqs")
    sh.startup()
    n = len(f.calls)
    run(sh, "cd ..", "cd sqs", "ls", "ls -l")
    assert len(f.calls) == n


def test_refresh_rescans():
    sh, f, _ = make_shell(queues_setup(), start="/us-east-1/sqs")
    sh.startup()
    n = len(f.calls)
    sh.run("refresh")
    assert [c[2] for c in f.calls[n:]] == ["ListQueues"]


def test_pagination_next_and_counts():
    sh, f, _ = make_shell(queues_setup(n_pages=2, per_page=3), start="/us-east-1")
    sh.startup()
    assert sh.run("cd sqs").ok
    v = cached_view(sh)
    assert v["more"] and v["count"] == 3
    assert sh.run("ls --next").ok
    v = cached_view(sh)
    assert v["count"] == 6 and not v["more"]
    assert "q1-2" in names(sh)


def test_lower_bound_count_from_incomplete_first_page():
    sh, f, _ = make_shell(queues_setup(n_pages=2, per_page=3), start="/", lookahead=5)
    sh.startup()
    assert sh.run("cd us-east-1").ok
    assert status(sh, "sqs") == "at least 3 entries"


def every_type_has_one(f):
    """Cloud Control lists one resource of every type."""
    f.on("cloudformation", "DescribeType", lambda r, p: cc_schema("Id"))
    f.on("cloudcontrol", "ListResources", lambda r, p: {"ResourceDescriptions": [
        {"Identifier": f"{p['TypeName'].split('::')[-1].lower()}-1", "Properties": json.dumps({"Id": "x"})}]})


def test_lookahead_is_tagged_and_bounded():
    sh, f, _ = make_shell(every_type_has_one, start="/us-east-1", lookahead=2)
    sh.startup()
    # cd checks that ec2/ has something (instances/ does); look-ahead then
    # scans the next categories, each DescribeType + ListResources.
    sh.run("cd ec2")
    look = [r for r in sh.ctx.aws.factory.requests if r.phase == "lookahead" and r.sent and r.command == sh.guard.command_no]
    assert len(look) == 2
    assert all(r.operation in ("DescribeType", "ListResources") for r in look)


def test_not_found_resource_fails_cd():
    sh, f, _ = make_shell(queues_setup(), start="/us-east-1/sqs")
    sh.startup()
    res = sh.run("cd missing")
    assert not res.ok and res.error.endswith("No such file or directory") and "gone" in res.detail
    assert sh.cwd == "/us-east-1/sqs"


def test_a_region_shaped_name_that_is_not_a_region_fails_cd():
    """Seen: `cd /us-west-9` landed there (a regex said it looked like a
    region). Before `ls /` has read the account's list, botocore's list of
    every region decides, without a request; the home region is taken as
    given. Fakes offer no list, so this one lends the session botocore's."""
    from types import SimpleNamespace

    sh, f, _ = make_shell(queues_setup(), start="/us-east-1")
    sh.startup()
    sh.ctx.aws.factory.session = SimpleNamespace(
        get_available_regions=lambda service, partition_name="aws": ["us-east-1", "us-west-2", "ap-east-1"]
        if partition_name == "aws" else [])
    n = len(f.calls)
    res = sh.run("cd /us-west-9")
    assert not res.ok and res.error == "/us-west-9: No such file or directory", res.error
    assert sh.cwd == "/us-east-1" and len(f.calls) == n  # no request to decide it
    assert sh.run("cd /ap-east-1").ok  # a real region this account may not have enabled: entered
    assert sh.run("cd /us-west-2").ok
    sh.run("ls /")  # the account's own list from here on (us-east-1, us-west-2)
    assert not sh.run("cd /ap-east-1").ok and sh.run("cd /us-west-2").ok


def test_cd_refuses_a_directory_whose_read_failed_when_nothing_says_it_exists():
    """Seen: `cd efs/file-systems/nope` landed there because the read failed
    with an internal error, which is not "not found". cd refuses a directory
    whose read failed outright when nothing is cached for it and no listing
    names it; a denied read, or a resource its type's listing shows, is
    entered as before, and ls says what is wrong."""
    fail = {"code": "ServiceInternalErrorException"}

    def setup(f):
        queues_setup()(f)
        f.on("cloudformation", "DescribeType", lambda r, p: cc_schema("Arn"))
        f.on("cloudcontrol", "ListResources", lambda r, p: {"ResourceDescriptions": [
            {"Identifier": "listed", "Properties": json.dumps({"Arn": "listed"})}]})

        def get(r, p):
            raise client_error(fail["code"], "Handler returned status FAILED: internal error", "GetResource")

        f.on("cloudcontrol", "GetResource", get)

    sh, f, _ = make_shell(setup, start="/us-east-1", catalog=True, budget=300)
    sh.startup()
    res = sh.run("cd lambda/functions/nope")
    assert not res.ok and res.error.startswith("error: /us-east-1/lambda/functions/nope: ") \
        and "ServiceInternalErrorException" in res.error
    assert sh.cwd == "/us-east-1"
    sh.run("ls lambda/functions")  # now the listing names `listed`: it exists, whatever its read says
    assert sh.run("cd lambda/functions/listed").ok and sh.cwd == "/us-east-1/lambda/functions/listed"
    assert not sh.run("cd ../nope").ok and sh.cwd == "/us-east-1/lambda/functions/listed"
    fail["code"] = "AccessDeniedException"  # denied is not "does not exist": entered, as before
    sh.run("clear")
    assert sh.run("cd /us-east-1/lambda/functions/secret").ok


def test_denied_is_shown_and_unavailable_is_left_out():
    def setup(f):
        f.on("cloudformation", "DescribeType", lambda r, p: cc_schema("X", handlers=("read",))
             if p["TypeName"] == "AWS::EC2::Volume" else cc_schema("X"))

        def lst(r, p):
            raise client_error("AccessDeniedException", "nope", "ListResources")

        f.on("cloudcontrol", "ListResources", lst)

    sh, f, _ = make_shell(setup, start="/us-east-1/ec2")
    sh.startup()
    res = sh.run("cd instances")
    assert res.ok and cached_view(sh)["status"] == "denied"
    res = sh.run("cd ../volumes")  # the path still answers, with its own reason
    assert cached_view(sh)["status"] == "unavailable"
    res = sh.run("cd ..")
    # Denied is not "none": it stays. A type the region does not offer has nothing.
    assert status(sh, "instances") == "denied" and "volumes" not in names(sh)
    assert "volumes/" not in sh.run("ls").text and "instances/" in sh.run("ls").text


# --- guard -------------------------------------------------------------------
def test_allowlist_has_no_body_reads_or_writes():
    # CreateSession issues S3 Express session credentials; it changes no resource.
    ops = {o for _, o in default_allowlist()} - {"CreateSession"}
    assert "GetObject" not in ops and "ReceiveMessage" not in ops
    assert not any(o.startswith(("Put", "Create", "Delete", "Update", "Send", "Set", "Modify", "Terminate"))
                   for o in ops)


def test_debug_count_excludes_refusals_and_late_calls_from_an_earlier_command():
    guard = Guard()
    guard.begin_command()
    earlier = Budget(5, command=guard.command_no)
    guard.set_budget(earlier, "lookahead")
    guard.check("sqs", "us-east-1", "ListQueues", {})
    assert guard.command_calls == 1

    guard.begin_command()
    guard.check("sqs", "us-east-1", "ListQueues", {})
    assert guard.command_calls == 0
    guard.set_budget(Budget(5, command=guard.command_no), "command")
    with pytest.raises(OperationNotAllowed):
        guard.check("sqs", "us-east-1", "ReceiveMessage", {})
    guard.check("sqs", "us-east-1", "ListQueues", {})
    assert guard.command_calls == 1


def test_guard_refuses_before_sending():
    g = Guard()
    requests = RequestLog(g)
    with pytest.raises(OperationNotAllowed):
        g.check("s3", "us-east-1", "GetObject", {"Bucket": "b", "Key": "k"})
    with pytest.raises(OperationNotAllowed):
        g.check("sqs", "us-east-1", "ReceiveMessage", {})
    assert [r.sent for r in requests] == [False, False]


def test_guard_blocks_real_botocore_client_before_any_request():
    import boto3

    g = Guard()
    requests = RequestLog(g)
    c = boto3.client("s3", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="y")
    g.attach(c, "s3", "us-east-1")
    sent = []
    c.meta.events.register("before-send.*.*", lambda **kw: sent.append(1))
    with pytest.raises(OperationNotAllowed):
        c.get_object(Bucket="b", Key="k")
    assert sent == []
    assert requests[-1].params == {"Bucket": "b", "Key": "k"}


def test_budget():
    g = Guard()
    g.set_budget(Budget(1))
    g.check("sts", "us-east-1", "GetCallerIdentity", {})
    with pytest.raises(BudgetExceeded):
        g.check("sts", "us-east-1", "GetCallerIdentity", {})


def test_view_never_scans():
    sh, f, _ = make_shell(queues_setup(), start="/us-east-1/sqs", ttl=0.0)
    sh.startup()
    n = len(f.calls)
    sh.run("pwd")
    assert cached_view(sh)["stale"]  # stale, but the view reuses it
    assert len(f.calls) == n


def test_stat_reports_type_and_identity():
    sh, f, _ = make_shell(queues_setup(), start="/us-east-1")
    sh.startup()
    n = len(f.calls)
    res = sh.run("stat sqs/q0-0/metadata.json")
    assert res.ok and len(f.calls) == n
    assert res.output["type"] == "file"


def test_json_output_shape():
    sh, f, out = make_shell(queues_setup(), start="/us-east-1")
    sh.startup()
    res = sh.run("cd sqs --json")
    sh.emit(res)
    line = json.loads(out.getvalue().strip().splitlines()[-1])
    assert line["ok"] and line["output"]["path"] == "/us-east-1/sqs" and "cwd" not in line
    sh.emit(sh.run("ls --json"))
    line = json.loads(out.getvalue().strip().splitlines()[-1])
    names = [e["name"] for e in line["output"]["entries"]]
    assert names == ["q0-0", "q0-1"]
    assert line["output"]["entries"][0]["identifier"].endswith("/q0-0")


def test_background_prefetch_fills_directory_counts():
    import threading

    gate = threading.Event()

    def setup(f):
        queues_setup()(f)
        inner = f.handlers[("cloudcontrol", "ListResources")]

        def slow(r, p):
            gate.wait(2)
            return inner(r, p)

        f.on("cloudcontrol", "ListResources", slow)

    sh, f, _ = make_shell(setup, start="/")
    from cloudfs.scheduler import Scheduler

    sh.lookahead = Scheduler(sh.vfs)
    sh.startup()
    sh.run("cd us-east-1")
    gate.set()
    sh.lookahead.wait(5)
    sh.run("pwd")
    assert status(sh, "sqs") == "2 entries"
    sh.lookahead.close()
    sh.ctx.close()


def test_index_keeps_only_viewed_pages():
    sh, f, _ = make_shell(queues_setup(n_pages=50, per_page=100), start="/us-east-1")
    sh.startup()
    sh.run("cd sqs")       # one page
    sh.run("ls --next")    # up to max_pages (10) more
    assert cached_count(sh, "entries") == 1100  # eleven pages viewed out of 50


def test_cloudcontrol_invalid_id_is_not_found():
    from cloudfs.errors import classify
    from cloudfs.model import NotFound

    err = client_error("InvalidRequestException", "Invalid id: \"i-nope\" (HandlerErrorCode: NotFound)", "GetResource")
    assert isinstance(classify(err), NotFound)
    assert not isinstance(classify(client_error("InvalidRequestException", "bad TypeName", "ListResources")),
                          NotFound)
    # An identifier the handler rejects as malformed names nothing (seen: acm wants an
    # ARN, secretsmanager "is not a valid ARN"); the same words on a listing stay an error.
    for msg in ("Secret Id nope is not a valid ARN. Provide a full secret ARN (HandlerErrorCode: InvalidRequest)",
                "Handler returned status FAILED: 2 validation errors detected: Value of the input at "
                "'certificateArn' failed to satisfy constraint: Member must have length greater than or equal to 20"):
        assert isinstance(classify(client_error("InvalidRequestException", msg, "GetResource")), NotFound)
        assert not isinstance(classify(client_error("InvalidRequestException", msg, "ListResources")), NotFound)


# --- normal-file-system behavior --------------------------------
def emitted(sh, out, line):
    out.seek(0)
    out.truncate()
    sh.emit(sh.run(line))
    return out.getvalue()


def test_commands_print_only_their_own_output():
    sh, f, out = make_shell(queues_setup(), start="/us-east-1")
    sh.startup()
    assert emitted(sh, out, "cd sqs") == ""                      # cd is silent
    assert emitted(sh, out, "pwd") == "/us-east-1/sqs\n"
    assert emitted(sh, out, "ls") == "q0-0/\nq0-1/\n"
    assert emitted(sh, out, "cd nope/x").startswith("cd: ")       # one error line, nothing else
    assert "PATH" not in emitted(sh, out, "cat q0-0/metadata.json")


def test_home_directory_and_tilde():
    sh, f, out = make_shell(queues_setup(), start="/us-east-1")
    sh.startup()
    sh.run("cd /")
    sh.run("cd")
    assert sh.cwd == "/us-east-1"
    sh.run("cd ~/sqs")
    assert sh.cwd == "/us-east-1/sqs"


def test_unix_flags_and_help_aliases():
    sh, f, out = make_shell(queues_setup(), start="/us-east-1")
    sh.startup()
    assert sh.run("ls -la sqs").ok
    assert "invalid option" in sh.run("ls -z").error
    for h in ("--help", "-h", "help", "?"):
        assert "read-only file system" in sh.run(h).text        # the whole help page
    for h in ("ls --help", "ls -h", "help ls", "help ll", "help dir"):
        text = sh.run(h).text                                   # ls's entry only
        assert text.startswith("ls [-l]") and "read-only file system" not in text and "cd [PATH]" not in text
        assert text.endswith("help lists every command.")
    res = sh.run("help nope")
    assert not res.ok and res.error == "no such command: nope (help lists them)"
    assert not sh.run("help ls cd").ok


def test_ls_loads_every_page():
    sh, f, out = make_shell(queues_setup(n_pages=3, per_page=2), start="/us-east-1")
    sh.startup()
    res = sh.run("ls sqs")
    assert res.text.count("/") == 6 and "more entries" not in res.text


def test_ls_long_shows_facts_not_bookkeeping():
    sh, f, out = make_shell(queues_setup(), start="/us-east-1", lookahead=5)
    sh.startup()
    text = sh.run("ls -l").text
    assert text.splitlines()[0].startswith("total ")
    assert "not scanned" not in text and "cached" not in text
    assert any(ln.startswith("2 items") and ln.endswith("  sqs/") for ln in text.splitlines())


def test_find_by_name_and_type():
    sh, f, out = make_shell(queues_setup(), start="/us-east-1")
    sh.startup()
    res = sh.run("find sqs -name 'q0-1*'")
    assert res.text.splitlines()[0] == "sqs/q0-1"
    res = sh.run("find /us-east-1/sqs -type f")
    assert "metadata.json" in res.text and all(line.endswith(".json") for line in res.text.splitlines())


def test_find_is_bounded():
    sh, f, out = make_shell(queues_setup(per_page=50), start="/us-east-1")
    sh.startup()
    res = sh.run("find sqs")  # 50 queues: one listing call; their files need no reads
    assert res.ok and res.text.count("metadata.json") == 50
    sh.walk_budget = 2
    res = sh.run("find /us-east-1")
    assert not res.ok and res.error.startswith("stopped early: ") and res.text  # what it found so far, then why
    assert len([r for r in sh.ctx.aws.factory.requests if r.command == sh.guard.command_no and r.sent]) <= 2


def test_ls_recursive():
    sh, f, out = make_shell(queues_setup(), start="/us-east-1")
    sh.startup()
    text = sh.run("ls -R sqs").text
    assert text.startswith("/us-east-1/sqs:\nq0-0/\nq0-1/")
    assert "/us-east-1/sqs/q0-0:\nmetadata.json" in text


def test_a_resource_type_with_nothing_in_it_is_hidden():
    """Hidden like a dotfile, not absent: ls leaves it out, ls -a shows it
    (ls -l -a says "empty"), and its path works as an empty directory's."""
    sh, f, out = make_shell(queues_setup(per_page=0), start="/us-east-1", budget=30)
    sh.startup()
    for line in ("ls", "ls -l"):
        assert "sqs/" not in (sh.run(line).text or ""), line
    assert "sqs/" in sh.run("ls -a").text.splitlines()
    assert status(sh, "sqs") == "empty"
    assert sh.run("ls sqs").text is None
    assert sh.run("ls -l /us-east-1/sqs").text == "total 0"
    assert sh.run("ls -R sqs").text == "/us-east-1/sqs:"
    assert sh.run("find sqs").text == "sqs"
    assert sh.run("stat sqs").output["type"] == "directory"
    assert sh.run("cat sqs").error == "/us-east-1/sqs: Is a directory"
    assert sh.run("cd sqs").ok and sh.cwd == "/us-east-1/sqs"
    assert "/us-east-1/sqs" not in (sh.run("find /us-east-1 -maxdepth 2").text or "")


def test_empty_categories_are_hidden_in_their_service():
    def setup(f):
        every_type_has_one(f)
        f.on("cloudcontrol", "ListResources", lambda r, p: {"ResourceDescriptions": [] if p["TypeName"] in (
            "AWS::EC2::Instance", "AWS::EC2::Volume") else [{"Identifier": "sg-1", "Properties": "{}"}]})

    sh, f, out = make_shell(setup, start="/us-east-1", budget=30)
    sh.startup()
    text = sh.run("ls ec2").text.splitlines()
    assert text[0] == "security-groups/" and "instances/" not in text and "volumes/" not in text
    assert sh.run("ls -a ec2").text.splitlines()[:3] == ["instances/", "volumes/", "security-groups/"]
    res = sh.run("cd ec2/instances")
    assert res.ok and sh.run("ls").text is None  # an empty directory, not a missing one
    # A resource reached by its own path does not need its category listed.
    assert sh.run("cd /us-east-1/ec2/security-groups/sg-1").ok


def test_a_failed_listing_is_never_taken_for_empty():
    def setup(f):
        every_type_has_one(f)
        f.on("cloudcontrol", "ListResources", lambda r, p: (_ for _ in ()).throw(
            client_error("ThrottlingException", "slow down", "ListResources", 400)))

    sh, f, out = make_shell(setup, start="/us-east-1", budget=30)
    sh.startup()
    assert {"instances/", "volumes/", "security-groups/"} <= set(sh.run("ls ec2").text.splitlines())


def test_the_display_after_a_command_never_scans_for_emptiness():
    sh, f, out = make_shell(queues_setup(), start="/us-east-1")
    sh.startup()
    n = len(f.calls)
    sh.run("pwd")
    assert len(f.calls) == n and {"sqs", "ec2"} <= set(names(sh))  # unknown: shown


def test_clear_forgets_the_cloud_and_reads_it_again():
    world = {"n": 2}

    def setup(f):
        queues_setup()(f)
        f.on("sqs", "ListQueues", lambda r, p: {"QueueUrls": [
            f"https://sqs.{r}.amazonaws.com/{ACCOUNT}/q{i}" for i in range(world["n"])]})

    sh, f, out = make_shell(setup, start="/us-east-1/sqs")
    sh.startup()
    assert sh.run("ls").text == "q0/\nq1/"
    world["n"] = 3
    assert sh.run("ls").text == "q0/\nq1/"   # cached within the TTL
    n = len(f.calls)
    res = sh.run("clear")
    assert res.ok and res.text is None and res.clear_screen
    assert f.calls[n:] == [] and cached_count(sh, "scans") == 0  # forgotten, nothing read yet
    assert sh.run("ls").text == "q0/\nq1/\nq2/"                       # the next command reads the cloud
    assert [c[2] for c in f.calls[n:]] == ["ListQueues"]
    assert not sh.run("clear now").ok


def test_clear_wipes_the_screen_only_on_a_terminal():
    class Tty(io.StringIO):
        def isatty(self):
            return True

    sh, f, out = make_shell(queues_setup(), start="/us-east-1")
    sh.startup()
    sh.emit(sh.run("clear"))
    assert out.getvalue() == "cache cleared: the next command reads the cloud afresh\n"  # no screen: say so
    sh.out = Tty()
    sh.emit(sh.run("clear"))
    assert sh.out.getvalue() == "\033[H\033[2J\033[3J"
    sh.json_mode = True
    sh.out = Tty()
    sh.emit(sh.run("clear"))
    assert json.loads(sh.out.getvalue())["output"]["cleared"] is True


def test_errors_are_plain_and_hint_at_regions():
    sh, f, out = make_shell(queues_setup(), start="/us-east-1")
    sh.startup()
    res = sh.run("ls /sqs")
    assert res.error == "/sqs: No such file or directory (regions come first: try /us-east-1/sqs)"
    res = sh.run("cat sqs/missing")
    assert res.error == "/us-east-1/sqs/missing: No such file or directory"
    assert "ResourceNotFoundException" in res.detail   # the API detail stays in JSON
    res = sh.run("stat sqs/missing")
    assert res.error.endswith("No such file or directory")


def test_cat_on_a_resource_prints_its_configuration_and_any_other_directory_is_a_directory():
    """Reading a resource directly returns its configuration."""
    sh, f, out = make_shell(queues_setup(), start="/us-east-1")
    sh.startup()
    res = sh.run("cat sqs/q0-0")
    assert res.ok and res.output and res.output == sh.run("cat sqs/q0-0/metadata.json").output
    assert res.text == sh.run("cat sqs/q0-0/metadata.json").text
    assert sh.run("cat sqs").error == "/us-east-1/sqs: Is a directory"                     # a type directory
    assert sh.run("cat sqs/q0-0/metrics").error == "/us-east-1/sqs/q0-0/metrics: Is a directory"
    both = sh.run("cat sqs/q0-0 sqs/q0-1")
    assert both.ok and both.text.startswith("==> sqs/q0-0 <==\n{") and "\n\n==> sqs/q0-1 <==\n{" in both.text


def test_an_index_from_an_older_version_is_rebuilt(tmp_path):
    import sqlite3

    from cloudfs.index import Index

    old = tmp_path / "old.sqlite"
    db = sqlite3.connect(old)
    db.execute("CREATE TABLE scans (path TEXT PRIMARY KEY, scanned_at REAL NOT NULL, complete INTEGER NOT NULL, "
               "next_token TEXT, status TEXT NOT NULL, error TEXT, pages INTEGER NOT NULL, count INTEGER NOT NULL)")
    db.execute("INSERT INTO scans VALUES ('/x', 1, 1, NULL, 'ok', NULL, 1, 0)")
    db.commit()
    db.close()
    idx = Index(old)
    assert idx.get_scan("/x") is None          # rebuilt, not crashed on the missing column
    idx.kv_set("k", 1)
    idx.close()
    assert Index(old).kv_get("k") == 1         # the current version is kept


def test_ls_and_cat_keep_going_after_a_missing_path():
    sh, f, out = make_shell(queues_setup(), start="/us-east-1", budget=30)
    sh.startup()
    res = sh.run("ls /us-east-1/sqs/missing /us-east-1/sqs /us-east-1/nosuch")
    assert not res.ok
    assert res.text.startswith("/us-east-1/sqs:\nq0-0/")          # the path that exists is listed
    assert res.error.splitlines() == ["/us-east-1/sqs/missing: No such file or directory",
                                      "/us-east-1/nosuch: No such file or directory"]
    sh.emit(res)
    assert out.getvalue().splitlines()[-2:] == ["ls: /us-east-1/sqs/missing: No such file or directory",
                                                "ls: /us-east-1/nosuch: No such file or directory"]
    res = sh.run("cat /us-east-1/sqs/q0-0/metadata.json /us-east-1/sqs/missing/metadata.json")
    assert not res.ok and res.text and "missing" in res.error


def regions_setup(regions, queues_in):
    """Every region has a default security group; queues only where listed."""
    def setup(f):
        f.on("ec2", "DescribeRegions", lambda r, p: {"Regions": [
            {"RegionName": x, "OptInStatus": "opt-in-not-required"} for x in regions]})
        f.on("cloudformation", "DescribeType", lambda r, p: cc_schema("Id"))
        f.on("cloudcontrol", "ListResources", lambda r, p: {"ResourceDescriptions": [
            {"Identifier": f"sg-{r}", "Properties": "{}"}] if p["TypeName"] == "AWS::EC2::SecurityGroup" else []})
        f.on("sqs", "ListQueues", lambda r, p: {"QueueUrls": [
            f"https://sqs.{r}.amazonaws.com/{ACCOUNT}/app-{r}"] if r in queues_in else []})
    return setup


def test_find_from_root_searches_home_first_and_reaches_other_regions():
    regions = [f"zz-test-{i}" for i in range(1, 16)] + ["us-east-1", "us-west-2"]
    sh, f, out = make_shell(regions_setup(regions, {"us-east-1", "us-west-2"}), start="/us-east-1", budget=30)
    sh.walk_budget = 200
    sh.startup()
    res = sh.run("find / -name 'app-*'")
    assert res.output["matches"][:2] == ["/us-east-1/sqs/app-us-east-1", "/us-west-2/sqs/app-us-west-2"], res.output
    res = sh.run("find / -maxdepth 3 -name 'app-*'")
    assert res.output["complete"], res.output["stopped"]


def test_ls_recursive_from_root_lists_the_home_region_first_and_completely():
    """`ls -R /` went region by region in listing order, a level at a time,
    so a budget that ran out had shown the top of every region and the
    bottom of none. Like find, it now lists the home region to its end first."""
    regions = ["ap-test-1", "us-east-1", "us-west-2"]
    sh, f, out = make_shell(regions_setup(regions, {"us-east-1", "us-west-2"}), start="/us-east-1", budget=30)
    sh.walk_budget = 400
    sh.startup()
    res = sh.run("ls -R /")
    assert res.ok, res.error
    heads = [line[:-1] for line in res.text.splitlines() if line.startswith("/") and line.endswith(":")]
    assert heads[0] == "/"
    home = [i for i, h in enumerate(heads) if h == "/us-east-1" or h.startswith("/us-east-1/")]
    assert home == list(range(1, len(home) + 1)), heads        # every home block, before any other region's
    assert "/us-east-1/sqs/app-us-east-1" in heads and "/us-east-1/ec2/security-groups/sg-us-east-1" in heads
    rest = heads[len(home) + 1:]
    assert rest[:2] == ["/ap-test-1", "/us-west-2"], heads     # then the others, breadth-first in listing order
    assert "/us-west-2/sqs/app-us-west-2" in rest
    # Below a region nothing changes: there is no home to put first.
    assert sh.run("ls -R /us-west-2").text.splitlines()[0] == "/us-west-2:"


def test_a_stopped_ls_recursive_from_root_has_shown_the_home_region():
    regions = [f"zz-test-{i}" for i in range(1, 16)] + ["us-east-1"]
    sh, f, out = make_shell(regions_setup(regions, {"us-east-1"}), start="/us-east-1", budget=30)
    sh.walk_budget = 60
    sh.startup()
    res = sh.run("ls -R /")
    assert not res.ok and res.status == 2
    assert "stopped early" in res.error and "/us-east-1 searched completely" in res.error, res.error
    assert "/us-east-1/sqs/app-us-east-1:" in res.text


def test_find_never_prints_an_empty_type_directory():
    sh, f, out = make_shell(regions_setup(["us-east-1"], set()), start="/us-east-1", budget=30)
    sh.walk_budget = 200
    sh.startup()
    found = sh.run("find /us-east-1 -maxdepth 2").output["matches"]
    assert "/us-east-1/ec2/security-groups" in found
    assert not any(p.endswith(("/instances", "/volumes", "/sqs", "/s3", "/sns")) for p in found), found
    found = sh.run("find /us-east-1 -type d").output["matches"]
    assert "/us-east-1/ec2" in found and "/us-east-1/ec2/instances" not in found and "/us-east-1/sqs" not in found
    text = sh.run("ls -R /us-east-1/ec2").text
    assert "instances" not in text and "/us-east-1/ec2/security-groups:" in text


def test_a_stopped_find_says_how_far_it_got():
    regions = [f"zz-test-{i}" for i in range(1, 16)] + ["us-east-1"]
    sh, f, out = make_shell(regions_setup(regions, {"us-east-1"}), start="/us-east-1", budget=30)
    sh.walk_budget = 40
    sh.startup()
    res = sh.run("find / -name 'app-*'")
    assert res.output["matches"] == ["/us-east-1/sqs/app-us-east-1"]
    assert res.output["stopped"] == ("request budget of 40 used up; /us-east-1 searched completely, "
                                     "other regions to -maxdepth 2")
    # what it says can be rerun: at that depth the search completes
    assert sh.run("find / -maxdepth 2 -name 'sqs'").output["complete"]


def test_find_matches_a_resource_by_its_arn_name_compound_part_and_name_tag():
    """ARN- and id-named resources answer to `-name` by the name inside the
    ARN, each part of an `a|b` identifier, and their Name tag (walk.aliases)."""
    def setup(f):
        def lst(r, p):
            t = p["TypeName"]
            if t == "AWS::SageMaker::Image":
                return {"ResourceDescriptions": [{"Identifier": f"arn:aws:sagemaker:{r}:{ACCOUNT}:image/sample-lab",
                                                  "Properties": json.dumps({"ImageName": "sample-lab"})}]}
            if t == "AWS::Lambda::Function":
                return {"ResourceDescriptions": [{"Identifier": "fn-1", "Properties": json.dumps(
                    {"FunctionName": "fn-1", "Tags": [{"Key": "Name", "Value": "sample-worker"}]})}]}
            if t == "AWS::Backup::BackupSelection":
                return {"ResourceDescriptions": [{"Identifier": "plan-1|sample-selection", "Properties": "{}"}]}
            return {"ResourceDescriptions": []}
        f.on("cloudcontrol", "ListResources", lst)
    sh, f, out = make_shell(setup, start="/us-east-1", catalog=True)
    sh.startup()
    res = sh.run("find sagemaker lambda backup -name 'sample-*'")
    assert res.ok, res.error
    found = sorted(paths.unescape(paths.split(m)[-1]) for m in res.output["matches"])
    assert found == [f"arn:aws:sagemaker:us-east-1:{ACCOUNT}:image/sample-lab", "fn-1", "plan-1|sample-selection"], found
    assert res.text.splitlines()[0] == f"sagemaker/images/arn:aws:sagemaker:us-east-1:{ACCOUNT}:image%2Fsample-lab"
    assert sh.run("find sagemaker -iname 'SAMPLE-L*'").output["matches"]
    assert not sh.run("find lambda -name 'fn-2'").output["matches"]


def test_find_takes_a_glob_path_one_service_in_every_region():
    regions = [f"zz-test-{i}" for i in range(1, 16)] + ["us-east-1", "us-west-2"]
    sh, f, out = make_shell(regions_setup(regions, {"us-east-1", "us-west-2"}), start="/us-east-1", budget=30)
    sh.walk_budget = 200
    sh.startup()
    res = sh.run("find '/*/sqs' -name 'app-*'")
    assert res.ok, res.error
    assert res.output["matches"] == ["/us-east-1/sqs/app-us-east-1", "/us-west-2/sqs/app-us-west-2"], res.output
    assert res.output["complete"]
    assert not any(r.operation == "ListResources" and r.sent for r in sh.ctx.aws.factory.requests
                   if r.command == sh.guard.command_no), "a glob over sqs lists no other type"


@pytest.mark.parametrize("bad", ["/us-east-1/nosuch", "/us-west-9/sqs"])
def test_find_over_several_paths_names_a_missing_one_and_keeps_every_match(bad):
    """GNU find: a start path that does not exist gets its own error line,
    naming it, and the others are still searched; exit 2 (`find
    /us-east-1/lambda /ap-southeast-7/lambda` used to blame the first path
    and print nothing)."""
    sh, f, out = make_shell(regions_setup(["us-east-1", "us-west-2"], {"us-east-1", "us-west-2"}),
                            start="/us-east-1", budget=30)
    sh.walk_budget = 200
    sh.startup()
    sh.vfs.ctx._known_regions = frozenset({"us-east-1", "us-west-2", "ap-southeast-7"})  # botocore's list
    res = sh.run(f"find /us-east-1/sqs {bad} /us-west-2/sqs -name 'app-*'")
    assert res.output["matches"] == ["/us-east-1/sqs/app-us-east-1", "/us-west-2/sqs/app-us-west-2"], res.output
    assert not res.ok and res.status == 2
    assert res.error.splitlines() == [f"{bad}: No such file or directory"], res.error
    assert "/us-east-1/sqs:" not in res.error
    sh.emit(res)
    assert out.getvalue().splitlines()[-3:] == ["/us-east-1/sqs/app-us-east-1", "/us-west-2/sqs/app-us-west-2",
                                                f"find: {bad}: No such file or directory"], out.getvalue()
    [skip] = res.output["skipped"]   # the raw error, naming the part that is not there
    assert skip["path"] == bad and re.fullmatch(r"no such (entry|region): (/[^ ]+)", skip["error"])
    assert bad.startswith(skip["error"].split(": ", 1)[1])
    assert not res.output["complete"] and "missing" not in res.output


def test_find_over_several_paths_names_a_bad_one_as_typed():
    sh, f, out = make_shell(regions_setup(["us-east-1"], {"us-east-1"}), start="/us-east-1", budget=30)
    sh.walk_budget = 200
    sh.startup()
    res = sh.run("find sqs nosuch -name 'app-*'")
    assert res.output["matches"] == ["sqs/app-us-east-1"]
    assert res.error.splitlines() == ["nosuch: No such file or directory"], res.error


def test_find_over_one_path_that_cannot_be_searched_fails_as_before():
    """One PATH: the command's own error, JSON output null and the raw error in
    `detail`, as every command on a bad path."""
    sh, f, out = make_shell(regions_setup(["us-east-1"], {"us-east-1"}), start="/us-east-1", budget=30)
    sh.startup()
    res = sh.run("find /us-east-1/nosuch -name x")
    assert not res.ok and res.status == 2 and res.output is None
    assert res.error == "/us-east-1/nosuch: No such file or directory"
    assert res.detail == "no such entry: /us-east-1/nosuch"   # the raw error, as on main


def test_grep_r_and_ls_over_several_paths_name_a_missing_one_and_keep_the_rest():
    def setup(f):
        regions_setup(["us-east-1", "us-west-2"], {"us-east-1", "us-west-2"})(f)
        f.on("sqs", "GetQueueAttributes", lambda r, p: {"Attributes": {"QueueArn": f"arn:aws:sqs:{r}:1:q"}})
        f.on("cloudcontrol", "GetResource", lambda r, p: {"ResourceDescription": {
            "Identifier": p["Identifier"], "Properties": json.dumps({"QueueUrl": p["Identifier"]})}})

    sh, f, out = make_shell(setup, start="/us-east-1", budget=30)
    sh.walk_budget = 200
    sh.startup()
    bad = "/us-east-1/nosuch"
    res = sh.run(f"grep -r -l QueueUrl /us-east-1/sqs {bad} /us-west-2/sqs")
    assert res.text and "app-us-east-1" in res.text and "app-us-west-2" in res.text, res.text
    assert not res.ok and res.status == 2 and res.error.splitlines() == [f"{bad}: No such file or directory"]
    for line in (f"ls /us-east-1/sqs {bad} /us-west-2/sqs", f"ls -R /us-east-1/sqs {bad} /us-west-2/sqs",
                 f"ls -d /us-east-1/sqs {bad} /us-west-2/sqs"):
        res = sh.run(line)
        assert "app-us-east-1" in res.text or "/us-east-1/sqs" in res.text, (line, res.text)
        assert "app-us-west-2" in res.text or "/us-west-2/sqs" in res.text, (line, res.text)
        assert not res.ok and res.status == 2, line
        assert res.error.splitlines() == [f"{bad}: No such file or directory"], (line, res.error)


def test_a_stopped_find_from_root_suggests_a_service_glob():
    regions = [f"zz-test-{i}" for i in range(1, 16)] + ["us-east-1"]
    sh, f, out = make_shell(regions_setup(regions, {"us-east-1"}), start="/us-east-1", budget=30)
    sh.walk_budget = 40
    sh.startup()
    res = sh.run("find / -name 'app-*'")
    assert not res.ok and "find '/*/sqs' -name GLOB" in res.error, res.error
    res = sh.run("find /us-east-1 -name 'app-*'")
    assert res.ok or "narrow PATH" in res.error


def test_a_mistyped_command_suggests_the_closest_one():
    sh, f, out = make_shell(queues_setup(), start="/us-east-1")
    sh.startup()
    assert sh.run("lss sqs").error == "command not found (did you mean ls?)"
    assert sh.run("grpe x").error == "command not found (did you mean grep?)"
    assert sh.run("qiut").error == "command not found (did you mean quit?)"     # aliases count
    assert sh.run("xyzzy").error == "command not found (try help)"              # nothing close
    assert sh.run("push").error == "this session is read-only (start cfs with --write)"


def test_a_denied_request_names_the_iam_action_it_needed():
    from cloudfs.errors import classify, iam_action
    from cloudfs.model import Denied

    assert iam_action("cloudcontrol", "ListResources") == "cloudformation:ListResources"
    assert iam_action("cloudwatch", "DescribeAlarms") == "cloudwatch:DescribeAlarms"     # signs as monitoring
    assert iam_action("elbv2", "DescribeLoadBalancers") == "elasticloadbalancing:DescribeLoadBalancers"
    assert iam_action("no-such-service", "X") is None
    err = classify(client_error("AccessDeniedException", "not authorized", "ListQueues"), "sqs")
    assert isinstance(err, Denied) and str(err).endswith("(needs sqs:ListQueues)")
    assert "needs" not in str(classify(client_error("AccessDeniedException", "no", "ListQueues")))  # no service
    assert "needs" not in str(classify(client_error("ThrottlingException", "slow", "ListQueues"), "sqs"))
