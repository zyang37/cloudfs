# CloudFS: notes for agents

CloudFS browses AWS resource metadata. Run `uv run cfs shell` for an
interactive session, `uv run cfs exec "pwd"` for a scripted command, or
`uv run cfs serve --socket PATH` for a socket session. All three start
read-only. With `--write`, commands can stage changes locally and `push` sends
them through Cloud Control. The project pins Python 3.13 for development.
Source lives in `src/cloudfs/` and tests in `tests/`.

Read the [README](README.md), [user documentation](docs/index.md), [development guide](docs/developer-guide/development.md), and
[architecture guide](docs/developer-guide/architecture.md) before making changes.

## Checks

Run `uv sync`, `uv run ruff check`, and `uv run pytest -q`. Keep behavior changes and their
regression tests together.

## Documentation

Leave `docs/` and `README.md` alone unless the user asks for a documentation change, or your
change makes something they say wrong. Then:

- Edit only the sentences that are now wrong. Do not reword, reorganize, or add to the rest.
- Do not document bug fixes, edge cases, or internal details. Put those in the pull request.
- If a new feature seems to need documentation, suggest it to the user instead of writing it.
- Run `uv run --group docs mkdocs build`, which fails on a broken link or a page missing from
  `mkdocs.yml`'s `nav`.

## Implementation rules

- **Never weaken read-only.** A session without `--write` stays exactly that: `cloudfs.write` is not imported, and no write, `GetObject`, `ReceiveMessage` or body read is on any allowlist. A new read operation goes in the service's `ServiceDef(operations=...)`; `tests/test_services.py` checks it. A `--service-apis` entry (`native_list` / `native_read` on the type's `ResourceDef`: `native.py`, `services/readers.py`) names its own operations, allowed when native reads are enabled; `tests/test_service_apis.py` holds them to reads.
- **Writes exist in one place.** Only in `src/cloudfs/write/`, only behind `--write`, only sent by `push`, only Cloud Control's `CreateResource`, `UpdateResource` and `DeleteResource`. Nothing outside `write/` imports it except `cli.py`. No native service write and no data-plane write (object bodies, messages). `tests/test_write_isolation.py` holds each of these; do not loosen it.
- Use a dedicated disposable account for live write tests and verify cleanup.
- Preserve Unix command behavior and separate text, JSON, and diagnostic output.
- Add resource types to the service registry and commands to the command registry.

## Testing

- Keep the default suite offline. Use `tests/fakes.py` and `tests/fixtures/` instead of real AWS clients.
- Run the focused tests listed in the development guide while working, then the full suite before finishing.
- Never run `--update-golden` just to make a regression test pass. Use it only for an intended output change, and review the diff.
- Report skipped tests. The emulator undo test is skipped when `aws-emulator` is not installed.

## Commit messages

Write each commit message as a single line, with no body or trailers. Start it
with a type prefix: `feat:`, `bugfix:`, `perf:`, `refactor:`, `docs:`, `test:`,
or `chore:`. For example, `docs: clarify path resolution and link handling`.

- Use the imperative mood, lowercase after the prefix, and no trailing period.
- Name the specific change in about 72 characters. Put the reasoning in the pull request.
- Make one logical change per commit, including its tests.

## Pull requests

- Branch from `main` and fill in `.github/pull_request_template.md`.
- List the commands you ran and their results under Testing.
- Commit, push, or open a pull request only when the user asks.
