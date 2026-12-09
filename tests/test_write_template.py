"""The action files (cloudfs/write/template.py): YAML templates from a type
schema, the restricted loader that reads them back, and what an edit means. No AWS."""

from __future__ import annotations

import re

import pytest

from schema_examples import EXAMPLES, example
from cloudfs.write import template as tpl
from cloudfs.write.schema import Schema, covered





def uncomment_all(text: str) -> str:
    """Every commented-out YAML line of a template's body uncommented (the
    leading "# " dropped), until none is left: what an update shows of what
    AWS set, and a delete's settings. Prose lines (`##`, `# ---`) and the
    header (up to the first blank line) stay."""
    head, _, body = text.partition("\n\n")
    lines = body.splitlines()
    changed = True
    while changed:
        changed = False
        for i, line in enumerate(lines):
            m = re.match(r"^(\s*(?:- )?\s*)# (.*)$", line)
            if m and not m.group(2).startswith("---") and not line.lstrip().startswith("##"):
                lines[i], changed = m.group(1) + m.group(2), True
    return head + "\n\n" + "\n".join(lines) + "\n"


# --- the loader: YAML syntax, JSON values -----------------------------------
def test_only_what_json_would_resolve_is_not_a_string():
    """The cases the stock loader gets wrong (probed on PyYAML 6.0.3): a
    date, yes/NO/on, an account id with a leading zero, a tilde."""
    text = """
Version: 2012-10-17
Enabled: yes
Other: NO
Switch: on
Account: 010101010101
Octal: 010
Hex: 0x1F
Tilde: ~
Nothing: null
Flag: true
Off: false
Count: 45
Negative: -3
Ratio: 0.5
Sci: 1e3
Quoted: "45"
Time: 12:30:00
Float: .5
Inf: .inf
"""
    assert tpl.parse(text) == {
        "Version": "2012-10-17", "Enabled": "yes", "Other": "NO", "Switch": "on", "Account": "010101010101",
        "Octal": "010", "Hex": "0x1F", "Tilde": "~", "Nothing": None, "Flag": True, "Off": False, "Count": 45,
        "Negative": -3, "Ratio": 0.5, "Sci": 1000.0, "Quoted": "45", "Time": "12:30:00", "Float": ".5", "Inf": ".inf"}


def test_a_key_is_always_text_and_a_duplicate_is_an_error_with_its_line():
    assert tpl.parse("1: a\ntrue: b\nnull: c\n") == {"1": "a", "true": "b", "null": "c"}
    with pytest.raises(tpl.TemplateError) as e:
        tpl.parse("A: 1\nB: 2\nA: 3\n")
    assert e.value.line == 3 and "duplicate key 'A' (also on line 1)" in str(e.value)
    with pytest.raises(tpl.TemplateError, match="duplicate key 'Key'"):
        tpl.parse("Tags:\n  - Key: a\n    Key: b\n")


def test_a_line_added_for_a_setting_overrides_its_untouched_form_line():
    """The form has `DelaySeconds: "<integer>"`; appending `DelaySeconds: 5`
    is what a script or an agent may do instead of editing in place."""
    assert tpl.parse('A: "<integer>"\nB: 1\nA: 45\n') == {"A": 45, "B": 1}
    assert tpl.parse('A: 45\nA: "<integer>"\n') == {"A": 45}
    assert tpl.parse('T:\n  - K: "<string>"\n    K: "x"\n') == {"T": [{"K": "x"}]}
    for text in ('A: "<integer>"\nA: 1\nA: 2\n', 'A: "<CHANGE: was x>"\nA: "y"\n'):   # two real values; a must-change one
        with pytest.raises(tpl.TemplateError, match="duplicate key 'A'"):
            tpl.parse(text)


