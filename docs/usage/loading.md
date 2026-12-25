# Caching and prefetch

## Cache

CloudFS reads metadata when a command needs it and reuses results that are newer
than `--ttl`. Before it opens the cache, it checks the AWS caller identity.
Profiles and role sessions share cached data only if they have the same account
and principal. Each emulator run has its own cache.

The cache is in `$XDG_CACHE_HOME/cloudfs` (default `~/.cache/cloudfs`). Only your user
can open that directory. You can delete it when no session is running.

When you enter a region, CloudFS loads the region's Resource Explorer counts and
the global counts, if available, and caches them for five minutes regardless of
`--ttl`. With prefetch on, `shell` and `serve` also load counts for the other
enabled regions in the background. `clear` discards cached counts and listings.

After a create succeeds, CloudFS shows the parent directory even if AWS listings
do not include the new resource yet.

## Large directories

`ls` loads up to ten pages, and `ls --next` loads more. If a command
searches a directory that has more pages than it read, it says so and exits 2:

- A glob with no match prints `no match in the first 100 entries ..., and it has more`.
- `find` and `grep -r` print `only its first 100 entries were searched; it has more ...`.

Log groups are an exception. If a pattern starts with literal text, CloudFS uses
CloudWatch Logs' own name search, which covers every log group.

## Request budget

Each command can send a limited number of AWS requests (`--budget`). When it
reaches the limit, it stops and says so. `find`, `grep -r`, `ls -R` and `tree`
also print how far they got (`stopped early: ...`) and suggest a `-maxdepth` for
the next run. If they cannot list a directory for another reason, such as denied
access or an API error, they name it, skip it and continue.

## Prefetch

In `shell` and `serve`, CloudFS reads ahead between commands. The default policy,
`--prefetch near`, prioritizes directories near your current directory and the
paths your last commands named. Use `cfs shell --prefetch learned` or
`cfs serve --socket PATH --prefetch learned` to prioritize reads based on
what you usually open after visiting a directory and how much time each AWS
request could save. `learned` starts with the same order as
`near` and adjusts as the session builds up history. Both policies refresh active directories.
Background reads pause during commands and stop after ten minutes of inactivity.
Use `--prefetch off` to turn background reads off, or `--prefetch-rate N` to
limit background requests per AWS service and region. Cloud Control has a separate limit of
two background requests per second across regions in each session.

In a multi-command `exec`, a directory visit can use up to five requests to
prepare for the next command. A single-command run skips read-ahead.

## Service API reads

For resource directories and `metadata.json`, CloudFS uses a service's own API
where supported. It falls back to Cloud Control when a native read fails, a
record does not fit its regional CloudFormation schema, or a nonempty listing
needs confirmation. Use `--service-apis off` to route these reads through
Cloud Control. This setting leaves [Resource Explorer discovery](reading-ls.md)
enabled when an index is available. S3 object listings and CloudWatch metrics
still use their service APIs. Write operations use Cloud Control in both modes.
