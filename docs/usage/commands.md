# Commands

These commands run inside a session: at the `shell` prompt, as arguments to
`exec`, or through a [socket session](socket-sessions.md). For the options
that start a session, see [Options](options.md). A session started with
`--write` adds the [write commands](../write-mode/index.md#write-commands).

| Command | Notes |
|---|---|
| `ls [-l] [-a] [-R] [-d] [PATH...]` | `-l` details; `-a` hidden entries; `-R` recursive; `-d` the directory itself; `--next` more pages; `--refresh` list again |
| `cd [PATH|-|~]` | `~` or nothing: your home region; `-`: back; a link takes you to its target |
| `cat PATH... [--since 15m --period 60 --stat Average] [--start T --end T]` | configuration, object metadata (never the body) or a metric, as JSON; `cat RESOURCE` prints the resource's `metadata.json`; `--start`/`--end` give a metric's window as ISO 8601 times; `--refresh` reads again |
| `tree [-L LEVELS] [-d] [-a] [--limit N] [PATH...]` | what is below PATH as a tree, three levels deep (`-L`): from `/` regions, services and types; from a region, down to the resources' names; from a type, each resource with its files and where its links point (links are never followed). Beside a name, what `ls -l` says of it. A long directory shows its first 20 entries and how many more there are (`--limit N`, `0` for all); `-d` directories only. Opening a resource reads its record (one request, none when cached). When the budget runs out, what was not read is marked `[not listed]` and tree exits 2 |
| `find [PATH...] [-name GLOB] [-iname GLOB] [-type d|f|l] [-maxdepth N]` | breadth-first, home region first; `-name` also matches Name tags and ARN names; exits 2 when a directory was too large to search whole, or when one of several start paths cannot be searched: that path gets its own error line, the others are still searched (JSON: `skipped`) |
| `grep [-r|-R] [-i] [-n] [-l] [-c] [-v] [-w] [-E|-F] [-A/-B/-C N] [--include GLOB] PATTERN [PATH...]` | GNU grep over what `cat` prints; `-R` also follows links; `grep --help` |
| `pwd` | the working directory (always a real path) |
| `stat PATH...` | type, link target, identity (type, identifier, ARN), entry count |
| `readlink PATH` | where a link points |
| `rel [-a] [PATH]` | the known relationships of a resource or a resource type directory (default: here), one a row: `FROM`, `REFERENCE TO`, `SOURCE` (where the reference shows: a `metadata.json`, a link, or `used-by/`). What it refers to, what refers to it, and the rules about its type, found in the metadata already read: a value that is another resource's id or ARN, a value that names a resource type, every link under the resource, and what its `used-by/` has listed. It reads the resource it names and nothing else, so it ends with `(known relationships only)`; `-a` prints every row past the first 100 |
| `history [-l] [PATH] [--since 24h] [--until T] [--action A] [--user U] [--interface I] [--limit N] [--failed] [--next]` | the successful cloud actions CloudTrail recorded for the resource, type, service or region at PATH (default: here), newest first, 20 at a time: time, action, user, interface, resource (`-l`: every resource touched); `--scope region|service|type|resource` cuts PATH, or the working directory, to that level; `--failed` adds failed attempts; `--next` reads the next 100 events; a read is kept three minutes, `--refresh` reads again |
| `whoami` | the account and home region |
| `clear` | clear the screen and drop every cached result |
| `help` | list the commands available in this session |
| `exit` or `quit` | leave the interactive shell |

Add `--json` to any command for JSON, or `--debug` to see its AWS calls.
Quote globs; CloudFS expands them itself. `ls -l '/*/sqs'` lists the queues
in every region.