# --- a template is a form: what is left as its placeholder is not set ------------
def test_fill_leaves_out_what_was_left_as_its_placeholder():
    raw = tpl.parse('''
Name: "orders"
Delay: "<integer>"
Kind: "<choose one>"
Policy: "<object>"
Tags:
  - Key: "<string>"
    Value: "<string>"
Rules:
  - Id: "r1"
    Days: "<integer>"
    Filter:
      Prefix: "<string>"
Nested:
  Deep:
    Leaf: "<boolean>"
Kept: []
Also: {}
Text: "<not one of ours>"
Copy: "<CHANGE: was a>"
''')
    sets, left = tpl.fill(raw)
    assert sets == {"Name": "orders", "Rules": [{"Id": "r1"}], "Kept": [], "Also": {},
                    "Text": "<not one of ours>", "Copy": "<CHANGE: was a>"}
    assert [("/".join(p), v) for p, v in left] == [
        ("Delay", "<integer>"), ("Kind", "<choose one>"), ("Policy", "<object>"), ("Tags/Key", "<string>"),
        ("Tags/Value", "<string>"), ("Rules/Days", "<integer>"), ("Rules/Filter/Prefix", "<string>"),
        ("Nested/Deep/Leaf", "<boolean>")]
    assert tpl.fill({}) == ({}, []) and tpl.fill({"A": "<string>"}) == ({}, [(("A",), "<string>")])
    assert tpl.placeholders(sets) == [(("Text",), "<not one of ours>"), (("Copy",), "<CHANGE: was a>")]   # these are errors


def test_a_syntax_error_carries_its_line_and_column():
    with pytest.raises(tpl.TemplateError) as e:
        tpl.parse('A: 1\nB: "unclosed\nC: 3\n')
    assert e.value.line is not None and str(e.value).startswith(f"line {e.value.line}")
    with pytest.raises(tpl.TemplateError) as e:
        tpl.parse("Name: <CHANGE: was orders>\n")   # the reason the generator quotes every string
    assert e.value.line == 1 and e.value.column


def test_a_file_that_sets_nothing_and_a_file_that_is_not_a_mapping():
    assert tpl.parse("") == {} and tpl.parse("# A: 1\n# B: 2\n") == {}
    for text in ("- a\n- b\n", "just text\n", "42\n"):
        with pytest.raises(tpl.TemplateError, match="must be a mapping of properties"):
            tpl.parse(text)
    with pytest.raises(tpl.TemplateError):
        tpl.parse("A: 1\n---\nB: 2\n")              # one document
    with pytest.raises(tpl.TemplateError):
        tpl.parse("A: !!python/object:os.system x\n")  # a safe loader
    with pytest.raises(tpl.TemplateError, match="not a value JSON can hold"):
        tpl.parse("A: !!binary aGk=\n")


def test_what_the_generator_writes_is_read_back_the_same():
    value = {"Name": "<CHANGE: was a: b>", "Policy": {"Version": "2012-10-17", "Statement": [
                {"Effect": "Allow", "Action": ["s3:Get*", "s3:List*"], "Resource": "*", "Condition": {}}]},
             "Empty": [], "Text": "line one\nline \"two\"\t# not a comment", "N": 0, "F": 1.5, "B": False, "Z": None,
             "odd key: yes": "x", "true": "y", "Nested": [[1, 2], [], [{"a": "b"}]], "Uni": "naïve ☃ \u0007 \u2028",
             "Account": "010101010101", "Bool-like": "no"}
    text = "".join(line + "\n" for k, v in value.items() for line in tpl.emit(k, v))
    assert tpl.parse(text) == value
    assert 'Name: "<CHANGE: was a: b>"' in text              # every string is quoted


def test_placeholders_and_keys_left_empty_are_found():
    doc = tpl.parse('A: "<string>"\nB:\n  C: "<CHANGE: was x>"\n  D:\nE:\n  - "<integer>"\nF: "a < b > c"\n')
    assert tpl.placeholders(doc) == [(("A",), "<string>"), (("B", "C"), "<CHANGE: was x>"), (("E",), "<integer>")]
    assert tpl.empties(doc) == [("B", "D")]


