# CloudFS architecture

CloudFS reads resource metadata as you browse. The read engine caches listings
and resource records in a SQLite index shared by sessions that use the same
index path. Renderers format the resulting views without calling AWS. See
[Write mode](#write-mode) for the path from a planned change to a Cloud Control request.

## AWS to local FS

```mermaid
flowchart LR
    subgraph AWS[AWS]
        CC[Cloud Control / native APIs]
        RE[Resource Explorer]
    end

    CC -->|listings + metadata| Read[Read engine]
    Read --> State[(SQLite index)]
    RE -->|regional counts| State
    State --> FS[Local virtual FS]

    Ahead[Prefetch between commands] -.-> Read
```

Solid arrows show how listings and resource metadata reach the virtual
filesystem. The dotted arrow shows reads that prepare for later commands.

- **Discovery** checks fresh listings first. A regional listing can hide types the index reports as empty or does not cover. Listing a service, walking the tree or expanding a wildcard checks uncovered types directly. A recent nonempty listing or create prevents a lagging negative index result from hiding the directory.
- **Resource Explorer** (`explorer.py`) queries only regions returned by `ListIndexes` and uses the aggregator for global types. It groups resource types into filters that fit each `ListResources` request. Pagination and retries for unseen types can require more requests. Partial results yield lower bounds or unknown counts. Resource records still come through the read engine.
- **Look-ahead** reads the first page of child directories between commands in `exec`. In `shell` and `serve`, the background scheduler chooses what to fetch and refresh based on activity and cache age.

`serve.py` listens on a Unix socket and runs one client command at a time
on the main thread. A disconnect interrupts that client's command. Each
command has its own request budget. After 30 idle minutes the server saves
the browsing state and releases the loaded session. It keeps the socket open
and restores the session when the next command arrives.

## Who owns what

| Component | Owns | Must not |
|---|---|---|
| CLI / Shell / commands | parsing, cwd, budgets, orchestration, output | duplicate read or cache policy |
| VFS (`vfs.py`) | `Ctx` for nodes; path resolution; `listing` dispatch (static → Discovery, dynamic → reader); `listing_cost`; `directory_view` / `file_view`; `stat`, `readlink` | format text or JSON |
| Discovery (`discovery.py`) | region and service listings, visibility of empty and unindexed directories | read listings except through the reader; format output |
| Resource Explorer (`explorer.py`) | index availability, type mappings, regional and global count snapshots | create indexes or fetch resource records |
| ReadEngine (`reader.py`) | dynamic listings, pagination, the freshness rule, invalidation, resource/document reads, state updates, prefetch reads | render output |
| Nodes / service adapters | AWS-specific reads, resource definitions, link rules, returned observations | write generic listing, resource or document records; compare scan or record timestamps |
| Index (`index.py`) | SQLite persistence, atomic commits, conditional appends, read snapshots, epochs | make AWS requests or choose wording |
| Projection (`projection.py`) | counts, status, visibility, provenance from the index; a record's note by its stored resource type | call AWS, resolve nodes, infer types from paths |
| Views (`views.py`) | detached directory/file values shared by renderers | hold clients, nodes or store handles |
| Relations (`relations.py`) | `rel`: known relationships, matched in the cached records when asked (ids, type names, link definitions, a listed `used-by/`) | store anything, resolve a node, make a request (it runs under a zero budget), add a link |
| Renderer (`render.py`) | text/JSON formatting; document text that grep searches | touch VFS, SQLite or AWS |
| Look-ahead (`prefetch.py`) | first-page reads of child directories between exec commands | keep its own scan-and-store code |
| Background scheduler (`scheduler.py`, `learned.py`, active in shell and serve) | ranks due reads by nearness to recent activity (`nearby`) or learned demand (`learned`), reads nothing with `off`, refreshes active directories, and enforces rates per service and region on its worker pool; takes look-ahead's place in the session | read or store except through the reader; run inside a command |
| Guard (`guard.py`) | the read allowlist, the write set and the per-thread write scope, request budgets, live debug events | allow an operation that nothing declared |
| Write mode (`write/`, only with `--write`) | planned actions and their files, the offline check, Cloud Control's three writes, the wait and the read-back | be imported by the read side; send outside `push`; touch the index except through `Ctx.changed` |

The index also stores S3 bucket-resolution facts and the CloudTrail streams
used by `history`. Regional CloudFormation schemas have a separate file cache
under `type-schemas/<identity>/<region>/` in the CloudFS cache directory. `registry.py`
reuses those files for up to 24 hours on live AWS. Emulator sessions fetch
schemas from their own endpoint. Path resolution can make AWS reads for links,
bucket kinds and metric namespaces.

## A listing, end to end

```mermaid
sequenceDiagram
    actor User
    participant Cmd as ls command
    participant VFS
    participant Reader as ReadEngine
    participant Provider as Node / adapter
    participant AWS as Guarded AWS client
    participant Store as SQLite Index
    participant Proj as Projection
    participant Render as Renderer

    User->>Cmd: ls -l PATH
    Cmd->>VFS: resolve PATH, listing(node)
    Note over VFS: a static node (region, service) is listed by Discovery instead
    VFS->>Reader: listing(node, mode, pages)
    Reader->>Store: cached scan fresh? (is_fresh)
    alt missing, stale, refresh or next
        Reader->>Provider: scan(ctx, token)
        Provider->>AWS: allowlisted metadata requests
        AWS-->>Provider: responses
        Provider-->>Reader: Page with observations
        Reader->>Store: commit page and observations atomically
    else fresh, or cached mode
        Note over Reader,Store: no AWS request
    end
    Reader->>Store: read the loaded listing
    Reader-->>Cmd: Listing (through VFS)
    Cmd->>VFS: directory_view(node, listing)
    VFS->>Proj: prepare the view
    Proj->>Store: one read snapshot of known facts
    Proj-->>Cmd: detached DirectoryView (through VFS)
    Cmd->>Render: format as text or JSON
    Render-->>Cmd: output
    Cmd-->>User: Result, printed by the Shell
```

`cat` takes the same read path, then formats the document. `find`, `ls -R`,
`grep` and globs drive the VFS step by step. Look-ahead uses the same reader
and renders nothing.

`rel` has no read path of its own. The command reads the resource it names
through the reader, as `ls` does; then `Relations.view` scans the index's
records under one snapshot and a request budget of zero, and returns a
detached view the renderer formats. Nothing is written, so there is no
relationship state to keep in step with the records.

## Freshness

- **Listings and records.** `ReadEngine.is_fresh`: within the TTL (60 s, `--ttl`) and, for
  a listing derived from another record, no older than `Node.valid_since`.
  Providers, link collections and look-ahead call `fresh_scan` /
  `fresh_resource` instead of comparing timestamps; a read another read
  depends on uses `ensure`.
- **Discovery.** Resource Explorer snapshots expire after five minutes and
  transient failures after 30 seconds, independently of `--ttl`. A regional
  `ls --refresh` bypasses these snapshots. S3 bucket-resolution facts have
  their own TTLs.
- **Checked on read.** Freshness is checked when data is read, so a cached view may show stale data.
- **Kept fresh.** In long-lived sessions the background scheduler refreshes pinned directories as they reach 80% of the listing TTL.
- **Modes.** `visit` scans unless fresh. `cached` never scans, even for more
  pages. `refresh` always rescans. `next` (`ls --next`) follows the saved
  token, even after expiry. A rescan that fails transiently keeps the last
  listing, marked stale, and text says so in a last `…` line.
- **Pages.** A listing expires with its oldest loaded page; an append never
  renews older pages. After `--next` past expiry the listing is marked stale
  (a last `…` line in text, `stale` in JSON); a visit or `--refresh`
  revalidates. Resource and document observations keep their own timestamps.
- **Shared writers.** An append is stored only while the listing still ends
  at the token it was read with. If a look-ahead thread or another
  `cfs exec` on the same file already stored that page or restarted the
  scan, the page and its observations are dropped, and loading continues from
  the current token for at most twice the requested pages of requests. Write
  transactions use `BEGIN IMMEDIATE`, so the check holds across processes.
  Opening is serialised by an `flock` on `<file>.lock`, so processes starting
  together on a new file wait instead of crashing.

## Write mode

A session started with `--write` gets nine more commands from
`src/cloudfs/write/`. Planning can read resource schemas and current settings
from AWS. The resulting actions stay on disk until `push` sends them.

```mermaid
flowchart LR
    Plan[new / update / cp / rm / undo] -->|record + YAML file| State[(action-state<br/>directory)]
    Editor[edit N, or any editor] --> State
    State --> Check{check}
    Check -->|draft| State
    Check -->|valid| Push[push]
    Push -->|Create / Update /<br/>DeleteResource| CC[Cloud Control]
    CC -->|progress events,<br/>read-back| State
    Push -.->|Ctx.changed| Index[(SQLite index)]
```

- **Plan** only reads. `write/target.py` resolves the path with `VFS.resolve`;
  the engine reads the type's schema and, for `update`, `cp` and `rm`, the
  resource (`GetResource`), then stores a record and one editable file in the
  action-state directory, which is outside the CloudFS tree and the index.
- **Check** (`engine.check`) decides `draft` or `valid` without sending the
  action. `status` and `push` run it again on any file that changed.
- **Push** reads the record again under the plan's lock, re-reads the
  resource an update or a delete was planned from (stale: not sent), saves a
  client token, sends, waits and reads the resource back. The action ends
  `rejected`, `succeeded` or `failed`, or stays `accepted` past the timeout.
  A send that got no answer stays `valid` and keeps its token. When a write ends, `Ctx.changed(path)` drops what the
  index cached at and below the path. Look-ahead does not resume after a
  command that wrote.

Three layers keep a read-only session read-only, and keep reads from writing
in a write session:

| Layer | What holds | Where |
|---|---|---|
| Not loaded | only `cli.build` imports `cloudfs.write`, and only with `--write`; a read-only shell knows the nine names from a tuple (`commands.WRITE_NAMES`) | `cli.py` |
| Not allowed | `Guard(writes=...)` is empty in a read-only session; in a write session it holds exactly `CreateResource`, `UpdateResource` and `DeleteResource`, and `GetResourceRequestStatus` joins the read allowlist | `guard.py`, `write/__init__.py` |
| Write scope | The shell opens a thread-local write scope for `push`. Nested read scopes, pool workers and prefetch reads run with read-only permissions. | `shell.py`, `vfs.py`, `guard.py` |

`tests/test_write_isolation.py` checks each layer. The guard logs a write's
`DesiredState` and `PatchDocument` as a length, not as text, because a
password may be in them. `--debug` tags a call made in the write scope
`write`.

## Guarantees

- **Unknown is not empty.** A directory that CloudFS could not read, or was
  denied access to, is never shown as empty.
- **One resource record.** Links and resource-backed files reuse it;
  `metadata.json` is never stored as a separate document.
- **Atomic.** A page commits with its resource, document and fact
  observations; a resource read with its related records. Failures roll back.
- **Stable rendering.** A view is detached from SQLite and from its listing;
  formatting never reads changing state.
- **Bounded.** Budgets, phase logging, cancellation and the session pool apply
  to commands, traversal and speculative reads. A speculative read never
  commits a page the budget cut short.
- **Late writes do not undo `clear`.** `clear` starts a new epoch. A write from an older epoch
  is dropped with its observations. A transient refresh failure keeps the
  previous listing rather than showing an empty directory.
- **Read-only unless `--write`.** The guard and allowlist refuse mutations and
  body reads. A write session adds only Cloud Control's three writes, sent
  only by `push`; body reads and native service writes are refused there too.
- **Every write is planned first.** A write is saved as a file on disk,
  checked, and then sent with a client token that was saved before the call,
  so a retry is the same request.
- **Undo uses the same engine.** It is a fifth planning command. `undo N`
  (`write/undo.py`) reads the same records as a history of completed
  operations (`write/history.py`: before, after, what depends on what), with
  the identity of each resource across deletion and recreation
  (`write/identity.py`), and stages ordinary `rm`, `new` and `update` actions
  in the order they must run. It sends nothing, and `push` sends them.

Code: start with `vfs.py`, `discovery.py`, `reader.py`, `index.py`,
`projection.py`, `views.py` and `render.py` in `src/cloudfs/`; for write mode,
`write/engine.py` and `write/store.py`, then `write/undo.py`. Recipes and tests:
[development.md](development.md).
