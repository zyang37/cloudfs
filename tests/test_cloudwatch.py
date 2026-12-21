"""CloudWatch: metric alarms with state, the metrics tree, metric reads (offline)."""

from __future__ import annotations

import datetime as dt
import json

import pytest
from fakes import ACCOUNT, cached_count, cached_view, cc_schema, client_error, make_shell, names, status

from cloudfs import paths
from cloudfs.services.cloudwatch import ALARMS_NOTE, METRICS_NOTE, dims_filename, parse_dims_filename

UTC = dt.UTC
T = dt.datetime(2026, 11, 3, 22, 10, tzinfo=UTC)


def metric_alarm(name, state="OK", metric="CPUUtilization"):
    return {"AlarmName": name, "AlarmArn": f"arn:aws:cloudwatch:us-east-1:{ACCOUNT}:alarm:{name}",
            "StateValue": state, "StateReason": f"Threshold crossed for {name}",
            "StateReasonData": json.dumps({"version": "1.0"}), "StateUpdatedTimestamp": T,
            "Namespace": "sample/app", "MetricName": metric, "ActionsEnabled": True}


ALARMS = [metric_alarm("sample-cpu-high-1", "ALARM"), metric_alarm("sample-mem-high-1", "INSUFFICIENT_DATA"),
          metric_alarm("team/a,b=c")]
COMPOSITE = [{"AlarmName": "sample-service-degraded-1", "StateValue": "OK",
              "AlarmRule": 'ALARM("sample-cpu-high-1")'}]

METRICS = [
    {"Namespace": "AWS/SQS", "MetricName": "NumberOfMessagesSent", "Dimensions": [{"Name": "QueueName", "Value": "q1"}]},
    {"Namespace": "AWS/SQS", "MetricName": "NumberOfMessagesSent", "Dimensions": [{"Name": "QueueName", "Value": "q2"}]},
    {"Namespace": "AWS/SQS", "MetricName": "ApproximateAgeOfOldestMessage",
     "Dimensions": [{"Name": "QueueName", "Value": "q1"}]},
    {"Namespace": "AWS/EBS", "MetricName": "VolumeIdleTime", "Dimensions": [{"Name": "VolumeId", "Value": "vol-1"}]},
    {"Namespace": "custom/app", "MetricName": "Latency",
     "Dimensions": [{"Name": "Stage", "Value": "a,b=c/d"}, {"Name": "Api", "Value": "x"}]},
    {"Namespace": "custom/app", "MetricName": "Total", "Dimensions": []},
]


def cw_world(alarms=ALARMS, composite=COMPOSITE, metrics=METRICS, metric_page=None, points=None):
    def setup(f):
        f.on("cloudformation", "DescribeType", lambda r, p: cc_schema("AlarmName"))

        def describe_alarms(r, p):
            types = p.get("AlarmTypes") or ["MetricAlarm"]
            names = p.get("AlarmNames")
            ma = [a for a in alarms if not names or a["AlarmName"] in names] if "MetricAlarm" in types else []
            ca = [a for a in composite if not names or a["AlarmName"] in names] if "CompositeAlarm" in types else []
            return {"MetricAlarms": ma, "CompositeAlarms": ca}

        def get_resource(r, p):
            name = p["Identifier"]
            for a in alarms:
                if a["AlarmName"] == name:
                    props = {"AlarmName": name, "MetricName": a["MetricName"], "Namespace": a["Namespace"],
                             "Threshold": 80, "Arn": a["AlarmArn"]}
                    return {"ResourceDescription": {"Identifier": name, "Properties": json.dumps(props)}}
            for a in composite:  # a lenient read handler: no metric fields
                if a["AlarmName"] == name:
                    return {"ResourceDescription": {"Identifier": name,
                                                    "Properties": json.dumps({"AlarmName": name})}}
            raise client_error("ResourceNotFoundException", f"{name} not found", "GetResource")

        def list_metrics(r, p):
            ms = [m for m in metrics if (not p.get("Namespace") or m["Namespace"] == p["Namespace"])
                  and (not p.get("MetricName") or m["MetricName"] == p["MetricName"])]
            if metric_page:
                start = int(p.get("NextToken") or 0)
                out = {"Metrics": ms[start:start + metric_page]}
                if start + metric_page < len(ms):
                    out["NextToken"] = str(start + metric_page)
                return out
            return {"Metrics": ms}

        def gmd(r, p):
            q = p["MetricDataQueries"][0]
            pts = points or []
            return {"MetricDataResults": [{"Id": q["Id"], "Timestamps": [t for t, _ in pts],
                                           "Values": [v for _, v in pts], "StatusCode": "Complete"}]}

        f.on("cloudwatch", "DescribeAlarms", describe_alarms)
        f.on("cloudcontrol", "GetResource", get_resource)
        f.on("cloudwatch", "ListMetrics", list_metrics)
        f.on("cloudwatch", "GetMetricData", gmd)

    return setup


