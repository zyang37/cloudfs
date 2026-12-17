---
name: Task
about: Plan a piece of CloudFS development work
---

### Goal

<!-- In a sentence or two: what will CloudFS do after this that it doesn't do now, and who needs it? -->

### Scope

<!-- List what this issue covers. Then list anything related that should go in a separate issue. -->

**Included:**

**Not included:**

### Where to start

<!--
    Name the files or modules to change and the tests that cover them. The code layout table
    in docs/development.md maps each kind of change to both. Add links to AWS API docs or
    earlier issues and pull requests if they help.
-->

### Done when

<!-- Replace the first item with results someone can check, such as a command and its output. Delete items that don't apply. -->

- [ ] (expected result)
- [ ] Offline tests cover the change, and `uv run pytest -q` and `uv run ruff check` pass
- [ ] The README or the guides in `docs/` describe the new behavior
- [ ] Sessions without `--write` are still read-only

### Depends on

<!-- Link the issues or pull requests that must be finished first, or write "nothing". -->
