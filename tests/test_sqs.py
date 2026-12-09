"""SQS: attributes, dead-letter links, metrics files, region identity (offline)."""

from __future__ import annotations

import datetime as dt
import json

from fakes import ACCOUNT, cached_count, cached_view, cc_schema, client_error, make_shell, names

UTC = dt.timezone.utc


def url(region: str, name: str) -> str:
    return f"https://sqs.{region}.amazonaws.com/{ACCOUNT}/{name}"


def sqs_world(queues: dict[str, dict[str, dict]] | None = None, metric_points=None, status="Complete"):
    """queues: region -> name -> CC properties (RedrivePolicy etc.)."""
    queues = queues if queues is not None else {
        "us-east-1": {
            "src": {"RedrivePolicy": {"deadLetterTargetArn": f"arn:aws:sqs:us-east-1:{ACCOUNT}:dlq",
                                      "maxReceiveCount": 3}},
            "dlq": {},
        }
    }

    def setup(f):
        f.on("cloudformation", "DescribeType", lambda r, p: cc_schema("QueueUrl"))

        def lst(r, p):
            if p["TypeName"] != "AWS::SQS::Queue":
                return {"ResourceDescriptions": []}
            return {"ResourceDescriptions": [
                {"Identifier": url(r, n), "Properties": json.dumps({"QueueUrl": url(r, n)})}
                for n in sorted(queues.get(r, {}))]}

        def get(r, p):
            name = p["Identifier"].rsplit("/", 1)[-1]
            if p["Identifier"] != url(r, name) or name not in queues.get(r, {}):
                raise client_error("ResourceNotFoundException", f"{p['Identifier']} not found", "GetResource")
            props = {"QueueUrl": p["Identifier"], "QueueName": name,
                     "Arn": f"arn:aws:sqs:{r}:{ACCOUNT}:{name}", **queues[r][name]}
            return {"ResourceDescription": {"Identifier": p["Identifier"], "Properties": json.dumps(props)}}

        def attrs(r, p):
            name = p["QueueUrl"].rsplit("/", 1)[-1]
            if name not in queues.get(r, {}):
                raise client_error("AWS.SimpleQueueService.NonExistentQueue", "no queue", "GetQueueAttributes")
            out = {"QueueArn": f"arn:aws:sqs:{r}:{ACCOUNT}:{name}", "VisibilityTimeout": "30",
                   "ApproximateNumberOfMessages": "4", "ApproximateNumberOfMessagesNotVisible": "1",
                   "ApproximateNumberOfMessagesDelayed": "0"}
            rp = queues[r][name].get("RedrivePolicy")
            if rp:
                out["RedrivePolicy"] = json.dumps(rp)
            return {"Attributes": out}

        def gmd(r, p):
            q = p["MetricDataQueries"][0]
            pts = metric_points if metric_points is not None else []
            return {"MetricDataResults": [{"Id": q["Id"], "Label": q["MetricStat"]["Metric"]["MetricName"],
                                           "Timestamps": [t for t, _ in pts], "Values": [v for _, v in pts],
                                           "StatusCode": status}]}

        def list_queues(r, p):
            return {"QueueUrls": [url(r, n) for n in sorted(queues.get(r, {}))]}

        f.on("cloudcontrol", "ListResources", lst)
        f.on("cloudcontrol", "GetResource", get)
        f.on("sqs", "ListQueues", list_queues)
        f.on("sqs", "GetQueueAttributes", attrs)
        f.on("cloudwatch", "GetMetricData", gmd)

    return setup


def ops_since(f, n):
    return [(c[2], c[1]) for c in f.calls[n:]]


def test_queue_listing_and_resource_children():
    sh, f, _ = make_shell(sqs_world(), start="/us-east-1/sqs")
    sh.startup()
    res = sh.run("cd src")
    assert res.ok, res.error
    assert names(sh) == ["metadata.json", "attributes.json", "dead-letter-queue", "metrics"]
    assert sh.run("ls").text == "metadata.json\nattributes.json\ndead-letter-queue -> /us-east-1/sqs/dlq\nmetrics/"