# --- alarms --------------------------------------------------------------------
def test_alarms_list_metric_alarms_with_state_only():
    sh, f, _ = make_shell(cw_world(), start="/us-east-1")
    sh.startup()
    n = len(f.calls)
    assert sh.run("cd cloudwatch/alarms").ok
    assert [c[2] for c in f.calls[n:]] == ["DescribeAlarms"]
    assert f.calls[-1][3]["AlarmTypes"] == ["MetricAlarm"]
    v = cached_view(sh)
    assert names(sh) == ["sample-cpu-high-1", "sample-mem-high-1", paths.escape("team/a,b=c")]
    assert "sample-service-degraded-1" not in names(sh)
    assert status(sh, "sample-cpu-high-1") == "ALARM since 2026-11-03"
    assert any("INSUFFICIENT_DATA" in e["status"] for e in v["entries"])
    assert ALARMS_NOTE in v["notes"]
    e = v["entries"][0]
    assert e["identifier"] == "sample-cpu-high-1" and e["summary"]["StateValue"] == "ALARM"


def test_composite_alarm_is_not_a_metric_alarm():
    sh, f, _ = make_shell(cw_world(), start="/us-east-1/cloudwatch/alarms")
    sh.startup()
    res = sh.run("cd sample-service-degraded-1")
    assert not res.ok and "no metric alarm" in res.error
    assert sh.cwd == "/us-east-1/cloudwatch/alarms"


def test_alarm_state_and_metadata_and_slash_names():
    sh, f, _ = make_shell(cw_world(), start="/us-east-1/cloudwatch/alarms")
    sh.startup()
    esc = paths.escape("team/a,b=c")
    res = sh.run(f"cd {esc}")
    assert res.ok, res.error
    assert status(sh, "state.json") == "file; not read"
    n = len(f.calls)
    doc = sh.run("cat state.json").output
    assert f.calls[n][3] == {"AlarmNames": ["team/a,b=c"], "AlarmTypes": ["MetricAlarm"]}
    assert doc["StateValue"] == "OK" and doc["StateReasonData"] == {"version": "1.0"}
    assert doc["StateUpdatedTimestamp"] == "2026-11-03T22:10:00Z"
    meta = sh.run("cat metadata.json").output
    assert meta["AlarmName"] == "team/a,b=c" and meta["Threshold"] == 80
    st = sh.run("stat .").output
    assert st["identifier"] == "team/a,b=c"


def test_alarm_deep_jump_without_listing():
    sh, f, _ = make_shell(cw_world(), start="/")
    sh.startup()
    n = len(f.calls)
    res = sh.run("cd /us-east-1/cloudwatch/alarms/sample-cpu-high-1")
    assert res.ok, res.error
    assert [c[2] for c in f.calls[n:]] == ["DescribeType", "GetResource"]


def test_alarms_lookahead_count():
    sh, f, _ = make_shell(cw_world(), start="/us-east-1", lookahead=5)
    sh.startup()
    assert sh.run("cd cloudwatch").ok
    assert status(sh, "alarms") == "3 entries"
    assert status(sh, "metrics") == "not scanned"  # a whole-region ListMetrics page is not look-ahead work


