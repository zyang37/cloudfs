<h1 align="center">
  <img src="https://raw.githubusercontent.com/zyang37/cloudfs/main/docs/assets/logo.svg" width="48" height="40" alt="" align="top"> CloudFS
</h1>

<p align="center">
  <a href="https://arxiv.org/abs/2612.23711"><img src="https://img.shields.io/badge/arXiv-2612.23711-b31b1b?logo=arxiv&logoColor=white" alt="Paper on arXiv: 2612.23711"></a>
  <a href="https://github.com/zyang37/cloudfs"><img src="https://img.shields.io/github/stars/zyang37/cloudfs?style=flat&color=c8430f&logo=github&logoColor=white&label=stars" alt="GitHub stars"></a>
  <a href="https://pypi.org/project/cloudfs-cli/"><img src="https://img.shields.io/pypi/v/cloudfs-cli?color=c8430f&logo=pypi&logoColor=white" alt="PyPI version"></a>
  <a href="https://pypi.org/project/cloudfs-cli/"><img src="https://img.shields.io/python/required-version-toml?tomlFilePath=https%3A%2F%2Fraw.githubusercontent.com%2Fzyang37%2Fcloudfs%2Fmain%2Fpyproject.toml&color=c8430f&logo=python&logoColor=white&label=python" alt="Supported Python versions"></a>
  <a href="https://github.com/zyang37/cloudfs/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-MIT-c8430f" alt="License: MIT"></a>
  <a href="https://github.com/zyang37/cloudfs/actions/workflows/ci.yml"><img src="https://github.com/zyang37/cloudfs/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI status"></a>
  <a href="https://zyang37.github.io/cloudfs/"><img src="https://img.shields.io/badge/docs-latest-c8430f?logo=materialformkdocs&logoColor=white" alt="Documentation"></a>
  <a href="https://zyang37.github.io/cloudfs/getting-started/quickstart/"><img src="https://img.shields.io/badge/quick_start-uv-c8430f?logo=uv&logoColor=white" alt="Quick start"></a>
</p>

Manage your cloud infrastructure as simply as your files.

CloudFS turns an AWS account into a directory tree. `ls` lists resources, and
`cat` prints a resource's configuration, an S3 object's metadata, or a
CloudWatch metric.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/zyang37/cloudfs/main/docs/assets/demo-browse-dark.gif">
    <img src="https://raw.githubusercontent.com/zyang37/cloudfs/main/docs/assets/demo-browse-light.gif" width="640" alt="Listing EC2 instances, SQS queues, S3 buckets and Lambda functions takes a different AWS CLI command for each: ec2 describe-instances, sqs list-queues, s3 ls and lambda list-functions. CloudFS lists the services in a region with ls, then uses ls, ll and cd for all of them. Listing an EC2 instance shows its subnet and VPC as links.">
  </picture>
</p>

## Quick start

CloudFS requires Python 3.11 or later on a Unix-like system such as macOS or Linux.
Install the `cloudfs-cli` package with [`uv`](https://docs.astral.sh/uv/) (or
`pipx install cloudfs-cli`); the command is `cfs`.
For a live account, configure AWS credentials with read access to the resources
you want to browse. CloudFS uses your AWS configuration by default.

Enable AWS Resource Explorer
```sh
uv run python scripts/enable_resource_explorer.py --profile NAME --apply
```

```sh
uv tool install cloudfs-cli
cfs shell --region us-east-1
```

To choose a named AWS profile, add `--profile NAME`. For scripts, run
`cfs exec --region us-east-1 "cd ec2/volumes" "ls -l"`.
To keep a session open across processes, see [Socket sessions](https://zyang37.github.io/cloudfs/usage/socket-sessions/).

## Run from source

Clone the repository and run CloudFS from the checkout with `uv`. On the first
run, `uv` sets up the project environment and installs its dependencies.

```sh
git clone https://github.com/zyang37/cloudfs.git
cd cloudfs
uv run cfs shell --region us-east-1
```

## Examples

List resources like directories. `ll` adds a line of details for each, and links
such as `dead-letter-queue` lead to related resources:

```text
cloudfs:/us-east-1$ ls sqs/orders
metadata.json    dead-letter-queue -> /us-east-1/sqs/orders-dlq
attributes.json  metrics/

cloudfs:/us-east-1$ ll ec2/instances
total 1
running; t3.small; web-1  i-0a1b2c3d/
```

Search resource configurations with `grep`:

```text
cloudfs:/us-east-1$ grep -r '"VolumeType"' ec2/volumes
ec2/volumes/vol-0a1b2c3d/metadata.json:  "VolumeType": "gp3",
ec2/volumes/vol-0spare01/metadata.json:  "VolumeType": "gp2",
```

Errors read like a Unix shell's:

```text
cloudfs:/us-east-1$ cat sqs/nope
cat: /us-east-1/sqs/nope: No such file or directory
```

Add `--json` to any command for JSON, or `--debug` to see its AWS calls. To
browse a local [AWS Emulator](https://github.com/aws/aws-emulator) instead of
AWS, replace `--profile` with `--aws-emu`.

## Documentation

- **Getting started:** [installation](https://zyang37.github.io/cloudfs/getting-started/installation/), [quick start](https://zyang37.github.io/cloudfs/getting-started/quickstart/), [the AWS Emulator](https://zyang37.github.io/cloudfs/getting-started/aws-emulator/)
- **Examples:** [short examples for each command](https://zyang37.github.io/cloudfs/examples/)
- **User guide:** [commands](https://zyang37.github.io/cloudfs/usage/commands/), [directory layout](https://zyang37.github.io/cloudfs/usage/filesystem/), [reading `ls`](https://zyang37.github.io/cloudfs/usage/reading-ls/), [caching and prefetch](https://zyang37.github.io/cloudfs/usage/loading/), [S3 event notifications](https://zyang37.github.io/cloudfs/usage/s3-notifications/), [options](https://zyang37.github.io/cloudfs/usage/options/)
- **Write mode:** [planning and pushing changes](https://zyang37.github.io/cloudfs/write-mode/), [undo](https://zyang37.github.io/cloudfs/write-mode/undo/)
- **Agents and scripts:** [overview](https://zyang37.github.io/cloudfs/agent-native/), [`cfs exec`](https://zyang37.github.io/cloudfs/examples/exec/), [socket sessions](https://zyang37.github.io/cloudfs/usage/socket-sessions/)
- **Developer guide:** [development](https://zyang37.github.io/cloudfs/developer-guide/development/), [architecture](https://zyang37.github.io/cloudfs/developer-guide/architecture/)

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

See the [development guide](https://zyang37.github.io/cloudfs/developer-guide/development/) for test commands and the [architecture guide](https://zyang37.github.io/cloudfs/developer-guide/architecture/) for how reads and writes work.
