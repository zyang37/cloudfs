# Commands

These commands run inside a session: at the `shell` prompt, as arguments to
`exec`, or through a [socket session](socket-sessions.md). For the options
that start a session, see [Options](options.md). A session started with
`--write` adds the [write commands](../write-mode/index.md#write-commands).
The `shell` keeps the last 1,000 commands you typed between sessions, in
`$XDG_STATE_HOME/cloudfs/history` (default `~/.local/state/cloudfs/history`).
On a terminal, output taller than the window opens in `$PAGER` (`less` by
default); set `PAGER=` (empty) to print it instead.

| Command | Notes |
|---|---|
| `ls [-l] [-a] [-R] [-d] [PATH...]` | `-l` details; `-a` hidden entries; `-R` recursive; `-d` the directory itself; `--next` more pages; `--refresh` list again |
| `cd [PATH|-|~]` | With `~` or no argument, goes to your home region. `-` goes back to the previous directory. Entering a link takes you to its target. |
| `cat PATH... [--since 15m --period 60 --stat Average] [--start T --end T]` | Prints a resource's configuration, an object's metadata (never its body) or a metric, as JSON. `cat RESOURCE` prints the resource's `metadata.json`. For a metric, `--start` and `--end` set the time window as ISO 8601 times. `--refresh` reads it again. |
| `tree [-L LEVELS] [-d] [-a] [--limit N] [PATH...]` | Prints what is below PATH as a tree, three levels deep unless you set `-L`. From `/`, that covers regions, services and types. From a region, it reaches the resources' names. From a type, it shows each resource with its files and where its links point; links are never followed. Each name has the details `ls -l` gives it. A long directory shows its first 20 entries and how many more there are; `--limit N` changes that, and `0` shows all. `-d` shows directories only. Opening a resource reads its record, which takes one request unless it is cached. If the budget runs out, whatever was not read is marked `[not listed]` and `tree` exits 2. |
| `find [PATH...] [-name GLOB] [-iname GLOB] [-type d|f|l] [-maxdepth N]` | Searches breadth-first, starting with your home region. `-name` also matches Name tags and ARN names. It exits 2 if a directory was too large to search completely, or if one of several start paths cannot be searched. That path gets its own error line (`skipped` in JSON), and the other paths are still searched. |
| `grep [-r|-R] [-i] [-n] [-l] [-c] [-v] [-w] [-E|-F] [-A/-B/-C N] [--include GLOB] PATTERN [PATH...]` | Runs GNU grep over the text `cat` prints. `-R` also follows links. See `grep --help`. |
| `pwd` | Prints the working directory, which is always a real path. |
| `stat PATH...` | Prints the type, link target, identity (type, identifier, ARN) and entry count. |
| `readlink PATH` | Prints where a link points. |
| `rel [-a] [PATH]` | Lists the known relationships of a resource or a resource type directory (the working directory by default), one per row, in the columns `FROM`, `REFERENCE TO` and `SOURCE`. `SOURCE` is where the reference appears: a `metadata.json`, a link, or `used-by/`. The rows cover what the resource refers to, what refers to it, and the rules about its type. `rel` finds them in metadata that was already read: a value that is another resource's id or ARN, a value that names a resource type, every link under the resource, and whatever its `used-by/` has listed. It reads only the resource it names, so the output ends with `(known relationships only)`. Only the first 100 rows are printed unless you add `-a`. |
| `history [-l] [PATH] [--since 24h] [--until T] [--action A] [--user U] [--interface I] [--limit N] [--failed] [--next]` | Lists the successful cloud actions CloudTrail recorded for the resource, type, service or region at PATH (the working directory by default), newest first, 20 at a time. Each row has the time, action, user, interface and resource; `-l` lists every resource the action touched. `--scope region|service|type|resource` cuts PATH, or the working directory, back to that level. `--failed` adds failed attempts. `--next` reads the next 100 events. A result is kept for three minutes; `--refresh` reads it again. |
| `whoami` | Prints the account and home region. |
| `clear` | Clears the screen and discards every cached result. |
| `help [COMMAND]` | Lists the commands available in this session. `help ls`, like `ls --help`, shows one command. |
| `exit` or `quit` | Leaves the interactive shell. |

Add `--json` to any command for JSON, or `--debug` to see its AWS calls.
Quote globs; CloudFS expands them itself. `ls -l '/*/sqs'` lists the queues
in every region.