# --- metric names ----------------------------------------------------------------
@pytest.mark.parametrize("dims", [
    [], [{"Name": "QueueName", "Value": "q1"}],
    [{"Name": "Api", "Value": "x"}, {"Name": "Stage", "Value": "a,b=c/d%2C\\e%"}],
    [{"Name": "K=1", "Value": ""}],
])
def test_dimension_filenames_roundtrip(dims):
    name = dims_filename(dims)
    assert paths.unescape(paths.escape(name)) == name
    assert parse_dims_filename(name) == sorted(dims, key=lambda d: d["Name"])


def test_bad_metric_filename():
    from cloudfs.model import NotFound

    with pytest.raises(NotFound):
        parse_dims_filename("QueueName")
    with pytest.raises(NotFound):
        parse_dims_filename("novalue.json")


# --- metrics tree --------------------------------------------------------------------
def test_metrics_tree_navigation_and_coverage_note():
    sh, f, _ = make_shell(cw_world(), start="/us-east-1/cloudwatch")
    sh.startup()
    assert sh.run("cd metrics").ok
    assert names(sh) == ["AWS", "custom"]
    assert METRICS_NOTE in cached_view(sh)["notes"]
    assert sh.run("cd AWS").ok
    assert names(sh) == ["EBS", "SQS"]
    assert sh.run("cd SQS").ok
    assert sh.cwd == "/us-east-1/cloudwatch/metrics/AWS/SQS"
    assert names(sh) == ["NumberOfMessagesSent", "ApproximateAgeOfOldestMessage"]
    assert f.calls[-1][3] == {"Namespace": "AWS/SQS"}
    assert sh.run("cd NumberOfMessagesSent").ok
    assert names(sh) == ["QueueName=q1.json", "QueueName=q2.json"]
    n = len(f.calls)
    doc = sh.run("cat QueueName=q2.json --since 30m --period 300 --stat sum").output
    q = f.calls[n][3]["MetricDataQueries"][0]["MetricStat"]
    assert q["Metric"]["Dimensions"] == [{"Name": "QueueName", "Value": "q2"}]
    assert q["Stat"] == "Sum" and q["Period"] == 300
    assert doc["Unit"] == "Count" and doc["Datapoints"] == [] and "not zero" in doc["Note"]


def test_metric_file_deep_jump_needs_no_list_metrics():
    sh, f, _ = make_shell(cw_world(points=[(T, 1.5)]), start="/")
    sh.startup()
    fname = paths.escape(dims_filename([{"Name": "Stage", "Value": "a,b=c/d"}, {"Name": "Api", "Value": "x"}]))
    n = len(f.calls)
    res = sh.run(f"cat /us-east-1/cloudwatch/metrics/custom/app/Latency/{fname}")
    assert res.ok, res.error
    # Telling a namespace from a metric name takes the namespace listings (cached after).
    ops = [c[2] for c in f.calls[n:]]
    assert ops[-1] == "GetMetricData" and ops.count("ListMetrics") <= 2
    dims = f.calls[-1][3]["MetricDataQueries"][0]["MetricStat"]["Metric"]["Dimensions"]
    assert dims == [{"Name": "Api", "Value": "x"}, {"Name": "Stage", "Value": "a,b=c/d"}]
    doc = res.output
    assert doc["Unit"] is None and "UnitNote" in doc
    assert doc["Datapoints"] == [{"Timestamp": "2026-11-03T22:10:00Z", "Value": 1.5}]
    n = len(f.calls)
    res = sh.run("cat /us-east-1/cloudwatch/metrics/custom/app/Total/no-dimensions.json")
    assert res.ok and f.calls[-1][3]["MetricDataQueries"][0]["MetricStat"]["Metric"]["Dimensions"] == []
    assert [c[2] for c in f.calls[n:]] == ["GetMetricData"]
    # The display after the reads is still the start directory; nothing was cached.
    assert sh.cwd == "/" and cached_count(sh, "documents") == 0


def test_metrics_paging_dedupes_names():
    sh, f, _ = make_shell(cw_world(metric_page=2), start="/us-east-1/cloudwatch")
    sh.startup()
    assert sh.run("cd metrics").ok
    # page 1 = two AWS/SQS metrics: one namespace, more to come
    assert names(sh) == ["AWS"] and cached_view(sh)["more"]
    assert sh.run("ls --next").ok  # loads the pages left: AWS/SQS again, AWS/EBS (still one AWS/), custom
    assert names(sh) == ["AWS", "custom"]
    assert not cached_view(sh)["more"]
    assert sh.run("cd AWS").ok and names(sh) == ["EBS", "SQS"]


