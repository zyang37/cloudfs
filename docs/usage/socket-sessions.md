# Socket sessions

Keep one session open, and send it commands from several processes.

## Start a session

The client is a Python module inside the CloudFS installation. Save the path of that
Python and of a socket in a private directory:

```sh
py="$(uv tool dir)/cloudfs-cli/bin/python"
sock="$(mktemp -d /tmp/cloudfs.XXXXXXXX)/cloudfs.sock"
```

If you installed CloudFS another way, set `py` to the Python of that environment.

`--start` starts the server and waits until it is ready. Options after `--serve`
configure it:

```sh
"$py" -m cloudfs.client --socket "$sock" --start --serve --region us-east-1
```

## Send commands

Each command continues where the last one stopped:

```sh
"$py" -m cloudfs.client --socket "$sock" -- cd /global
"$py" -m cloudfs.client --socket "$sock" -- pwd
```

The `pwd` command prints `/global`. Command output goes to stdout and prompts go to
stderr. The exit status is that of the command.

Place client options before the `--`:

| Option | Effect |
|---|---|
| `--no-prompt` | Do not print prompts |
| `--budget N` | Change this command's request budget |

## Check or stop the session

`--ping` shows the session ID and whether the session is loaded. `--stop` closes the
listener:

```sh
"$py" -m cloudfs.client --socket "$sock" --ping
"$py" -m cloudfs.client --socket "$sock" --stop
```

## How the server behaves

- It handles one command at a time.
- After 30 idle minutes it unloads the session and keeps listening. The next command
  restores the saved directory and browsing state.
- On startup it can replace a stale socket. An existing file, symbolic link, or active
  listener causes startup to stop.
