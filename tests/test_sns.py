"""SNS: topics, attributes.json, subscriptions/ (offline, fake SNS)."""

from __future__ import annotations

import json

from fakes import ACCOUNT, client_error, make_shell

R = "us-east-1"


def tarn(name: str, region: str = R) -> str:
    return f"arn:aws:sns:{region}:{ACCOUNT}:{name}"


def qarn(name: str, region: str = R) -> str:
    return f"arn:aws:sqs:{region}:{ACCOUNT}:{name}"


QUEUE_POLICY = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "sns.amazonaws.com"},
                                                         "Action": "sns:Publish", "Resource": "*"}]}


def sns_world(n_topics: int = 0):
    """Two topics: alerts (an sqs subscription with a filter, raw delivery off;
    an https one; a pending email one) and quiet (no subscriptions)."""
    topics = {
        "alerts-topic-1": [
            {"SubscriptionArn": tarn("alerts-topic-1") + ":aaaa", "Protocol": "sqs", "Endpoint": qarn("oncall-q-1"),
             "attrs": {"RawMessageDelivery": "false", "FilterPolicy": json.dumps({"severity": ["low"]}),
                       "FilterPolicyScope": "MessageAttributes", "PendingConfirmation": "false"}},
            {"SubscriptionArn": tarn("alerts-topic-1") + ":bbbb", "Protocol": "https",
             "Endpoint": "https://hooks.example.com/sns?x=1", "attrs": {"RawMessageDelivery": "true"}},
            {"SubscriptionArn": "PendingConfirmation", "Protocol": "email", "Endpoint": "ops@example.com"},
        ],
        "quiet": [],
    }
    for i in range(n_topics):
        topics[f"extra-{i:03d}"] = []

    def setup(f):
        def list_topics(r, p):
            names = sorted(topics) if r == R else []
            start = int(p.get("NextToken") or 0)
            page = names[start:start + 100]
            out = {"Topics": [{"TopicArn": tarn(n, r)} for n in page]}
            if start + 100 < len(names):
                out["NextToken"] = str(start + 100)
            return out

        def get_topic(r, p):
            name = p["TopicArn"].rsplit(":", 1)[-1]
            if r != R or name not in topics:
                raise client_error("NotFound", "Topic does not exist", "GetTopicAttributes", 404)
            subs = topics[name]
            return {"Attributes": {
                "TopicArn": p["TopicArn"], "Owner": ACCOUNT, "Policy": json.dumps(QUEUE_POLICY),
                "EffectiveDeliveryPolicy": json.dumps({"http": {"defaultHealthyRetryPolicy": {"numRetries": 3}}}),
                "SubscriptionsConfirmed": str(sum(s["SubscriptionArn"] != "PendingConfirmation" for s in subs)),
                "SubscriptionsPending": str(sum(s["SubscriptionArn"] == "PendingConfirmation" for s in subs)),
                "SubscriptionsDeleted": "0", "DisplayName": ""}}

        def list_subs(r, p):
            name = p["TopicArn"].rsplit(":", 1)[-1]
            if name not in topics:
                raise client_error("NotFound", "Topic does not exist", "ListSubscriptionsByTopic", 404)
            return {"Subscriptions": [
                {"SubscriptionArn": s["SubscriptionArn"], "Owner": ACCOUNT, "Protocol": s["Protocol"],
                 "Endpoint": s["Endpoint"], "TopicArn": p["TopicArn"]} for s in topics[name]]}

        def get_sub(r, p):
            for subs in topics.values():
                for s in subs:
                    if s["SubscriptionArn"] == p["SubscriptionArn"]:
                        return {"Attributes": {"SubscriptionArn": s["SubscriptionArn"], "Protocol": s["Protocol"],
                                               "Endpoint": s["Endpoint"], **s.get("attrs", {})}}
            raise client_error("NotFound", "Subscription does not exist", "GetSubscriptionAttributes", 404)

        f.on("sns", "ListTopics", list_topics)
        f.on("sns", "GetTopicAttributes", get_topic)
        f.on("sns", "ListSubscriptionsByTopic", list_subs)
        f.on("sns", "GetSubscriptionAttributes", get_sub)

    return setup


def ops(f, start: int = 0) -> list[str]:
    return [c[2] for c in f.calls[start:]]


