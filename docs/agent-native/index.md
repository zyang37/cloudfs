# Agent Native

AI agents use CloudFS with the same commands as people: `ls`, `cat`, `find` and `grep`.
They run them without the interactive shell, in one of these ways:

| To | Use |
|---|---|
| Run a few commands and exit | [`cfs exec`](../examples/exec.md) |
| Continue where an earlier run stopped | [Saved sessions](../examples/sessions.md) |
| Keep one session open for many commands | [Socket sessions](../usage/socket-sessions.md) |
| Read results in a program | [JSON output](../examples/json.md) |

## Give an agent read access

Sessions are read-only unless you add `--write`, so an agent can look around without
changing anything:

```sh
cfs exec --region us-east-1 --text "ls" "find sqs -name 'orders*'"
```

## Let an agent plan a change

With `--write`, `new` and `update` return the path of a file instead of opening an editor:

```sh
cfs exec --region us-east-1 --write --text "new sqs/invoices"
```

```text
[1] new /us-east-1/sqs/invoices (AWS::SQS::Queue): draft
    /home/me/work/action-state/001-new-sqs-invoices.yaml
```

The agent edits the file, then checks the plan from the same directory:

```sh
cfs exec --region us-east-1 --write --text "status"
```

Nothing changes in AWS until someone runs `push`. An agent with `--write` can run it too,
so give it AWS credentials that allow only what it should change. See
[Write mode](../write-mode/index.md).
