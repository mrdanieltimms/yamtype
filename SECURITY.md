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

`yamtype` is designed with defense-in-depth for production deployments (Docker, Kubernetes, Airflow, AWS, GCP):

* **Read-only YAML composition:** Uses `ruamel.yaml` in `YAML(typ="base", pure=True).compose()` mode—never constructs arbitrary Python objects and rejects YAML aliases (`*`) and merge keys (`<<`).
* **Strict file containment:** Discovered `!yamtype` YAML files, sibling overlays, `.yamtype`, `pyproject.toml`, and `.env` files must resolve within `config_root` as regular files (supporting internal Kubernetes `..data` symlinks while rejecting escaping symlinks, special files, and oversized inputs).
* **Opt-in `.env` loading:** `.env` fallback is **disabled by default** (`dotenv = false`) so stray `.env` files are never loaded accidentally in production. Opt in locally via `YAMTYPE_DOTENV=1` or `dotenv = true` / `".env.local"`, and force-disable in production via `YAMTYPE_DOTENV=0` (or `false`).
* **Zero-leak `!env` handling:** Validation failures redact secret values to `<$VAR_NAME>`, clear `exc.__context__ = None`, and keep secrets out of `repr()`, `pickle`, and stack-frame `f_locals`.
