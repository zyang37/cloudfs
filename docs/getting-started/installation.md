# Installation

CloudFS requires Python 3.11 or later on a Unix-like system such as macOS or Linux.
Install the `cloudfs-cli` package with [`uv`](https://docs.astral.sh/uv/):

```sh
uv tool install cloudfs-cli
```

Or with [`pipx`](https://pipx.pypa.io/):

```sh
pipx install cloudfs-cli
```

Check that it runs:

```sh
cfs --version
```

The command is `cfs`, not `cloudfs`. To upgrade later, run
`uv tool upgrade cloudfs-cli` or `pipx upgrade cloudfs-cli`.

To run CloudFS from a clone of the repository, see the
[development guide](../developer-guide/development.md).

## AWS credentials

Configure AWS credentials with read access to the resources you want to browse.
CloudFS uses the standard AWS credential chain and your configured region,
including credentials from `aws login`. To use a named profile, add
`--profile NAME` to `shell`, `exec` or `serve`.

CloudFS sends only read requests unless you start it with `--write`. See
[Write mode](../write-mode/index.md).

To run CloudFS without an AWS account, use the [AWS Emulator](aws-emulator.md).

## AWS Resource Explorer

Resource Explorer can speed up browsing. From a CloudFS checkout, use your AWS
profile to check for missing indexes.

```sh
uv run python scripts/enable_resource_explorer.py --profile NAME
```

To enable Resource Explorer in the remaining supported Regions, add `--apply`.

```sh
uv run python scripts/enable_resource_explorer.py --profile NAME --apply
```

If setup fails, see the [AWS Resource Explorer setup guide](https://docs.aws.amazon.com/resource-explorer/latest/userguide/getting-started-setting-up.html).

## Next steps

- [Quick start](quickstart.md): open a shell and list resources.
- [Commands](../usage/commands.md): the commands available in a session.
