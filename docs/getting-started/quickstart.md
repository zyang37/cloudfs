# Quick start

After [installing CloudFS](installation.md), open an interactive shell in a
region:

```sh
cfs shell --region us-east-1
```

To choose a named AWS profile, add `--profile NAME`. For scripts, run
`cfs exec --region us-east-1 "cd ec2/volumes" "ls -l"`.
To keep a session open across processes, see [Socket sessions](../usage/socket-sessions.md).

List resources like directories. `ll` adds a line of details for each, and links
such as `dead-letter-queue` lead to related resources:

```console
cloudfs:/us-east-1$ ls sqs/orders
metadata.json    dead-letter-queue -> /us-east-1/sqs/orders-dlq
attributes.json  metrics/

cloudfs:/us-east-1$ ll ec2/instances
total 1
running; t3.small; web-1  i-0a1b2c3d/
```

Search resource configurations with `grep`:

```console
cloudfs:/us-east-1$ grep -r '"VolumeType"' ec2/volumes
ec2/volumes/vol-0a1b2c3d/metadata.json:  "VolumeType": "gp3",
ec2/volumes/vol-0spare01/metadata.json:  "VolumeType": "gp2",
```

Errors read like a Unix shell's:

```console
cloudfs:/us-east-1$ cat sqs/nope
cat: /us-east-1/sqs/nope: No such file or directory
```

Add `--json` to any command for JSON, or `--debug` to see its AWS calls.
Quote globs; CloudFS expands them itself. `ls -l '/*/sqs'` lists the queues
in every region.

## Next steps

- [Examples](../examples/index.md): short examples for each command.
- [Commands](../usage/commands.md): every command and its options.
- [Directory layout](../usage/filesystem.md): the path of each service and resource type.
- [Agent Native](../agent-native/index.md): run commands from agents and scripts.
- [Write mode](../write-mode/index.md): create, update and delete resources.
