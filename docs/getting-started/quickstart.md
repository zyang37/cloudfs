# Quick start

After [installing CloudFS](installation.md), open an interactive shell in a
region:

```sh
uv run cfs shell --region us-east-1
```

To choose a named AWS profile, add `--profile NAME`. For scripts, run
`uv run cfs exec --region us-east-1 "cd ec2/volumes" "ls -l"`.
To keep a session open across processes, see [Socket sessions](../usage/socket-sessions.md).

Example session, in an account with an SQS queue named `orders`:

```console
cloudfs: account 123456789012, home /us-east-1. Read-only. Type help for commands.
cloudfs:/us-east-1$ cd sqs/orders
cloudfs:/us-east-1/sqs/orders$ ls
metadata.json
attributes.json
dead-letter-queue -> /us-east-1/sqs/orders-dlq
metrics/
cloudfs:/us-east-1/sqs/orders$ grep -r '"VolumeType"' /us-east-1/ec2/volumes
/us-east-1/ec2/volumes/vol-0a1/metadata.json:  "VolumeType": "gp3",
cloudfs:/us-east-1/sqs/orders$ cat /us-east-1/sqs/nope
cat: /us-east-1/sqs/nope: No such file or directory
```

In a terminal, the shell colors its prompt, so you can see where each command
starts, and `ls` lists names in columns across the window: directories in bold
blue, links in cyan, files plain. `ls -1` lists one name per line. Set
`NO_COLOR` to any value to turn the colors off. `exec`, socket sessions and
output piped to another program print one plain name per line, as above.

Add `--json` to any command for JSON, or `--debug` to see its AWS calls.
Quote globs; CloudFS expands them itself. `ls -l '/*/sqs'` lists the queues
in every region.

## Next steps

- [Commands](../usage/commands.md): every command and its options.
- [Directory layout](../usage/filesystem.md): the path of each service and resource type.
- [Scripting](../usage/scripting.md): run commands from scripts with `exec`.
- [Write mode](../write-mode/index.md): create, update and delete resources.
