# S3 event notifications

For a general-purpose bucket, `ls -l s3/<bucket>/.notifications` lists
its direct Lambda notification configurations. Each directory is named by
its escaped notification ID and contains `relationship.json` and a `target`
link. The JSON preserves event types, prefix/suffix filters and the exact
Lambda ARN, records the configuration fetch time, and states that downstream
changes are unknown. It shows how notifications are
configured, not whether they were delivered.

```text
ls -l s3/releases/.notifications
cat s3/releases/.notifications/deploy/relationship.json
readlink s3/releases/.notifications/deploy/target
```

Unqualified Lambda targets in the current account link to their function
paths. Qualified targets (aliases or versions) and other-account targets remain
exact ARN links, which CloudFS does not traverse. The listing reports SNS/SQS
notification counts and whether EventBridge is enabled, but does not follow
those routes. An empty listing means no direct Lambda notification was found,
not that the bucket cannot trigger other activity. Permission failures remain
errors. Directory and table buckets do not expose this directory.

CloudFS reads notifications only when you list `.notifications`. Bucket listings
and recursive commands do not request them. Listing the directory sends one
`GetBucketNotificationConfiguration` request, then uses the normal listing
TTL. Use `ls --refresh s3/<bucket>/.notifications` to read it again. No Lambda
code or object contents are read, and no downstream modification links are inferred.
