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
| `new [PATH]` | plan a create. `PATH` is a type directory (`sqs`, `logs/log-groups`) or the new resource's path (`sqs/orders` names it); none: the type of where you are. The file is a form: every setting the type takes is a line to fill in, and a value left as its `"<...>"` placeholder is not set |
| `update [PATH]` | plan an update of a resource (or the one you are in). The file is its current settings: what you change is what `push` changes; a deleted line removes the setting |
| `cp [SRC]` | plan a create that starts from `SRC`'s settings. No destination: the copy is created beside `SRC`, and you name it in the file |
| `rm [-f] [PATH...]` | plan a delete of each resource; `-f`: a missing one is no error. One resource per path: no directories, no globs |
| `edit N` | reopen action N's file and check it; a rejected or failed action becomes a new attempt |
| `status [N]` | every action and its state; `status N`: one in full (what is wrong, each change, the exact request, the IAM actions it needs, the result and the resource as read back). A request that ended since the last look (after `^C` or a timeout in `push`) is reported above the table, with what AWS returned |
| `push [N...] [--timeout S] [--no-wait] [-k]` | send the valid actions, or the named ones. Waits up to 300 s for each, prints what AWS returned (a new resource's identifier, the resource as read back) and stops at the first that does not succeed (`-k` keeps going). `--no-wait` returns once a request is accepted; the interactive shell only: `exec` always waits |
| `push --retry N...` | send failed actions again as they are, each as a new request under its own number (failed ones only; to change one first, edit its file and `push N`). `status N` keeps what the earlier attempts ended with. A failed create may have left a resource behind: its line says so, and a retry can then make a second one |
| `drop N...` | take actions out of the plan (deleting an action's file does not: the action waits as a draft until the file is back or it is dropped) |
| `undo N` | plan the reverse of succeeded action N, with whatever else has to be reversed for that to work, in order. It plans ordinary actions and sends nothing: `status` lists them and `push` sends them ([Undo](undo.md)) |

## Action states

| State | Meaning |
|---|---|
| `draft` | the file does not pass the checks yet; `status N` says why |
| `valid` | passes every check that can be made without AWS; `push` will send it |
| `rejected` | Cloud Control refused the call at once; nothing changed |
| `accepted` | Cloud Control is working on it; `status` asks again |
| `succeeded` | done, and the resource was read back |
| `failed` | accepted, then failed; `status N` says what, if anything, it left behind. `push N` does not send it again as it is: `push --retry N` does, or edit its file and `push N` |

## Editing action files

- **A person at the shell** gets their editor (`$VISUAL`, else `$EDITOR`, else `vi`) from `new`, `update`, `cp` and
  `edit`, and the action is checked when the editor closes.
- **In `exec` and `serve`**, the command returns the file's path. Edit it
  with your own tools. The next `status` or `push` checks it.
- Fill in the values you want and leave the rest. CloudFS ignores a line that
  still has its `"<...>"` placeholder. You must replace the placeholders of
  required settings, and `"<CHANGE: ...>"` in a copy.
- A create must set at least one value, even if the type requires none.
- An update is refused as stale when the resource changed after the file was
  written, and a setting AWS fixes at creation cannot be updated: `cp` to a
  new resource, then `rm` the old one.
- A setting AWS never shows again (a password) is typed into the file in
  plain text. The directory is private to you, and such a value is masked in
  `status`, the logs and the engine's records.
