# Scripting

`exec` runs commands without an interactive shell:

```sh
uv run cfs exec --region us-east-1 "cd ec2/volumes" "ls -l"
```

Each argument is one command. The commands run in order in one session, so `ls -l`
runs in the directory that `cd` entered. Output is JSON by default. Add `--text`
to print the same text as the shell, without the colors and columns the shell
uses in a terminal.

## Resuming a scripted session

A fresh `exec` emits a startup JSON object followed by one object per command.
If startup fails, `exec` reports the error and exits with code 2 before running any commands.
Save `output.session_id` from the startup object to continue later. For example,
with `jq` installed:

```sh
id=$(uv run cfs exec --region us-east-1 'cd /global' | jq -r 'select(.command == "startup") | .output.session_id')
uv run cfs exec --region us-east-1 --session "$id" --text pwd
```

The second command prints `/global`. With `--text`, a fresh session prints its
ID on stderr. Resume with the same AWS account and principal or the same emulator instance. Start a new session if an older saved session has no verified identity. Saved sessions
live under `$XDG_STATE_HOME/cloudfs/sessions` (default
`~/.local/state/cloudfs/sessions`). An unknown ID is an error.

## Exit status

An `exec` run returns the highest exit status of its commands: 0 for success,
1 for an empty selection (such as `grep` finding no match), or 2 for an error
or an incomplete search. The socket client returns the status of its command.