# --- create ------------------------------------------------------------------
def test_a_create_template_of_a_queue_is_a_form_with_every_setting_live():
    s = example("AWS::SQS::Queue")
    text = tpl.create_template(s, where="/us-east-2/sqs", region="us-east-2", name="orders")
    lines = text.splitlines()
    assert lines[:3] == ["# type: AWS::SQS::Queue", "# action: create", "# in: /us-east-2/sqs (us-east-2)"]
    assert lines[3] == '# a value left as "<...>" is not set'      # the one fixed line: the rest is the schema's
    assert any(line.startswith('QueueName: "orders"') and "[create-only] string" in line for line in lines)
    assert "# --- optional ---" in lines
    assert any(line.startswith('VisibilityTimeout: "<integer>"') for line in lines)
    assert '  - Key: "<string>"' in text and '    Value: "<string>"' in text
    body = text.split("\n\n", 1)[1].splitlines()
    assert not [line for line in body if line.startswith("#") and not line.startswith("# ---")]   # nothing to uncomment
    assert tpl.fill(tpl.parse(text))[0] == {"QueueName": "orders"}       # untouched: only the name the path gave
    edited = text.replace('VisibilityTimeout: "<integer>"', "VisibilityTimeout: 45")
    assert tpl.fill(tpl.parse(edited))[0] == {"QueueName": "orders", "VisibilityTimeout": 45}
    tagged = edited.replace('Key: "<string>"', 'Key: "team"').replace('Value: "<string>"', 'Value: "a"')
    assert tpl.fill(tpl.parse(tagged))[0]["Tags"] == [{"Key": "team", "Value": "a"}]
    assert tpl.fill(tpl.parse(tpl.create_template(s, where="/us-east-2/sqs", region="us-east-2")))[0] == {}


def test_an_instance_template_sets_nothing_until_something_is_filled_in():
    s = example("AWS::EC2::Instance")
    assert s.required == []
    text = tpl.create_template(s, where="/us-east-2/ec2/instances", region="us-east-2")
    assert tpl.fill(tpl.parse(text))[0] == {} and 'ImageId: "<string>"' in text and 'InstanceType: "<string>"' in text


def test_a_required_setting_shows_the_value_the_schema_fixes_and_an_optional_one_never_does():
    """An optional line always holds a placeholder, so leaving it alone
    sets nothing: its default is in the note, not in the value."""
    s = example("AWS::Logs::LogGroup")
    text = tpl.create_template(s, where="/r/logs/log-groups", region="r", name="app")
    (line,) = [x for x in text.splitlines() if x.startswith("LogGroupClass:")]
    assert line.startswith('LogGroupClass: "<choose one>"') and 'default "STANDARD"' in line
    assert tpl.fill(tpl.parse(text))[0] == {"LogGroupName": "app"}
    p = tpl.create_template(example("AWS::SSM::Parameter"), where="/r/ssm/parameters", region="r", name="p")
    assert 'Tags: "<object>"' in p and "# --- required ---" in p             # a free-form object: one placeholder
    assert tpl.fill(tpl.parse(p))[0] == {"Name": "p"}                        # Type and Value still to be given


def test_every_type_gives_a_form_that_parses_and_sets_nothing_by_itself():
    """Each synthetic schema, at two depths: the template is valid YAML,
    holds no read-only property, every required top-level property is in
    it, every placeholder in it is one of the generator's, and left
    untouched it sets nothing but what the schema itself fixes for a
    required property (no key is left with nothing under it)."""
    for name in EXAMPLES:
        s = example(name)
        for depth in (0, 2):
            text = tpl.create_template(s, where="/r/x", region="r", depth=depth)
            raw = tpl.parse(text)
            assert not [n for n in raw if not s.settable(n)], s.type_name
            assert [n for n in s.required if s.settable(n) and n in s.properties and n not in raw] == [], s.type_name
            assert {v for _, v in tpl.placeholders(raw)} <= tpl.UNSET, s.type_name
            sets, left = tpl.fill(raw)
            assert tpl.placeholders(sets) == [] and tpl.empties(sets) == [], s.type_name
            assert set(sets) <= set(s.required), (s.type_name, set(sets) - set(s.required))
            tpl.parse(uncomment_all(text))


# --- copy ---------------------------------------------------------------------
def _source_down_to(s: Schema, path: tuple[str, ...]) -> dict | None:
    """A source whose objects lead to `path`'s parent, which holds one
    settable plain value (so it is copied); None when `path` runs through a
    list or its parent has no such value."""
    out: dict = {}
    cur = out
    for i, k in enumerate(path[:-1]):
        if s.kind(s.node_at(path[:i + 1]) or {}) != "object":
            return None
        cur[k] = {}
        cur = cur[k]
    for k in (s.node_at(path[:-1]).get("properties") or {}):
        kind = s.kind(s.node_at(path[:-1] + (k,)) or {})
        if k != path[-1] and not covered(s.read_only, path[:-1] + (k,)) and kind in ("string", "boolean", "integer"):
            cur[k] = {"string": "x", "boolean": False, "integer": 1}[kind]
            return out
    return None


