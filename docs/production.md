# Production Deployment Guide

Deployment checklists for running `yamtype` safely in containers, orchestrators, and cloud runtimes. For vulnerability reporting and security internals, see [SECURITY.md](../SECURITY.md); for core usage, see [README.md](../README.md).

## Secret & Schema Hygiene

* **Masking stops on read.** Once accessed, `yp.runtime.api_key` is a normal Python `str`; pass it directly to the consumer so error trackers and notebooks don't capture it.
* **Empty env vars fail closed on non-nullable `!env`.** `!env` and `!env(str)` reject `""` with `E002` instead of passing empty strings or falling back to `.env` or `default=`. Use `!env(str(min=0))` when `""` is valid, or nullable `!env(T)?` when `""` should evaluate to `None` (useful for GitHub Actions / Docker Compose optional secrets).
* **Keep secrets out of overlays.** Overlays (`*.<env>.yaml`) are plain YAML files tracked in Git; inject secrets via `!env(...)` from your runtime secret manager instead.

## Docker & Containers

* Exclude `.env`, `.env.*`, and local credentials in both `.dockerignore` and `.gitignore` so secrets never enter image layers.
* Set `ENV YAMTYPE_DOTENV=0` and an explicit `ENV YAMTYPE_ROOT=/app` in production `Dockerfile`s.
* Run containers as a non-root user (`USER appuser`). Generated `__init__.pyi` stubs are written atomically with mode `0o644` so non-root users can read stubs built as `root`.

## Apache Airflow (MWAA / Cloud Composer / Self-Hosted)

* **Colocate configs next to DAGs.** Tag files with `!yamtype(<name>)` (e.g. `dags/pipeline/cache.yaml` with `!yamtype(cache)` and `dags/etl/ingest.yaml` with `!yamtype(ingest)`).
* **Ignore non-yamtype YAML.** Untagged Airflow, Helm, and CI YAML files are skipped automatically; use `exclude` in `.yamtype` or `pyproject.toml` for archive or fixture folders.
* **Never put `.env` files in DAG buckets.** Set `YAMTYPE_DOTENV=0` on workers and inject secrets via Airflow Connections, Secrets Backends, or environment variables.
* **Import at DAG top level, validate in tasks.** `import yamtype as yp` does zero I/O and resolves `!env` lazily, keeping scheduler parsing green; call `yp.check(strict_env=True)` inside tasks (keyword-only `strict_env`; catch `yp.YamtypeError` to inspect `.diagnostics`).
* **Keep secrets out of XCom and `op_kwargs`.** `yp.to_kwargs(yp.runtime)` and `dict(yp.runtime)` resolve every `!env` entry and XCom stores plaintext in the metadata DB; read `yp.runtime.api_key` inside the task body instead.
* **Register secrets with `SecretsMasker`.** Call `airflow.utils.log.secrets_masker.mask_secret(yp.runtime.api_key)` before passing secrets to libraries that may log arguments.
* **Pin `YAMTYPE_ROOT` on shared workers.** Set explicit `YAMTYPE_ROOT` to scope discovery; POSIX `fork()` hooks automatically reset locks and cached configs in Celery prefork and Gunicorn workers.

## AWS (EKS / IRSA, ECS, Lambda)

* Prefer IAM Roles for Service Accounts (IRSA), ECS task roles with Secrets Manager env injection, or Lambda environment variables with `YAMTYPE_DOTENV=0`.
* Set explicit `YAMTYPE_ROOT` (e.g. `/var/task` in Lambda or `/app` in ECS) so upward walks cannot pick up an untrusted `.yamtype` or `pyproject.toml` in `/tmp` or a parent directory.

## GCP (Workload Identity Federation, Cloud Run, Cloud Composer)

* Prefer Workload Identity Federation (WIF) and Secret Manager env or volume injection over static JSON key files, with `YAMTYPE_DOTENV=0` and explicit `YAMTYPE_ROOT`.
* For local dev only, `yamtype`'s `.env` parser supports multiline single-quoted GCP Service Account JSON and PEM keys; never ship `.env` files to Cloud Run or Composer buckets.

## Kubernetes

* Mount ConfigMaps and Secrets inside `YAMTYPE_ROOT`. `yamtype` supports kubelet's `..data` symlinks (skipping `..*` snapshot dirs) and rejects any symlink escaping `YAMTYPE_ROOT`.
* Outside notebooks, loaded YAML configs stay cached per `(YAMTYPE_ROOT, YAMTYPE_ENV)` until `yp.reload()` or a new process.
* While `!env` bindings reactively pick up env or mounted `.env` changes, YAML ConfigMap rotations require `yp.reload()` or a rolling pod restart (e.g. via Reloader or config-hash annotations).

## Multiprocessing (`spawn` / `forkserver`)

Set `YAMTYPE_ROOT` (and `YAMTYPE_ENV` if used) in the parent environment before spawning workers so child processes inherit the project root regardless of working directory. Passing config sections (`yp.pipeline`, `yp.runtime`) across processes is safe: pickled sections carry the config root and re-resolve `!env` lazily without serializing secrets.
