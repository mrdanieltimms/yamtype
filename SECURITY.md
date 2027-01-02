# Security Policy

## Supported Versions

| Version | Supported |
| --- | --- |
| `0.1.x` | Yes |

## Reporting a Vulnerability

Please **do not** report security vulnerabilities through public GitHub issues.

Instead, report them privately via GitHub's **Private Vulnerability Reporting** on
[https://github.com/mrdanieltimms/yamtype/security/advisories/new](https://github.com/mrdanieltimms/yamtype/security/advisories/new).

Include as much detail as possible:

* A clear description of the vulnerability and potential impact.
* A minimal reproduction (discovered `!yamtype` YAML file(s), overlay/env setup, Python version, and command/snippet).
* Any suggested mitigation or fix, if you have one.

We aim to acknowledge reports within 72 hours and coordinate a fix and disclosure timeline with you.

## Security Guarantees & Design Boundaries

`yamtype` treats discovered YAML, `.yamtype`, and `pyproject.toml` files as **trusted repository configuration**, not an untrusted-input sandbox. Within that model, it applies defense-in-depth (see [docs/production.md](docs/production.md) for Docker, Airflow, AWS, GCP, and Kubernetes checklists):

### Guarantees

* **Read-only YAML composition & resource caps:** Parses YAML via `ruamel.yaml` in `YAML(typ="base", pure=True).compose()` mode—never constructs arbitrary Python objects, rejects anchors (`&`), aliases (`*`), and merge keys (`<<`), caps config/settings/`.env` reads at `10 MiB`, and caps YAML/tag nesting depth at `64`.
* **Config file containment:** All files read by `yamtype` (`!yamtype` YAML, sibling overlays, `.yamtype`, `pyproject.toml`, and `.env`) must resolve inside `config_root` as regular files (`O_NOFOLLOW`/`O_NONBLOCK` + `fstat`), supporting Kubernetes `..data` symlinks while rejecting escaping symlinks, FIFOs/devices, and oversized files.
* **Read-only runtime, zero network I/O:** Importing and reading config performs zero network calls and zero filesystem writes. Only the `yamtype sync` CLI writes files (`__init__.pyi`, atomic write with mode `0o644`, refusing mismatched `VIRTUAL_ENV`).
* **Opt-in `.env` loading:** Disabled by default (`dotenv = false`), never mutates `os.environ`, and can be force-disabled via `YAMTYPE_DOTENV=0`. Malformed `.env` errors (`E006`) cite line numbers only, never file contents.
* **Accidental-leak masking for `!env`:** Validation errors (`E002`) redact `!env` values to `<$VAR_NAME>`, clear `exc.__context__ = None` (`from None`), scrub raw secret locals from exception frames (`f_locals`), and mask `.env` maps as `<_RedactedEnvMap(N keys)>`. `repr()`, `yp.to_dict()`, `yamtype tree`, `copy.deepcopy`, and `pickle` (`__reduce__`) never emit resolved `!env` values—pickled nodes carry only `(var_name, spec, config_root, dotenv_setting)` and re-resolve lazily.

### Explicit Boundaries & Non-Goals

* **Resolved values & unpacking:** Accessing `yp.runtime.api_key`, `yp.runtime["api_key"]`, `yp.to_kwargs(yp.runtime)`, `dict(yp.runtime)`, or `**yp.runtime` resolves `!env` bindings into normal Python values. Pass secrets directly to consumers; use `yp.to_dict()` for secret-safe exports.
* **`!env` defaults and literal overlay overrides are not secrets:** `default=` values and plain YAML overlay literals live in Git and are not masked—`default=` appears in the tag column of `yamtype tree` (truncated if long; the value column shows `<$VAR_NAME>`), in full under `"env_default"` in `yamtype tree --json`, and in `E002` errors on invalid defaults; literal overlay overrides over `!env` keys replace the binding and display their literal value directly.
* **Process memory:** Resolved `!env` values are cached in memory on `_EnvCell` until the source changes or `yp.reload()`, and Python `str` objects cannot be zeroed in RAM. `yamtype` does not protect against memory inspection, core dumps, or hostile local code.
* **Leaf values & IPC:** File containment applies only to files read by `yamtype`—`!path` leaf values are not restricted to `config_root` (though leading `~` is rejected rather than expanded), and `!url` validates scheme/host syntax only (not an SSRF filter). `pickle` support is for trusted IPC (`multiprocessing`); never unpickle untrusted data.
* **Root pinning:** When `YAMTYPE_ROOT` is unset, discovery walks upward from `cwd` for `.yamtype` or `pyproject.toml`. Always set `YAMTYPE_ROOT` explicitly in production and shared environments.