def test_every_copy_offers_the_write_only_settings_inside_what_it_copied():
    """Synthetic schemas with write-only settings below the top level
    (LoginProfile/Password, AuthParameters/BasicAuthParameters/Password, ...):
    a copy of a source that has the object around one gets a line for it,
    the form parses, and a required one left alone leaves that object out
    (an optional one is never the reason)."""
    counts = [check_nested_copy(example(name)) for name in EXAMPLES]
    assert any(required for _, required in counts)
    assert any(total > required for total, required in counts)


def check_nested_copy(s):
    offered = dropped = 0
    for p in s.write_only:
        src = _source_down_to(s, p) if len(p) > 1 else None
        if src is None:
            continue
        text = tpl.copy_template(s, src, source="/r/x/a", region="r", identifier="a")
        desired, left = tpl.fill(tpl.parse(text))
        assert any(q[:len(p)] == p for q, _ in left), (s.type_name, p)
        offered += 1
        _, gone = tpl.unfinished(s, desired, left, src)
        if p[-1] in (s.node_at(p[:-1]).get("required") or []):
            assert (p[:-1], p[-1]) in gone, (s.type_name, p)
            dropped += 1
        else:
            assert (p[:-1], p[-1]) not in gone, (s.type_name, p)   # (a required sibling may drop it)
    return offered, dropped


@pytest.mark.online
@pytest.mark.parametrize("type_name", ["AWS::IAM::User", "AWS::AppStream::DirectoryConfig"])
def test_live_copy_template_handles_nested_write_only_fields(registry_schema, type_name):
    offered, _ = check_nested_copy(registry_schema(type_name))
    assert offered > 0


@pytest.mark.online
def test_live_queue_schema_builds_a_create_template(registry_schema):
    schema = registry_schema("AWS::SQS::Queue")
    assert schema.type_name == "AWS::SQS::Queue" and schema.has("create")
    form = tpl.create_template(schema, where="/sqs", region="test", name="example")
    assert tpl.fill(tpl.parse(form))[0] == {"QueueName": "example"}


def test_copy_drops_what_aws_assigned_and_asks_for_a_new_name():
    s = example("AWS::SQS::Queue")
    current = {"QueueName": "a.fifo", "FifoQueue": True, "VisibilityTimeout": 30,
               "Arn": "arn:aws:sqs:r:1:a.fifo", "QueueUrl": "https://sqs/1/a.fifo"}
    text = tpl.copy_template(s, current, source="/r/sqs/a.fifo", region="r", identifier="u")
    plain, _ = tpl.fill(tpl.parse(text))
    assert plain == {"QueueName": "<CHANGE: was a.fifo>", "FifoQueue": True, "VisibilityTimeout": 30}
    assert tpl.placeholders(plain) == [(("QueueName",), "<CHANGE: was a.fifo>")]
    assert 'QueueName: "<CHANGE: was a.fifo>"' in text and "# copy-of: /r/sqs/a.fifo (r)" in text
    named, _ = tpl.fill(tpl.parse(tpl.copy_template(s, current, source="/r/sqs/a.fifo", region="r", identifier="u",
                                                    name="b.fifo")))
    assert named["QueueName"] == "b.fifo" and tpl.placeholders(named) == []


def test_a_copied_object_gets_a_line_for_the_write_only_setting_it_needs():
    """An IAM user's LoginProfile reads back without its Password (write-only),
    which a LoginProfile requires: the copy shows a line to fill it in."""
    s = example("AWS::IAM::User")
    current = {"UserName": "ana", "Path": "/", "Arn": "arn:aws:iam::1:user/ana",
               "LoginProfile": {"PasswordResetRequired": False}}
    text = tpl.copy_template(s, current, source="/global/iam/users/ana", region="r", identifier="ana")
    body = text.split("\n\n", 1)[1]
    assert re.search(r'^LoginProfile:.*\n  PasswordResetRequired: false\n  Password: "<string>" +# \[required\] '
                     r'\[write-only\] string', body, re.M), body
    desired, left = tpl.fill(tpl.parse(text))
    assert desired["LoginProfile"] == {"PasswordResetRequired": False} and (("LoginProfile", "Password"), "<string>") in left
    kept, dropped = tpl.unfinished(s, desired, left, current)        # left as copied: not set
    assert "LoginProfile" not in kept and dropped == [(("LoginProfile",), "Password")]
    changed = {**desired, "LoginProfile": {"PasswordResetRequired": True}}
    assert tpl.unfinished(s, changed, left, current) == (changed, [])  # changed: the user means it (an error later)
    no_login = tpl.copy_template(s, {"UserName": "ana"}, source="/global/iam/users/ana", region="r", identifier="ana")
    assert "Password" not in tpl.fill(tpl.parse(no_login))[0].get("LoginProfile", {})   # nothing to copy, nothing asked


