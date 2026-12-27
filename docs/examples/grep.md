# `grep`

Search inside resource configurations.

## Search a resource type

```console
cloudfs:/us-east-1$ grep -r VolumeType ec2/volumes
ec2/volumes/vol-0a1b2c3d/metadata.json:  "VolumeType": "gp3",
ec2/volumes/vol-0spare01/metadata.json:  "VolumeType": "gp2",
```

## Find resources with a setting

Which volumes still use `gp2`?

```console
cloudfs:/us-east-1$ grep -r '"VolumeType": "gp2"' ec2/volumes
ec2/volumes/vol-0spare01/metadata.json:  "VolumeType": "gp2",
```

Which security group rules allow any address?

```console
cloudfs:/us-east-1$ grep -r --include rules.json 0.0.0.0/0 ec2/security-groups
ec2/security-groups/sg-0a1b2c3d/rules.json:      "CidrIp": "0.0.0.0/0",
```

## List only the matching files

```console
cloudfs:/us-east-1$ grep -rl us-east-1a ec2/volumes
ec2/volumes/vol-0a1b2c3d/metadata.json
```

## Show the lines after a match

```console
cloudfs:/us-east-1$ grep -A 3 RedrivePolicy sqs/orders/metadata.json
  "RedrivePolicy": {
    "deadLetterTargetArn": "arn:aws:sqs:us-east-1:123456789012:orders-dlq",
    "maxReceiveCount": 3
  }
```

See also: [`grep` options](../usage/commands.md#grep)