def test_an_alarm_links_what_it_watches_and_where_it_notifies():
    """An alarm links to its actions and the resource it monitors."""
    def setup(f):
        cw_world()(f)
        inner = f.handlers[("cloudcontrol", "GetResource")]

        def get(r, p):
            out = inner(r, p)
            props = json.loads(out["ResourceDescription"]["Properties"])
            if props.get("AlarmName") == "sample-cpu-high-1":
                props.update({"Dimensions": [{"Name": "QueueName", "Value": "orders"}],
                              "AlarmActions": [f"arn:aws:sns:us-east-1:{ACCOUNT}:ops-alerts",
                                               f"arn:aws:autoscaling:us-east-1:{ACCOUNT}:scalingPolicy:abc:autoScalingGroupName/web:policyName/up"],
                              "OKActions": [f"arn:aws:sns:us-east-1:{ACCOUNT}:ops-alerts"]})
                out["ResourceDescription"]["Properties"] = json.dumps(props)
            return out

        f.on("cloudcontrol", "GetResource", get)

    sh, f, _ = make_shell(setup, start="/us-east-1/cloudwatch/alarms/sample-cpu-high-1")
    sh.startup()
    assert sh.run("readlink watches").text == "/us-east-1/sqs/orders"
    res = sh.run("ls -l actions")
    assert res.ok, res.error
    w = len("on ALARM; Auto Scaling policy")  # the details column: as wide as its longest
    assert res.text.splitlines() == [
        "total 3",
        f"{'on ALARM; SNS topic'.ljust(w)}  ALARM:ops-alerts -> /us-east-1/sns/ops-alerts",
        f"on ALARM; Auto Scaling policy  ALARM:up -> arn:aws:autoscaling:us-east-1:{ACCOUNT}:scalingPolicy:abc:autoScalingGroupName/web:policyName/up",
        f"{'on OK; SNS topic'.ljust(w)}  OK:ops-alerts -> /us-east-1/sns/ops-alerts"]
    assert "watches" not in sh.run("ls ../sample-mem-high-1").text  # no dimension CloudFS knows a directory for
    assert sh.run("ls -l ../sample-mem-high-1").text.splitlines()[-1].endswith("empty  actions/")


def test_no_metrics_means_a_hidden_metrics_directory():
    sh, f, _ = make_shell(cw_world(metrics=[]), start="/us-east-1")
    sh.startup()
    assert sh.run("ls cloudwatch").text == "alarms/"
    assert sh.run("ls -a cloudwatch").text == "alarms/\nmetrics/"
    res = sh.run("cd cloudwatch/metrics")
    assert res.ok, res.error
    assert sh.cwd == "/us-east-1/cloudwatch/metrics" and sh.run("ls").text is None


def test_metrics_listing_carries_the_two_week_note():
    sh, f, _ = make_shell(cw_world(), start="/us-east-1")
    sh.startup()
    res = sh.run("cd cloudwatch/metrics")
    assert res.ok and METRICS_NOTE in cached_view(sh)["notes"]


def test_stat_on_metric_file_is_offline():
    sh, f, _ = make_shell(cw_world(), start="/us-east-1/cloudwatch/metrics")
    sh.startup()
    sh.run("ls custom/app")
    n = len(f.calls)
    out = sh.run("stat custom/app/Total/no-dimensions.json").output
    assert len(f.calls) == n
    assert out["Namespace"] == "custom/app" and out["Dimensions"] == [] and out["type"] == "file"


def test_missing_namespace_is_not_found():
    sh, f, _ = make_shell(cw_world(), start="/us-east-1/cloudwatch/metrics")
    sh.startup()
    res = sh.run("ls sample/orders")
    assert not res.ok and res.error.endswith("No such file or directory (no metrics in namespace sample in the last ~2 weeks)") \
        or "no metrics in namespace" in res.why