def test_required_inside_an_optional_setting_says_what_it_is_required_for():
    """A Policies entry needs PolicyName and PolicyDocument, but the user needs
    no Policies: a bare [required] there read as if the form could not be sent
    without them. Required at the top stays [required]."""
    s = example("AWS::IAM::User")
    for text in (tpl.create_template(s, where="/global/iam/users", region="r"),
                 tpl.copy_template(s, {"UserName": "ana"}, source="/global/iam/users/ana", region="r",
                                   identifier="ana")):
        assert re.search(r'^  - PolicyDocument: .*# \[required if Policies is set\] ', text, re.M), text
        assert re.search(r'^    PolicyName: .*# \[required if Policies is set\] ', text, re.M), text
        assert "[required]" not in text.split("\n\n", 1)[1]     # the type requires nothing at the top
    lam = tpl.create_template(example("AWS::Lambda::Function"), where="/r/lambda/functions", region="r")
    assert re.search(r'^Role: .*# \[required\] ', lam, re.M)


def test_copy_of_a_lambda_function_cannot_carry_its_code():
    """Code is required and write-only: no read returns it, so the copy has
    the property as lines to fill in, and the header says so."""
    s = example("AWS::Lambda::Function")
    current = {"FunctionName": "f", "Role": "arn:aws:iam::1:role/r", "Runtime": "python3.13", "Handler": "i.h",
               "Arn": "arn:aws:lambda:r:1:function:f"}
    text = tpl.copy_template(s, current, source="/r/lambda/functions/f", region="r", identifier="f", name="g")
    assert "# write-only, not copied: " in text and "Code/ZipFile" in text
    assert "# --- required, write-only ---" in text
    assert "Code:" in text and '  ZipFile: "<string>"' in text
    desired, left = tpl.fill(tpl.parse(text))
    assert "Arn" not in desired and desired["FunctionName"] == "g"
    assert "Code" not in desired and ("Code", "ZipFile") in [p for p, _ in left]   # nothing given for it yet


# --- update --------------------------------------------------------------------
QUEUE = {"QueueName": "q", "FifoQueue": False, "VisibilityTimeout": 30, "Tags": [{"Key": "a", "Value": "1"}],
         "Arn": "arn", "QueueUrl": "url"}


def verdicts(type_name: str, current: dict, edited: dict) -> list[tuple[str, str, str]]:
    return [(c.op["op"], c.op["path"], c.verdict) for c in tpl.plan_update(example(type_name), current, edited)]


def test_an_unedited_update_template_is_no_change():
    s = example("AWS::SQS::Queue")
    text = tpl.update_template(s, QUEUE, where="/r/sqs/q", region="r", identifier="url")
    edited, _ = tpl.fill(tpl.parse(text))
    assert edited == {"VisibilityTimeout": 30, "Tags": QUEUE["Tags"]}               # only what changes in place
    assert tpl.plan_update(s, QUEUE, edited) == []
    assert '# Arn: "arn"' in text and "# --- read-only ---" in text                   # for reference only
    assert '# QueueName: "q"' in text and "# FifoQueue: false" in text               # fixed at creation: the same
    assert "# --- not set ---" in text
    assert '\nDelaySeconds: "<integer>"' in text                                        # a live line, not a comment
    assert "QueueName" in tpl.parse(uncomment_all(text))