def test_topics_listed_by_name_with_arn():
    sh, f, _ = make_shell(sns_world(), start="/us-east-1")
    sh.startup()
    res = sh.run("ls sns")
    assert res.ok, res.error
    assert res.text == "alerts-topic-1/\nquiet/"
    e = {x["name"]: x for x in res.output["entries"]}["alerts-topic-1"]
    assert e["identifier"] == tarn("alerts-topic-1") and e["arn"] == tarn("alerts-topic-1")
    assert "sns/" in sh.run("ls /us-east-1").text


def test_topic_listing_pages():
    sh, f, _ = make_shell(sns_world(n_topics=150), start="/us-east-1")
    sh.startup()
    res = sh.run("ls sns")
    assert len(res.text.splitlines()) == 152 and "more entries" not in res.text


def test_topic_dir_and_attributes_cost_one_call():
    sh, f, _ = make_shell(sns_world(), start="/us-east-1")
    sh.startup()
    n = len(f.calls)
    res = sh.run("ls /us-east-1/sns/alerts-topic-1")
    assert res.text == "attributes.json\nsubscriptions/"
    assert ops(f, n) == ["GetTopicAttributes"]
    n = len(f.calls)
    doc = sh.run("cat /us-east-1/sns/alerts-topic-1/attributes.json").output
    assert ops(f, n) == []                                       # served from the topic's record
    assert doc["TopicArn"] == tarn("alerts-topic-1")
    attrs = doc["Attributes"]
    assert attrs["Policy"]["Statement"][0]["Principal"] == {"Service": "sns.amazonaws.com"}  # parsed
    assert attrs["EffectiveDeliveryPolicy"]["http"]["defaultHealthyRetryPolicy"]["numRetries"] == 3
    assert attrs["SubscriptionsConfirmed"] == 2 and attrs["SubscriptionsPending"] == 1


def test_deep_cat_of_attributes_is_one_call():
    sh, f, _ = make_shell(sns_world(), start="/")
    sh.startup()
    n = len(f.calls)
    assert sh.run("cat /us-east-1/sns/quiet/attributes.json").ok
    assert ops(f, n) == ["GetTopicAttributes"]


def test_subscriptions_named_from_protocol_and_endpoint_with_notes():
    sh, f, _ = make_shell(sns_world(), start="/us-east-1/sns/alerts-topic-1")
    sh.startup()
    res = sh.run("ls -l subscriptions")
    assert res.text.splitlines()[1:] == [
        "confirmed  filter     sqs-oncall-q-1.json",
        "confirmed  raw        https-hooks.example.com.json",
        "pending confirmation  email-ops@example.com.json",
    ]
    by = {x["name"]: x for x in res.output["entries"]}
    assert by["sqs-oncall-q-1.json"]["note"] == "confirmed  filter"
    assert by["https-hooks.example.com.json"]["note"] == "confirmed  raw"
    assert by["email-ops@example.com.json"]["note"] == "pending confirmation"


def test_cat_subscription_shows_filter_raw_delivery_and_queue_path():
    sh, f, _ = make_shell(sns_world(), start="/us-east-1/sns/alerts-topic-1/subscriptions")
    sh.startup()
    n = len(f.calls)
    doc = sh.run("cat sqs-oncall-q-1.json").output
    assert ops(f, n) == []                       # attributes were read with the listing
    assert doc["Protocol"] == "sqs" and doc["Endpoint"] == qarn("oncall-q-1")
    assert doc["Queue"] == "/us-east-1/sqs/oncall-q-1"
    a = doc["Attributes"]
    assert a["FilterPolicy"] == {"severity": ["low"]} and a["FilterPolicyScope"] == "MessageAttributes"
    assert a["RawMessageDelivery"] is False
    assert "Endpoint" not in a and "SubscriptionArn" not in a     # said once, at the top
    assert sh.run("cd /us-east-1/sqs").ok        # the path is one the user can jump to


def test_pending_subscription_says_so_without_erroring():
    sh, f, _ = make_shell(sns_world(), start="/us-east-1/sns/alerts-topic-1/subscriptions")
    sh.startup()
    n = len(f.calls)
    res = sh.run("cat email-ops@example.com.json")
    assert res.ok, res.error
    assert res.output["Status"] == "pending confirmation" and "Attributes" not in res.output
    assert "GetSubscriptionAttributes" not in ops(f, n)


