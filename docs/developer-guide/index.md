# Developer guide

Read these guides before making changes:

- [Development](development.md): setup, tests, linting, the docs site, and code layout.
- [Architecture](architecture.md): how reads and writes flow through CloudFS.

Before opening a pull request, run the linter, the offline test suite and the
docs build from the repository root:

```sh
uv sync
uv run ruff check
uv run pytest -q
uv run --group docs mkdocs build
```

Keep behavior changes, regression tests, and the corresponding documentation
in the same pull request. Branch from `main` and fill in the pull request
template.

By participating, you agree to follow the
[Code of Conduct](https://github.com/zyang37/cloudfs-aws/blob/main/.github/CODE_OF_CONDUCT.md).
To report a vulnerability, follow the
[security policy](https://github.com/zyang37/cloudfs-aws/blob/main/.github/SECURITY.md)
instead of opening an issue.
