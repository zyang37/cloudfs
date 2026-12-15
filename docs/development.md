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

`tests/regression/` runs real commands on a made-up account and compares the text,
JSON and exit status with the output saved in `tests/regression/golden/`, one folder per case. It is part of
the offline suite. To run it alone, use `uv run pytest -q tests/regression`.

- **A test fails:** the failure shows what changed. Fix the code, or if you meant the change, run `uv run pytest -q tests/regression --update-golden` and review the diff in `golden/` before committing it.
- **A bug is fixed:** add a folder to `golden/` with a `commands.txt` that shows the fixed behavior, one command per line, then save its output with `--update-golden`.
- **A case needs new AWS data:** add it to `account.py`. These tests never use AWS: a network connection, or a request `account.py` has no answer for, fails the case.

Write mode, `history` and background prefetch are not covered here. They have their own tests.

### Performance tests

`tests/perf/` measures CloudFS on a made-up account, without AWS. It takes a few minutes, so it
runs only when asked:

```sh
uv run pytest -q tests/perf --perf
```

| File | Measures | Fails when |
|---|---|---|
| `test_requests.py` | AWS requests per command, in a small and a large account | a command sends more than its baseline: any increase up to 19 requests, over 5% above that |
| `test_waiting.py` | time spent waiting on AWS, when every request takes 50 ms | it is over 25% above the baseline, plus half a request |
| `test_hit_rate.py` | how often prefetch has the answer ready, and the requests it spends | the hit rate drops more than 2 points, or background requests rise more than 10% |
| `test_own_cost.py` | CloudFS's own time, start, memory and cache size | time grows much faster than the directory, or a long session keeps growing |

The numbers are printed at the end of each run. Seconds and megabytes depend on the machine, so
they are only printed. The rest is compared with `tests/perf/baseline.json`.

After an intended change, or an improvement worth keeping, run with `--perf --update-baseline` and
review the diff. The limits are in `tests/perf/conftest.py`.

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
