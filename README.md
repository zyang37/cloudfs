# CloudFS

Browse an AWS account with familiar filesystem commands. Use `cd` to enter
a region, `ls` to list resources, and `cat` to read a resource's configuration,
an S3 object's metadata, or a CloudWatch metric.

Sessions are read-only by default. S3 object contents and SQS message bodies
stay in AWS. To change a resource, start a session with `--write`, review the
local plan, and run `push` to apply it. See [Write mode](#write-mode).

## Quick start

CloudFS requires Python 3.12 or later on a Unix-like system such as macOS or Linux.
From the repository root, use `uv` to install CloudFS.
For a live account, configure AWS credentials with read access to the resources
you want to browse. CloudFS uses your AWS configuration by default.

```sh
uv sync
uv run cloudfs shell --region us-east-1
```

To choose a named AWS profile, add `--profile NAME`. For scripts, run
`uv run cloudfs exec --region us-east-1 "cd ec2/volumes" "ls -l"`.
To keep a session open across processes, see [Using a socket session](#using-a-socket-session).

In an account with an SQS queue named `orders`, a shell session might look like this:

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

### On the AWS Emulator

`--aws-emu` takes the place of `--profile` in `shell`, `exec` and `serve`: the
session browses the [AWS Emulator](https://github.com/aws/aws-emulator) running
on this machine, and no request goes to AWS.

```console
$ aws-emulator &
$ uv run cloudfs shell --aws-emu
cloudfs: AWS Emulator at https://127.0.0.1:9297, account 000000000000, home /us-east-1. Read-only. Type help for commands.
```

- CloudFS reads the emulator's endpoint, certificate and credentials from
  `~/.aws/emulator/<port>/`. Use `--region` to choose a home directory.
- With several emulators running, the one on the default port (9297) is
  browsed; `EMULATOR_DATA_PORT=<port>` chooses another.
- Write support depends on which handlers the emulator reports for each type. A directory whose
  listing the emulator has not built is empty (`--debug` shows the
  `NotImplemented` answer).
- The emulator keeps its state in memory, so each start of it gets a new
  cache: nothing from an earlier start is shown.
- By default, resource directories use the emulator's native service listings
  where available. For `metadata.json`, CloudFS tries the native reader and
  then Cloud Control. If neither can supply a record, CloudFS can show fields
  from the service listing. For some resource types that is just the name.

## Commands

| Command | Notes |
|---|---|
| `ls [-l] [-a] [-R] [-d] [PATH...]` | `-l` details; `-a` hidden entries; `-R` recursive; `-d` the directory itself; `--next` more pages; `--refresh` list again |
| `cd [PATH\|-\|~]` | `~` or nothing: your home region; `-`: back; a link takes you to its target |
| `cat PATH... [--since 15m --period 60 --stat Average] [--start T --end T]` | configuration, object metadata (never the body) or a metric, as JSON; `cat RESOURCE` prints the resource's `metadata.json`; `--start`/`--end` give a metric's window as ISO 8601 times; `--refresh` reads again |
| `tree [-L LEVELS] [-d] [-a] [--limit N] [PATH...]` | what is below PATH as a tree, three levels deep (`-L`): from `/` regions, services and types; from a region, down to the resources' names; from a type, each resource with its files and where its links point (links are never followed). Beside a name, what `ls -l` says of it. A long directory shows its first 20 entries and how many more there are (`--limit N`, `0` for all); `-d` directories only. Opening a resource reads its record (one request, none when cached). When the budget runs out, what was not read is marked `[not listed]` and tree exits 2 |
| `find [PATH...] [-name GLOB] [-iname GLOB] [-type d\|f\|l] [-maxdepth N]` | breadth-first, home region first; `-name` also matches Name tags and ARN names; exits 2 when a directory was too large to search whole, or when one of several start paths cannot be searched: that path gets its own error line, the others are still searched (JSON: `skipped`) |
| `grep [-r\|-R] [-i] [-n] [-l] [-c] [-v] [-w] [-E\|-F] [-A/-B/-C N] [--include GLOB] PATTERN [PATH...]` | GNU grep over what `cat` prints; `-R` also follows links; `grep --help` |
| `pwd` | the working directory (always a real path) |
| `stat PATH...` | type, link target, identity (type, identifier, ARN), entry count |
| `readlink PATH` | where a link points |
| `rel [-a] [PATH]` | the known relationships of a resource or a resource type directory (default: here), one a row: `FROM`, `REFERENCE TO`, `SOURCE` (where the reference shows: a `metadata.json`, a link, or `used-by/`). What it refers to, what refers to it, and the rules about its type, found in the metadata already read: a value that is another resource's id or ARN, a value that names a resource type, every link under the resource, and what its `used-by/` has listed. It reads the resource it names and nothing else, so it ends with `(known relationships only)`; `-a` prints every row past the first 100 |
| `history [-l] [PATH] [--since 24h] [--until T] [--action A] [--user U] [--interface I] [--limit N] [--failed] [--next]` | the successful cloud actions CloudTrail recorded for the resource, type, service or region at PATH (default: here), newest first, 20 at a time: time, action, user, interface, resource (`-l`: every resource touched); `--scope region\|service\|type\|resource` cuts PATH, or the working directory, to that level; `--failed` adds failed attempts; `--next` reads the next 100 events; a read is kept three minutes, `--refresh` reads again |
| `whoami` | the account and home region |
| `clear` | clear the screen and drop every cached result |
| `help` | list the commands available in this session |
| `exit` or `quit` | leave the interactive shell |

Add `--json` to any command for JSON, or `--debug` to see its AWS calls.
Quote globs; CloudFS expands them itself. `ls -l '/*/sqs'` lists the queues
in every region.

## Write mode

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
each and reads the resource back. A change that was pushed is reversed by
planning its reverse: [`undo N`](#undo).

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
| `undo N` | plan the reverse of succeeded action N, with whatever else has to be reversed for that to work, in order. It plans ordinary actions and sends nothing: `status` lists them and `push` sends them ([Undo](#undo)) |

| State | Meaning |
|---|---|
| `draft` | the file does not pass the checks yet; `status N` says why |
| `valid` | passes every check that can be made without AWS; `push` will send it |
| `rejected` | Cloud Control refused the call at once; nothing changed |
| `accepted` | Cloud Control is working on it; `status` asks again |
| `succeeded` | done, and the resource was read back |
| `failed` | accepted, then failed; `status N` says what, if anything, it left behind. `push N` does not send it again as it is: `push --retry N` does, or edit its file and `push N` |

- **A person at the shell** gets their editor (`$VISUAL`, else `$EDITOR`, else `vi`) from `new`, `update`, `cp` and
  `edit`, and the action is checked when the editor closes.
- **In `exec` and `serve`**, the command returns the file's path. Edit it
  with your own tools. The next `status` or `push` checks it.
- The file is a form, not a list to uncomment: fill in the values you want and
  leave the rest. A line still holding its `"<...>"` placeholder is not set; a
  required one, or a copy's `"<CHANGE: ...>"`, must be replaced.
- A create that sets nothing is never valid, whatever the type requires.
- An update is refused as stale when the resource changed after the file was
  written, and a setting AWS fixes at creation cannot be updated: `cp` to a
  new resource, then `rm` the old one.
- A setting AWS never shows again (a password) is typed into the file in
  plain text. The directory is private to you, and such a value is masked in
  `status`, the logs and the engine's records.

### Undo

`undo N` plans the reverse of an action that succeeded. It sends nothing: it
stages ordinary `rm`, `new` and `update` actions, and `push` sends them.

```console
cloudfs[write]:/us-east-1$ undo 1                          # action 1 made a VPC; 2 to 4 were built in it
Compensation plan for [1] new /us-east-1/ec2/vpcs/vpc-789:

  [5]  DELETE  /us-east-1/ec2/instances/i-123        undoes 4
  [6]  DELETE  /us-east-1/ec2/security-groups/sg-9   undoes 3
  [7]  DELETE  /us-east-1/ec2/subnets/subnet-456     undoes 2
  [8]  DELETE  /us-east-1/ec2/vpcs/vpc-789           undoes 1

4 actions staged (status lists them; push sends them, in this order).
cloudfs[write]:/us-east-1$ push
```

| Action N was | Its reverse |
|---|---|
| a create | a delete of what it made |
| a delete | a create with the settings the resource had: what cloudfs asked for when it made it, at the values last read; for one it did not make, its last reading |
| an update | an update that puts back the values it changed, and only those |

- **What depends on it is reversed with it, and nothing else.** A resource
  made referring to the one being deleted is deleted first. A resource that
  was only *changed* to refer to it has those properties put back and stays.
  A later change to the same property is reversed with it; a later change to
  another property is kept.
- **A resource made again gets a new id** where AWS assigns one, and
  references follow it: after `undo` of a VPC's delete, `undo` of its
  subnet's delete creates the subnet in the new VPC. `status N` shows the
  ids a resource has had (`resource  R1: vpc-111 -> vpc-999`).
- **Nothing is done twice.** What is already gone, already back, or already
  planned is said, not planned again. An undo that was pushed is an action
  too, and `undo` of it reverses it.
- **Refused, with the reason, and nothing staged** when a safe reverse
  cannot be worked out: a value changed since by something other than
  cloudfs, a reference no action made, a setting AWS never returns that a
  create requires, two resources that refer to each other, or an action on
  the same resources still planned or running.
- **Order is kept at push.** An undo's action is not sent before the ones it
  comes after have succeeded, whichever numbers `push` is given, and an
  interrupted undo carries on from the plan on disk.

What undo does not bring back: what a deleted resource held (objects,
messages, data), the id AWS gave it, and what AWS made beside it on its own.
It sees a dependency only where one resource holds another's id or ARN (the
rule `rel` matches by); a reference by plain name is not seen, and AWS
refuses a delete that would break one.

## Reading `ls`

A regional `ls` uses an existing AWS Resource Explorer index to avoid
listing each resource type. CloudFS checks for indexes with
`resource-explorer-2:ListIndexes` and reads them with
`resource-explorer-2:ListResources`. If the region has no index or the
request fails, CloudFS checks directories directly. The emulator always
uses direct checks.

Use `ls -la` to see hidden directories and why they were hidden. An
`empty (index)` label means the index reported no resources. A
`not indexed` label means the index does not cover that type. Both can
hide resources, especially after a change or with a filtered AWS view.
Use `ls --refresh` to bypass the index or name a resource type directly,
for example `ls /us-east-1/ec2/instances`. Fresh listings take precedence.

Counts marked `(index)` come from Resource Explorer. `at least 4 items` indicates a partial count.
`not checked` means the command exhausted its budget. An unchecked directory stays visible.

A last `…` line flags a listing that is incomplete or not current:

- `… more entries not loaded (showing the first N; ls --next for more)`
- `… listed up to 2m ago, so it may be out of date; ls --refresh lists it again` (`ls --next` carried on from expired pages)
- `… could not list it again (<error>); showing what was listed 2m ago` (a re-read failed)

`--json` lists every loaded entry (hidden ones flagged) and reports the same
in its `stale`, `error` and `more` fields.

## What's where

Every region has the same tree. IAM, CloudFront and Route 53 live once, under `/global/`.

| Path | Contents |
|---|---|
| `ec2/instances/<id>/`, `volumes/`, `security-groups/`, `vpcs/`, `subnets/`, `route-tables/`, `internet-gateways/`, `nat-gateways/`, `network-acls/`, `network-interfaces/`, `vpc-endpoints/`, `peering-connections/` | `metadata.json`, `rules.json` / `routes.json`, and links to related resources (subnet, VPC, interfaces, ACL, `attached-to` owner) |
| `s3/<bucket>/<key...>` | objects as files; hidden `.metadata.json`, `.policy.json` (the bucket policy; `"PolicyDocument": null` = none), `.versions/`, `.uploads/`, `.notifications/` (direct Lambda triggers); directory and table buckets too |
| `sqs/<queue>/` | `metadata.json`, `attributes.json`, `dead-letter-queue` link, `metrics/` |
| `sns/<topic>/` | `attributes.json`, `subscriptions/<protocol>-<endpoint>.json` |
| `cloudwatch/alarms/<name>/` | `metadata.json`, `state.json`, a `watches` link to the metric's resource, `actions/` links |
| `cloudwatch/metrics/<Namespace/Parts>/<Metric>/<Dim=Value>.json` | metric data, read with `cat` |
| `lambda/functions/<name>/` | `metadata.json`; links to its `role`, `log-group`, `security-groups/`, `subnets/` |
| `logs/log-groups/<name>/` | `metadata.json`; a pattern (`'logs/log-groups/app-*'`, `find -name 'app-*'`) asks CloudWatch Logs for the names, so it finds a group among tens of thousands |
| `kms/keys/<id>/` | every key, pending deletion too: `metadata.json` (state, manager, aliases), `policy.json`, `grants.json` |
| `batch/job-definitions/<name>:<rev>/` | every revision, INACTIVE too |
| `acm/` | certificates of every key type |
| `backup/` | plans, selections, vaults; `region-settings.json` (the region's opt-ins) |
| `rbin/` | Recycle Bin rules, and the images, snapshots and volumes it holds |
| `serverlessrepo/` | SAR applications with their sharing `policy.json` |
| `/global/iam/roles/<name>/` | `metadata.json` with `RoleLastUsed` (`{}` = never used), `managed-policies/` links |
| `/global/iam/instance-profiles/<name>/` | `metadata.json`, `roles/` links |
| `/global/route53/hosted-zones/<zone-id>/` | `metadata.json`; `ls -l` shows each zone's domain name. Also `health-checks/`, `query-logging-configs/` |
| `wafv2/web-acls/`, `wafv2/rule-groups/` | `metadata.json`; named `<name>\|<id>\|<scope>`. The CloudFront-scope ones are in `/us-east-1/wafv2/`, next to that region's own |
| `logs/account-policies/` | the account's log policies of every policy type, in one directory |
| `dynamodb/tables/<name>/`, `ecs/clusters/<name>/`, … | resource properties in `metadata.json` |

`used-by/` lists what uses a resource. It is looked up only when you list it
(walks skip it) and ends with a note on what it searched:

- security group: network interfaces carrying it (named by owner), and groups whose rules refer to it
- subnet: the network interfaces in it (named by owner)
- IAM role: instance profiles holding it, Lambda functions running as it
- IAM instance profile: its instances

Names that are not valid path segments are escaped: `%2F` for `/`, `%` for an
empty segment.

## How it loads

- Commands read metadata on demand and reuse fresh results within `--ttl`. CloudFS checks the AWS caller identity before opening the cache. Profiles and role sessions share cached data only when they identify the same account and principal. Each emulator run has its own cache.
- Entering a region loads its Resource Explorer counts and global counts when available. CloudFS caches them for five minutes, independently of `--ttl`. With prefetch enabled, `shell` and `serve` also fetch counts for other enabled regions in the background. Use `clear` to discard cached counts and listings.
- After a successful create, CloudFS keeps the parent visible while AWS listings catch up.
- A directory can be too large to list to its end (`ls` loads ten pages; `ls --next` loads more). A glob, `find` or `grep -r` over it never answers "none" from the part it saw: a glob says `no match in the first 100 entries ..., and it has more`, `find` and `grep -r` say `only its first 100 entries were searched; it has more ...`, and all exit 2. For log groups a pattern with a literal start is answered by the service's own name search instead, whole.
- When a command's request budget runs out, it says so and stops; `find`, `grep -r`, `ls -R` and `tree` say how far they got (`stopped early: ...`, with a `-maxdepth` to rerun with). A directory they cannot list for another reason (denied, a failed API) is named and skipped, and they go on.

### Prefetch

In `shell` and `serve`, CloudFS reads ahead between commands. The default policy,
`--prefetch heat`, prioritizes reads near your current directory and recently
visited paths. Use `cloudfs shell --prefetch learned` or
`cloudfs serve --socket PATH --prefetch learned` to prioritize reads based on
what you usually open after visiting a directory and how much time each AWS
request could save. Learned starts in heat order and uses the session's own
history as it accumulates. Both policies refresh active directories.
Background reads pause during commands and stop after ten minutes of inactivity.
Use `--prefetch-rate N` to limit background requests per AWS service and region,
or `--prefetch-rate 0` to turn them off. Cloud Control has a separate limit of
two background requests per second across regions in each session.

In a multi-command `exec`, a directory visit can use up to five requests to
prepare for the next command. A single-command run skips read-ahead.

## Service API reads

For resource directories and `metadata.json`, CloudFS uses a service's own API
where supported. It falls back to Cloud Control when a native read fails, a
record does not fit its regional CloudFormation schema, or a nonempty listing
needs confirmation. Use `--service-apis off` to route these reads through
Cloud Control. This setting leaves [Resource Explorer discovery](#reading-ls)
enabled when an index is available. S3 object listings and CloudWatch metrics
still use their service APIs. Write operations use Cloud Control in both modes.

## Using a socket session

Use `serve` when several commands or processes need the same working directory.
The client can start the server and wait until it is ready. Run these from the
repository root in the same terminal:

```sh
sock="$(mktemp -d /tmp/cloudfs.XXXXXXXX)/cloudfs.sock"
uv run python -m cloudfs.client --socket "$sock" --start --serve --region us-east-1
uv run python -m cloudfs.client --socket "$sock" -- cd /global
uv run python -m cloudfs.client --socket "$sock" -- pwd
uv run python -m cloudfs.client --socket "$sock" --stop
```

The `pwd` command prints `/global`. Command output goes to stdout and prompts go
to stderr. Pass `--no-prompt` to silence prompts or `--budget N` to change one
command's budget. Place client options before the `--` that introduces the
command. Options after `--serve` configure a newly started server.

Use a socket path in a private directory, as in the example. On startup, CloudFS
can replace a stale socket. An existing file, symbolic link, or active listener
causes startup to stop.

The server handles one command at a time. After 30 idle minutes it unloads the
session and keeps listening. The next command restores the saved directory and
browsing state. Use the client's `--ping` to see the session ID and whether it
is loaded, and `--stop` to close the listener.

## Options

Pass startup options after `shell`, `exec`, or `serve`. The table lists all
16 public flags. Options for commands you run inside CloudFS are listed under
[Commands](#commands).

| Option | Commands | Default | What it does |
|---|---|---|---|
| `--profile NAME` | `shell`, `exec`, `serve` | AWS credential chain | Use a named AWS profile. |
| `--region REGION` | `shell`, `exec`, `serve` | `AWS_REGION`, then `AWS_DEFAULT_REGION`, then the configured region | Start in that region's directory. With no configured region, browsing starts at `/`. |
| `--aws-emu` | `shell`, `exec`, `serve` | Off | Use the emulator's local endpoint and credentials. Mutually exclusive with `--profile`. See [On the AWS Emulator](#on-the-aws-emulator). |
| `--json` | `shell`, `serve` | Off (text) | Print command results as JSON. |
| `--text` | `exec` | Off (JSON) | Print command results as text. |
| `--debug` | `shell`, `exec`, `serve` | Off | Show AWS calls and per-command summaries on stderr. |
| `--budget N` | `shell`, `exec`, `serve` | 200 | Limit the AWS requests a command can spend. A native resource read can group several calls into one budget unit. |
| `--ttl SECONDS` | `shell`, `exec`, `serve` | 60 | Set how long cached listings stay fresh. |
| `--prefetch heat\|learned` | `shell`, `serve` | `heat` | Choose how CloudFS prioritizes background reads. |
| `--prefetch-rate N` | `shell`, `serve` | 50 with service APIs on, 2 with them off | Set background requests per second per service and region. Use 0 to disable background reads. |
| `--service-apis on/off` | `shell`, `exec`, `serve` | `on` | Choose how CloudFS reads resource listings and records. See [Service API reads](#service-api-reads). |
| `--write` | `shell`, `exec`, `serve` | Off (read-only) | Enable local change planning and apply reviewed actions with `push`. |
| `--action-state DIR` | `shell`, `exec`, `serve` | `./action-state` in write mode | Choose where to keep planned changes. Requires `--write`. |
| `--session ID` | `exec`, `serve` | New session | Restore the browsing state for this exact ID. |
| `--socket PATH` | `serve` | Required | Listen for client commands on this Unix socket. |
| `--help` | `cloudfs`, `shell`, `exec`, `serve` | Off | Print usage and options. |

### Resuming a scripted session

A fresh `exec` emits a startup JSON object followed by one object per command.
If startup fails, `exec` reports the error and exits with code 2 before running any commands.
Save `output.session_id` from the startup object to continue later. For example,
with `jq` installed:

```sh
id=$(uv run cloudfs exec --region us-east-1 'cd /global' | jq -r 'select(.command == "startup") | .output.session_id')
uv run cloudfs exec --region us-east-1 --session "$id" --text pwd
```

The second command prints `/global`. With `--text`, a fresh session prints its
ID on stderr. Resume with the same AWS account and principal or the same emulator instance. Start a new session if an older saved session has no verified identity. Saved sessions
live under `$XDG_STATE_HOME/cloudfs/sessions` (default
`~/.local/state/cloudfs/sessions`). An unknown ID is an error.

An `exec` run returns the highest exit status of its commands: 0 for success,
1 for an empty selection (such as `grep` finding no match), or 2 for an error
or an incomplete search. The socket client returns the status of its command.

## S3 event notifications

For a general-purpose bucket, `ls -l s3/<bucket>/.notifications` discovers
its direct Lambda notification configurations. Each directory is named by
its escaped notification ID and contains `relationship.json` and a `target`
link. The JSON preserves event types, prefix/suffix filters and the exact
Lambda ARN, records the configuration fetch time, and states that downstream
changes are unknown. This describes configured routing, not verified delivery.

```text
ls -l s3/releases/.notifications
cat s3/releases/.notifications/deploy/relationship.json
readlink s3/releases/.notifications/deploy/target
```

Unqualified Lambda targets in the current account link to their function
paths. Qualified targets (aliases or versions) and other-account targets remain
exact ARN links, which CloudFS does not traverse. The listing reports SNS/SQS
notification counts and whether EventBridge is enabled, but does not follow
those routes. An empty listing means no direct Lambda notification was found,
not that the bucket cannot trigger other activity. Permission failures remain
errors. Directory and table buckets do not expose this directory.

Notification discovery is lazy: ordinary bucket listings and recursive walks
make no notification requests. An explicit visit makes one
`GetBucketNotificationConfiguration` request, then uses the normal listing
TTL. Use `ls --refresh s3/<bucket>/.notifications` to read it again. No Lambda
code or object contents are read, and no downstream modification links are inferred.

## Development

Run the offline tests with `uv run pytest -q`. See the [development guide](docs/development.md) for test commands and the [architecture guide](docs/architecture.md) for how reads and writes work.