def test_a_deleted_subscription_reads_deleted_in_ls_and_cat():
    """SNS lists a subscription being deleted with SubscriptionArn "Deleted":
    `ls -l` and `cat` must agree that it is deleted (not confirmed, not pending)."""
    def setup(f):
        sns_world()(f)
        f.on("sns", "ListSubscriptionsByTopic", lambda r, p: {"Subscriptions": [
            {"SubscriptionArn": "Deleted", "Protocol": "sqs", "Endpoint": qarn("old-q"), "TopicArn": p["TopicArn"],
             "Owner": ACCOUNT}]})

    sh, f, _ = make_shell(setup, start="/us-east-1/sns/quiet")
    sh.startup()
    res = sh.run("ls -l subscriptions")
    assert res.text.splitlines()[1:] == ["deleted  sqs-old-q.json"]
    res = sh.run("cat subscriptions/sqs-old-q.json")
    assert res.ok, res.error
    assert res.output["Status"] == "deleted" and "deleted" in res.output["Note"] and "Attributes" not in res.output
    assert "GetSubscriptionAttributes" not in ops(f, 0)


def test_deep_cat_of_a_subscription():
    sh, f, _ = make_shell(sns_world(), start="/")
    sh.startup()
    n = len(f.calls)
    res = sh.run("cat /us-east-1/sns/alerts-topic-1/subscriptions/https-hooks.example.com.json")
    assert res.ok, res.error
    assert res.output["Attributes"]["RawMessageDelivery"] is True
    assert ops(f, n) == ["ListSubscriptionsByTopic", "GetSubscriptionAttributes"]


def test_duplicate_endpoint_names_are_disambiguated():
    def setup(f):
        sns_world()(f)
        f.on("sns", "ListSubscriptionsByTopic", lambda r, p: {"Subscriptions": [
            {"SubscriptionArn": "PendingConfirmation", "Protocol": "email", "Endpoint": "ops@example.com",
             "TopicArn": p["TopicArn"]},
            {"SubscriptionArn": "PendingConfirmation", "Protocol": "email", "Endpoint": "ops@example.com",
             "TopicArn": p["TopicArn"]}]})

    sh, f, _ = make_shell(setup, start="/us-east-1/sns/quiet")
    sh.startup()
    assert sh.run("ls subscriptions").text == "email-ops@example.com.json\nemail-ops@example.com-2.json"


def test_empty_subscriptions_and_missing_topic():
    sh, f, _ = make_shell(sns_world(), start="/us-east-1")
    sh.startup()
    res = sh.run("ls -l sns/quiet/subscriptions")
    assert res.ok and res.output["count"] == 0 and res.output["complete"]
    assert res.text == "total 0"  # an empty directory inside a resource stays, like on disk
    for line in ("cd sns/nope", "cat sns/nope/attributes.json", "ls sns/nope/subscriptions"):
        res = sh.run(line)
        assert not res.ok and "nope" in res.error, (line, res.error)
        assert "Handler" not in res.error


def test_revisit_is_free():
    sh, f, _ = make_shell(sns_world(), start="/us-east-1")
    sh.startup()
    for line in ("ls sns", "ls sns/alerts-topic-1", "ls -l sns/alerts-topic-1/subscriptions",
                 "cat sns/alerts-topic-1/attributes.json"):
        assert sh.run(line).ok
    n = len(f.calls)
    for line in ("ls sns", "ls sns/alerts-topic-1", "ls -l sns/alerts-topic-1/subscriptions",
                 "cat sns/alerts-topic-1/attributes.json", "cat sns/alerts-topic-1/subscriptions/sqs-oncall-q-1.json"):
        assert sh.run(line).ok
    assert ops(f, n) == []


def test_lookahead_counts_subscriptions():
    sh, f, _ = make_shell(sns_world(), start="/us-east-1", lookahead=5)
    sh.startup()
    sh.run("cd sns/alerts-topic-1")
    text = sh.run("ls -l").text
    assert any(ln.startswith("3 items") and ln.endswith("subscriptions/") for ln in text.splitlines()), text


def test_denied_listing_is_not_empty():
    def setup(f):
        sns_world()(f)
        f.on("sns", "ListTopics", lambda r, p: (_ for _ in ()).throw(
            client_error("AuthorizationError", "not authorized", "ListTopics", 403)))

    sh, f, _ = make_shell(setup, start="/us-east-1")
    sh.startup()
    res = sh.run("ls sns")
    assert not res.ok and "denied" in res.error