def test_dead_letter_links_follow_to_canonical_queue():
    sh, f, _ = make_shell(sqs_world(), start="/us-east-1/sqs/src")
    sh.startup()
    res = sh.run("readlink dead-letter-queue")
    assert res.output == "/us-east-1/sqs/dlq"
    n = len(f.calls)
    res = sh.run("cat dead-letter-queue/metadata.json")
    assert res.ok, res.error
    assert res.output["QueueName"] == "dlq"
    assert ops_since(f, n) == [("GetResource", "us-east-1")]
    # The same queue record is reached through its canonical path: no new call.
    n = len(f.calls)
    res = sh.run("cat /us-east-1/sqs/dlq/metadata.json")
    assert res.output["QueueName"] == "dlq" and len(f.calls) == n
    res = sh.run("cd dead-letter-queue")   # lands on the dead-letter queue itself
    assert sh.cwd == res.output["path"] == "/us-east-1/sqs/dlq"
    assert sh.run("pwd").text == "/us-east-1/sqs/dlq"
    assert sh.run("cd -").ok and sh.cwd == "/us-east-1/sqs/src"


def test_no_dead_letter_link_without_redrive_policy():
    sh, f, _ = make_shell(sqs_world(), start="/us-east-1/sqs/dlq")
    assert sh.startup().ok
    assert "dead-letter-queue" not in names(sh)
    assert not sh.run("readlink dead-letter-queue").ok


def test_attributes_label_estimates():
    sh, f, _ = make_shell(sqs_world(), start="/us-east-1/sqs/src")
    sh.startup()
    res = sh.run("cat attributes.json")
    doc = res.output
    # The attributes as SQS names them (Approximate… already says "estimate"), numbers parsed.
    assert doc["ApproximateNumberOfMessages"] == 4 and doc["ApproximateNumberOfMessagesNotVisible"] == 1
    assert doc["RedrivePolicy"]["maxReceiveCount"] == 3
    assert "Estimates" not in doc and "EstimateNote" not in doc


def test_metric_read_with_options_and_missing_data():
    t0 = dt.datetime(2026, 11, 4, 10, 0, tzinfo=UTC)
    pts = [(t0, 5.0), (t0 + dt.timedelta(minutes=3), 7.0)]  # minutes 1-2 have no data
    sh, f, _ = make_shell(sqs_world(metric_points=pts), start="/us-east-1/sqs/src")
    sh.startup()
    n = len(f.calls)
    res = sh.run("cat metrics/ApproximateNumberOfMessagesVisible.json --since 15m --period 60 --stat Maximum")
    assert res.ok, res.error
    calls = f.calls[n:]
    assert [c[2] for c in calls] == ["GetMetricData"]
    q = calls[0][3]["MetricDataQueries"][0]["MetricStat"]
    assert q["Metric"] == {"Namespace": "AWS/SQS", "MetricName": "ApproximateNumberOfMessagesVisible",
                           "Dimensions": [{"Name": "QueueName", "Value": "src"}]}
    assert q["Period"] == 60 and q["Stat"] == "Maximum"
    p = calls[0][3]
    assert p["EndTime"] - p["StartTime"] == dt.timedelta(minutes=15)
    doc = res.output
    assert doc["Datapoints"] == [{"Timestamp": "2026-11-04T10:00:00Z", "Value": 5.0},
                                 {"Timestamp": "2026-11-04T10:03:00Z", "Value": 7.0}]
    assert doc["Unit"] == "Count" and doc["Estimate"] is True
    assert doc["Statistic"] == "Maximum" and doc["Period"] == 60 and doc["Complete"] is True
    assert doc["Window"]["Since"] == "15m"
    # Not persisted: the next read asks again.
    n = len(f.calls)
    sh.run("cat metrics/ApproximateNumberOfMessagesVisible.json")
    assert [c[2] for c in f.calls[n:]] == ["GetMetricData"]
    assert cached_count(sh, "documents") == 0


def test_metric_empty_window_and_partial():
    sh, f, _ = make_shell(sqs_world(metric_points=[], status="PartialData"), start="/us-east-1/sqs/src")
    sh.startup()
    doc = sh.run("cat metrics/NumberOfMessagesSent.json").output
    assert doc["Datapoints"] == [] and doc["DatapointCount"] == 0
    assert doc["Complete"] is False and doc["StatusCode"] == "PartialData"
    assert "not zero" in doc["Note"] and "Estimate" not in doc
    assert doc["Statistic"] == "Sum"


