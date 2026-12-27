# `ls`

List regions, services and resources.

## List a directory

```console
cloudfs:/us-east-1$ ls sqs
orders/  orders-dlq/
```

A resource is a directory too:

```console
cloudfs:/us-east-1$ ls sqs/orders
metadata.json    dead-letter-queue -> /us-east-1/sqs/orders-dlq
attributes.json  metrics/
```

## Show details

`-l` adds a line of details for each entry:

```console
cloudfs:/us-east-1$ ls -l ec2/volumes
total 2
8 GiB gp3; in-use; us-east-1a       vol-0a1b2c3d/
100 GiB gp2; available; us-east-1b  vol-0spare01/
```

`ll` is short for `ls -l`.

## Show hidden entries

```console
cloudfs:/us-east-1$ ls -a s3/example-documents
.metadata.json  .versions/  .notifications/  reports/
.policy.json    .uploads/   readme.txt
```

## List everything below a directory

```console
cloudfs:/us-east-1$ ls -R s3/example-documents
/us-east-1/s3/example-documents:
readme.txt  reports/

/us-east-1/s3/example-documents/reports:
2026/  daily.csv

/us-east-1/s3/example-documents/reports/2026:
january.csv
```

## List again from AWS

CloudFS reuses a recent listing. `--refresh` reads it again:

```console
cloudfs:/us-east-1$ ls --refresh sqs
orders/  orders-dlq/
```

See also: [`ls` options](../usage/commands.md#ls), [Reading `ls`](../usage/reading-ls.md)
