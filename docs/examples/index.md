# Read mode

Short examples for each command that reads AWS, grouped by what you want to do. To change
resources, see [Write mode](../write-mode/index.md). For AI agents and scripts, see
[Agent Native](../agent-native/index.md). Each page starts
with the simplest use of the command and adds one option at a time.

The examples use a made-up account, starting in its home region:

```console
$ cfs shell --region us-east-1
cloudfs: account 123456789012 (default), home /us-east-1. Read-only. Type help for commands.
cloudfs:/us-east-1$ ls
ec2/  s3/  sqs/  sns/  cloudwatch/  lambda/  logs/
```

## Browse

- [`ls`](ls.md): list regions, services and resources
- [`cd` and `pwd`](cd.md): move around
- [`tree`](tree.md): see several levels at once

## Inspect

- [`cat`](cat.md): print a resource's configuration
- [Metrics](metrics.md): print a CloudWatch metric
- [`stat`](stat.md): get a resource's type, identifier and ARN

## Search

- [`find`](find.md): search by name
- [`grep`](grep.md): search inside configurations
- [Patterns](patterns.md): match many paths with `*`

## Trace

- [Links](links.md): go from a resource to the ones it uses
- [`rel`](rel.md): list what a resource refers to, and what refers to it
- [`history`](history.md): see who changed what

For every option, see [Commands](../usage/commands.md).
