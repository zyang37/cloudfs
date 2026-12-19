# Installation

CloudFS requires Python 3.11 or later on a Unix-like system such as macOS or Linux.
From the repository root, use [`uv`](https://docs.astral.sh/uv/) to install CloudFS:

```sh
git clone https://github.com/zyang37/cloudfs.git
cd cloudfs
uv sync
```

Check that it runs:

```sh
uv run cloudfs --help
```

The command is also installed as `cfs`, the name CloudFS uses in its messages.
`cfs` and `cloudfs` run the same program.

## AWS credentials

Configure AWS credentials with read access to the resources you want to browse.
CloudFS uses the standard AWS credential chain and your configured region. To
use a named profile, add `--profile NAME` to `shell`, `exec` or `serve`.

CloudFS sends only read requests unless you start it with `--write`. See
[Write mode](../write-mode/index.md).

To run CloudFS without an AWS account, use the [AWS Emulator](aws-emulator.md).

## Next steps

- [Quick start](quickstart.md): open a shell and list resources.
- [Commands](../usage/commands.md): the commands available in a session.
