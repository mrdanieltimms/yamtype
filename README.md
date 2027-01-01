<p align="center">
  <img src="https://raw.githubusercontent.com/mrdanieltimms/yamtype/main/assets/banner.png" alt="yamtype — typed YAML for Python" width="100%">
</p>

[![CI](https://github.com/mrdanieltimms/yamtype/actions/workflows/ci.yml/badge.svg)](https://github.com/mrdanieltimms/yamtype/actions/workflows/ci.yml)
[![codecov](https://codecov.io/gh/mrdanieltimms/yamtype/graph/badge.svg)](https://codecov.io/gh/mrdanieltimms/yamtype)
[![PyPI version](https://img.shields.io/pypi/v/yamtype.svg)](https://pypi.org/project/yamtype/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Typed: PEP 561](https://img.shields.io/badge/typed-pyright%20%7C%20mypy%20%7C%20ty-blue.svg)](https://typing.python.org/en/latest/spec/distributing.html)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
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

### 2. Create `config.yaml` at your project root

```yaml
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

### 3. Validate and sync type stubs

```bash
uv run yamtype check
uv run yamtype sync
```

### 4. Import and use with full static typing

```python
import yamtype as yp

# Eagerly validate config.yaml, active overlay, and all required !env vars at startup
yp.check()

# Typed dot-access, indexing, iteration, and dict() conversion
lr: float = yp.model.threshold
threshold: float = yp.model["threshold"]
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
| `!env` | Optional inner type & `default=X` | Inner type (default `str`) | Inner type | Scalar is the env var name (`!env(int(1;64);default=4) MAX_WORKERS`). `default=` is percent-decoded (`%20` → space); malformed `%` escapes fail with `E003`. |
| `<tag>?` | Trailing `?` with no space | `T \| None` | `T \| None` | Accepts plain unquoted `null` or `~` (or unset env var for `!env(...)?`). |

### Strict YAML & Key Rules

* **Every leaf value must be tagged (`E001`).** Untagged mappings are config sections; the document root must be an untagged YAML mapping (`E006`).
* **Strict nulls (`E002`):** Only plain, unquoted `null` or `~` evaluates to `None`. Quoted `"null"` / `"~"` are literal strings. Empty/blank unquoted scalars (e.g. `foo: !str?` followed by newline) are always rejected.
* **Duplicate keys (`E009`)** and **YAML aliases (`*ref`) / merge keys (`<<`) (`E011`)** are rejected.
* **Strict section key names (`E004`):** Keys must be valid non-keyword Python identifiers, must not start with `_`, must not be named `keys` (preserves `dict(yp.section)`), and must not be named `check` at the top level.

---

## Untagged Environment Overlays (`YAMTYPE_ENV`)

Define environment-specific overrides in sibling files named `config.<env>.yaml` next to `config.yaml`:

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

Activate an overlay with `YAMTYPE_ENV`:

```bash
YAMTYPE_ENV=prod python app.py
```

* Nested untagged mapping sections merge recursively.
* Tagged leaves—including `!list(...)` and `!dict(...)`—**replace the base leaf whole**.
* Overriding an `!env` key in an overlay provides the **literal value directly** (validated against the inner tag), not a replacement env var name.
* Overlays must be untagged (`E008`) and may only reference keys defined in `config.yaml` (`E010`).
* If `YAMTYPE_ENV` is set and `config.<env>.yaml` does not exist, loading fails loudly with `E012`.
* `yamtype check` validates **all** sibling `config.*.yaml` files regardless of whether `YAMTYPE_ENV` is set.

---

## Config Root, `.env`, and Zero-Leak Secrets

### Root Resolution

1. If `YAMTYPE_ROOT` is set, `yamtype` uses `Path(YAMTYPE_ROOT).resolve()` and requires `config.yaml` there. Setting `YAMTYPE_ROOT=""` fails closed (`FileNotFoundError`) instead of walking upward from CWD.
2. Otherwise, `yamtype` walks upward from `Path.cwd()` to the nearest ancestor containing `config.yaml` (never scanning subdirectories or `/`).
3. Root resolution is cached on `(os.environ.get("YAMTYPE_ROOT"), os.environ.get("YAMTYPE_ENV"))`, so calling `os.chdir()` after initial load keeps working and tests can switch fixtures via `monkeypatch.setenv("YAMTYPE_ROOT", ...)` without any reset API.
4. All loaded files (`config.yaml`, overlays, `.yamtype`, `pyproject.toml`, `.env`, and custom `dotenv` paths) must resolve inside `config_root` as regular files (supporting internal Kubernetes `..data` symlinks while rejecting escaping symlinks and path traversal with `E006` / `E012`).

### `.env` Precedence & Settings (Opt-In by Default)

`!env` resolves in strict order: **`os.environ` → optional `<root>/.env` fallback → percent-decoded `default=`**.

To prevent stray `.env` files from ever being loaded accidentally in Docker, Kubernetes, Airflow, AWS, or GCP deployments, **`.env` loading is disabled by default (`dotenv = false`)**. When enabled, `yamtype`'s built-in `.env` parser never mutates `os.environ`, reads `.env` lazily only when a `!env` variable is absent from `os.environ`, supports multiline single/double-quoted PEM keys and JSON, and silently ignores a missing `.env` file.

Opt in for local development via `YAMTYPE_DOTENV=1` (or `true`/`yes`/`on`), or in `<root>/.yamtype` (TOML) / `[tool.yamtype]` in `<root>/pyproject.toml`:

```toml
[tool.yamtype]
dotenv = false  # default: false | true | ".env.local" (overridden by YAMTYPE_DOTENV)
```

`YAMTYPE_DOTENV` is parsed strictly (case-insensitive `0`/`false`/`no`/`off` always disables `.env`; `1`/`true`/`yes`/`on` enables `.env` locally; empty or unrecognized values fail closed with `E006`). Likewise, `YAMTYPE_ENV=""` fails closed with `E012`.

### Zero-Leak Secret Guarantees

1. Validation failures (`E002`) from `!env` values redact the value to `<$VAR_NAME>`, clear `exc.__context__ = None` (`from None`), and keep raw secrets and `.env` maps out of stack-frame `f_locals` so APM tools (Sentry, Datadog, `rich.traceback`) never capture plaintext secrets.
2. `repr()` on config sections, dicts, and internal `.env` maps renders `!env` entries as `<$VAR_NAME>` (or `<_RedactedEnvMap(N keys)>`), even after resolution.
3. `pickle` and `copy.deepcopy` (`__reduce__`) serialize only `(var_name, tag_spec, config_root, dotenv_setting)`—never the resolved secret—and re-resolve lazily on unpickle.

---

## Security & Production Deployment

### Schema Hygiene

* **Use `!env(str(min=1))` for required secrets** so an empty environment variable (`API_KEY=""`) fails validation with `E002` instead of silently passing as an empty string.
* **Never store secrets as literal overrides in `config.<env>.yaml`.** Overlays are plain YAML files typically tracked in Git, and literal overlay values are not redacted in diagnostics or `repr()`. Keep secrets in `!env(...)` bindings injected by your runtime secret manager.

### Docker & Containers

* Exclude `.env`, `.env.*`, and local credentials in `.dockerignore` (in addition to `.gitignore`) so secrets are never baked into image layers.
* Set `ENV YAMTYPE_DOTENV=0` and an explicit `ENV YAMTYPE_ROOT=/app` in production `Dockerfile`s.
* Run containers as a non-root user (`USER appuser`). In multi-stage builds where `yamtype sync` runs as `root`, generated `__init__.pyi` stubs are written atomically with mode `0o644` so non-root runtime users can read them.

### Apache Airflow (MWAA / Cloud Composer / Self-Hosted)

* **Never place `.env` files in S3/GCS DAG buckets** (DAG storage is often readable across tasks and teams). Set `YAMTYPE_DOTENV=0` in Airflow worker environments and inject secrets via Airflow Connections/Secrets Backend or environment variables.
* **Keep `import yamtype as yp` at DAG top level and validate inside tasks:** `import yamtype` does zero I/O and `!env` resolves lazily, keeping scheduler DAG parsing green without worker secrets. Call `yp.check(strict_env=True)` inside task execution to fail fast when required secrets are missing.
* **Never pass resolved secrets or `dict(yp.secrets)` into XCom or `op_kwargs`.** `dict(yp.secrets)` iterates and resolves every `!env` binding, and XCom persists plaintext values in the Airflow metadata database. Resolve `yp.secrets.<key>` directly inside the task body instead.
* **Register resolved secrets with `SecretsMasker`:** Once accessed, `yp.secrets.api_key` is a normal Python `str`. Call `airflow.utils.log.secrets_masker.mask_secret(yp.secrets.api_key)` before passing secrets to libraries that may log arguments.
* **Set explicit `YAMTYPE_ROOT` in shared workers** (and multi-DAG environments) so tasks never resolve an unintended ancestor `config.yaml`. `yamtype` registers POSIX `os.register_at_fork` hooks to reset internal locks, clear cached config, and invalidate cached `!env` cells (even on section references saved before `fork()`) in forked children (safe for Celery prefork and Gunicorn workers).

### AWS (EKS / IRSA, ECS, Lambda)

* Prefer IAM Roles for Service Accounts (IRSA), ECS task roles / Secrets Manager env injection, or Lambda environment variables with `YAMTYPE_DOTENV=0`.
* Always set explicit `YAMTYPE_ROOT` (e.g., `/var/task` in Lambda or `/app` in ECS) so upward directory walks cannot pick up an untrusted `config.yaml` placed in `/tmp` or a shared parent directory.

### GCP (Workload Identity Federation, Cloud Run, Cloud Composer)

* Prefer Workload Identity Federation (WIF) and Secret Manager environment/volume injection over static service-account JSON key files, with `YAMTYPE_DOTENV=0` and explicit `YAMTYPE_ROOT`.
* For local development only, `yamtype`'s `.env` parser supports multiline single-quoted GCP Service Account JSON and PEM private keys; never ship those `.env` files to Cloud Run or Composer buckets.

### Kubernetes

* Mount ConfigMaps and Secrets inside `config_root`. `yamtype` supports Kubernetes `..data` internal symlinks for `config.yaml`, overlays, and `.env` while rejecting any symlink escaping `config_root`.
* **ConfigMap / Secret rotation vs. process-lifetime cache:** `yamtype` caches the loaded config tree and resolved `!env` values per `(YAMTYPE_ROOT, YAMTYPE_ENV)` for the lifetime of the process (resetting only in forked children). Atomic `..data` rotations take effect on new processes / pod rollouts—trigger a rolling restart (e.g., via Reloader or config-hash pod annotations) when rotating mounted configs or secrets.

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
| `yamtype check` | Validate `config.yaml` and all sibling `config.*.yaml` overlays | `--strict-env`, `--json` |
| `yamtype sync` | Write colocated `site-packages/yamtype/__init__.pyi` | `--check`, `--out <path>` |

**Exit codes:** `0` = success, `1` = validation/config error or stale stub, `2` = CLI usage error, missing `config.yaml`, or mismatched `VIRTUAL_ENV`.

### Diagnostic Codes

| Code | Meaning |
| --- | --- |
| `E001` | Untagged leaf value |
| `E002` | Value fails type, strict-null, or bound constraint (`!env` redacted to `<$VAR_NAME>`) |
| `E003` | Invalid `!tag` syntax, unknown tag, or malformed `%` escape in `default=` |
| `E004` | Invalid Python identifier, leading `_`, `keys`, or top-level `check` |
| `E005` | Missing required `!env` variable |
| `E006` | Malformed YAML syntax or non-mapping document root |
| `E007` | Missing or stale `.pyi` stub (`yamtype sync --check`) |
| `E008` | `!tag` found inside an untagged overlay file |
| `E009` | Duplicate key in YAML mapping |
| `E010` | Unknown key in overlay file (not defined in `config.yaml`) |
| `E011` | Unsupported YAML alias (`*`) or merge key (`<<`) |
| `E012` | `YAMTYPE_ENV` set but matching `config.<env>.yaml` does not exist |

---

## License

MIT — see [LICENSE](LICENSE).
