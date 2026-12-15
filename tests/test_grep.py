"""grep: GNU grep's options over what cat prints (offline)."""

from __future__ import annotations

import pytest
from fakes import make_shell
from test_parallel import session
from test_s3 import shell as s3_shell
from test_sqs import sqs_world

from cloudfs import grep
from cloudfs.model import UsageError


def sqs():
    sh, f, out = make_shell(sqs_world(), start="/us-east-1/sqs", budget=30)
    sh.startup()
    return sh


def lines(res) -> list[str]:
    return (res.text or "").splitlines()


# --- the command line ----------------------------------------------------------
def test_options_bundle_take_values_and_permute_like_gnu_grep():
    o = grep.parse(["-rinA3", "pat", "dir", "-C", "2", "--include=*.json", "--exclude", "x*", "-m1"])
    assert (o.recursive, o.ignore_case, o.number) == (True, True, True)
    assert o.patterns == ["pat"] and o.operands == ["dir"]
    assert (o.before, o.after, o.max_count) == (2, 2, 1)
    assert o.include == ["*.json"] and o.exclude == ["x*"]
    o = grep.parse(["-e", "a", "--regexp=b", "-5", "--", "-v", "f"])
    assert o.patterns == ["a", "b"] and o.operands == ["-v", "f"] and o.before == o.after == 5 and not o.invert
    assert grep.parse(["--color=never", "--color", "-I", "x"]).patterns == ["x"]


@pytest.mark.parametrize("tokens, message", [
    ([], "usage: grep"), (["-z", "x"], "invalid option -- 'z'"), (["--frobnicate", "x"], "unknown option"),
    (["-A"], "needs a value"), (["-A", "x", "p"], "invalid number"), (["[[:nope:]]", "f"], None),
])
def test_bad_command_lines_say_what_is_wrong(tokens, message):
    with pytest.raises(UsageError) as e:
        grep.Search(grep.parse(tokens))
    assert message is None or message in str(e.value)


@pytest.mark.parametrize("pattern, mode, hits, misses", [
    (r"gp3\|gp2", "basic", ["gp2"], ["gp4"]),
    ("gp3|gp2", "basic", ["a gp3|gp2 b"], ["gp2"]),
    ("gp3|gp2", "extended", ["gp2"], ["gp4"]),
    (r"a\+b", "basic", ["aab"], ["a+b"]),
    ("a+b", "basic", ["a+b"], ["aab"]),
    (r"x\{2\}", "basic", ["xx"], ["x{2}"]),
    ("[[:digit:]]\\{3\\}", "basic", ["vol 123"], ["vol 12"]),
    ("[]a]", "basic", ["]"], ["b"]),
    ("[\\]", "basic", ["back\\slash"], ["slash"]),
    ("*star", "basic", ["a *star"], ["star"]),
    (r"\<run", "basic", ["is running"], ["rerun"]),
    ("a.c", "fixed", ["a.c"], ["abc"]),
])
def test_patterns_mean_what_they_mean_in_grep(pattern, mode, hits, misses):
    rx = grep.compile_pattern(grep.Options(patterns=[pattern], mode=mode))
    assert all(rx.search(h) for h in hits), hits
    assert not any(rx.search(m) for m in misses), misses


# --- files ---------------------------------------------------------------------
def test_one_file_prints_its_matching_lines_as_cat_prints_them():
    sh = sqs()
    cat = lines(sh.run("cat src/attributes.json"))
    res = sh.run("grep Approximate src/attributes.json")
    assert res.ok and lines(res) == [ln for ln in cat if "Approximate" in ln]
    assert lines(res)[0].startswith('  "Approximate')  # one field per line, no file name


def test_short_documents_print_one_field_per_line():
    sh = sqs()
    text = sh.run("cat dlq/metadata.json").text
    assert text.startswith("{\n  ") and '\n  "QueueName": "dlq",' in text
    assert lines(sh.run("grep QueueName dlq/metadata.json")) == ['  "QueueName": "dlq",']


