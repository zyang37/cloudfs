# Write mode

Start a session with `--write` to create, update and delete resources. Each
change is first saved as a YAML file on your machine, which you can review and
edit. `push` sends the changes to AWS.

!!! warning
    `push` changes live resources. Test on the
    [AWS Emulator](../getting-started/aws-emulator.md) or in a disposable
    account first.

CloudFS retrieves write schemas from CloudFormation in the selected region and
caches successful responses for one day. With `--aws-emu`, it asks the emulator
for its schema. An incomplete emulator schema can limit which writes it supports.

```sh
uv run cloudfs shell --profile dev --write
```

```console
cloudfs: account 123456789012, home /us-east-1. Write mode: new, update, cp and rm plan changes; push sends them. Planned actions are YAML files in /home/me/work/action-state. Type help for commands.
cloudfs[write]:/us-east-1$ new sqs/orders                  # opens $EDITOR on a template of a queue's settings
[1] new /us-east-1/sqs/orders (AWS::SQS::Queue): valid
cloudfs[write]:/us-east-1$ update logs/log-groups/app      # opens the log group's current settings
[2] update /us-east-1/logs/log-groups/app: valid (1 change, in place)
cloudfs[write]:/us-east-1$ rm sqs/old
[3] rm /us-east-1/sqs/old: valid
cloudfs[write]:/us-east-1$ status
  #  ACTION  PATH                            STATE  TIME
  1  new     /us-east-1/sqs/orders           valid  14:02:11
  2  update  /us-east-1/logs/log-groups/app  valid  14:02:40
  3  rm      /us-east-1/sqs/old              valid  14:03:05
3 valid (push sends them)
cloudfs[write]:/us-east-1$ push
[1] new /us-east-1/sqs/orders: succeeded in 61 s
  identifier  https://sqs.us-east-1.amazonaws.com/123456789012/orders
  read back   {"QueueName": "orders", "VisibilityTimeout": 30, ...}
[2] update /us-east-1/logs/log-groups/app: succeeded in 1 s
  read back  {"LogGroupName": "app", "RetentionInDays": 90, ...}
[3] rm /us-east-1/sqs/old: succeeded in 60 s
```

`new`, `update`, `cp` and `rm` read the information needed to plan a change.
Each action has an editable YAML file under `./action-state/` on your
machine. Use `--action-state DIR` to choose another directory. A later
`--write` session using the same directory can continue the plan.
`push` sends valid actions through Cloud Control
(`CreateResource`, `UpdateResource`, `DeleteResource`), in order, waits for
each and reads the resource back. To reverse a pushed change, use
[`undo N`](undo.md).

## Write commands

| Command | Notes |
|---|---|
| `new [PATH]` | Plans a create. `PATH` is a type directory (`sqs`, `logs/log-groups`) or the path of the new resource (`sqs/orders` also names it). With no `PATH`, `new` uses the type of the directory you are in. The file is a form with one line for each setting the type takes. A value left as its `"<...>"` placeholder is not set. |
| `update [PATH]` | Plans an update of a resource, or of the one you are in. The file holds its current settings. `push` changes only what you changed, and deleting a line removes that setting. |
| `cp [SRC]` | Plans a create that starts from `SRC`'s settings. `cp` takes no destination. The copy is created beside `SRC`, and you name it in the file. |
| `rm [-f] [PATH...]` | Plans a delete of each resource. With `-f`, a missing resource is not an error. Each path must name one resource; directories and globs are not accepted. |
| `edit N` | Reopens action N's file and checks it. A rejected or failed action becomes a new attempt. |
| `status [N]` | Lists every action and its state. `status N` shows one action in full: what is wrong with it, each change, the exact request, the IAM actions it needs, the result, and the resource as read back. If a request ended since the last `status` (after `^C` or a timeout in `push`), it is reported above the table with what AWS returned. |
| `push [N...] [--timeout S] [--no-wait] [-k]` | Sends the valid actions, or only the ones you name. It waits up to 300 s for each, prints what AWS returned (a new resource's identifier and the resource as read back), and stops at the first action that does not succeed unless you add `-k`. `--no-wait` returns once a request is accepted. It is available in the interactive shell only; `exec` always waits. |
| `push --retry N...` | Sends failed actions again unchanged, each as a new request with its own number. It takes failed actions only. To change one first, edit its file and run `push N`. `status N` still shows how the earlier attempts ended. A failed create may have left a resource behind. Its line says so, and a retry can then create a second one. |
| `drop N...` | Takes actions out of the plan. Deleting an action's file does not do this: the action stays as a draft until the file is back or the action is dropped. |
| `undo N` | Plans the reverse of succeeded action N, with anything else that must be reversed for that to work, in order. It plans ordinary actions and sends nothing. `status` lists them and `push` sends them. See [Undo](undo.md). |

## Action states

| State | Meaning |
|---|---|
| `draft` | The file does not pass the checks yet. `status N` says why. |
| `valid` | The action passes every check that can be made without AWS. `push` will send it. |
| `rejected` | Cloud Control refused the call immediately. Nothing changed. |
| `accepted` | Cloud Control is working on it. `status` asks again. |
| `succeeded` | The action is done, and the resource was read back. |
| `failed` | Cloud Control accepted the request, and it then failed. `status N` says what it left behind, if anything. `push N` will not send it again unchanged. Use `push --retry N`, or edit its file and run `push N`. |

## Editing action files

- **In the interactive shell**, `new`, `update`, `cp` and `edit` open your editor
  (`$VISUAL`, else `$EDITOR`, else `vi`). The action is checked when the editor closes.
- **In `exec` and `serve`**, the command returns the file's path. Edit it
  with your own tools. The next `status` or `push` checks it.
- Fill in the values you want and leave the rest. CloudFS ignores a line that
  still has its `"<...>"` placeholder. You must replace the placeholders of
  required settings, and `"<CHANGE: ...>"` in a copy.
- A create must set at least one value, even if the type requires none.
- An update is refused as stale if the resource changed after the file was
  written.
- A setting that AWS fixes at creation cannot be updated. To change it, `cp` to
  a new resource and then `rm` the old one.
- A setting that AWS never returns, such as a password, is typed into the file in
  plain text. The directory is private to you, and such a value is masked in
  `status`, the logs and the engine's records.
