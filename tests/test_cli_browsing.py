"""Exercise browsing commands against small, offline AWS response fixtures."""

import json


def outputs(result):
    assert result.returncode == 0, result.stdout + result.stderr
    rows = [json.loads(line) for line in result.stdout.splitlines()]
    assert all(row["ok"] for row in rows), rows
    return [row["output"] for row in rows[1:]]


def test_queue_attributes_follow_the_region(fixture_exec):
    regions = ("us-east-1", "us-west-2")
    commands = [f"cat /{region}/sqs/orders/attributes.json" for region in regions]
    queues = outputs(fixture_exec(*commands))
    assert [queue["QueueArn"] for queue in queues] == [
        f"arn:aws:sqs:{region}:123456789012:orders" for region in regions
    ]


def test_s3_object_headers_and_incomplete_uploads(fixture_exec):
    bucket = "/us-east-1/s3/example-documents"
    listing, headers, uploads = outputs(fixture_exec(
        f"ls {bucket}/reports", f"cat {bucket}/reports/daily.csv", f"ls {bucket}/.uploads/reports",
    ))
    assert [entry["name"] for entry in listing["entries"]] == ["daily.csv"]
    assert headers["ContentType"] == "text/csv"
    assert "next.csv" in [entry["name"] for entry in uploads["entries"]]