def test_an_update_template_holds_only_what_changes_in_place_one_line_each_unset():
    """2026-11-16: the update file is the editable settings. Create-only and
    create-only-for-some-values ones are commented out below them; a
    setting not yet set is one line, however deep its value."""
    s = example("AWS::Lambda::Function")
    current = {"FunctionName": "f", "PackageType": "Zip", "Role": "arn:aws:iam::1:role/r", "Runtime": "python3.12",
               "Handler": "app.h", "Arn": "arn:aws:lambda:r:1:function:f"}
    text = tpl.update_template(s, current, where="/r/lambda/functions/f", region="r", identifier="f")
    raw = tpl.parse(text)
    assert not [n for n in raw if s.fixed(n) or not s.settable(n)]
    unset = text.split("# --- not set ---", 1)[1].split("\n# --- ", 1)[0].splitlines()[1:]
    assert '\nTags: "<list>"' in text and '\nVpcConfig: "<object>"' in text
    assert len(unset) > 10 and not [x for x in unset if x.startswith((" ", "-", "#"))], "one line each"
    assert '# --- create-only ---\n# FunctionName: "f"' in text
    assert "DurableConfig" not in text or "## not set: DurableConfig" in text           # conditional: named only
    assert tpl.fill(raw)[0] == {k: current[k] for k in ("Runtime", "Handler", "Role")}


def test_a_setting_fixed_at_creation_left_out_of_an_update_file_keeps_its_value():
    sqs = example("AWS::SQS::Queue")
    whole = {k: v for k, v in QUEUE.items() if k not in ("Arn", "QueueUrl")}
    assert tpl.plan_update(sqs, QUEUE, {"VisibilityTimeout": 45, "Tags": QUEUE["Tags"]}) == \
        tpl.plan_update(sqs, QUEUE, {**whole, "VisibilityTimeout": 45})                  # QueueName, FifoQueue: kept
    assert verdicts("AWS::SQS::Queue", QUEUE, {"VisibilityTimeout": 30, "Tags": QUEUE["Tags"], "QueueName": "q2"}) == [
        ("replace", "/QueueName", "re-create")]                                          # written back to change it
    rds = example("AWS::RDS::DBInstance")
    assert ("MultiAZ",) in rds.conditional_create_only and rds.fixed("MultiAZ")
    db = {"DBInstanceIdentifier": "d", "Engine": "mysql", "MultiAZ": False, "DBInstanceClass": "db.t3.micro"}
    text = tpl.update_template(rds, db, where="/r/rds/d", region="r", identifier="d")
    assert "# --- create-only for some values ---\n# Engine:" in text
    assert "\nMultiAZ" not in text and "## not set: AutoMinorVersionUpgrade" in text
    edited = tpl.fill(tpl.parse(text))[0]
    assert edited == {"DBInstanceClass": "db.t3.micro"} and tpl.plan_update(rds, db, edited) == []
    assert verdicts("AWS::RDS::DBInstance", db, {**edited, "MultiAZ": True}) == [
        ("replace", "/MultiAZ", "maybe re-create")]


def test_a_one_line_unset_list_can_be_overridden_by_a_block_below_it():
    s = example("AWS::SQS::Queue")
    text = tpl.update_template(s, {"QueueName": "q", "VisibilityTimeout": 30}, where="/r/sqs/q", region="r",
                               identifier="url")
    assert '\nTags: "<list>"' in text
    added = text + 'Tags:\n  - Key: "team"\n    Value: "a"\n'
    assert tpl.fill(tpl.parse(added))[0]["Tags"] == [{"Key": "team", "Value": "a"}]
    assert tpl.fill(tpl.parse(text))[0] == {"VisibilityTimeout": 30}


def test_each_edit_gets_the_verdict_the_schema_gives():
    base = {k: v for k, v in QUEUE.items() if k not in ("Arn", "QueueUrl")}
    assert verdicts("AWS::SQS::Queue", QUEUE, {**base, "VisibilityTimeout": 45}) == [
        ("replace", "/VisibilityTimeout", "in place")]
    assert verdicts("AWS::SQS::Queue", QUEUE, {**base, "DelaySeconds": 5}) == [("add", "/DelaySeconds", "in place")]
    assert verdicts("AWS::SQS::Queue", QUEUE, {k: v for k, v in base.items() if k != "Tags"}) == [
        ("remove", "/Tags", "in place")]
    assert verdicts("AWS::SQS::Queue", QUEUE, {**base, "QueueName": "q2"}) == [("replace", "/QueueName", "re-create")]
    assert verdicts("AWS::SQS::Queue", QUEUE, {**base, "Arn": "other"}) == [("add", "/Arn", "refused")]
    assert verdicts("AWS::SQS::Queue", QUEUE, {**base, "VisibilityTimeout": 45, "QueueName": "q2"}) == [
        ("replace", "/QueueName", "re-create"), ("replace", "/VisibilityTimeout", "in place")]


