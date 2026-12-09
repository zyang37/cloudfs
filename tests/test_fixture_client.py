"""Offline AWS response playback."""

from __future__ import annotations

import datetime

import pytest
from botocore.exceptions import ClientError, ParamValidationError

from support.fixture_client import FixtureClientFactory, MissingResponse

T = datetime.datetime(2026, 11, 3, 22, 10, tzinfo=datetime.timezone.utc)


ENTRIES = [
    {"service": "s3", "region": "us-east-1", "operation": "ListObjectsV2",
     "params": {"Bucket": "b", "Delimiter": "/"},
     "response": {"KeyCount": 1, "Contents": [{"Key": "k", "LastModified": {"__datetime__": T.isoformat()}}]}},
    {"service": "s3", "region": "us-east-1", "operation": "HeadObject",
     "params": {"Bucket": "b", "Key": "missing"}, "error": {"Code": "404", "Message": "Not Found"},
     "http_status": 404},
    {"service": "cloudcontrol", "region": "us-east-1", "operation": "GetResource",
     "params": {"TypeName": "AWS::SQS::Queue", "Identifier": "x"},
     "error": {"Code": "ResourceNotFoundException", "Message": "gone"}, "http_status": 404},
    {"service": "sqs", "region": "us-west-2", "operation": "ListQueues", "params": {},
     "response": {"QueueUrls": ["u1"], "NextToken": "t1"}},
    {"service": "sqs", "region": "us-west-2", "operation": "ListQueues", "params": {"NextToken": "t1"},
     "response": {"QueueUrls": ["u2"]}},
]


def test_replay_response_and_datetimes():
    f = FixtureClientFactory(ENTRIES)
    s3 = f.client("s3", "us-east-1")
    assert s3.meta.region_name == "us-east-1"
    r = s3.list_objects_v2(Bucket="b", Delimiter="/")
    assert r["Contents"][0]["LastModified"] == T
    assert r["ResponseMetadata"]["HTTPStatusCode"] == 200
    assert s3.list_objects_v2(Delimiter="/", Bucket="b")["KeyCount"] == 1


def test_replay_errors_are_modeled_exceptions():
    f = FixtureClientFactory(ENTRIES)
    cc = f.client("cloudcontrol", "us-east-1")
    with pytest.raises(cc.exceptions.ResourceNotFoundException) as ei:
        cc.get_resource(TypeName="AWS::SQS::Queue", Identifier="x")
    assert ei.value.response["Error"]["Code"] == "ResourceNotFoundException"
    s3 = f.client("s3", "us-east-1")
    with pytest.raises(ClientError) as ei:
        s3.head_object(Bucket="b", Key="missing")
    assert ei.value.response["ResponseMetadata"]["HTTPStatusCode"] == 404


def test_unmatched_region_names_the_requested_call():
    s3 = FixtureClientFactory(ENTRIES).client("s3", "us-west-2")
    with pytest.raises(MissingResponse, match=r"s3.ListObjectsV2 in us-west-2"):
        s3.list_objects_v2(Bucket="b", Delimiter="/")


def test_replay_validates_params_like_a_real_client():
    f = FixtureClientFactory(ENTRIES)
    with pytest.raises(ParamValidationError):
        f.client("s3").list_objects_v2(Bucket="b", NoSuchParam=1)


def test_on_call_runs_first_and_can_block():
    seen = []

    def guard(service, region, operation, params):
        seen.append((service, region, operation, params))
        if operation == "HeadObject":
            raise PermissionError("blocked")

    f = FixtureClientFactory(ENTRIES)
    s3 = f.client("s3", "us-east-1", on_call=guard)
    s3.list_objects_v2(Bucket="b", Delimiter="/")
    with pytest.raises(PermissionError):
        s3.head_object(Bucket="b", Key="missing")
    assert [x[2] for x in seen] == ["ListObjectsV2", "HeadObject"]


def test_paginator():
    f = FixtureClientFactory(ENTRIES)
    sqs = f.client("sqs", "us-west-2")
    assert sqs.can_paginate("list_queues")
    urls = [u for page in sqs.get_paginator("list_queues").paginate() for u in page.get("QueueUrls", [])]
    assert urls == ["u1", "u2"]


def test_unknown_method():
    f = FixtureClientFactory(ENTRIES)
    with pytest.raises(AttributeError):
        f.client("s3").not_a_method()
