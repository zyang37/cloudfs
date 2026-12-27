# Patterns

Match many paths at once with `*`, `?` and `[...]`. Quote the pattern.

## Match names

```console
cloudfs:/us-east-1$ ls -d 'sqs/*-dlq'
sqs/orders-dlq/
```

## List a service in every region

```console
cloudfs:/us-east-1$ ls -l '/*/sqs'
/us-east-1/sqs:
total 2
orders/
orders-dlq/

/us-west-2/sqs:
total 1
orders/
```

## Print several resources

```console
cloudfs:/us-east-1$ cat 'ec2/volumes/*'
==> ec2/volumes/vol-0a1b2c3d <==
{
  "VolumeId": "vol-0a1b2c3d",
  "VolumeType": "gp3",
  "Size": 8,
  "AutoEnableIO": false,
  "AvailabilityZone": "us-east-1a",
  "Tags": []
}

==> ec2/volumes/vol-0spare01 <==
{
  "VolumeId": "vol-0spare01",
  "VolumeType": "gp2",
  "Size": 100,
  "AutoEnableIO": false,
  "AvailabilityZone": "us-east-1b",
  "Tags": []
}
```

See also: [`find`](find.md), [Large directories](../usage/loading.md#large-directories)