def test_a_create_only_property_inside_a_changed_object_is_noticed():
    s = example("AWS::EKS::Cluster")
    assert ("KubernetesNetworkConfig", "IpFamily") in s.create_only and ("KubernetesNetworkConfig",) not in s.create_only
    current = {"KubernetesNetworkConfig": {"IpFamily": "ipv4", "ElasticLoadBalancing": {"Enabled": False}}}
    other = {"KubernetesNetworkConfig": {"IpFamily": "ipv4", "ElasticLoadBalancing": {"Enabled": True}}}
    family = {"KubernetesNetworkConfig": {"IpFamily": "ipv6", "ElasticLoadBalancing": {"Enabled": False}}}
    whole = {}  # the object removed whole: the create-only value inside goes with it
    assert [(c.op["path"], c.verdict) for c in tpl.plan_update(s, current, other)] == [
        ("/KubernetesNetworkConfig/ElasticLoadBalancing/Enabled", "in place")]
    assert [(c.op["path"], c.verdict) for c in tpl.plan_update(s, current, family)] == [
        ("/KubernetesNetworkConfig/IpFamily", "re-create")]
    assert [(c.op["path"], c.verdict, c.why) for c in tpl.plan_update(s, current, whole)] == [
        ("/KubernetesNetworkConfig", "re-create", "create-only: KubernetesNetworkConfig/IpFamily")]


def test_any_change_to_a_type_without_an_update_handler_is_a_re_create():
    assert verdicts("AWS::EC2::KeyPair", {"KeyName": "k", "KeyType": "rsa"}, {"KeyName": "k", "KeyType": "ed25519"}) == [
        ("replace", "/KeyType", "re-create")]


def test_the_patch_tests_the_values_the_edit_was_made_against():
    s = example("AWS::SQS::Queue")
    base = {k: v for k, v in QUEUE.items() if k not in ("Arn", "QueueUrl")}
    changes = tpl.plan_update(s, QUEUE, {**base, "VisibilityTimeout": 45, "DelaySeconds": 5})
    assert tpl.patch(changes) == [{"op": "replace", "path": "/VisibilityTimeout", "value": 45},
                                  {"op": "add", "path": "/DelaySeconds", "value": 5}]
    assert tpl.patch(changes, QUEUE)[0] == {"op": "test", "path": "/VisibilityTimeout", "value": 30}
    assert len(tpl.patch(changes, QUEUE)) == 3  # an add has nothing to test


def test_a_list_is_replaced_whole_and_never_tested():
    """The bug the first real run found: `was` and the `test` held a list's
    first element. A test of a list is left out altogether."""
    s = example("AWS::SQS::Queue")
    base = {k: v for k, v in QUEUE.items() if k not in ("Arn", "QueueUrl")}
    tags = [{"Key": "a", "Value": "1"}, {"Key": "b", "Value": "2"}]
    (change,) = tpl.plan_update(s, QUEUE, {**base, "Tags": tags})
    assert change.old == QUEUE["Tags"] and change.op == {"op": "replace", "path": "/Tags", "value": tags}
    assert tpl.patch([change], QUEUE) == [change.op]


def test_an_unordered_list_in_another_order_is_no_change():
    s = example("AWS::SQS::Queue")
    assert s.node_at(("Tags",))["insertionOrder"] is False
    current = {**QUEUE, "Tags": [{"Key": "b", "Value": "2"}, {"Key": "a", "Value": "1"}]}
    edited = {"QueueName": "q", "FifoQueue": False, "VisibilityTimeout": 30,
              "Tags": [{"Value": "1", "Key": "a"}, {"Value": "2", "Key": "b"}]}
    assert tpl.plan_update(s, current, edited) == []
    assert tpl.base_hash(s, current) == tpl.base_hash(s, {**current, "Tags": edited["Tags"]})


# --- delete --------------------------------------------------------------------
def test_a_delete_template_sets_nothing_and_shows_what_will_go():
    s = example("AWS::SQS::Queue")
    text = tpl.delete_template(s, QUEUE, where="/r/sqs/q", region="r", identifier="url", number=3)
    assert tpl.parse(text) == {} and "drop 3" in text and '#   QueueName: "q"' in text
    assert all(line.startswith("#") for line in text.splitlines())


