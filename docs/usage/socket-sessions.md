# Socket sessions

Use `serve` when several commands or processes need the same working directory.
The client can start the server and wait until it is ready. Run these from the
repository root in the same terminal:

```sh
sock="$(mktemp -d /tmp/cloudfs.XXXXXXXX)/cloudfs.sock"
uv run python -m cloudfs.client --socket "$sock" --start --serve --region us-east-1
uv run python -m cloudfs.client --socket "$sock" -- cd /global
uv run python -m cloudfs.client --socket "$sock" -- pwd
uv run python -m cloudfs.client --socket "$sock" --stop
```

The `pwd` command prints `/global`. Command output goes to stdout and prompts go
to stderr. Pass `--no-prompt` to silence prompts or `--budget N` to change one
command's budget. Place client options before the `--` that introduces the
command. Options after `--serve` configure a newly started server.

Use a socket path in a private directory, as in the example. On startup, CloudFS
can replace a stale socket. An existing file, symbolic link, or active listener
causes startup to stop.

The server handles one command at a time. After 30 idle minutes it unloads the
session and keeps listening. The next command restores the saved directory and
browsing state. Use the client's `--ping` to see the session ID and whether it
is loaded, and `--stop` to close the listener.
