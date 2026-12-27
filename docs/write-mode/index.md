# Write mode

Start a session with `--write` to create, update and delete resources. Each
change is first saved as a YAML file on your machine, which you can review and
edit. `push` sends the changes to AWS.

!!! warning
    `push` changes live resources. Test on the
    [AWS Emulator](../getting-started/aws-emulator.md) or in a disposable
    account first.

## How it works

**1. Plan.** `new`, `update`, `cp` and `rm` save each change as a file in
`./action-state/`. Nothing is sent to AWS.

**2. Check.** `status` lists the planned changes and says whether each is valid.

**3. Push.** `push` sends the valid changes in order, waits for each and reads the
resource back.

```console
$ cfs shell --write
cloudfs[write]:/us-east-1$ rm sqs/old
[1] rm /us-east-1/sqs/old: valid
cloudfs[write]:/us-east-1$ status
  #  ACTION  PATH                STATE  TIME
  1  rm      /us-east-1/sqs/old  valid  14:03:05
1 valid (push sends it)
cloudfs[write]:/us-east-1$ push
[1] rm /us-east-1/sqs/old: succeeded in 60 s
```

To reverse a pushed change, use [`undo`](undo.md).

## Write commands

For examples, see [`new`](../examples/new.md), [`update`](../examples/update.md),
[`cp`](../examples/cp.md), [`rm`](../examples/rm.md) and [`undo`](undo.md).

| Command | What it does |
|---|---|
| `new [PATH]` | [Plan a create](#planning-a-change) |
| `update [PATH]` | [Plan an update](#planning-a-change) of a resource, or of the one you are in |
| `cp [SRC]` | [Plan a create](#planning-a-change) that starts from `SRC`'s settings |
| `rm [-f] [PATH...]` | [Plan a delete](#planning-a-change) of each resource |
| `edit N` | Reopen action N's file and check it. A rejected or failed action becomes a new attempt |
| `status [N]` | [List every action](#checking-the-plan), or show one in full |
| `push [N...] [--timeout S] [--no-wait] [-k]` | [Send the valid actions](#pushing), or only the ones you name |
| `push --retry N...` | [Send failed actions again](#retrying-a-failed-action) unchanged |
| `drop N...` | Take actions out of the plan |
| `undo N` | [Plan the reverse](undo.md) of succeeded action N |

### Planning a change

- **`new`** takes a type directory (`sqs`, `logs/log-groups`) or the path of the new
  resource (`sqs/orders` also names it). With no path, it uses the type of the directory
  you are in. The file has one line for each setting the type takes.
- **`update`** opens the resource's current settings. `push` changes only what you
  changed, and deleting a line removes that setting.
- **`cp`** takes no destination. The copy is created beside `SRC`, and you name it in the
  file.
- **`rm`** takes one resource per path, not directories or globs. With `-f`, a missing
  resource is not an error.

To take an action out of the plan, use `drop`. If you only delete its file, the action
stays as a draft.

### Checking the plan

`status N` shows one action in full: what is wrong with it, each change, the exact
request, the IAM actions it needs, the result, and the resource as read back.

If a request ended since the last `status` (after `^C` or a timeout in `push`), `status`
reports it above the table with what AWS returned.

### Pushing

`push` prints what AWS returned for each action and stops at the first one that does not
succeed.

| Option | Effect |
|---|---|
| `--timeout S` | Wait up to S seconds for each action (default 300) |
| `--no-wait` | Return once a request is accepted. Interactive shell only; `exec` always waits |
| `-k` | Keep going after an action fails |

### Retrying a failed action

`push --retry N` sends a failed action again as a new request with its own number. To
change the action first, edit its file and run `push N` instead. `status N` still shows
how the earlier attempts ended.

A failed create may have left a resource behind. Its line says so, and a retry can then
create a second one.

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

## Plans and schemas

- A later `--write` session that uses the same directory can continue the plan. Use
  `--action-state DIR` to choose another directory.
- `push` sends changes through Cloud Control (`CreateResource`, `UpdateResource` and
  `DeleteResource`).
- CloudFS gets each type's settings from CloudFormation in the selected region and caches
  them for one day. With `--aws-emu`, it asks the emulator. An incomplete emulator schema
  can limit which writes it supports.
