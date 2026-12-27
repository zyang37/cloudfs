# `stat`

Get a resource's type, identifier and ARN.

## Look up a resource

```console
cloudfs:/us-east-1$ stat sqs/orders
path: /us-east-1/sqs/orders
type: directory
resource_type: AWS::SQS::Queue
region: us-east-1
identifier: https://sqs.us-east-1.amazonaws.com/123456789012/orders
arn: arn:aws:sqs:us-east-1:123456789012:orders
entries: 4
```

## Look up a resource type

```console
cloudfs:/us-east-1$ stat ec2/instances
path: /us-east-1/ec2/instances
type: directory
resource_type: AWS::EC2::Instance
region: us-east-1
entries: 1
```

See also: [`stat` options](../usage/commands.md#stat)
