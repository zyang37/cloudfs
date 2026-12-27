# `cfs exec`

Run commands from a script, without opening a shell.

## Run one command

```console
$ cfs exec --region us-east-1 --text "ls -l ec2/volumes"
Session: 2606beef-9af4-4e75-bb3e-94f2d7746dac
total 2
8 GiB gp3; in-use; us-east-1a       vol-0a1b2c3d/
100 GiB gp2; available; us-east-1b  vol-0spare01/
```

The session ID goes to stderr, so it stays out of pipes. You can use it to
[resume the session](sessions.md). Without `--text`, the output is [JSON](json.md).

## Run several commands

Each argument is one command. They run in order in the same session:

```console
$ cfs exec --region us-east-1 --text "cd sqs/orders" "pwd" "readlink dead-letter-queue"
Session: d3115c6f-c2f7-44de-a3c0-74e0092538e2
/us-east-1/sqs/orders
/us-east-1/sqs/orders-dlq
```

## Check the result

The exit status is the highest of the commands':

| Status | Meaning |
|---|---|
| 0 | Success |
| 1 | Nothing selected, such as `grep` finding no match |
| 2 | An error or an incomplete search |

For example:

```sh
if cfs exec --region us-east-1 --text "grep -r gp2 ec2/volumes"; then
  echo "some volumes still use gp2"
fi
```

If startup fails, `exec` reports the error and exits with 2 before running any command.

See also: [Options](../usage/options.md), [JSON output](json.md)
