# CloudFS: notes for agents

CloudFS browses AWS resource metadata. Run `uv run cloudfs shell` for an
interactive session, `uv run cloudfs exec "pwd"` for a scripted command, or
`uv run cloudfs serve --socket PATH` for a socket session. All three start
read-only. With `--write`, commands can stage changes locally and `push` sends
them through Cloud Control. The project pins Python 3.13 for development.
Source lives in `src/cloudfs/` and tests in `tests/`.

Read the [README](README.md), [development guide](docs/development.md), and
[architecture guide](docs/architecture.md) before making changes.

## Checks

Run `uv sync` and `uv run pytest -q`. Keep behavior changes, regression tests,
and the corresponding user documentation together.

## Implementation rules

- **Never weaken read-only.** A session without `--write` stays exactly that: `cloudfs.write` is not imported, and no write, `GetObject`, `ReceiveMessage` or body read is on any allowlist. A new read operation goes in the service's `ServiceDef(operations=...)`; `tests/test_services.py` checks it. A `--service-apis` entry (`native_list` / `native_read` on the type's `ResourceDef`: `native.py`, `services/readers.py`) names its own operations, allowed when native reads are enabled; `tests/test_service_apis.py` holds them to reads.
- **Writes exist in one place.** Only in `src/cloudfs/write/`, only behind `--write`, only sent by `push`, only Cloud Control's `CreateResource`, `UpdateResource` and `DeleteResource`. Nothing outside `write/` imports it except `cli.py`. No native service write and no data-plane write (object bodies, messages). `tests/test_write_isolation.py` holds each of these; do not loosen it.
- Use a dedicated disposable account for live write tests and verify cleanup.
- Preserve Unix command behavior and separate text, JSON, and diagnostic output.
- Add resource types to the service registry and commands to the command registry.
