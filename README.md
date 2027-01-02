<p align="center">
  <img src="https://raw.githubusercontent.com/mrdanieltimms/yamtype/main/assets/banner.svg" alt="yamtype - typed YAML for Python" width="100%">
</p>

[![CI](https://github.com/mrdanieltimms/yamtype/actions/workflows/ci.yml/badge.svg)](https://github.com/mrdanieltimms/yamtype/actions/workflows/ci.yml)
[![PyPI version](https://img.shields.io/pypi/v/yamtype.svg)](https://pypi.org/project/yamtype/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Typed: PEP 561](https://img.shields.io/badge/typed-pyright%20%7C%20mypy%20%7C%20ty-blue.svg)](https://typing.python.org/en/latest/spec/distributing.html)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](https://github.com/mrdanieltimms/yamtype/blob/main/LICENSE)

[**Quickstart**](#quickstart) | [**Tags**](#tags) | [**Overlays**](#overlays) | [**Python API**](#python-api) | [**CLI**](#cli) | [**Production & Security**](#production--security) | [**Coding Agents**](#coding-agents)

---

# Yamtype
---


**Your YAML file is the schema.**

Put types and limits directly in your YAML. Import your config in Python with full autocomplete, static type checking, and runtime validation.

Define it once. No schema boilerplate. No untyped `cfg["..."]` dicts.

```yaml
# config.yaml
!yamtype

pipeline:
  threshold: !float(0.0;1.0) 0.75
  mode: !enum(fast;accurate) fast
```

```python
# app.py (after `yamtype sync`)
import yamtype as yp

yp.pipeline.threshold  # float
yp.pipeline.treshold   # Type error: maybe "threshold"?
```

* **One source of truth** — Types, limits, and values live on one line.
* **Real IDE support** — Autocomplete, hover docs, and typo checks in `pyright`, `mypy`, and `ty`.
* **No silent YAML bugs** — `!str NO` stays `"NO"`, `!float 1e-3` is `0.001`, duplicates fail.
* **Safe prod overrides** — Plain `config.prod.yaml` files obey your base schema.
* **Typed env vars** — `!env` parses real types and masks values in errors and `to_dict()`.

**What it isn't:**

* **Not a secrets manager** — It reads env vars and masks them in errors; inject secrets from your runtime or secret store.
* **Not an API or request validator** — Use Pydantic for external HTTP payloads and dynamic user data.
* **Not a CLI sweep runner** — Use Hydra for command-line overrides and hyperparameter sweeps.

---

## Quickstart

### 1. Install

```bash
uv add yamtype
# or
pip install yamtype
```

### 2. Tag any YAML file with `!yamtype`

`yamtype` discovers `*.yaml` and `*.yml` files that opt in with a root `!yamtype` tag. Plain YAML files (CI workflows, Docker Compose, Helm, dbt) are ignored automatically.

* **Bare `!yamtype`** mounts top-level keys directly onto `yp.*`.
* **`!yamtype(<name>)`** mounts the file under `yp.<name>.*` (filenames never affect Python imports).

Flat root mount (`config.yaml` → `yp.pipeline.*`, `yp.runtime.*`):

```yaml
!yamtype

# Pipeline settings
pipeline:
  # Execution mode
  mode: !enum(fast;accurate) fast
  # Decision threshold
  threshold: !float(0.0;1.0) 0.75
  batch_size: !int(1;10000) 500
  tags: !list(str;min=1) [prod, v2]
  resources: !dict(str;int(ge=0))
    cpu: 4
    mem_gb: 16
  note: !str? null

runtime:
  workers: !env(int(1;64);default=4) MAX_WORKERS
  api_key: !env(str) API_KEY
```

Namespaced file anywhere in your repo (`src/pipeline/cache.yaml` → `yp.cache.*`):

```yaml
# Cache settings
!yamtype(cache)

enabled: !bool true
max_gb: !float(0.5;64.0) 4.0
```

### 3. Validate and sync type stubs

```bash
uv run yamtype check
uv run yamtype sync
```

Generated `__init__.pyi` stubs include source locations (`path/to/file.yaml:<line>`) and your YAML `#` comments as hover docs.

### 4. Import and use with full static typing

```python
# app.py
import yamtype as yp

# Eagerly validate discovered !yamtype files, active overlays, and required !env vars
# (requires API_KEY in env, or pass strict_env=False)
yp.check()

threshold: float = yp.pipeline.threshold
batch_size: int = yp.pipeline.batch_size
tags: list[str] = yp.pipeline.tags
resources: dict[str, int] = yp.pipeline.resources
max_gb: float = yp.cache.max_gb
workers: int = yp.runtime.workers
```

```bash
API_KEY=demo uv run python app.py
```

Before you run `yamtype sync`, accessing `yp.<anything>` fails loudly in `pyright`, `mypy`, and `ty` so missing stubs never silently degrade to `Any`.

---

## Tags

YAML 1.2 tags forbid spaces, flow characters (`, [ ] { }`), angle brackets (`<`, `>`), and unescaped `%` (in `!env(...;default=...)`, percent-encode them as `%20`, `%3B`, `%3C`, `%3E`, `%25`). Separate tag parameters with semicolons (`;`) inside `(...)`; hyphens (`-`), dots (`.`), and underscores (`_`) are allowed.

| Tag Syntax | Constraints / Modifiers | Runtime Type | `.pyi` Type | Semantics |
| --- | --- | --- | --- | --- |
| `!str` | `min=N`, `max=N` (char length) | `str` | `str` | Reads non-null scalars as raw text (`!str 007` → `"007"`, `!str NO` → `"NO"`). Rejects unquoted `null`/`~`/`Null`/`NULL` and blank scalars (quote `"NULL"` for a literal string). |
| `!int` | `(lo;hi)` inclusive, or `ge=`, `gt=`, `le=`, `lt=` | `int` | `int` | Base-10 integers only (no `_` separators or scientific notation). Rejects booleans, floats, and quoted strings. |
| `!float` | `(lo;hi)` inclusive, or `ge=`, `gt=`, `le=`, `lt=` | `float` | `float` | Coerces int or float scalars to `float` (no `_` separators). Rejects booleans, `NaN`, `Inf`, and quoted strings. |
| `!bool` | — | `bool` | `bool` | YAML 1.2 lowercase `true` or `false` only. |
| `!enum(a;b;c)` | 1+ semicolon-separated choices | `str` | `Literal["a", "b", "c"]` | Supports hyphens, dots, and underscores (e.g. `us-east-1`, `v2.1-beta`). |
| `!date` | — | `datetime.date` | `datetime.date` | Strict `YYYY-MM-DD` format (rejects `20260105` and `2026-W02-1`). |
| `!datetime` | — | `datetime.datetime` | `datetime.datetime` | RFC 3339 / ISO-8601 date and time (`T`/`t` or space required; `Z`/`z` becomes `+00:00`). |
| `!path` | `exists` (optional) | `pathlib.Path` | `pathlib.Path` | Relative paths resolve against the project root. `!path(exists)` accepts both files and directories. Rejects unexpanded `~` (`~/...`). |
| `!url` | Optional scheme allowlist `(s3;gs;...)` | `str` | `str` | Defaults to `http`/`https` with non-empty host. Pass schemes (e.g. `!url(s3;gs;postgresql)`) for storage, database, or broker URIs. |
| `!list(T)` | `min=N`, `max=N`; nested `T` allowed | `list[T]` | `list[T]` | Returns a fresh `list` copy on read so cached config stays immutable (e.g. `!list(float(0.0;1.0);min=1)`). |
| `!dict(K;V)` | `min=N`, `max=N`; nested `K`, `V` allowed | `dict[K, V]` | `dict[K, V]` | Returns a fresh `dict` copy on read so cached config stays immutable (e.g. `!dict(str;int(ge=0))`). |
| `!env` | Optional scalar inner type & `default=X` | Inner type (default `str`) | Inner type | Reads an env var (`!env(int(1;64);default=4) MAX_WORKERS`). Supports scalar inner types only (`str`, `int`, `float`, `bool`, `enum`, `url`, `path`, `date`, `datetime`; not `list`/`dict`). Non-nullable `!env` rejects `""` by default (use `!env(str(min=0))` to allow empty). Nullable `!env(T)?` treats unset or `""` as `None` (except `!env(str(min=0))?`, which preserves `""`). `default=` is percent-decoded (e.g. `%20` for spaces, `%3B` for `;`, `%25` for `%`; preserved verbatim for `url`). |
| `<tag>?` | Trailing `?` with no space | `T \| None` | `T \| None` | Accepts plain unquoted `null` or `~` (or unset/`""` for `!env(T)?`). Unquoted `NULL`/`Null` fails with `E002`. |

### File Headers & Strict YAML Rules

* **Opt-in headers:** Use `!yamtype` (flat mount) or `!yamtype(<name>)` (namespaced mount); leading `#` comments and `---` are allowed.
* **Filename independence:** Namespaces never come from filenames, so renaming `cache.yaml` to `cache-v2.yaml` never breaks imports.
* **No cross-file collisions (`E013`):** Loading fails if two files claim the same top-level key or namespace (e.g. two `!yamtype(cache)` files).
* **Tag every leaf (`E001`):** Untagged mappings become config sections; each `!yamtype` document root must be a mapping (`E006`).
* **Strict nulls (`E002`):** Only unquoted `null` or `~` becomes `None`; unquoted `NULL`/`Null` fails loudly (quote `"NULL"` or `"null"` for a literal string), and blank scalars always fail.
* **No duplicates, anchors, or aliases:** Duplicate keys (`E009`), YAML anchors (`&anchor`), aliases (`*ref`), and merge keys (`<<`) (`E011`) are rejected.
* **Strict identifiers (`E004`):** Use valid non-keyword Python identifiers (standard Unicode, no leading `_`, no `keys`, and no top-level `YamtypeError`/`check`/`reload`/`to_dict`/`to_kwargs`).
* **Warnings (`W001`, `W002`):** Non-yamtype files starting with a near-miss tag (like `!yamltype`, `!YAMTYPE`, `!yamtypes`, or commented `# !yamtype`) emit `W001`, and `.yamtype` shadowing `[tool.yamtype]` emits `W002`. `yamtype check` prints warnings to `stderr` and exits `0` unless `--fail-on-warnings` is passed; runtime `yp.check()` surfaces them as Python `UserWarning`s.

---

## Overlays

Override any base file `<dir>/<stem>.<ext>` with a sibling plain YAML file `<dir>/<stem>.<env>.yaml` (or `.yml`) with **no** `!yamtype` header:

```yaml
# config.prod.yaml (plain untagged YAML only)
pipeline:
  threshold: 0.9
  tags: [prod]
  resources:
    cpu: 32
    mem_gb: 64
runtime:
  workers: 16  # overrides !env directly with a literal value
```

```yaml
# src/pipeline/cache.prod.yaml (sibling overlay for src/pipeline/cache.yaml)
enabled: true
max_gb: 16.0
```

Activate an overlay environment with `YAMTYPE_ENV`:

```bash
YAMTYPE_ENV=prod python app.py
```

* **Partial & empty overlays:** Only base files that need environment changes require a sibling `.<env>.yaml`/`.yml` file, and empty/comment-only overlay files are treated cleanly as `{}`.
* **Raw-scalar preservation in overlays:** Untagged overlays still validate against the base schema's raw-text rules—so `NO` stays `"NO"`, `007` stays `"007"`, `2.10` stays `"2.10"`, and `5e-4` parses as `0.0005`.
* **Merge vs. replace:** Nested sections merge recursively; tagged leaves—including `!list(...)` and `!dict(...)`—replace the base value whole.
* **Literal `!env` overrides:** Overriding an `!env` key supplies the literal value directly (validated against the inner type) and replaces the `!env` binding, so `yamtype tree --env`, `yp.to_dict()`, `repr()`, and `E002` reflect the active literal value.
* **Strict overlay checks:** Overlays must be untagged (`E008`) and may only override keys present in their base file (`E010`).
* **Fail closed on missing env (`E012`):** Setting `YAMTYPE_ENV` to `""` or to a name matching zero overlays fails loudly—unless that name is explicitly listed in `environments` (e.g. `YAMTYPE_ENV=dev` when base YAML holds `dev` defaults).
* **Independent siblings:** A sibling file carrying its own `!yamtype(...)` header (like `app.worker.yaml`) loads as a separate base file, never an overlay.
* **Validate every overlay:** Both `yamtype check` and `yamtype sync` validate all base files and sibling overlays (ignoring shell `YAMTYPE_ENV`); set `environments` to reject unlisted names (`E014`).

---

## Project Setup & `.env`

### Root Resolution & File Scanning

* **Explicit root:** If `YAMTYPE_ROOT` is set, `yamtype` uses that directory and refuses empty values or filesystem root `/`.
* **Auto-discovery:** Otherwise, it walks upward from the current working directory to the nearest `.yamtype` or `pyproject.toml`.
* **Fast scanning:** It scans `*.yaml` and `*.yml` files in deterministic path order, skipping any file whose first content line doesn't start with `!yamtype`.
* **Automatic pruning:** Dot-folders, virtualenvs, `tests`, build artifacts, and nested git/pyproject subprojects are skipped automatically; customize with `include` or `exclude`.
* **Safe paths:** Relative `!path` values resolve against the project root, and every loaded file must resolve inside that root as a regular file.

### Settings & `.env` Loading

`!env` resolves in strict order: **`os.environ` → optional `.env` file → `default=`**. Values update automatically whenever `os.environ`, `YAMTYPE_DOTENV`, or an enabled `.env` file changes.

**`.env` loading is disabled by default (`dotenv = false`)** so stray files never load in production. When enabled, `yamtype` never mutates `os.environ` and only reads `.env` for keys absent from `os.environ` (set `YAMTYPE_*` controls in the process environment).

Opt in locally via `YAMTYPE_DOTENV=1` (boolean toggle only: `0`/`false`/`no`/`off` or `1`/`true`/`yes`/`on`, not a file path; invalid values fail with `E006`), or configure `<root>/.yamtype` (TOML, takes precedence; emits `W002` if `[tool.yamtype]` also exists) or `[tool.yamtype]` in `pyproject.toml`:

```toml
# pyproject.toml (omit [tool.yamtype] when using .yamtype)
[tool.yamtype]
dotenv = false  # false | true | ".env.local" (enable/disable via boolean YAMTYPE_DOTENV)
include = ["configs", "src/pipeline"]  # optional: scan only these relative paths
exclude = ["archive", "fixtures"]
environments = ["dev", "staging", "prod"]  # optional: allow zero-overlay envs & reject unlisted overlays (E014)
```

Missing `.env` files are ignored at runtime (`yamtype check` prints a note when valid or on `E005`). Malformed `.env` lines fail with `E006` citing only the line number, never the file content.

### Masked `!env` Secrets

* `!env` values are masked as `<$VAR_NAME>` in validation errors (`E002`), `repr()`, `to_dict()`, `yamtype tree`, and pickles.
* Failed validations and `.env` loaders keep raw secret values out of tracebacks so error trackers like Sentry or Datadog don't capture them.
* Pickled or deep-copied sections store only the variable name and schema, re-resolving lazily in the receiving process.

Once accessed in Python (for example `yp.runtime.api_key`), the value is a normal Python `str`.

---

## Python API

Always access config through the module (`import yamtype as yp`, then `yp.pipeline.threshold`) rather than `from yamtype import pipeline` or module/cell-level aliasing like `cfg = yp.pipeline`—cached references keep pointing at the old immutable snapshot after `yp.reload()` or notebook auto-reload.

* **`yp.check(*, strict_env=True)`** — Eagerly validates discovered `!yamtype` files, active overlays, and required `!env` vars at startup (`strict_env` is keyword-only; pass `strict_env=False` to skip `!env`). Emits `W001`/`W002` as `UserWarning`s and raises `yp.YamtypeError` on errors.
* **`yp.YamtypeError`** — Public exception (`from yamtype import YamtypeError`, subclasses `ValueError`) raised on validation/config/`!env` errors; exposes typed `err.diagnostics` (`tuple` of diagnostic records with `.code`, `.message`, `.file`, `.line`, `.col`, `.key`, `.tag`, `.value`). Accessing `yp.YamtypeError` or `hasattr(yp, "YamtypeError")` never triggers YAML loading.
* **`yp.reload()`** — Re-reads discovered YAML files from disk and clears cached `!env` values.
* **`yp.to_dict(section=None)`** — Recursively exports the config, a section, or a `!dict` as JSON-safe dicts with `!env` masked as `<$VAR_NAME>` and absolute `Path` strings.
* **`yp.to_kwargs(section)`** — Shallowly converts a config section into a `TypedDict`-typed dict for statically type-checked `fn(**yp.to_kwargs(yp.section))`, `{**yp.to_kwargs(yp.section)}`, and `dict(yp.to_kwargs(yp.section))` across `pyright`, `mypy --strict`, and `ty`. Direct `dict(yp.section)` and unannotated `{**yp.section}` also pass `pyright`, `mypy --strict`, and `ty` (for `dict[str, T]`-annotated `{**...}` or `fn(**...)` in `mypy --strict`, use `yp.to_kwargs(yp.section)` because `yamtype` intentionally omits a catch-all `__getitem__(str)` fallback so string-key typos fail statically). Unlike `yp.to_dict()`, `to_kwargs()` resolves `!env` bindings inside that section.
* **Section iteration, indexing, & hashing** — `iter(yp.section)` yields `str` keys (`all(k in yp.section for k in yp.section)` is `True`), `yp.section["key"]` is statically checked against exact key literals (typos fail type checkers), and sections are immutable and hashable (`@functools.lru_cache` works). `.get()`, `.items()`, and `.values()` are intentionally omitted so those names remain usable as YAML keys.
* **Live introspection** — `dir(yp)` lists top-level config keys for live tab completion, and runtime `AttributeError` includes close-match typo hints (`did you mean ...?`).
* **Safe `os.chdir()` & tests** — Root resolution caches per `(YAMTYPE_ROOT, YAMTYPE_ENV)`, so `os.chdir()` works and tests can swap roots via `monkeypatch.setenv`.
* **Notebook auto-reload** — In Jupyter and IPython, `yamtype` automatically reloads at cell execution boundaries when loaded YAML, overlays, settings, `.env`, or newly created `!yamtype` files change (zero overhead outside notebooks; same-cell programmatic file edits still require `yp.reload()`).

### Typing & Virtual Environments

`yamtype sync` writes `__init__.pyi` into your active venv's `site-packages/yamtype/`, enabling zero-config autocomplete in `pyright`, `mypy`, `ty`, and IDEs.

Use one virtual environment per project (or `--out <path>` for shared editable installs). `yamtype sync` exits with code `2` if `VIRTUAL_ENV` does not match `sys.prefix`.

Generated section classes use full-path PascalCase prefixed with `_` (e.g. `pipeline` → `_Pipeline`, `pipeline.retry` → `_PipelineRetry`). Quote section annotations (or enable `from __future__ import annotations`) since stub classes exist only for static checking:

```python
import yamtype as yp

def run(cfg: "yp._Pipeline") -> float:
    return cfg.threshold * cfg.batch_size

run(yp.pipeline)
```

### Pre-Commit & CI

Standard YAML linters like `pre-commit-hooks`'s `check-yaml` reject custom `!tags` by default. Pass `--unsafe` and pair it with `yamtype check` and `yamtype sync --check` locally:

```yaml
repos:
  - repo: https://github.com/pre-commit/pre-commit-hooks
    rev: v5.0.0
    hooks:
      - id: check-yaml
        args: ["--unsafe"]
```

In CI (on a fresh runner where `.venv` has no generated stub yet):

```bash
uv run yamtype check
uv run yamtype sync
uv run pyright  # or mypy / ty
```

Use `yamtype sync --check` in local pre-commit hooks or against a committed `--out` stub (e.g. `yamtype sync --out stubs/yamtype/__init__.pyi --no-line-numbers` paired with `yamtype sync --check --out stubs/yamtype/__init__.pyi --no-line-numbers`, or `yamtype sync --check --semantic` to ignore blank-line and comment-only edits).

---

## CLI

| Command | Purpose | Flags |
| --- | --- | --- |
| `yamtype --version` | Print installed version | — |
| `yamtype check` | Validate all discovered `!yamtype` files and untagged sibling overlays (ignores shell `YAMTYPE_ENV`) | `--strict-env`, `--env <name>`, `--fail-on-warnings`, `--json` |
| `yamtype sync` | Validate base files + sibling overlays and write colocated `site-packages/yamtype/__init__.pyi` | `--check`, `--out <path>`, `--no-line-numbers`, `--semantic` |
| `yamtype tree` | Print resolved `yp.*` keys, `!tag`, secret-safe values (`<$VAR_NAME>`), and `file:line` | `--env <name>`, `--json` |

`yamtype tree --json` formats `!path` values relative to the project root (unlike `yp.to_dict()`, which emits resolved absolute paths).

**Exit codes:** `0` = success, `1` = validation/config error, `--fail-on-warnings`, or stale stub, `2` = CLI usage error, missing project root / zero `!yamtype` files, or mismatched `VIRTUAL_ENV`.

### JSON Output Schemas (`--json`)

Both `yamtype check --json` and `yamtype tree --json` always emit valid JSON to `stdout` with a stable top-level schema across exit codes `0`, `1`, and `2` (all discovered file lists use project-relative POSIX paths):

* **`yamtype check --json`:** `{"ok": bool, "root": str | null, "files": [str], "overlays": [str], "diagnostics": [Diagnostic], "warnings": [Diagnostic], "skipped_subprojects": [str], "missing_dotenv": str | null}`
* **`yamtype tree --json`:** `{"ok": bool, "root": str | null, "env": str | null, "base_files": [str], "overlay_files": [str], "entries": [TreeEntry], "diagnostics": [Diagnostic]}`
* Each `Diagnostic` object contains `{"code", "message", "file", "line", "col", "key", "tag", "value"}`.

### Diagnostic Codes

| Code | Meaning |
| --- | --- |
| `E001` | Untagged leaf value |
| `E002` | Value fails type, strict-null, or bound constraint (`!env` masked as `<$VAR_NAME>`) |
| `E003` | Invalid `!tag` syntax, malformed `!yamtype(...)` header, unknown tag, or malformed `%` escape in `default=` |
| `E004` | Invalid key or `!yamtype(<name>)` mount name (non-identifier, Python keyword, leading `_`, `keys`, or top-level `YamtypeError`/`check`/`reload`/`to_dict`/`to_kwargs`) |
| `E005` | Missing required `!env` variable |
| `E006` | Malformed YAML/TOML/`.env` syntax, non-mapping root, invalid settings, or file containment/size error |
| `E007` | Missing or stale `.pyi` stub (`yamtype sync --check`) |
| `E008` | `!tag` found inside an untagged overlay file |
| `E009` | Duplicate key in YAML mapping |
| `E010` | Unknown key in overlay file (not defined in its base `!yamtype` file) |
| `E011` | Unsupported YAML anchor (`&`), alias (`*`), or merge key (`<<`) |
| `E012` | `YAMTYPE_ENV` (or `--env`) matches zero untagged overlay files (when not listed in `environments`), or is empty/invalid |
| `E013` | Cross-file namespace / top-level key collision, or ambiguous `.yaml`+`.yml` overlay pair |
| `E014` | Overlay file or active environment is not listed in configured `environments` |
| `W001` | Warning: non-yamtype YAML file has a near-miss header tag (e.g. `!yamltype(...)`, `!yamtypes`, `# !yamtype`) |
| `W002` | Warning: both `.yamtype` and `[tool.yamtype]` in `pyproject.toml` exist (`.yamtype` takes precedence) |

---

## Production & Security

`yamtype` parses YAML in read-only mode, enforces project-root file containment, and disables `.env` loading by default.

* **[Production Deployment Guide](https://github.com/mrdanieltimms/yamtype/blob/main/docs/production.md)** — Checklists for Docker, Airflow, AWS, GCP, Kubernetes, and `multiprocessing`.
* **[Security Policy](https://github.com/mrdanieltimms/yamtype/blob/main/SECURITY.md)** — Vulnerability reporting, secret-masking internals, and runtime boundaries.

---

## Coding Agents

Paste this block into your project's `AGENTS.md` or `CLAUDE.md` so coding agents inspect, edit, and type-check `yamtype` configs without guessing:

```markdown
## Configuration (`yamtype`)

- **Inspect config first:** Run `yamtype tree` (or `yamtype tree --json`) instead of grepping YAML files. It lists every `yp.*` key, `!tag`, value, and `file:line` while masking `!env` secrets as `<$VAR_NAME>`.
- **Use in Python:** Always read config via `import yamtype as yp` (`yp.section.key`)—avoid `from yamtype import <section>` or `cfg = yp.section` aliases so reloads don't go stale; never parse `yamtype` YAML files manually with `yaml` or `ruamel`. Use `**yp.to_kwargs(yp.section)` for statically typed kwargs/dict unpacking; use `yp.to_dict(...)` for JSON-serializable, secret-safe exports. Catch `yp.YamtypeError` (`ValueError` subclass with `.diagnostics`). Quote section type annotations: `def run(cfg: "yp._Pipeline") -> None:`.
- **File headers:** Only YAML files whose root node is tagged `!yamtype` (flat mount onto `yp.*`) or `!yamtype(name)` (mounted under `yp.<name>.*`) are loaded. Filenames never create namespaces.
- **Tag syntax:** Every leaf value in a base file must have a `!tag`. Tag parameters use **semicolons `;`**, never commas (`,`), and `?` has no leading space:
  - `!str`, `!str(min=1;max=64)`, `!int(1;100)`, `!float(0.0;1.0)`, `!float(gt=0.0)`, `!bool`
  - `!enum(a;b;c)`, `!date` (`YYYY-MM-DD`), `!datetime`, `!path` (no `~`), `!url` / `!url(s3;gs;postgresql)`
  - `!list(T;min=1)`, `!dict(K;V)`, `!env(int(1;64);default=4) VAR_NAME` (scalar inner types only; `default=` is percent-decoded, e.g. `%20`, `%3B`, `%25`, `%3C`, `%3E`, except on `!env(url;default=...)` where URL `%`-encoding is kept verbatim; non-nullable `!env` rejects `""` by default—use `!env(str(min=0))` to allow empty, or `!env(T)?` to treat unset/`""` as `None`)
  - Append `?` for nullable values (`!str?`, `!env(str)?`); write explicit lowercase `null` or `~`, never `NULL`, `Null`, or a blank value.
- **Overlays (`<stem>.<env>.yaml`):** Plain untagged YAML only—never put `!tags` in overlays and never add keys missing from the base file.
- **Forbidden YAML:** No keys starting with `_`, no key named `keys`, no top-level `YamtypeError`/`check`/`reload`/`to_dict`/`to_kwargs`, no duplicate keys, no anchors (`&`), aliases (`*`), or merge keys (`<<`).
- **After any config edit:** Run `yamtype check --fail-on-warnings --json` (fix any reported errors/warnings) and then `yamtype sync` to refresh `.pyi` stubs before running `pyright`, `mypy`, or `ty`.
```

---

## License

MIT — see [LICENSE](https://github.com/mrdanieltimms/yamtype/blob/main/LICENSE). Contributions are welcome — see [CONTRIBUTING.md](https://github.com/mrdanieltimms/yamtype/blob/main/CONTRIBUTING.md).
