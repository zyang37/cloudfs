# Options

Pass startup options after `shell`, `exec`, or `serve`. The table lists all
16 public flags. Options for commands you run inside CloudFS are listed under
[Commands](commands.md).

| Option | Commands | Default | What it does |
|---|---|---|---|
| `--profile NAME` | `shell`, `exec`, `serve` | AWS credential chain | Use a named AWS profile. |
| `--region REGION` | `shell`, `exec`, `serve` | `AWS_REGION`, then `AWS_DEFAULT_REGION`, then the configured region | Start in that region's directory. With no configured region, browsing starts at `/`. |
| `--aws-emu` | `shell`, `exec`, `serve` | Off | Use the emulator's local endpoint and credentials. Mutually exclusive with `--profile`. See [AWS Emulator](../getting-started/aws-emulator.md). |
| `--json` | `shell`, `serve` | Off (text) | Print command results as JSON. |
| `--text` | `exec` | Off (JSON) | Print command results as text. |
| `--debug` | `shell`, `exec`, `serve` | Off | Show AWS calls and per-command summaries on stderr. |
| `--budget N` | `shell`, `exec`, `serve` | 200 | Limit the AWS requests a command can spend. A native resource read can group several calls into one budget unit. |
| `--ttl SECONDS` | `shell`, `exec`, `serve` | 60 | Set how long cached listings stay fresh. |
| `--prefetch nearby|learned|off` | `shell`, `serve` | `nearby` | Choose what CloudFS reads ahead between commands, or turn it off. See [Prefetch](loading.md#prefetch). |
| `--prefetch-rate N` | `shell`, `serve` | 50 with service APIs on, 2 with them off | Set background requests per second per service and region. |
| `--service-apis on/off` | `shell`, `exec`, `serve` | `on` | Choose how CloudFS reads resource listings and records. See [Service API reads](loading.md#service-api-reads). |
| `--write` | `shell`, `exec`, `serve` | Off (read-only) | Enable local change planning and apply reviewed actions with `push`. |
| `--action-state DIR` | `shell`, `exec`, `serve` | `./action-state` in write mode | Choose where to keep planned changes. Requires `--write`. |
| `--session ID` | `exec`, `serve` | New session | Restore the browsing state for this exact ID. |
| `--socket PATH` | `serve` | Required | Listen for client commands on this Unix socket. |
| `--help` | `cfs`, `shell`, `exec`, `serve` | Off | Print usage and options. |
| `--version` | `cfs` | Off | Print the version, for example `cloudfs 0.1.0a3`, and exit. |
