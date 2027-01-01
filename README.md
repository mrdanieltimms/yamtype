<p align="center">
  <img src="https://raw.githubusercontent.com/mrdanieltimms/yamtype/main/assets/banner.svg" alt="yamtype - typed YAML for Python" width="100%">
</p>

[![CI](https://github.com/mrdanieltimms/yamtype/actions/workflows/ci.yml/badge.svg)](https://github.com/mrdanieltimms/yamtype/actions/workflows/ci.yml)
[![PyPI version](https://img.shields.io/pypi/v/yamtype.svg)](https://pypi.org/project/yamtype/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Typed: PEP 561](https://img.shields.io/badge/typed-pyright%20%7C%20mypy%20%7C%20ty-blue.svg)](https://typing.python.org/en/latest/spec/distributing.html)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

[**Quickstart**](#quickstart) | [**Install guide**](#1-install) | [**Documentation**](#supported-tags) | [**Security**](#security--production-deployment) | [**Contributing**](CONTRIBUTING.md)

**Typed YAML configuration for Python (`>=3.11`) with zero-config IDE autocomplete and static type checking across `pyright`, `mypy`, and `ty`.**

`yamtype` validates types and bounds directly from YAML 1.2 `!tags`, loads configuration lazily with zero import-time I/O, protects `!env` secrets from ever leaking into tracebacks, `repr()`, or pickles, and generates a colocated PEP 561 `.pyi` stub so editors and type checkers work with zero extra configuration.

---

## Quickstart

### 1. Install

```bash
uv add yamtype
# or
pip install yamtype
```

### 2. Tag any YAML file with `!yamtype`

`yamtype` discovers `*.yaml` and `*.yml` files across your project that opt in with a root `!yamtype` header. Normal YAML files (CI workflows, Docker Compose, Helm, dbt) are ignored automatically.

* **Bare `!yamtype`** merges the file's top-level keys directly onto `yp.*`.
* **`!yamtype(<name>)`** mounts the file's keys under `yp.<name>.*` (no extra indentation, and filenames never affect your Python imports).

**Flat root mount (`config.yaml` → `yp.model.*`, `yp.priors.*`, `yp.secrets.*`):**

```yaml
!yamtype

# Model hyperparameters
model:
  # Model family identifier
  name: !enum(gemini-2.5-pro;resnet50) gemini-2.5-pro
  # Decision threshold
  threshold: !float(0.0;1.0) 0.75
  layers: !int(1;1000) 50
  tags: !list(str;min=1) [prod, v2]
  limits: !dict(str;int(ge=0))
    cpu: 4
    mem_gb: 16
  note: !str? null

priors:
  alpha: !float(0.0;1.0) 0.1
  beta: !float(0.0;1.0) 0.9

secrets:
  workers: !env(int(1;64);default=4) MAX_WORKERS
  api_key: !env(str) API_KEY
```

**Namespaced file anywhere in your repo (`src/pricing/promos.yaml` → `yp.promos.*`):**

```yaml
# Promotion rules
!yamtype(promos)

bogof: !bool true
max_discount: !float(0.0;0.75) 0.40
```

### 3. Validate and sync type stubs

```bash
uv run yamtype check
uv run yamtype sync
```

Generated `__init__.pyi` stubs include exact source locations (`relative/path/to/file.yaml:<line>`) alongside your YAML `#` comments on every field and section.

### 4. Import and use with full static typing

```python
import yamtype as yp

# Eagerly validate discovered !yamtype files, active overlays, and required !env vars at startup
yp.check()

# Typed dot-access, indexing, iteration, and dict() conversion
lr: float = yp.model.threshold
threshold: float = yp.model["threshold"]
max_discount: float = yp.promos.max_discount
priors: dict[str, float] = dict(yp.priors)

for name, value in yp.priors:
    print(name, value)
```

Before running `yamtype sync`, accessing `yp.<anything>` fails loudly in `pyright`, `mypy`, and `ty` so missing stubs are caught immediately rather than silently typed as `Any`.

---

## Supported `!tags`

YAML 1.2 tags forbid whitespace and flow indicators (`, [ ] { }`). Tag parameters are separated by semicolons (`;`) inside parentheses `(...)`. Hyphens (`-`), dots (`.`), and underscores (`_`) are valid tag characters.

| Tag Syntax | Constraints / Modifiers | Runtime Type | `.pyi` Type | Semantics |
| --- | --- | --- | --- | --- |
| `!str` | `min=N`, `max=N` (char length) | `str` | `str` | Reads any non-null scalar as raw text (`!str 007` → `"007"`, `!str NO` → `"NO"`). Rejects null/blank unless `!str?`. |
| `!int` | `(lo;hi)` inclusive, or `ge=`, `gt=`, `le=`, `lt=` | `int` | `int` | Base-10 integer scalars only. Rejects `bool`, floats, and quoted strings. |
| `!float` | `(lo;hi)` inclusive, or `ge=`, `gt=`, `le=`, `lt=` | `float` | `float` | Coerces int/float scalars to `float`. Rejects `bool`, `NaN`, `Inf`, `-Inf`, and quoted strings. |
| `!bool` | — | `bool` | `bool` | YAML 1.2 lowercase `true` / `false` only. |
| `!enum(a;b;c)` | 1+ semicolon-separated tokens | `str` | `Literal["a", "b", "c"]` | Supports hyphens/dots/underscores (e.g. `gemini-2.5-pro`). |
| `!date` | — | `datetime.date` | `datetime.date` | Must match `^\d{4}-\d{2}-\d{2}$` (rejects `20260105` and `2026-W02-1`). |
| `!datetime` | — | `datetime.datetime` | `datetime.datetime` | ISO-8601 date+time (`T` or space separator required; `Z` normalized to `+00:00`). |
| `!path` | `exists` (optional flag) | `pathlib.Path` | `pathlib.Path` | Relative paths resolved against the config root. |
| `!url` | — | `str` | `str` | Validates `http`/`https` scheme and non-empty host. |
| `!list(T)` | `min=N`, `max=N`; nested `T` allowed | `tuple[T, ...]` | `tuple[T, ...]` | Homogeneous immutable tuple (e.g. `!list(float(0.0;1.0);min=1)`). |
| `!dict(K;V)` | `min=N`, `max=N`; nested `K`, `V` allowed | `_FrozenDict[K, V]` | `Mapping[K, V]` | Immutable, picklable mapping (e.g. `!dict(str;int(ge=0))`). |
| `!env` | Optional inner type & `default=X` | Inner type (default `str`) | Inner type | Scalar is the env var name (`!env(int(1;64);default=4) MAX_WORKERS`). `!env` / `!env(str)` rejects empty strings (`""`) by default (pass `!env(str(min=0))` to allow `""`). `default=` is percent-decoded (`%20` → space); malformed `%` escapes fail with `E003`. |
| `<tag>?` | Trailing `?` with no space | `T \| None` | `T \| None` | Accepts plain unquoted `null` or `~` (or unset env var for `!env(...)?`). |

### Multi-File Header, Strict YAML & Key Rules

* **Opt-in `!yamtype` header (leading `#` comments and `---` allowed):**
  * Bare `!yamtype` merges the file's top-level keys directly onto `yp.*`.
  * `!yamtype(<name>)` mounts the file's keys under `yp.<name>.*` (`<name>` must satisfy the same `E004` identifier rules as a top-level key; malformed arguments fail with `E003`).
  * Namespaces are never inferred from filenames—renaming `promos.yaml` to `my-promos-v2.yaml` never breaks Python imports.
* **Cross-file collision safety (`E013`):** If two discovered files claim the same top-level key or namespace (e.g., two `!yamtype(promos)` files, or a bare `!yamtype` file defining `promos:` alongside a `!yamtype(promos)` file), loading fails fast citing both relative file paths.
* **Every leaf value must be tagged (`E001`).** Untagged mappings are config sections; each `!yamtype` document root must be a YAML mapping (`E006`).
* **Strict nulls (`E002`):** Only plain, unquoted `null` or `~` evaluates to `None`. Quoted `"null"` / `"~"` are literal strings. Empty/blank unquoted scalars (e.g. `foo: !str?` followed by newline) are always rejected.
* **Duplicate keys (`E009`)** and **YAML aliases (`*ref`) / merge keys (`<<`) (`E011`)** are rejected.
* **Strict section key & mount names (`E004`):** Identifiers must be NFKC-normalized, valid non-keyword Python identifiers, must not start with `_`, must not be named `keys` (preserves `dict(yp.section)`), and must not be named `check`, `reload`, or `to_dict` at the top level.
* **Near-miss header warnings (`W001`):** YAML files whose leading tag looks like a typo for `!yamtype` (e.g. `!yamltype(...)`, `!YAMTYPE`, `!yam_type`) are ignored as non-yamtype files and flagged with `W001` in `yamtype check` (and `yp.check()`).

---

## Untagged Environment Overlays (`YAMTYPE_ENV`)

For any discovered base file `<dir>/<stem>.<ext>` (`.yaml` or `.yml`), define environment-specific overrides in a sibling untagged file `<dir>/<stem>.<env>.yaml` (or `.yml`) **without** a `!yamtype` header:

```yaml
# config.prod.yaml (plain untagged YAML only)
model:
  threshold: 0.9
  tags: [prod]
  limits:
    cpu: 32
secrets:
  workers: 16  # overrides !env directly with a literal value
```

```yaml
# src/pricing/promos.prod.yaml (sibling overlay for src/pricing/promos.yaml)
bogof: false
max_discount: 0.25
```

Activate an overlay environment with `YAMTYPE_ENV`:

```bash
YAMTYPE_ENV=prod python app.py
```

* Partial overlays are supported across multi-file projects: only the files that need overrides require a sibling `.<env>.yaml`/`.yml` file.
* Nested untagged mapping sections merge recursively.
* Tagged leaves—including `!list(...)` and `!dict(...)`—**replace the base leaf whole**.
* Overriding an `!env` key in an overlay provides the **literal value directly** (validated against the inner tag), not a replacement env var name.
* Overlays must be untagged (`E008`) and may only reference keys defined in their base file (`E010`).
* If `YAMTYPE_ENV` is set and matches **zero** overlay files across all discovered `!yamtype` files, loading fails loudly with `E012`.
* Sibling files that carry their own `!yamtype` header (e.g., `app.worker.yaml` tagged `!yamtype(worker)` next to `app.yaml`) are treated as independent base files—never as overlays.
* `yamtype check` validates **all** discovered `!yamtype` base files and **all** untagged sibling `<dir>/<stem>.*.<ext>` overlays regardless of whether `YAMTYPE_ENV` is set. Configure `environments = ["dev", "staging", "prod"]` in `.yamtype` or `[tool.yamtype]` to reject unlisted overlay names (like `config.prdo.yaml`) with `E014`.

---

## Project Root, Settings, `.env`, and Zero-Leak Secrets

### Root Resolution & File Scanning

1. If `YAMTYPE_ROOT` is set, `yamtype` uses `Path(YAMTYPE_ROOT).resolve()` and requires it to exist as a non-root directory (refusing filesystem root `/`). Setting `YAMTYPE_ROOT=""` fails closed (`FileNotFoundError`) instead of walking upward from CWD.
2. Otherwise, `yamtype` walks upward from `Path.cwd()` to the nearest ancestor containing `.yamtype` or `pyproject.toml` (never scanning filesystem root `/`).
3. `yamtype` recursively scans `<root>` for `*.yaml` and `*.yml` files sorted deterministically by POSIX relative path, using a fast leading-line pre-filter that skips any file whose first non-empty, non-`#` comment, non-`---` line does not start with `!yamtype`.
4. Built-in directories are always pruned: all dot-folders (`.git`, `.venv`, `.ipynb_checkpoints`, `.claude`, `..*`, etc.), `venv`, `node_modules`, `__pycache__`, `build`, `dist`, `site-packages`, `dist-packages`, `tests`, `mlruns`, `mlartifacts`, `wandb`, any virtualenv directory (`pyvenv.cfg`, `conda-meta`, `bin/activate`), and any subfolder with its own `pyproject.toml`, `.yamtype`, or `.git`. Configure `include` (to scan only specific relative paths) or `exclude` (to skip additional paths) in `<root>/.yamtype` (TOML) or `[tool.yamtype]` in `<root>/pyproject.toml`.
5. Relative `!path` values in any discovered file always resolve against `<root>` (the project root).
6. Root resolution is cached on `(os.environ.get("YAMTYPE_ROOT"), os.environ.get("YAMTYPE_ENV"))`, so calling `os.chdir()` after initial load keeps working and tests can switch fixtures via `monkeypatch.setenv("YAMTYPE_ROOT", ...)`. In interactive IPython / Jupyter notebooks, `yamtype` lazily registers a `pre_run_cell` hook on first config load (only when IPython is already loaded in `sys.modules`, keeping zero import-time I/O and zero overhead outside notebooks) that checks loaded YAML files, active overlays, settings files, and any enabled `.env` file before each cell and invalidates the cache automatically on edits or deletions. You can also call `yp.reload()` manually (for example after adding brand-new YAML files or in non-notebook processes), use `dir(yp)` / tab completion for live top-level autocomplete, and call `yp.to_dict()` (or `yp.to_dict(yp.model)`) to export a JSON-serializable nested `dict` with all `!env` values masked as `<$VAR_NAME>`.
7. All loaded files (`!yamtype` configs, overlays, `.yamtype`, `pyproject.toml`, `.env`, and custom `dotenv` paths) must resolve inside `<root>` as regular files (supporting internal Kubernetes `..data` symlinks while ignoring/rejecting escaping symlinks and path traversal).

### `.env` Precedence & Settings (Opt-In by Default)

`!env` resolves lazily in strict order: **`os.environ` → optional `<root>/.env` fallback → percent-decoded `default=`**, and automatically re-reads and re-validates whenever the underlying `os.environ` variable is set, modified, or deleted, or when `YAMTYPE_DOTENV` or an enabled `.env` file changes (so tests using `monkeypatch.setenv(...)` and runtime env updates always see the current value).

To prevent stray `.env` files from ever being loaded accidentally in Docker, Kubernetes, Airflow, AWS, or GCP deployments, **`.env` loading is disabled by default (`dotenv = false`)**. When enabled, `yamtype`'s built-in `.env` parser never mutates `os.environ`, reads `.env` lazily only when a `!env` variable is absent from `os.environ`, supports multiline single/double-quoted PEM keys and JSON, and silently ignores a missing `.env` file at runtime (`yamtype check` prints a CLI-only `Note:` when a configured `.env` file is not found). Lines without `KEY=VALUE`, variable names containing whitespace or control characters, and unquoted values that start with `#` after whitespace fail with `E006` (line number only, never the content).

Opt in for local development via `YAMTYPE_DOTENV=1` (or `true`/`yes`/`on`), or configure settings in `<root>/.yamtype` (TOML, takes precedence) or `[tool.yamtype]` in `<root>/pyproject.toml`:

```toml
[tool.yamtype]
dotenv = false  # default: false | true | ".env.local" (overridden by YAMTYPE_DOTENV)
include = ["configs", "src/pricing"]  # optional: scan only these relative paths
exclude = ["archive", "fixtures"]
environments = ["dev", "staging", "prod"]  # optional: reject unlisted overlay names (E014)
```

`YAMTYPE_DOTENV` is parsed strictly (case-insensitive `0`/`false`/`no`/`off` always disables `.env`; `1`/`true`/`yes`/`on` enables `.env` locally; empty or unrecognized values fail closed with `E006`). Likewise, `YAMTYPE_ENV=""` fails closed with `E012`.

### Zero-Leak Secret Guarantees

1. Validation failures (`E002`) from `!env` values redact the value to `<$VAR_NAME>`, clear `exc.__context__ = None` (`from None`), and keep raw secrets and `.env` maps out of stack-frame `f_locals` so APM tools (Sentry, Datadog, `rich.traceback`) never capture plaintext secrets.
2. `repr()` on config sections, dicts, and internal `.env` maps renders `!env` entries as `<$VAR_NAME>` (or `<_RedactedEnvMap(N keys)>`), even after resolution.
3. `pickle` and `copy.deepcopy` (`__reduce__`) serialize only `(var_name, tag_spec, config_root, dotenv_setting)`—never the resolved secret—and re-resolve lazily on unpickle.

---

## Security & Production Deployment

### Schema Hygiene

* **Redaction stops when you read a value.** `yp.secrets.api_key` is a plain `str`. Pass it straight to the call that needs it: if you store it in a variable, error trackers that record local variables can capture it, and notebooks save it if you display it.
* **Empty env vars fail closed by default.** `!env` and `!env(str)` (including `!env(str)?`) default to `min=1`, so an empty environment variable (`API_KEY=""`) fails validation with `E002` instead of silently passing as `""` or falling back to `.env`. Use `!env(str(min=0))` when an empty string is intentionally valid.
* **Never store secrets as literal overrides in `*.<env>.yaml` overlays.** Overlays are plain YAML files typically tracked in Git. Literals that override an `!env` key are redacted in diagnostics, `repr()`, `to_dict()`, and `yamtype tree`, but they still sit in the file and in pickles. Keep secrets in `!env(...)` bindings injected by your runtime secret manager.

### Docker & Containers

* Exclude `.env`, `.env.*`, and local credentials in `.dockerignore` (in addition to `.gitignore`) so secrets are never baked into image layers.
* Set `ENV YAMTYPE_DOTENV=0` and an explicit `ENV YAMTYPE_ROOT=/app` in production `Dockerfile`s.
* Run containers as a non-root user (`USER appuser`). In multi-stage builds where `yamtype sync` runs as `root`, generated `__init__.pyi` stubs are written atomically with mode `0o644` so non-root runtime users can read them.

### Apache Airflow (MWAA / Cloud Composer / Self-Hosted)

* **Colocate `!yamtype(<dag_or_domain>)` files next to your pipelines** (e.g., `dags/pricing/promos.yaml` with `!yamtype(promos)` and `dags/etl/ingest.yaml` with `!yamtype(ingest)`), and use `exclude` in `.yamtype` / `pyproject.toml` if your DAG repo holds archived or fixture YAML directories. Untagged Airflow/Helm/CI YAML files in the same bucket are skipped automatically.
* **Never place `.env` files in S3/GCS DAG buckets** (DAG storage is often readable across tasks and teams). Set `YAMTYPE_DOTENV=0` in Airflow worker environments and inject secrets via Airflow Connections/Secrets Backend or environment variables.
* **Keep `import yamtype as yp` at DAG top level and validate inside tasks:** `import yamtype` does zero filesystem scanning or I/O, and `!env` resolves lazily, keeping scheduler DAG parsing green without worker secrets. Call `yp.check(strict_env=True)` inside task execution to fail fast when required secrets are missing.
* **Never pass resolved secrets or `dict(yp.secrets)` into XCom or `op_kwargs`.** `dict(yp.secrets)` iterates and resolves every `!env` binding, and XCom persists plaintext values in the Airflow metadata database. Resolve `yp.secrets.<key>` directly inside the task body instead.
* **Register resolved secrets with `SecretsMasker`:** Once accessed, `yp.secrets.api_key` is a normal Python `str`. Call `airflow.utils.log.secrets_masker.mask_secret(yp.secrets.api_key)` before passing secrets to libraries that may log arguments.
* **Set explicit `YAMTYPE_ROOT` in shared workers** (and multi-DAG environments) so multi-file discovery is strictly scoped to the intended project directory instead of walking upward to an ancestor `pyproject.toml` or `.yamtype`. `yamtype` registers POSIX `os.register_at_fork` hooks to reset internal locks, clear cached config, and invalidate cached `!env` cells (even on section references saved before `fork()`) in forked children (safe for Celery prefork and Gunicorn workers).

### AWS (EKS / IRSA, ECS, Lambda)

* Prefer IAM Roles for Service Accounts (IRSA), ECS task roles / Secrets Manager env injection, or Lambda environment variables with `YAMTYPE_DOTENV=0`.
* Always set explicit `YAMTYPE_ROOT` (e.g., `/var/task` in Lambda or `/app` in ECS) so upward directory walks cannot pick up an untrusted `.yamtype` or `pyproject.toml` in `/tmp` or a shared parent directory.

### GCP (Workload Identity Federation, Cloud Run, Cloud Composer)

* Prefer Workload Identity Federation (WIF) and Secret Manager environment/volume injection over static service-account JSON key files, with `YAMTYPE_DOTENV=0` and explicit `YAMTYPE_ROOT`.
* For local development only, `yamtype`'s `.env` parser supports multiline single-quoted GCP Service Account JSON and PEM private keys; never ship those `.env` files to Cloud Run or Composer buckets.

### Kubernetes

* Mount ConfigMaps and Secrets inside `YAMTYPE_ROOT`. `yamtype` supports Kubernetes `..data` internal symlinks (automatically pruning kubelet's `..*` snapshot directories during scanning) while rejecting any symlink escaping `YAMTYPE_ROOT`.
* **ConfigMap / Secret rotation vs. process-lifetime cache:** Outside notebooks, `yamtype` caches the loaded YAML config tree per `(YAMTYPE_ROOT, YAMTYPE_ENV)` for the lifetime of the process (resetting in forked children or on `yp.reload()`). While `!env` bindings reactively re-read if `os.environ`, `YAMTYPE_DOTENV`, or a mounted `.env` file changes, atomic `..data` YAML ConfigMap rotations take effect on `yp.reload()` or new processes / pod rollouts—trigger a rolling restart (e.g., via Reloader or config-hash pod annotations) when rotating mounted configs or pod environment variables.

---

## Typing Patterns & Architecture Notes

### One-Venv-Per-Project Design

`yamtype sync` writes `__init__.pyi` directly into the active virtual environment's `site-packages/yamtype/` directory alongside `py.typed` (a PEP 561 colocated stub). This enables zero-config discovery in `pyright`, `mypy`, `ty`, and every Python IDE, with the deliberate trade-off that **each project must use its own virtual environment**.

To prevent accidentally writing stubs into an ephemeral `uvx` environment or the wrong interpreter, `yamtype sync` refuses to run (exit code `2`) if `VIRTUAL_ENV` is set and does not match `sys.prefix`. Run `uv run yamtype sync` inside your project environment, or pass `--out <path>` explicitly.

### Quoted Section Type Annotations

Generated section classes are named in full-path PascalCase prefixed with `_` (e.g., `model` → `_Model`, `train.model` → `_TrainModel`). Annotate helper functions using quoted string annotations so they work cleanly at runtime without importing stub-only classes:

```python
import yamtype as yp

def fit(cfg: "yp._Model") -> float:
    return cfg.threshold * cfg.layers

fit(yp.model)
```

### Pre-Commit (`check-yaml --unsafe`) & CI

Standard YAML linters such as `pre-commit-hooks`'s `check-yaml` reject custom YAML `!tags` by default. Pass `--unsafe` to `check-yaml` and pair it with `yamtype check` and `yamtype sync --check`:

```yaml
repos:
  - repo: https://github.com/pre-commit/pre-commit-hooks
    rev: v5.0.0
    hooks:
      - id: check-yaml
        args: ["--unsafe"]
```

In CI:

```bash
uv run yamtype check
uv run yamtype sync --check
```

### Airflow & `multiprocessing` (`spawn` / `forkserver`)

* **Airflow DAG parsing:** `import yamtype as yp` performs zero filesystem I/O, and `!env` values resolve lazily on first attribute access. Scheduler DAG parse loops stay green even when worker-only secrets are absent from the scheduler environment. Call `yp.check(strict_env=True)` inside task execution (or app startup) to fail fast when required secrets are missing.
* **`spawn` / `forkserver` workers:** Set `YAMTYPE_ROOT` (and `YAMTYPE_ENV` if used) in the parent environment before spawning workers so child processes inherit the config root regardless of working directory. Passing any config section (`yp.model`, `yp.secrets`) across process boundaries is also safe: pickled sections carry `config_root` (so workers can locate `.env`) without ever serializing plaintext secrets.

---

## CLI Reference

| Command | Purpose | Flags |
| --- | --- | --- |
| `yamtype --version` | Print installed version | — |
| `yamtype check` | Validate all discovered `!yamtype` files and untagged sibling overlays | `--strict-env`, `--json` |
| `yamtype sync` | Write colocated `site-packages/yamtype/__init__.pyi` | `--check`, `--out <path>` |
| `yamtype tree` | Print every resolved `yp.*` key, `!tag`, secret-safe value (`<$VAR_NAME>`), and `file:line` | `--env <name>`, `--json` |

**Exit codes:** `0` = success, `1` = validation/config error or stale stub, `2` = CLI usage error, missing project root / zero `!yamtype` files, or mismatched `VIRTUAL_ENV`.

### Diagnostic Codes

| Code | Meaning |
| --- | --- |
| `E001` | Untagged leaf value |
| `E002` | Value fails type, strict-null, or bound constraint (`!env` redacted to `<$VAR_NAME>`) |
| `E003` | Invalid `!tag` syntax, malformed `!yamtype(...)` header, unknown tag, or malformed `%` escape in `default=` |
| `E004` | Invalid Python identifier, leading `_`, `keys`, or top-level `check`/`reload`/`to_dict` (key or `!yamtype(<name>)` mount) |
| `E005` | Missing required `!env` variable |
| `E006` | Malformed YAML/TOML syntax, non-mapping document root, invalid settings, or file containment/size error |
| `E007` | Missing or stale `.pyi` stub (`yamtype sync --check`) |
| `E008` | `!tag` found inside an untagged overlay file |
| `E009` | Duplicate key in YAML mapping |
| `E010` | Unknown key in overlay file (not defined in its base `!yamtype` file) |
| `E011` | Unsupported YAML alias (`*`) or merge key (`<<`) |
| `E012` | `YAMTYPE_ENV` set but matches zero untagged overlay files across all discovered base files |
| `E013` | Cross-file namespace / top-level key collision or ambiguous `.yaml`+`.yml` overlay pair |
| `E014` | Overlay file or active environment is not listed in configured `environments` |
| `W001` | Warning: non-yamtype YAML file has a near-miss header tag (e.g. `!yamltype(...)`) |

---

## Using with Coding Agents

Paste this block into your project's `AGENTS.md` or `CLAUDE.md` so coding agents inspect, edit, and type-check `yamtype` configs without guessing:

```markdown
## Configuration (`yamtype`)

- **Inspect config first:** Run `yamtype tree` (or `yamtype tree --json`) instead of grepping YAML files. It lists every `yp.*` key, `!tag`, value, and `file:line` while masking `!env` secrets as `<$VAR_NAME>`.
- **Use in Python:** Always read config via `import yamtype as yp` (`yp.section.key`); never parse `yamtype` YAML files manually with `yaml` or `ruamel`. Quote section type annotations in function signatures: `def fit(cfg: "yp._Model") -> None:`.
- **File headers:** Only YAML files whose root node is tagged `!yamtype` (mounted flat onto `yp.*`) or `!yamtype(name)` (mounted under `yp.<name>.*`) are loaded. Filenames never create namespaces.
- **Tag syntax:** Every leaf value in a base file must have a `!tag`. Tag parameters use **semicolons `;`**, never commas (`,`), and `?` has no leading space:
  - `!str`, `!str(min=1;max=64)`, `!int(1;100)`, `!float(0.0;1.0)`, `!float(gt=0.0)`, `!bool`
  - `!enum(a;b;c)`, `!date` (`YYYY-MM-DD`), `!datetime`, `!path`, `!url`
  - `!list(T;min=1)`, `!dict(K;V)`, `!env(int(1;64);default=4) VAR_NAME` (`default=` uses `%20` for spaces; `!env` / `!env(str)` rejects `""` by default—use `!env(str(min=0))` to allow empty)
  - Append `?` for nullable values (`!str?`, `!env(str)?`); write explicit `null` or `~`, never a blank value.
- **Overlays (`<stem>.<env>.yaml`):** Plain untagged YAML only—never put `!tags` in overlays and never add keys missing from the base file.
- **Forbidden YAML:** No keys starting with `_`, no key named `keys`, no top-level `check`/`reload`/`to_dict`, no duplicate keys, no anchors/aliases (`*`) or merge keys (`<<`).
- **After any config edit:** Run `yamtype check --json` (fix any reported errors) and then `yamtype sync` to refresh `.pyi` stubs before running `pyright`, `mypy`, or `ty`.
```

---

## License

MIT — see [LICENSE](LICENSE).
