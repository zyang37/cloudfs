"""The command registry: what every command must do, and that the docs cover
each one (offline)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fakes import cc_schema, make_shell

from cloudfs.commands import ALIASES, COMMANDS, ArgSpec, help_text, parse
from cloudfs.model import UsageError

COMMANDS_DOC = Path(__file__).resolve().parent.parent / "docs" / "usage" / "commands.md"
VISIBLE = [c for c in COMMANDS if not c.hidden]


def empty_setup(f):
    """An account with nothing in it: every listing is empty."""
    f.on("cloudformation", "DescribeType", lambda r, p: cc_schema("Id"))
    f.on("cloudcontrol", "ListResources", lambda r, p: {"ResourceDescriptions": []})
    f.on("sqs", "ListQueues", lambda r, p: {"QueueUrls": []})
    f.on("sns", "ListTopics", lambda r, p: {"Topics": []})
    f.on("s3", "ListBuckets", lambda r, p: {"Buckets": []})
    f.on("s3", "ListDirectoryBuckets", lambda r, p: {"Buckets": []})
    f.on("s3tables", "ListTableBuckets", lambda r, p: {"tableBuckets": []})
    f.on("cloudwatch", "DescribeAlarms", lambda r, p: {"MetricAlarms": []})
    f.on("cloudwatch", "ListMetrics", lambda r, p: {"Metrics": []})


# --- the registry ---------------------------------------------------------------
def test_names_and_aliases_are_unique():
    names = [c.name for c in COMMANDS] + list(ALIASES)
    assert len(names) == len(set(names))
    assert all(line.split()[0] in {c.name for c in COMMANDS} for line in ALIASES.values())


def test_help_lists_every_visible_command_and_only_those():
    text = help_text(COMMANDS)
    for c in COMMANDS:
        if c.hidden:
            assert c.usage not in text
        elif c.summary:
            assert c.usage in text and c.summary.splitlines()[0] in text
        else:
            assert re.search(rf"^  .*\b{c.name}\b", text, re.M)  # listed by name ("help, exit")


def test_the_commands_page_has_a_row_for_every_visible_command():
    table = [line for line in COMMANDS_DOC.read_text().splitlines() if line.startswith("| `")]
    documented = {re.match(r"\| `([^\s`]+)", line).group(1) for line in table}
    expected = {c.name for c in VISIBLE if c.summary}  # help and exit need no row
    assert expected <= documented, expected - documented


@pytest.mark.parametrize("cmd", VISIBLE, ids=lambda c: c.name)
def test_every_command_answers_help_and_rejects_an_unknown_option(cmd):
    sh, f, out = make_shell(empty_setup, start="/us-east-1")
    sh.startup()
    res = sh.run(f"{cmd.name} --help")
    assert res.ok and cmd.name in res.text  # the shell's help, or the command's own (grep --help)
    if cmd.parse is None:  # grep words its own errors (GNU grep's parser)
        res = sh.run(f"{cmd.name} --no-such-option")
        assert not res.ok and "unknown option --no-such-option" in res.error
        res = sh.run(f"{cmd.name} -%")
        assert not res.ok and "invalid option -- '%'" in res.error


def test_a_command_takes_only_its_own_options():
    sh, f, out = make_shell(empty_setup, start="/us-east-1")
    sh.startup()
    assert sh.run("pwd -P").ok
    assert "invalid option -- 'l'" in sh.run("pwd -l").error
    assert "unknown option --since" in sh.run("ls --since 5m").error


# --- the generic parser -----------------------------------------------------------
SPEC = ArgSpec(short={"l": "long", "1": None}, long={"--long": "long"}, values={"--since": "since", "-name": "name"})


def test_parse_flags_values_and_operands():
    a = parse(["-l1", "--since", "5m", "-name", "x*", "a", "b"], SPEC)
    assert a.flags == {"long"} and a.values == {"since": "5m", "name": "x*"} and a.positional == ["a", "b"]
    assert parse(["--since=5m"], SPEC).values == {"since": "5m"}
    assert parse(["-"], SPEC).positional == ["-"]


def test_parse_double_dash_ends_the_options():
    a = parse(["-l", "--", "-weird", "--long"], SPEC)
    assert a.flags == {"long"} and a.positional == ["-weird", "--long"]


def test_parse_errors():
    with pytest.raises(UsageError, match="--since needs a value"):
        parse(["--since"], SPEC)
    with pytest.raises(UsageError, match="unknown option --nope"):
        parse(["--nope"], SPEC)
    with pytest.raises(UsageError, match="invalid option -- 'z'"):
        parse(["-lz"], SPEC)


def test_specs_combine_and_the_right_one_wins():
    s = ArgSpec(short={"a": "all"}) | ArgSpec(short={"a": "almost-all", "b": "b"})
    assert s.short == {"a": "almost-all", "b": "b"}
