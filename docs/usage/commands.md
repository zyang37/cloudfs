# Commands

These commands run inside a session: at the `shell` prompt, as arguments to
`exec`, or through a [socket session](socket-sessions.md). For sample output, see
[Examples](../examples/index.md). For the options that start a session, see
[Options](options.md).

| Command | What it does |
|---|---|
| `ls [-l] [-a] [-R] [-d] [PATH...]` | [List a directory](#ls) |
| `cd [PATH|-|~]` | [Change directory](#cd) |
| `pwd` | Print the working directory, which is always a real path |
| `tree [-L LEVELS] [-d] [-a] [--limit N] [PATH...]` | [Show several levels as a tree](#tree) |
| `cat PATH...` | [Print a configuration, an object's metadata or a metric](#cat) |
| `stat PATH...` | [Print a resource's type, identifier and ARN](#stat) |
| `find [PATH...] [-name GLOB] [-type d|f|l] [-maxdepth N]` | [Search by name](#find) |
| `grep [OPTION...] PATTERN [PATH...]` | [Search inside configurations](#grep) |
| `readlink PATH` | Print where a link points |
| `rel [-a] [PATH]` | [List known relationships](#rel) |
| `history [-l] [PATH] [--since 24h]` | [List recorded cloud actions](#history) |
| `whoami` | Print the account and home region |
| `clear` | Clear the screen and discard every cached result |
| `help [COMMAND]` | List the commands, or show one. `ls --help` works too |
| `exit` or `quit` | Leave the interactive shell |

A session started with `--write` adds the
[write commands](../write-mode/index.md#write-commands).

## For every command

- Add `--json` for JSON, or `--debug` to see the command's AWS calls.
- Quote globs; CloudFS expands them itself. `ls -l '/*/sqs'` lists the queues in
  every region.

## `ls`

Lists a directory. `ll` is short for `ls -l`. [Examples](../examples/ls.md)

| Option | Effect |
|---|---|
| `-l` | Show details |
| `-a` | Show hidden entries |
| `-R` | List everything below the directory |
| `-d` | List the directory itself, not its contents |
| `--next` | Load more pages of a long listing |
| `--refresh` | List again from AWS |

[Reading `ls`](reading-ls.md) explains the counts and notes it prints.

## `cd`

Changes directory. [Examples](../examples/cd.md)

| Argument | Goes to |
|---|---|
| `PATH` | That directory. Entering a link takes you to its target |
| `-` | The previous directory |
| `~` or none | Your home region |

## `tree`

Prints what is below a directory, three levels deep. [Examples](../examples/tree.md)

| Option | Effect |
|---|---|
| `-L LEVELS` | Set the depth |
| `-d` | Show directories only |
| `-a` | Show hidden entries |
| `--limit N` | Show up to N entries of each directory (default 20; `0` shows all) |

Each name has the details `ls -l` gives it. Links are shown but not followed.
Opening a resource takes one request unless it is cached. If the
[budget](loading.md#request-budget) runs out, whatever was not read is marked
`[not listed]` and `tree` exits 2.

## `cat`

Prints JSON: a resource's configuration, an S3 object's metadata (never its body), or
a metric. `cat RESOURCE` prints the resource's `metadata.json`.
[Examples](../examples/cat.md)

| Option | Effect |
|---|---|
| `--refresh` | Read again from AWS |

These options apply to [metrics](../examples/metrics.md):

| Option | Effect |
|---|---|
| `--since 15m` | Cover this long, up to now |
| `--start T`, `--end T` | Cover a time window, as ISO 8601 times |
| `--period 60` | Seconds between values |
| `--stat Average` | Which statistic to print |

## `stat`

Prints the type, link target, identity (type, identifier, ARN) and entry count.
[Examples](../examples/stat.md)

## `find`

Searches by name, starting with your home region if you give no path.
[Examples](../examples/find.md)

| Option | Effect |
|---|---|
| `-name GLOB` | Match the name, Name tag or ARN name |
| `-iname GLOB` | The same, ignoring case |
| `-type d|f|l` | Match only directories, files or links |
| `-maxdepth N` | Go at most N levels down |

`find` exits 2 if a directory was too large to search completely, or if a start path
cannot be searched. It reports that path (`skipped` in JSON) and still searches the
others.

## `grep`

Runs GNU grep over the text `cat` prints. [Examples](../examples/grep.md)

| Option | Effect |
|---|---|
| `-r` | Search directories |
| `-R` | Search directories and follow links |
| `-i` | Ignore case |
| `-w` | Match whole words |
| `-v` | Select lines that do not match |
| `-E`, `-F` | Read the pattern as an extended regex, or as plain text |
| `-n` | Show line numbers |
| `-l` | Show only the names of matching files |
| `-c` | Count matching lines |
| `-A N`, `-B N`, `-C N` | Show N lines after, before or around a match |
| `--include GLOB` | Search only files whose name matches |

`grep --help` lists the rest.

## `rel`

Lists the known relationships of a resource or a resource type: what it refers to,
what refers to it, and the rules about its type. [Examples](../examples/rel.md)

| Option | Effect |
|---|---|
| `-a` | Print every row, not only the first 100 |

`SOURCE` is where the reference appears: a `metadata.json`, a link, or `used-by/`.

`rel` reads only the resource you name. It finds the rest in metadata that was already
read: ids and ARNs of other resources, names of resource types, links, and any
`used-by/` you have listed. So the output ends with `(known relationships only)`.

## `history`

Lists the successful cloud actions CloudTrail recorded for a resource, type, service or
region, newest first. [Examples](../examples/history.md)

| Option | Effect |
|---|---|
| `-l` | List every resource each action touched |
| `--since 24h`, `--until T` | Set the time range |
| `--action A` | Match the action, such as `'Delete*'` |
| `--user U` | Match the user |
| `--interface I` | Match the interface, such as `terraform` |
| `--scope region|service|type|resource` | Widen PATH to that level |
| `--failed` | Include failed attempts |
| `--limit N` | Show N rows (default 20) |
| `--next` | Read the next 100 events |
| `--refresh` | Read again. Otherwise a result is kept for three minutes |

## In the interactive shell

The shell keeps the last 1,000 commands you typed, in
`$XDG_STATE_HOME/cloudfs/history` (default `~/.local/state/cloudfs/history`).

Output taller than the window opens in `$PAGER` (`less` by default). Set `PAGER=`
(empty) to print it instead.
