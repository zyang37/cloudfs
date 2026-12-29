"""--debug: one line per AWS call, with result and time for real clients."""

from __future__ import annotations

import io
import json
import re

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from botocore.stub import Stubber
from fakes import make_shell
from test_core import queues_setup

from cloudfs.debug import DebugLog, brief, want_color
from cloudfs.guard import Guard, OperationNotAllowed

ANSI = re.compile(r"\033\[[0-9;]*m")


def real_client(guard: Guard, service: str = "sqs"):
    c = boto3.client(service, region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="y")
    guard.attach(c, service, "us-east-1")
    return c


def test_a_real_call_prints_its_result_and_time():
    g = Guard()
    out = io.StringIO()
    g.listeners.append(DebugLog(out, color=False))
    c = real_client(g)
    with Stubber(c) as stub:
        stub.add_response("list_queues", {"QueueUrls": []}, {"QueueNamePrefix": "orders"})
        c.list_queues(QueueNamePrefix="orders")
    line = out.getvalue().strip()
    assert re.fullmatch(r"aws us-east-1 sqs ListQueues QueueNamePrefix=orders  ok \d+ms", line), line


def test_an_api_error_prints_the_botocore_message_on_one_line():
    g = Guard()
    out = io.StringIO()
    g.listeners.append(DebugLog(out, color=False))
    c = real_client(g)
    with Stubber(c) as stub:
        stub.add_client_error("list_queues", "AccessDenied", "no\nreason", 403)
        with pytest.raises(ClientError) as exc:
            c.list_queues()
    message = str(exc.value).replace("\n", r"\n")
    assert re.fullmatch(r"aws us-east-1 sqs ListQueues  AccessDenied \d+ms  " + re.escape(message),
                        out.getvalue().strip())


def test_a_connection_error_prints_the_botocore_message_and_transport_error(monkeypatch):
    g = Guard()
    out = io.StringIO()
    g.listeners.append(DebugLog(out, color=False))
    c = real_client(g)
    exc = EndpointConnectionError(endpoint_url="https://sqs.us-east-1.amazonaws.com/",
                                  error=OSError("Too many open files"))

    def fail(*args):
        raise exc

    monkeypatch.setattr(c._endpoint, "make_request", fail)
    with pytest.raises(EndpointConnectionError):
        c.list_queues()
    line = out.getvalue().strip()
    assert re.fullmatch(r"aws us-east-1 sqs ListQueues  EndpointConnectionError \d+ms  "
                        + re.escape(f"{exc} (Too many open files)"), line)


def test_refused_and_skipped_calls_say_why():
    g = Guard()
    out = io.StringIO()
    g.listeners.append(DebugLog(out, color=False))
    with pytest.raises(OperationNotAllowed):
        g.check("s3", "us-east-1", "GetObject", {"Bucket": "b", "Key": "k"})
    assert out.getvalue().startswith("aws us-east-1 s3 GetObject Bucket=b Key=k  refused: s3:GetObject is not allowed")