def test_names_numbers_counts_and_files():
    sh = sqs()
    both = "src/attributes.json dlq/attributes.json"
    assert lines(sh.run(f"grep -n VisibilityTimeout {both}")) == [
        'src/attributes.json:4:  "VisibilityTimeout": "30",', 'dlq/attributes.json:4:  "VisibilityTimeout": "30",']
    assert lines(sh.run(f"grep -h VisibilityTimeout {both}")) == ['  "VisibilityTimeout": "30",'] * 2
    assert lines(sh.run("grep -H QueueArn dlq/attributes.json"))[0].startswith("dlq/attributes.json:")
    assert lines(sh.run(f"grep -c Redrive {both}")) == ["src/attributes.json:1", "dlq/attributes.json:0"]
    assert lines(sh.run(f"grep -l Redrive {both}")) == ["src/attributes.json"]
    assert lines(sh.run(f"grep -L Redrive {both}")) == ["dlq/attributes.json"]
    assert lines(sh.run("grep -o 'arn:aws:sqs:[^\"]*' dlq/attributes.json")) == [
        "arn:aws:sqs:us-east-1:123456789012:dlq"]


def test_invert_case_words_whole_lines_and_max_count():
    sh = sqs()
    f = "dlq/attributes.json"
    assert all("Approximate" not in ln for ln in lines(sh.run(f"grep -v Approximate {f}")))
    assert lines(sh.run(f"grep -i visibilitytimeout {f}")) == ['  "VisibilityTimeout": "30",']
    assert not sh.run(f"grep -w Visibility {f}").text
    assert lines(sh.run(f"grep -x '}}' {f}")) == ["}"]
    assert len(lines(sh.run(f"grep -m 2 Approximate {f}"))) == 2


def test_context_lines_and_group_separators():
    sh = sqs()
    res = sh.run("grep -n -A1 -e QueueArn -e Delayed dlq/attributes.json")
    assert lines(res) == ['3:  "QueueArn": "arn:aws:sqs:us-east-1:123456789012:dlq",',
                          '4-  "VisibilityTimeout": "30",', "--",
                          '7:  "ApproximateNumberOfMessagesDelayed": 0', "8-}"]


def test_no_match_is_not_success_and_says_nothing():
    sh = sqs()
    res = sh.run("grep nothing-like-this dlq/attributes.json")
    assert not res.ok and res.error is None and res.text is None
    assert res.output["matches"] == [] and res.output["complete"]
    assert sh.run("grep -q QueueArn dlq/attributes.json").ok
    assert sh.run("grep -q QueueArn dlq/attributes.json").text is None


def test_errors_read_like_file_system_errors_and_the_rest_still_run():
    sh = sqs()
    res = sh.run("grep QueueArn nope.json dlq dlq/attributes.json")
    assert lines(res) == ['dlq/attributes.json:  "QueueArn": "arn:aws:sqs:us-east-1:123456789012:dlq",']
    assert res.error.splitlines() == ["/us-east-1/sqs/nope.json: No such file or directory",
                                      "/us-east-1/sqs/dlq: Is a directory (grep -r searches it)"]
    assert not res.ok
    res = sh.run("grep -s QueueArn nope.json dlq/attributes.json")
    assert res.error is None and not res.ok and res.text


# --- directories (-r) -----------------------------------------------------------
def test_recursive_names_files_as_the_start_was_typed():
    sh = sqs()
    assert lines(sh.run("grep -rl Redrive src")) == ["src/metadata.json", "src/attributes.json"]
    assert lines(sh.run("grep -rl Redrive")) == ["src/metadata.json", "src/attributes.json"]
    assert lines(sh.run("grep -rl Redrive .")) == ["./src/metadata.json", "./src/attributes.json"]
    assert lines(sh.run("grep -rl Redrive /us-east-1/sqs")) == [
        "/us-east-1/sqs/src/metadata.json", "/us-east-1/sqs/src/attributes.json"]
    assert lines(sh.run("grep -rlh Redrive src")) == ["src/metadata.json", "src/attributes.json"]
    one = lines(sh.run("grep -r QueueName dlq/metadata.json"))
    assert one == ['  "QueueName": "dlq",']  # a file operand: no name, as grep -r FILE


def test_recursive_skips_links_and_metrics_and_include_narrows_it():
    sh = sqs()
    n = sh.guard.command_no
    res = sh.run("grep -rc '' src")
    assert [c["path"] for c in res.output["counts"]] == ["src/metadata.json", "src/attributes.json"]
    ops = [r.operation for r in sh.ctx.aws.factory.requests if r.command == n + 1 and r.sent]
    assert "GetMetricData" not in ops  # metrics/ is entered only from inside it
    res = sh.run("grep -rl --include attributes.json Arn")
    assert lines(res) == ["dlq/attributes.json", "src/attributes.json"]
    assert lines(sh.run("grep -rl --exclude '*.json' Arn")) == []


