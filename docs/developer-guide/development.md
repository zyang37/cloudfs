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

## Linting

Run `uv run ruff check` to lint the code, and `uv run ruff check --fix` to apply
safe fixes. The rules are in `.github/ruff.toml`. When a line needs an exception, add a
`noqa` comment with the rule code and the reason. The project does not use
`ruff format`.

## Documentation

The user documentation lives in `docs/` and is built into a site with
[MkDocs](https://www.mkdocs.org/) and the
[Material](https://squidfunk.github.io/mkdocs-material/) theme. The site's
configuration and navigation are in `mkdocs.yml` at the repository root; add
each new page to its `nav`. The docs tools are in the `docs` dependency group,
which `uv sync` leaves out.

```sh
uv run --group docs mkdocs serve   # preview at http://127.0.0.1:8000, reloads on save
uv run --group docs mkdocs build   # build into site/
```

The build is strict: a broken link between pages, a missing `#anchor` or a
page left out of `nav` fails it. CI runs the same build.

`.github/workflows/docs.yml` publishes the site to GitHub Pages when a change to
it reaches `main`, or when started by hand from the Actions tab. It is skipped
until a repository admin sets **Settings > Pages > Source** to **GitHub Actions**.

The command tables in [Commands](../usage/commands.md) and
[Write mode](../write-mode/index.md) are checked by `tests/test_commands.py`
and `tests/test_write_commands.py`: add a row there for each new command.

The demos on the home page are drawn by `docs/assets/make_demo.py`, which runs the
real shell on fake AWS answers. After changing what `ls`, `cd` or `tree` print,
draw them again (on macOS, for its fonts) and look at the result:

```sh
uv run --with pillow python docs/assets/make_demo.py
```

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
