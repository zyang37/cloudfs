# `history`

See who changed what, from CloudTrail. `history` covers the last 24 hours unless you
add `--since`.

## Show recent changes

```console
cloudfs:/us-east-1$ history
DATE-TIME (EST)      ACTION              USER    INTERFACE  RESOURCE
2026-12-27 03:56:19  DeleteVolume        alice   aws-cli    vol-0old00001
2026-12-27 03:21:19  SetQueueAttributes  deploy  terraform  orders
2026-12-27 00:58:19  RunInstances        bob     console    i-0a1b2c3d +1
2026-12-26 23:08:19  CreateVolume        alice   boto3      vol-0spare01

Last 24h; us-east-1/
Source: AWS CloudTrail
```

## Look at one resource type

```console
cloudfs:/us-east-1$ history ec2/volumes --since 7d
DATE-TIME (EST)      ACTION        USER   INTERFACE  RESOURCE
2026-12-27 03:56:19  DeleteVolume  alice  aws-cli    vol-0old00001
2026-12-27 00:58:19  RunInstances  bob    console    vol-0a1b2c3d +1
2026-12-26 23:08:19  CreateVolume  alice  boto3      vol-0spare01

Last 7d; us-east-1/ec2/volumes/
Source: AWS CloudTrail
```

## Find deletions

```console
cloudfs:/us-east-1$ history --action 'Delete*'
DATE-TIME (EST)      ACTION        USER   INTERFACE  RESOURCE
2026-12-27 03:56:19  DeleteVolume  alice  aws-cli    vol-0old00001

Last 24h; us-east-1/
Source: AWS CloudTrail
```

## See everything one person touched

`-l` lists every resource in each action:

```console
cloudfs:/us-east-1$ history -l --user bob
DATE-TIME (EST)      ACTION        USER  INTERFACE  RESOURCE
2026-12-27 00:58:19  RunInstances  bob   console    i-0a1b2c3d +1
    i-0a1b2c3d (Instance), vol-0a1b2c3d (Volume)

Last 24h; us-east-1/
Source: AWS CloudTrail
```

See also: [`history` options](../usage/commands.md#history)