def test_a_directory_operand_through_a_link_is_searched_at_its_target():
    sh = sqs()
    res = sh.run("grep -r QueueName src/dead-letter-queue")
    assert lines(res) == ['src/dead-letter-queue/metadata.json:  "QueueName": "dlq",']


def test_recursive_reads_a_buckets_configuration_but_not_its_versions():
    sh, f, s = s3_shell(start="/us-east-1", budget=30)
    res = sh.run("grep -r Versioning s3")
    assert lines(res) == ['s3/logs-bkt/.metadata.json:  "VersioningConfiguration": {']
    files = sh.run("grep -rl '' s3/logs-bkt").output["files"]
    assert "s3/logs-bkt/.metadata.json" in files and "s3/logs-bkt/top.txt" in files
    assert not any("/.versions/" in p or "/.uploads/" in p for p in files)
    ops = [c[2] for c in f.calls]
    assert "GetObject" not in ops


def test_from_slash_a_dot_start_prints_dot_slash_paths():
    sh = sqs()
    sh.run("cd /")
    assert lines(sh.run("find . -maxdepth 1"))[:2] == [".", "./us-east-1"]


def test_json_output_lists_every_match():
    sh = sqs()
    res = sh.run("grep -rn --json QueueName")
    assert res.json and res.output["files"] == ["dlq/metadata.json", "src/metadata.json"]
    assert res.output["matches"][0] == {"path": "dlq/metadata.json", "line": 3, "text": '  "QueueName": "dlq",'}


def test_help():
    sh = sqs()
    assert "--include GLOB" in sh.run("grep --help").text
    assert "grep [-r]" in sh.run("help").text


# --- the request budget ------------------------------------------------------------
GREP_SHAPES = ["grep -r Size /", "grep -rl -i stopped /us-east-1", "grep -rn '\"Id\"' /",
               "grep -R -l '' /us-east-1/ec2/instances"]


@pytest.mark.parametrize("parallel", [1, 8])
@pytest.mark.parametrize("line", GREP_SHAPES)
def test_a_grep_at_any_budget_prints_a_prefix_and_never_claims_more(line, parallel):
    full, _, _ = session(1, delay=0, walk_budget=10_000)
    full.startup()
    everything = full.run(line).output["matches"]
    assert everything
    for budget in range(1, 80):
        sh, f, _ = session(parallel, delay=0, walk_budget=budget)
        sh.startup()
        res = sh.run(line)
        got = res.output["matches"]
        assert got == everything[:len(got)], (budget, res.output["stopped"])  # nothing missing, nothing made up
        if res.output["complete"]:
            assert got == everything, budget
        else:
            assert not res.ok and "stopped early: request budget of " in res.error, (budget, res.error)
        assert len([r for r in sh.ctx.aws.factory.requests if r.command == sh.guard.command_no and r.sent]) <= budget
        sh.ctx.close()


@pytest.mark.parametrize("line", GREP_SHAPES)
def test_parallel_grep_prints_the_same_and_makes_the_same_calls(line):
    from test_parallel import play

    one = play([line], 1, delay=0.001)
    many = play([line], 8, delay=0.001)
    assert one[0] == many[0] and one[1] == many[1]


# --- globs -------------------
def test_globs_match_what_exists_in_every_region():
    sh, f, _ = session(8, delay=0)
    sh.startup()
    res = sh.run("ls -d '/*/sqs'")
    # A literal name matches a hidden (empty) entry too, as a dotfile typed by name does.
    assert lines(res) == ["/ap-south-1/sqs/", "/eu-west-1/sqs/", "/us-east-1/sqs/", "/us-west-2/sqs/"]
    assert "/ap-south-1/sqs:\ntotal 0" in sh.run("ls -l '/*/sqs'").text  # ap-south-1 has no queues
    assert lines(sh.run("ls -d sqs/app-*")) == ["sqs/app-billing/", "sqs/app-orders/"]  # relative, sorted
    cat = sh.run("cat 'ec2/volumes/*/metadata.json'")
    assert cat.ok and [d["VolumeId"] for d in cat.output] == ["vol-0data", "vol-0loose", "vol-0root"]
    assert lines(sh.run("grep -h '\"Size\"' 'ec2/volumes/vol-0[dl]*/metadata.json'")) == ['  "Size": 1,'] * 2
    assert lines(sh.run("ls -d '/*/sqs/app-[ow]*'")) == ["/us-east-1/sqs/app-orders/", "/us-west-2/sqs/app-west/"]
    res = sh.run("ls '/*/nothing'")
    assert not res.ok and res.error == "/*/nothing: No such file or directory"


