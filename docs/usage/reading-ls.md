# Reading `ls`

In a region, `ls` uses the account's AWS Resource Explorer index, if there is
one, instead of listing each resource type. CloudFS checks for indexes with
`resource-explorer-2:ListIndexes` and reads them with
`resource-explorer-2:ListResources`. If the region has no index or the
request fails, CloudFS checks directories directly. On the emulator,
CloudFS always checks directories directly.

See [AWS Resource Explorer setup](../getting-started/installation.md#aws-resource-explorer)
to enable indexing across Regions.

## Hidden directories

Use `ls -la` to see hidden directories and why they were hidden. An
`empty (index)` label means the index reported no resources. A
`not indexed` label means the index does not cover that type. Both can
hide resources, especially after a change or with a filtered AWS view.
Use `ls --refresh` to bypass the index or name a resource type directly,
for example `ls /us-east-1/ec2/instances`. Fresh listings take precedence.
In `shell` and `serve`, background reads list `not indexed` directories, so
some of them appear in a later `ls`; until then, plain `ls` ends with a note
saying how many have not been looked in yet.

## Counts

- `(index)`: the count comes from Resource Explorer.
- `at least 4 items`: the count is partial.
- `not checked`: the command ran out of requests before it reached the directory. The directory stays visible.

## Incomplete or old listings

If a listing is incomplete or out of date, its last line starts with `…`:

- `… more entries not loaded (showing the first N; ls --next for more)`
- `… listed up to 2m ago, so it may be out of date; ls --refresh lists it again` (`ls --next` carried on from expired pages)
- `… could not list it again (<error>); showing what was listed 2m ago` (a re-read failed)

`--json` lists every loaded entry (hidden ones flagged) and reports the same
in its `stale`, `error` and `more` fields.
