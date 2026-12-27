# `cat`

Print a resource's configuration as JSON.

## Print a resource

```console
cloudfs:/us-east-1$ cat ec2/volumes/vol-0spare01
{
  "VolumeId": "vol-0spare01",
  "VolumeType": "gp2",
  "Size": 100,
  "AutoEnableIO": false,
  "AvailabilityZone": "us-east-1b",
  "Tags": []
}
```

This prints the resource's `metadata.json`.

## Print another file

Some resources have more files. A queue's `attributes.json` has its message counts:

```console
cloudfs:/us-east-1$ cat sqs/orders/attributes.json
{
  "QueueUrl": "https://sqs.us-east-1.amazonaws.com/123456789012/orders",
  "QueueArn": "arn:aws:sqs:us-east-1:123456789012:orders",
  "VisibilityTimeout": "30",
  "ApproximateNumberOfMessages": 4,
  "ApproximateNumberOfMessagesNotVisible": 1,
  "ApproximateNumberOfMessagesDelayed": 0,
  "RedrivePolicy": {
    "deadLetterTargetArn": "arn:aws:sqs:us-east-1:123456789012:orders-dlq",
    "maxReceiveCount": 3
  }
}
```

## Print an S3 object's metadata

`cat` never reads an object's contents:

```console
cloudfs:/us-east-1$ cat s3/example-documents/reports/daily.csv
{
  "URI": "s3://example-documents/reports/daily.csv",
  "Bucket": "example-documents",
  "Key": "reports/daily.csv",
  "Size": 2048,
  "LastModified": "2026-01-15T09:30:00Z",
  "ETag": "\"0123456789abcdef\"",
  "StorageClass": "STANDARD",
  "ContentType": "text/csv",
  "Metadata": {
    "source": "example"
  },
  "Body": "not shown: cloudfs reads metadata only"
}
```

See also: [`cat` options](../usage/commands.md#cat), [Metrics](metrics.md)