def test_the_templates_of_every_type_in_the_tree_survive_a_resource_shaped_like_their_schema():
    """For each type CloudFS serves: an update and a copy template built from
    the create template's own sample values parse, and uncommenting
    everything in them is still valid YAML."""
    for name in EXAMPLES:
        s = example(name)
        current = tpl.parse(tpl.create_template(s, where="/r/x", region="r", depth=2))   # every setting "set"
        current = {k: v for k, v in current.items() if v is not None}
        for text in (tpl.update_template(s, current, where="/r/x/y", region="r", identifier="y"),
                     tpl.copy_template(s, current, source="/r/x/y", region="r", identifier="y"),
                     tpl.delete_template(s, current, where="/r/x/y", region="r", identifier="y")):
            tpl.parse(text)
            tpl.parse(uncomment_all(text))


def test_values_are_written_in_the_schemas_order_and_notes_are_cut_at_a_word():
    """Follow schema key order and truncate descriptions at word boundaries."""
    s = example("AWS::SQS::Queue")
    current = {"QueueName": "q", "Tags": [{"Value": "a", "Key": "team"}], "Arn": "arn", "QueueUrl": "url"}
    for text in (tpl.update_template(s, current, where="/r/sqs/q", region="r", identifier="url"),
                 tpl.copy_template(s, current, source="/r/sqs/q", region="r", identifier="url"),
                 tpl.delete_template(s, current, where="/r/sqs/q", region="r", identifier="url")):
        assert text.index('Key: "team"') < text.index('Value: "a"'), text
    assert tpl.parse(tpl.update_template(s, current, where="/r/sqs/q", region="r", identifier="url"))["Tags"] == [
        {"Key": "team", "Value": "a"}]
    assert tpl.ordered(s, {"Zeta": 1, "QueueName": "q"}) == {"Zeta": 1, "QueueName": "q"}   # the top level keeps its order
    long = "The length of time during which a message will be unavailable after a message is delivered from the queue"
    assert tpl._sentence(long) == "The length of time during which a message will be unavailable after a …"
    assert tpl._sentence("Short. And more.") == "Short." and len(tpl._sentence("x" * 200)) <= 74
    notes = [line.split("  # ", 1)[1] for line in tpl.create_template(s, where="/r/sqs", region="r").splitlines()
             if "  # " in line and "·" in line]
    described = [n.split(" · keys")[0] for n in notes]               # the description, before what an object takes
    assert notes and all(len(n.rsplit(" · ", 1)[-1]) <= 74 for n in described)


def test_an_object_that_is_not_spelled_out_says_what_goes_in_it():
    """Describe the keys or value type expected by an object field."""
    q = tpl.create_template(example("AWS::SQS::Queue"), where="/r/sqs", region="r")
    (line,) = [x for x in q.splitlines() if x.startswith("RedrivePolicy:")]
    assert line.startswith('RedrivePolicy: "<object>"')
    assert "· keys in its description: deadLetterTargetArn, maxReceiveCount" in line
    p = tpl.create_template(example("AWS::SSM::Parameter"), where="/r/ssm/parameters", region="r")
    (line,) = [x for x in p.splitlines() if x.startswith("Tags:")]
    assert "# object (free-form) · " in line                         # a mapping, as the schema says
    deep = tpl.create_template(example("AWS::Lambda::Function"), where="/r/lambda/functions", region="r", depth=1)
    assert any('"<object>"' in x and "· keys: " in x for x in deep.splitlines())      # known keys are named


def test_a_copy_leaves_out_what_the_source_reads_back_empty():
    """SNS rejects an empty ArchivePolicy on creation."""
    s = example("AWS::SNS::Topic")
    current = {"TopicName": "t", "DisplayName": "", "ArchivePolicy": {}, "Subscription": [], "FifoTopic": False,
               "TopicArn": "arn:aws:sns:r:1:t"}
    text = tpl.copy_template(s, current, source="/r/sns/t", region="r", identifier="arn:aws:sns:r:1:t")
    sets, _ = tpl.fill(tpl.parse(text))
    assert sets == {"TopicName": "<CHANGE: was t>", "FifoTopic": False}               # false is a setting; {} is not
    assert 'ArchivePolicy: "<object>"' in text                                          # still offered, to fill in
    upd = tpl.fill(tpl.parse(tpl.update_template(s, current, where="/r/sns/t", region="r", identifier="x")))[0]
    assert upd["ArchivePolicy"] == {} and tpl.plan_update(s, current, upd) == []        # an update shows what is there