def test_color_on_a_terminal_and_never_in_a_pipe(monkeypatch):
    class Tty(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("CLICOLOR_FORCE", raising=False)
    assert want_color(Tty()) and not want_color(io.StringIO())
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert want_color(io.StringIO())
    monkeypatch.setenv("NO_COLOR", "1")
    assert not want_color(Tty())

    g = Guard()
    out = Tty()
    g.listeners.append(DebugLog(out, color=True))
    c = real_client(g)
    with Stubber(c) as stub:
        stub.add_response("list_queues", {"QueueUrls": []})
        c.list_queues()
    text = out.getvalue()
    assert "\033[32mok\033[0m" in text and "\033[36mus-east-1\033[0m" in text
    assert ANSI.sub("", text).startswith("aws us-east-1 sqs ListQueues  ok ")


def test_session_calls_print_as_they_happen_and_look_ahead_is_tagged():
    sh, f, _ = make_shell(queues_setup(), start="/us-east-1", lookahead=3, budget=30)
    out = io.StringIO()
    sh.guard.listeners.append(DebugLog(out, color=False))
    sh.startup()          # look-ahead from the region scans the flat services
    sh.run("cd sqs")
    lines = out.getvalue().splitlines()
    assert lines[0] == "aws us-east-1 sts GetCallerIdentity"
    assert "aws us-east-1 sqs ListQueues MaxResults=1000  look-ahead" in lines, lines
    assert not any("skipped" in ln for ln in lines)  # look-ahead ending at its budget is not news
    assert re.fullmatch(r"aws: no calls \(answered from the cache, read \d+s ago\)", lines[-1]), lines[-1]
    n = len(lines)
    sh.run("ls")          # cached: only the closing line, with the age of what it used
    sh.run("pwd")         # nothing from the cloud at all
    tail = out.getvalue().splitlines()[n:]
    assert re.fullmatch(r"aws: no calls \(answered from the cache, read \d+s ago\)", tail[0]) and tail[1:] == ["aws: no calls"]
    sh.run("clear")
    assert out.getvalue().splitlines()[-1] == "aws: no calls"   # clear reads nothing itself
    sh.run("ls")
    assert re.fullmatch(r"aws: 1 call in \d+\.\ds", out.getvalue().splitlines()[-1])


def test_index_only_probes_are_not_printed():
    sh, f, _ = make_shell(queues_setup(), start="/us-east-1")
    out = io.StringIO()
    sh.guard.listeners.append(DebugLog(out, color=False))
    sh.startup()
    sh.run("ls /us-east-1/sqs/q0-0/metadata.json")
    assert "skipped" not in out.getvalue() and "no requests allowed" not in out.getvalue()


def test_at_the_prompt_a_debug_line_prints_above_it_and_the_prompt_is_redrawn():
    from cloudfs.debug import OverPrompt

    class Tty(io.StringIO):
        def isatty(self):
            return True

    out = Tty()
    over = OverPrompt(out, "cloudfs:/us-east-1$ ", typed=lambda: "ls ec")
    line = "aws us-east-1 cloudcontrol ListResources TypeName=AWS::EC2::Volume  ok 288ms  look-ahead\n"
    over.write(line)
    assert out.getvalue() == "\r\033[K" + line + "cloudfs:/us-east-1$ ls ec"  # clear, print, redraw with the input
    pipe = io.StringIO()  # not a terminal: nothing to redraw
    OverPrompt(pipe, "cloudfs:/$ ", typed=lambda: "x").write(line)
    assert pipe.getvalue() == line


def test_the_shell_prompt_redirects_debug_lines_while_it_waits(monkeypatch):
    from cloudfs.cli import prompt
    from cloudfs.debug import OverPrompt

    sh, f, _ = make_shell(queues_setup(), start="/us-east-1")
    out = io.StringIO()
    log = DebugLog(out, color=False)
    sh.guard.listeners.append(log)
    sh.startup()
    out.truncate(0)
    out.seek(0)
    seen = {}

    def fake_input(text):
        seen["prompt"], seen["over"] = text, isinstance(log.stream, OverPrompt)
        log.stream.write("aws us-east-1 sqs ListQueues  look-ahead\n")  # a background call while we type
        return "pwd"

    monkeypatch.setattr("builtins.input", fake_input)
    assert prompt(sh) == "pwd"
    assert seen == {"prompt": "cloudfs:/us-east-1$ ", "over": True}
    assert out.getvalue() == "aws us-east-1 sqs ListQueues  look-ahead\n"  # reached the real stream (not a tty: as is)
    assert log.stream is out  # restored once the line is read


def test_debug_on_one_command_inside_the_shell(capsys):
    sh, f, _ = make_shell(queues_setup(), start="/us-east-1")
    listeners_before = sh.guard.listeners.copy()
    sh.startup()
    capsys.readouterr()
    res = sh.run("ls --debug /us-east-1/sqs/q0-0")
    assert res.ok, res.error
    err = capsys.readouterr().err.splitlines()
    assert err[0].startswith("aws us-east-1 ") and err[-1].startswith("aws: ")
    assert sh.guard.listeners == listeners_before             # only for that command
    sh.run("ls /us-east-1/sqs")
    assert capsys.readouterr().err == ""


def test_debug_on_one_command_ends_with_it_when_interrupted(capsys, monkeypatch):
    sh, f, _ = make_shell(queues_setup(), start="/us-east-1")
    listeners_before = sh.guard.listeners.copy()
    sh.startup()

    def interrupted(*a, **k):
        raise KeyboardInterrupt  # ^C in the middle of the command

    monkeypatch.setattr(sh.commands["ls"], "run", interrupted)
    with pytest.raises(KeyboardInterrupt):
        sh.run("ls --debug /us-east-1/sqs")
    monkeypatch.undo()
    assert sh.guard.listeners == listeners_before             # the session is not left in debug mode
    capsys.readouterr()
    sh.run("ls /us-east-1/sqs")
    assert capsys.readouterr().err == ""


def test_brief_keeps_lines_short():
    assert brief({"NextToken": "x" * 300, "TypeName": "AWS::EC2::Instance", "MaxResults": None}) == \
        "NextToken=xxxxxxxx… TypeName=AWS::EC2::Instance"
    long = brief({f"K{i}": "v" * 40 for i in range(10)})
    assert len(long) <= 122 and long.endswith(" …") and all(len(p) == 43 for p in long.split()[:-1])
    assert brief({"Filters": [{"Name": "a"}, {"Name": "b"}]}) == "Filters=[2]"


def test_cli_debug_goes_to_stderr_and_leaves_output_alone(fixture_exec):
    command = "ls /us-east-1/sqs"
    p = fixture_exec("--debug", command)
    assert p.returncode == 0, p.stderr
    assert "aws us-east-1 sqs ListQueues" in p.stderr and "\033[" not in p.stderr  # a pipe: no color
    results = [json.loads(line) for line in p.stdout.splitlines()]
    assert results[-1]["ok"] and results[-1]["output"]["entries"]
    quiet = fixture_exec(command)
    assert quiet.returncode == 0, quiet.stderr
    names = [e["name"] for e in results[-1]["output"]["entries"]]
    assert quiet.stderr == ""
    assert [e["name"] for e in json.loads(quiet.stdout.splitlines()[-1])["output"]["entries"]] == names
