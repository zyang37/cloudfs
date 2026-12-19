# S3 event notifications

For a general-purpose bucket, `ls -l s3/<bucket>/.notifications` lists the
notifications the bucket sends directly to Lambda functions. Each one is a
directory named by its escaped notification ID, and it contains
`relationship.json` and a `target` link. `relationship.json` has the event
types, the prefix and suffix filters, the exact Lambda ARN and the time the
configuration was fetched. CloudFS reads only the configuration, so the file
marks delivery as unverified and downstream changes as unknown.

```text
ls -l s3/releases/.notifications
cat s3/releases/.notifications/deploy/relationship.json
readlink s3/releases/.notifications/deploy/target
```

If a target is a function in the current account with no alias or version, its
`target` links to the function's path. If the target has an alias or a version,
or is in another account, `target` is the exact ARN and CloudFS does not follow
it. The listing also reports how many SNS and SQS notifications the bucket has
and whether EventBridge is enabled, but it does not follow them. An empty
listing means only that CloudFS found no direct Lambda notification. The bucket
may still send events elsewhere. If CloudFS is not allowed to read the
configuration, the listing fails with an error. Directory and table buckets do
not have this directory.

CloudFS reads notifications only when you list `.notifications`. Bucket listings
and recursive commands do not request them. Listing the directory sends one
`GetBucketNotificationConfiguration` request, then uses the normal listing
TTL. Use `ls --refresh s3/<bucket>/.notifications` to read it again. CloudFS
does not read Lambda code or object contents, and it adds no links to the
resources a function might change.
