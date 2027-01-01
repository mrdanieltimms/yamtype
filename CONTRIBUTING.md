# Contributing to `yamtype`

Thank you for your interest in contributing to `yamtype`!

## Development Setup

`yamtype` targets Python `>=3.11` and uses [`uv`](https://docs.astral.sh/uv/) for dependency management.

```bash
git clone https://github.com/mrdanieltimms/yamtype.git
cd yamtype
uv sync
```

## Running Checks & Tests

Before opening a pull request, verify that all linters, strict type checkers, and tests pass cleanly:

```bash
uv run ruff check src tests
uv run ruff format --check src tests
uv run pyright
uv run mypy --strict src/yamtype
uv run ty check src/yamtype
uv run pytest -v
```

Note: Do not commit a generated `src/yamtype/__init__.pyi` or any `.env*` files.

## Coding Standards

* **Single runtime dependency:** `ruamel.yaml` (strictly read-only `YAML(typ="base", pure=True).compose()`). Keep CLI (`argparse`), settings (`tomllib`), and `.env` parsing pure stdlib.
* **Functional internals:** Prefer pure functions, `NamedTuple` IR records, and immutable tuples/mappings. Avoid `@dataclass` hierarchies and unnecessary mutable global state.
* **Zero type suppressions:** `src/yamtype/` must pass `pyright` (strict), `mypy --strict`, and `ty check` with zero `# type: ignore` or `# noqa` comments.
* **Clean public namespace:** Never add `from __future__ import annotations` to `src/yamtype/__init__.py`, and prefix all internal modules and imports with `_` so user YAML keys never collide with package internals.
* **Zero-leak secrets:** Any error path touching `!env` values or `.env` files must redact values to `<$VAR_NAME>`, clear `exc.__context__ = None` (`from None`), and keep raw secrets out of `repr()`, `pickle`, and stack-frame `f_locals`.

## Submitting Changes

1. Open an issue first for non-trivial behavioral or API changes so we can align on design and scope.
2. Create a feature branch from `main`.
3. Add or update unit, type-checker, and security regression tests covering your changes.
4. Ensure all checks above pass and open a pull request with a clear description of what changed and why.

## Code of Conduct

All contributors are expected to abide by our [Code of Conduct](CODE_OF_CONDUCT.md).
