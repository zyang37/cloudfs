# Links

Go from a resource to the ones it uses. CloudFS shows each relationship as a link.

## See a resource's links

```console
cloudfs:/us-east-1$ ls -l ec2/instances/i-0a1b2c3d
total 6
        metadata.json
1 item  volumes/
1 item  security-groups/
empty   network-interfaces/
        subnet -> /us-east-1/ec2/subnets/subnet-0a1b2c3d
        vpc -> /us-east-1/ec2/vpcs/vpc-0a1b2c3d
```

## Follow a link

```console
cloudfs:/us-east-1$ cd sqs/orders/dead-letter-queue
cloudfs:/us-east-1/sqs/orders-dlq$ pwd
/us-east-1/sqs/orders-dlq
```

## Read through a link

```console
cloudfs:/us-east-1$ cat sqs/orders/dead-letter-queue
{
  "VisibilityTimeout": 30,
  "Arn": "arn:aws:sqs:us-east-1:123456789012:orders-dlq",
  "QueueName": "orders-dlq",
  "QueueUrl": "https://sqs.us-east-1.amazonaws.com/123456789012/orders-dlq"
}
```

## Print where a link points

```console
cloudfs:/us-east-1$ readlink lambda/functions/process-orders/role
/global/iam/roles/process-orders-role
```

See also: [`rel`](rel.md), [`used-by/`](../usage/filesystem.md#used-by)
