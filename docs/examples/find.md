# `find`

Search for resources by name.

## Search a service

```console
cloudfs:/us-east-1$ find sqs -name 'orders*' -type d
sqs/orders
sqs/orders-dlq
```

`-type d` matches directories, `f` files and `l` links.

## Search by Name tag

`-name` also matches a resource's Name tag:

```console
cloudfs:/us-east-1$ find ec2/instances -name web-1
ec2/instances/i-0a1b2c3d
```

## Find S3 objects

```console
cloudfs:/us-east-1$ find s3 -name '*.csv'
s3/example-documents/reports/daily.csv
s3/example-documents/reports/2026/january.csv
```

## Search several services

`-maxdepth` limits how far down `find` looks:

```console
cloudfs:/us-east-1$ find lambda sqs -maxdepth 2 -name '*orders*'
lambda/functions/process-orders
sqs/orders
sqs/orders-dlq
```

## Search every region

```console
cloudfs:/us-east-1$ find '/*/sqs' -name orders
/us-east-1/sqs/orders
/us-west-2/sqs/orders
```

See also: [`find` options](../usage/commands.md#find)
