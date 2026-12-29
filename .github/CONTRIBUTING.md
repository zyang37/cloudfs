# Contributing to CloudFS

Thank you for your interest in contributing to CloudFS!

Please read these guides before making changes:

- [Development guide](https://zyang37.github.io/cloudfs/developer-guide/development/): setup, tests, and code layout
- [Architecture guide](https://zyang37.github.io/cloudfs/developer-guide/architecture/): how requests flow through CloudFS

Before opening a pull request, run the linter, the offline test suite and the docs build from the repository root:

```sh
uv sync
uv run ruff check
uv run pytest -q
uv run --group docs mkdocs build
```

On every pull request to `main`, CI runs the linter, the regression tests, the
whole offline suite and the [performance tests](https://zyang37.github.io/cloudfs/developer-guide/development/#performance-tests).

Keep behavior changes, regression tests, and the corresponding documentation
in the same pull request.

By participating, you agree to follow our [Code of Conduct](CODE_OF_CONDUCT.md).
To report a vulnerability, follow the [security policy](SECURITY.md) instead of
opening an issue.
