# Developing CloudFS

From the repository root, run `uv sync` to install CloudFS and its test
dependencies. The project pins Python 3.13 for development and supports
Python 3.11 or later.

## Run the CLI locally

From the repository root, use `uv run cfs` to try changes in your checkout.

```sh
uv run cfs shell --region us-east-1
uv run cfs exec --region us-east-1 --text "pwd" "ls"
```

These commands use your configured AWS credentials. Use `uv run cfs shell --aws-emu`
to test against a running [AWS Emulator](../getting-started/aws-emulator.md).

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

The demos on the home page and in [Directory layout](../usage/filesystem.md)
are drawn by `docs/assets/make_demo.py`, which runs the real shell on fake AWS
answers. After changing what `ls`, `cd` or `tree` print, draw them again (on
macOS, for its fonts) and look at the result:

```sh
uv run --with pillow --with imageio-ffmpeg python docs/assets/make_demo.py
```

## Releasing

The **Release** workflow (`.github/workflows/release.yml`) builds the wheel and source
archive, tests CloudFS and the built wheel on every supported Python (3.11 to 3.14), and
uploads them as the package `cloudfs-cli`. The Python import is still named `cloudfs`, and
the command is `cfs`. CI on pull requests tests only the development version in
`.python-version`. When support for a Python version is added or dropped, change the
workflow's `test` matrix and the `Programming Language :: Python` classifiers in
`pyproject.toml` together.

1. On GitHub, open **Actions > Release > Run workflow** and keep the branch on `main`.
2. Enter the version without a `v`, such as `0.1.0` or `0.2.0a1`
   ([version format](https://packaging.python.org/en/latest/discussions/versioning/)).
   To release something other than the latest commit, enter a commit from `main`.
3. Leave **Upload to PyPI** unchecked for a trial run. It uploads to TestPyPI and
   creates no tag or release.
4. Run it again with **Upload to PyPI** checked. After the upload, the workflow tags the
   commit `v<version>` and drafts a GitHub release with generated notes.
5. Open **Releases**, edit the draft, and publish it.

A version uploaded to PyPI cannot be replaced, even if you delete it. If a job fails after
the upload, use **Re-run failed jobs**.

The workflow reads its upload tokens from the repository secrets `TEST_PYPI_API_TOKEN` and
`PYPI_API_TOKEN`.

The version in `src/cloudfs/__init__.py` is a placeholder that the workflow replaces, so a
release needs no version change in the code. To build locally, run `uv build`. The files
are saved in `dist/`.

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
