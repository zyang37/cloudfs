# AWS Emulator

Use `--aws-emu` instead of `--profile` to browse an
[AWS Emulator](https://github.com/aws/aws-emulator) running on this machine. It
works with `shell`, `exec` and `serve`. No request goes to AWS.

```console
$ aws-emulator &
$ uv run cloudfs shell --aws-emu
cloudfs: AWS Emulator at https://127.0.0.1:9297, account 000000000000, home /us-east-1. Read-only. Type help for commands.
```

- CloudFS reads the emulator's endpoint, certificate and credentials from
  `~/.aws/emulator/<port>/`. Use `--region` to choose a home directory.
- If several emulators are running, CloudFS uses the one on the default port,
  9297. Set `EMULATOR_DATA_PORT=<port>` to choose another.
- Write support depends on which handlers the emulator reports for each type. If the
  emulator does not implement a listing, the directory is empty, and `--debug`
  shows the `NotImplemented` response.
- The emulator keeps its state in memory. CloudFS starts a new cache each time
  the emulator starts.
- By default, resource directories use the emulator's native service listings
  where available. For `metadata.json`, CloudFS tries the native reader and
  then Cloud Control. If neither can supply a record, CloudFS can show fields
  from the service listing. For some resource types, the only field is the name.