def test_metric_bad_options_and_bounds():
    sh, f, _ = make_shell(sqs_world(metric_points=[]), start="/us-east-1/sqs/src")
    sh.startup()
    res = sh.run("cat metrics/NumberOfMessagesSent.json --period 61")
    assert not res.ok and "--period" in res.error
    res = sh.run("cat metrics/NumberOfMessagesSent.json --since 400d")
    assert not res.ok and "too long" in res.why
    res = sh.run("cat metrics/NumberOfMessagesSent.json --since 7d --period 60")
    assert res.ok and res.output["Period"] > 60 and "raised" in res.output["Notes"][0]
    assert 7 * 86400 / res.output["Period"] <= 1440
    res = sh.run("cat metrics/Nope.json")
    assert not res.ok


def test_same_name_in_two_regions_are_distinct():
    world = {"us-east-1": {"sample-q": {}}, "us-west-2": {"sample-q": {"VisibilityTimeout": 99}}}
    sh, f, _ = make_shell(sqs_world(world), start="/")
    sh.startup()
    assert sh.run("cd /us-east-1/sqs").ok
    ea = [e for e in cached_view(sh)["entries"] if e["name"] == "sample-q"][0]
    assert sh.run("cd /us-west-2/sqs").ok
    eb = [e for e in cached_view(sh)["entries"] if e["name"] == "sample-q"][0]
    assert ea["identifier"] == url("us-east-1", "sample-q") and eb["identifier"] == url("us-west-2", "sample-q")
    ma = sh.run("cat /us-east-1/sqs/sample-q/metadata.json").output
    mb = sh.run("cat /us-west-2/sqs/sample-q/metadata.json").output
    assert ma["Arn"] != mb["Arn"] and mb["VisibilityTimeout"] == 99 and "VisibilityTimeout" not in ma
    st = sh.run("stat /us-west-2/sqs/sample-q").output
    assert st["identifier"] == url("us-west-2", "sample-q") and st["region"] == "us-west-2"


def test_deep_jump_derives_url_and_revisit_is_free():
    sh, f, _ = make_shell(sqs_world(), start="/")
    sh.startup()
    n = len(f.calls)
    res = sh.run("cd /us-east-1/sqs/src")
    assert res.ok, res.error
    assert [c[2] for c in f.calls[n:]] == ["DescribeType", "GetResource"]
    assert f.calls[-1][3]["Identifier"] == url("us-east-1", "src")
    n = len(f.calls)
    assert sh.run("cd ..").ok  # queues/ itself was never listed: this visit lists it
    assert [c[2] for c in f.calls[n:]] == ["ListQueues"]
    n = len(f.calls)
    for line in ("cd src", "cd ..", "cd src", "cd metrics", "cd ..",
                 "cd /us-east-1/sqs/src"):
        assert sh.run(line).ok
    assert len(f.calls) == n


def test_missing_queue_is_not_found():
    sh, f, _ = make_shell(sqs_world(), start="/us-east-1/sqs")
    sh.startup()
    res = sh.run("cd nosuch")
    assert not res.ok and "not found" in res.why
    assert sh.cwd == "/us-east-1/sqs"


def test_receive_message_is_impossible():
    sh, f, _ = make_shell(sqs_world())
    import pytest

    from cloudfs.guard import OperationNotAllowed

    with pytest.raises(OperationNotAllowed):
        sh.ctx.client("sqs", "us-east-1").receive_message(QueueUrl=url("us-east-1", "src"))


def test_entry_roundtrip_keeps_zero_and_lower_bound_counts():
    from cloudfs.model import Entry, Kind

    for e in (Entry("a", Kind.DIR, count=0), Entry("b", Kind.DIR, count=7, count_exact=False),
              Entry("c", Kind.FILE, hidden=True)):
        assert Entry.from_json(e.to_json()) == e


def test_history_scope_level_cuts_a_link_s_target_as_cd_would():
    """`history LINK --scope resource` is the scope `cd LINK; history --scope
    resource` gives: the link's target, not the resource the link sits in."""
    from cloudfs.commands.base import Args
    from cloudfs.commands.history import _scope_target
    sh, f, _ = make_shell(sqs_world(), start="/us-east-1/sqs")
    sh.startup()
    via_path = _scope_target(sh, Args(positional=["src/dead-letter-queue"], values={"scope": "resource"}))
    assert sh.run("cd src/dead-letter-queue").ok
    via_cd = _scope_target(sh, Args(values={"scope": "resource"}))
    assert via_path == via_cd == "/us-east-1/sqs/dlq"
