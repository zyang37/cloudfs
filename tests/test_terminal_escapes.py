"""Names and values from the cloud never control the terminal: an S3 key or a
Name tag may hold escape sequences, line ends or marks that reorder text, and
text output shows them escaped."""

from __future__ import annotations

import datetime as dt
import io
import json
import re

import pytest
import test_history
import test_s3
from fakes import cc_schema, make_shell
from test_terminal_style import Tty

from cloudfs import paths, style
from cloudfs.commands import Result
from cloudfs.debug import DebugLog
from cloudfs.guard import CallRecord

EVIL = "a\x1b]0;PWN\x07\x1b[2Jb\x9b31m\u202ec\nd"
RAW = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069]")


def emitted(sh, line: str) -> str:
    """What the shell writes for `line`."""
    sh.out = io.StringIO()
    sh.emit(sh.run(line))
    return sh.out.getvalue()


@pytest.mark.parametrize("char", ["\x1b", "\n", "\x7f", "\x85", "\x9b", "\u061c", "\u200f", "\u2028", "\u202e", "\u2069"])
def test_a_path_segment_escapes_what_a_terminal_acts_on_and_round_trips(char):
    name = f"a{char}b"
    assert char not in paths.escape(name)
    assert paths.unescape(paths.escape(name)) == name


def test_ordinary_names_in_any_script_are_kept():
    for name in ("caf\u00e9", "\u65e5\u672c\u8a9e", "\u05e9\u05dc\u05d5\u05dd", "\U0001f469\u200d\U0001f4bb"):
        assert paths.escape(name) == style.inline(name) == style.safe(name) == name


def test_inline_writes_one_line_as_json_does():
    assert style.inline("a\x1b[2J\nb\u202e") == "a\\u001b[2J\\nb\\u202e"


def test_safe_keeps_line_ends_and_only_the_colors_cloudfs_prints():
    assert style.safe("a\r\nb\tc\rd") == "a\r\nb\tc\\rd"
    red = style.paint(style.RED, "x")
    assert style.safe(red, color=True) == red
    assert "\x1b" not in style.safe(red)
    assert "\x1b" not in style.safe("\x1b[8m\x1b[2J\x1b]52;c;x", color=True)


@pytest.mark.parametrize("command", ["stat", "ls", "ls -l", "cat"])
def test_an_s3_key_cannot_reach_the_terminal(command):
    s = test_s3.FakeS3().bucket("b")
    s.put("b", "up/" + EVIL)
    sh, _, _ = test_s3.shell(s)
    out = emitted(sh, f"{command} '/us-east-1/s3/b/up/*'")
    assert "PWN" in out
    assert not RAW.search(out)


def test_a_line_end_in_a_key_adds_no_line_to_stat():
    s = test_s3.FakeS3().bucket("b")
    s.put("b", "up/x\ntype: directory")
    sh, _, _ = test_s3.shell(s)
    out = emitted(sh, "stat '/us-east-1/s3/b/up/*'")
    assert [x for x in out.splitlines() if x.startswith("type:")] == ["type: file"]


def test_json_output_keeps_the_exact_value():
    s = test_s3.FakeS3().bucket("b")
    s.put("b", "up/" + EVIL)
    sh, _, _ = test_s3.shell(s)
    out = emitted(sh, "stat --json '/us-east-1/s3/b/up/*'")
    assert not RAW.search(out)
    assert json.loads(out)["output"]["key"] == "up/" + EVIL


def test_history_shows_a_resource_s_name_on_one_line():
    e = test_history.event("CreateBucket", dt.timedelta(minutes=5), source="s3.amazonaws.com")
    e["Resources"] = [{"ResourceType": "AWS::S3::Bucket", "ResourceName": EVIL}]
    sh, _, _ = make_shell(test_history.world([e]))
    sh.startup()
    out = emitted(sh, "history -l /us-east-1")
    assert "PWN" in out
    assert not RAW.search(out)
    assert not any(x.startswith("d") for x in out.splitlines())


def test_an_error_and_colored_output_are_escaped_too():
    s = test_s3.FakeS3().bucket("b")
    sh, _, _ = test_s3.shell(s)
    sh.out, sh.interactive = Tty(), True
    sh.emit(Result(command="x", ok=False, text=style.paint(style.CYAN, "n") + EVIL, error=EVIL))
    out = sh.out.getvalue()
    assert style.paint(style.CYAN, "n") in out
    assert not RAW.search(style.visible(out))


@pytest.mark.parametrize("command", ["ls -l /us-east-1/lambda/functions", "tree /us-east-1/lambda",
                                     "stat /us-east-1/lambda/functions/fn"])
def test_a_name_tag_stays_on_its_line(command):
    props = json.dumps({"FunctionName": "fn", "Tags": [{"Key": "Name", "Value": EVIL}]})

    def setup(f):
        described = {"Identifier": "fn", "Properties": props}
        f.on("cloudformation", "DescribeType", lambda r, p: cc_schema("FunctionName"))
        f.on("cloudcontrol", "ListResources", lambda r, p: {"ResourceDescriptions": [described]})
        f.on("cloudcontrol", "GetResource", lambda r, p: {"ResourceDescription": described})

    sh, _, _ = make_shell(setup, catalog=True)
    sh.startup()
    out = emitted(sh, command)
    assert "PWN" in out
    assert not RAW.search(out)
    assert not any(x.startswith("d") for x in out.splitlines())


@pytest.mark.parametrize("color", [False, True])
def test_a_debug_line_shows_a_parameter_escaped(color):
    out = io.StringIO()
    rec = CallRecord("s3", "us-east-1", "HeadObject", {"Key": EVIL}, True, True, "command", 1)
    DebugLog(out, color=color).started(rec, pending=False)
    assert "PWN" in out.getvalue()
    assert not RAW.search(style.visible(out.getvalue()))
    assert out.getvalue().count("\n") == 1
