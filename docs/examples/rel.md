# `rel`

List what a resource refers to, and what refers to it.

## Show a resource's relationships

```console
cloudfs:/us-east-1$ rel sqs/orders
FROM                    REFERENCE TO                SOURCE
/us-east-1/sqs/orders   /us-east-1/sqs/orders-dlq   /us-east-1/sqs/orders/metadata.json
(known relationships only)
```

`SOURCE` is the file or link that holds the reference.

## Find what refers to a resource

`rel` searches only what CloudFS has already read. Read the resources that might
refer to it first:

```console
cloudfs:/us-east-1$ grep -rl orders-dlq sqs
sqs/orders/metadata.json
sqs/orders/attributes.json
sqs/orders-dlq/metadata.json
sqs/orders-dlq/attributes.json
cloudfs:/us-east-1$ rel sqs/orders-dlq
FROM                    REFERENCE TO                SOURCE
/us-east-1/sqs/orders   /us-east-1/sqs/orders-dlq   /us-east-1/sqs/orders/metadata.json
(known relationships only)
```

See also: [`rel` options](../usage/commands.md#rel), [Links](links.md)