def test_a_glob_does_not_match_hidden_names_unless_it_starts_with_a_dot():
    sh, f, s = s3_shell(start="/us-east-1", budget=30)
    shown = lines(sh.run("ls -d 's3/logs-bkt/*'"))
    assert "s3/logs-bkt/top.txt" in shown and not any(p.split("/")[-1].startswith(".") for p in shown)
    assert lines(sh.run("ls -d 's3/logs-bkt/.v*'")) == ["s3/logs-bkt/.versions/"]
    res = sh.run("grep -l Versioning 's3/*/.metadata.json'")
    assert lines(res) == ["s3/logs-bkt/.metadata.json"]


def test_cd_takes_one_match():
    sh, f, _ = session(1, delay=0)
    sh.startup()
    assert sh.run("cd 'ec2/vol*'").ok and sh.cwd == "/us-east-1/ec2/volumes"
    res = sh.run("cd '/us-*'")
    assert not res.ok and "too many arguments" in res.error


# --- what a stopped or empty grep says --------------------------------------------
def test_exit_status_tells_no_match_from_errors_and_stops():
    sh = sqs()
    assert sh.run("grep QueueArn dlq/attributes.json").status == 0
    assert sh.run("grep nothing dlq/attributes.json").status == 1
    assert sh.run("grep nothing nope.json").status == 2


def test_a_grep_from_slash_that_stops_says_what_it_did_not_search_and_how_to_narrow():
    sh, f, _ = session(8, delay=0, walk_budget=40)
    sh.startup()
    res = sh.run("grep -rl Size /")
    assert res.status == 2 and lines(res)[:1] == ["/us-east-1/ec2/volumes/vol-0root/metadata.json"]
    note = res.error.splitlines()[-1]
    assert note.startswith("stopped early: request budget of 40 used up; read 6 of the at least 10 files found so far "
                           "(not every directory was listed): ")
    assert "/us-east-1 searched completely, the other regions only partly" in note
    assert "'/*/cloudwatch/alarms'" in note


# --- links --------------------
def test_grep_r_on_a_directory_of_links_says_why_it_found_nothing():
    sh, f, _ = session(1, delay=0)
    sh.startup()
    res = sh.run("grep -r Size ec2/instances/i-0aaa/volumes")
    assert res.status == 2 and res.text is None
    assert res.error == ("/us-east-1/ec2/instances/i-0aaa/volumes: no files below it, only links, "
                         "which grep -r does not follow (grep -R follows them)")
    assert sh.run("grep -rs Size ec2/instances/i-0aaa/volumes").error is None


def test_grep_R_follows_links_and_searches_each_target_once():
    sh, f, _ = session(8, delay=0)
    sh.startup()
    res = sh.run("grep -R -h '\"Size\"' ec2/instances/i-0aaa/volumes")
    assert res.ok and sorted(lines(res)) == ['  "Size": 1,', '  "Size": 8,']
    files = sh.run("grep -R -l '' ec2/instances/i-0aaa").output["files"]
    # volumes and security groups through the instance's links; the volumes'
    # attachments/ link back to the instance, which is not searched again
    assert files == ["ec2/instances/i-0aaa/metadata.json",
                     "ec2/instances/i-0aaa/volumes/vol-0data/metadata.json",
                     "ec2/instances/i-0aaa/volumes/vol-0root/metadata.json",
                     "ec2/instances/i-0aaa/security-groups/sg-0web/metadata.json",
                     "ec2/instances/i-0aaa/security-groups/sg-0web/rules.json"]


def test_cat_with_several_files_heads_each_one():
    sh = sqs()
    res = sh.run("cat dlq/metadata.json 'src/meta*'")
    assert res.text.startswith("==> dlq/metadata.json <==\n{\n")
    assert "\n}\n\n==> src/metadata.json <==\n{\n" in res.text
    assert not sh.run("cat dlq/metadata.json").text.startswith("==>")
