# Developing CloudFS

From the repository root, run `uv sync` to install CloudFS and its test
dependencies. The project pins Python 3.13 for development and supports
Python 3.12 or later.

## Tests

Run `uv run pytest -q` for the offline suite. Unit tests use fake AWS clients.
Integration tests use small AWS response fixtures to exercise browsing, output, session
restore, and the Unix socket client. Run the cross-region queue and S3 browsing tests with
`uv run pytest -q tests/test_cli_browsing.py`.

The optional read-only AWS checks use the configured AWS credentials and region.
Run them with `uv run pytest --online -m online`. The emulator undo test
starts its own local emulator if `aws-emulator` is on `PATH` or
`AWS_EMULATOR_BIN` points to the executable. Pytest skips that test when the
binary is unavailable.

### Regression tests

`tests/regression/` runs real commands on a made-up account and compares the text, JSON
and exit status with saved output. Each folder in `tests/regression/golden/` is one case.
These tests are part of the offline suite. To run them alone, use
`uv run pytest -q tests/regression`.

When a test fails, it shows which lines changed. Fix the code, or if you meant to change
the output, save the new version and review the diff in `golden/`:

```sh
uv run pytest -q tests/regression --update-golden
```

When you fix a bug, add a case for it. Create a folder in `golden/` with a `commands.txt`
that shows the fixed behavior, one command per line, then save its output with the command
above. If it needs AWS data the account does not have, add that to
`tests/regression/account.py`. A case fails if it opens a network connection or sends a
request the account cannot answer.

Write mode, `history` and background prefetch have their own tests.

### Performance tests

Run `uv run pytest -q tests/perf --perf`. These tests use a made-up account, never AWS.

| Test | What it checks |
|---|---|
| `test_requests.py` | How many AWS requests each command sends |
| `test_waiting.py` | How long commands wait on AWS, and whether requests run in parallel |
| `test_hit_rate.py` | How often prefetch has the answer ready, and how many requests it uses |
| `test_own_cost.py` | CloudFS's own speed on large directories, startup time, and memory in long sessions |

After an intended change, add `--update-baseline` to save the new numbers, and review the diff.

## Linting

Run `uv run ruff check` to lint the code, and `uv run ruff check --fix` to apply
safe fixes. The rules are in `.github/ruff.toml`. When a line needs an exception, add a
`noqa` comment with the rule code and the reason. The project does not use
`ruff format`.

## Code layout

| Change | Start here | Verification |
|---|---|---|
| CLI options and session startup | `src/cloudfs/cli.py` | `tests/test_cli.py`, `tests/test_serve.py` |
| Browsing commands | `src/cloudfs/commands/`, `src/cloudfs/shell.py` | `tests/test_commands.py` |
| Resource types and relationships | `src/cloudfs/services/`, `src/cloudfs/nodes.py` | `tests/test_services.py` and the service-specific tests |
| Directory discovery | `src/cloudfs/explorer.py`, `src/cloudfs/discovery.py` | `tests/test_explorer.py`, `tests/test_hidden.py` |
| Cache and read-ahead | `src/cloudfs/reader.py`, `src/cloudfs/index.py`, `src/cloudfs/prefetch.py`, `src/cloudfs/scheduler.py`, `src/cloudfs/learned.py` | `tests/test_reader.py`, `tests/test_prefetch.py`, `tests/test_heat_prefetch.py` |
| Staging, applying and undoing writes | `src/cloudfs/write/` | `tests/test_write_*.py` |

For each new resource type, add a mapping to `explorer.TYPES` or explain its absence in `explorer.NOT_INDEXED`.
Register each read operation on its service definition. Keep all mutations in
the write package and send them through the Cloud Control client during
`push`. Run `tests/test_write_isolation.py` when changing the guard or write
path. See the [architecture guide](architecture.md) for the request flow.
