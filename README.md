<p align="center">
  <img src="docs/assets/logo.svg" width="92" height="77" alt="">
</p>

<h1 align="center">CloudFS</h1>

<p align="center">
  <b>Cloud as Filesystem</b><br>
  <a href="https://arxiv.org/abs/2612.23711">Paper</a> ·
  <a href="docs/index.md">Documentation</a> ·
  <a href="docs/getting-started/quickstart.md">Quick start</a>
</p>

Browse an AWS account with familiar filesystem commands. Use `cd` to enter
a region, `ls` to list resources, and `cat` to read a resource's configuration,
an S3 object's metadata, or a CloudWatch metric.

Sessions are read-only by default. S3 object contents and SQS message bodies
stay in AWS. To change a resource, start a session with `--write`, review the
local plan, and run `push` to apply it. See [Write mode](docs/write-mode/index.md).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/demo-browse-dark.gif">
  <img src="docs/assets/demo-browse-light.gif" width="824" alt="Browsing through your cloud infrastructure. Listing EC2 instances, SQS queues, S3 buckets and Lambda functions takes a different AWS CLI command for each: ec2 describe-instances, sqs list-queues, s3 ls and lambda list-functions. CloudFS lists the services in a region with ls, then uses ls, ll and cd for all of them.">
</picture>

## Quick start

CloudFS requires Python 3.12 or later on a Unix-like system such as macOS or Linux.
From the repository root, use `uv` to install CloudFS.
For a live account, configure AWS credentials with read access to the resources
you want to browse. CloudFS uses your AWS configuration by default.

```sh
uv sync
uv run cloudfs shell --region us-east-1
```

To choose a named AWS profile, add `--profile NAME`. For scripts, run
`uv run cloudfs exec --region us-east-1 "cd ec2/volumes" "ls -l"`.
To keep a session open across processes, see [Socket sessions](docs/usage/socket-sessions.md).

Example session, in an account with an SQS queue named `orders`:

```console
cloudfs: account 123456789012, home /us-east-1. Read-only. Type help for commands.
cloudfs:/us-east-1$ cd sqs/orders
cloudfs:/us-east-1/sqs/orders$ ls
metadata.json
attributes.json
dead-letter-queue -> /us-east-1/sqs/orders-dlq
metrics/
cloudfs:/us-east-1/sqs/orders$ grep -r '"VolumeType"' /us-east-1/ec2/volumes
/us-east-1/ec2/volumes/vol-0a1/metadata.json:  "VolumeType": "gp3",
cloudfs:/us-east-1/sqs/orders$ cat /us-east-1/sqs/nope
cat: /us-east-1/sqs/nope: No such file or directory
```

Add `--json` to any command for JSON, or `--debug` to see its AWS calls. To
browse a local [AWS Emulator](https://github.com/aws/aws-emulator) instead of
AWS, replace `--profile` with `--aws-emu`.

## Documentation

The documentation is in [`docs/`](docs/index.md). To view it as a site, run
`uv run --group docs mkdocs serve`.

- **Getting started:** [installation](docs/getting-started/installation.md), [quick start](docs/getting-started/quickstart.md), [the AWS Emulator](docs/getting-started/aws-emulator.md)
- **User guide:** [commands](docs/usage/commands.md), [directory layout](docs/usage/filesystem.md), [reading `ls`](docs/usage/reading-ls.md), [caching and prefetch](docs/usage/loading.md), [scripting](docs/usage/scripting.md), [socket sessions](docs/usage/socket-sessions.md), [S3 event notifications](docs/usage/s3-notifications.md), [options](docs/usage/options.md)
- **Write mode:** [planning and pushing changes](docs/write-mode/index.md), [undo](docs/write-mode/undo.md)
- **Developer guide:** [development](docs/developer-guide/development.md), [architecture](docs/developer-guide/architecture.md)

## Paper

For the design and evaluation of CloudFS, read the paper,
[*CloudFS: An Agent-Native Interface for Cloud Infrastructure Management*](https://arxiv.org/abs/2612.23711).
If you use CloudFS in your research, please cite:

```bibtex
@misc{yang2026cloudfsagentnativeinterfacecloud,
      title={CloudFS: An Agent-Native Interface for Cloud Infrastructure Management},
      author={Zhenning Yang and Minghao Li and Kaden Gruizenga and Yiming Qiu and Hui Guan and Ang Chen},
      year={2026},
      eprint={2612.23711},
      archivePrefix={arXiv},
      primaryClass={cs.DC},
      url={https://arxiv.org/abs/2612.23711},
}
```

## Development

Run the offline tests with `uv run pytest -q`. See the [development guide](docs/developer-guide/development.md) for test commands and the [architecture guide](docs/developer-guide/architecture.md) for how reads and writes work.
