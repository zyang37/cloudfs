# Saved sessions

Continue in the directory where an earlier `cfs exec` stopped.

## Resume a session

Save the session ID from the first run, then pass it to the next:

```sh
id=$(cfs exec --region us-east-1 "cd sqs/orders" |
  jq -r 'select(.command == "startup") | .output.session_id')
cfs exec --region us-east-1 --session "$id" --text pwd
```

The second command prints `/us-east-1/sqs/orders`.

Resume with the same AWS account and principal, or the same emulator instance. An unknown
ID is an error. If an older saved session has no verified identity, start a new one.

Sessions are saved in `$XDG_STATE_HOME/cloudfs/sessions` (default
`~/.local/state/cloudfs/sessions`).

## Keep a session open

If you run many commands, start a server once and send commands to it. See
[Socket sessions](../usage/socket-sessions.md).
