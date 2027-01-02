from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from yamtype import __version__
from yamtype._cli import main

_VENV_BIN = Path(sys.executable).parent


def _run_cli(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    cli_bin = shutil.which("yamtype", path=str(_VENV_BIN))
    cmd = [cli_bin, *args] if cli_bin is not None else [sys.executable, "-m", "yamtype._cli", *args]
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_cli_version_and_no_subcommand(tmp_path: Path) -> None:
    res = _run_cli(["--version"], cwd=tmp_path)
    assert res.returncode == 0
    assert __version__ in res.stdout

    res_empty = _run_cli([], cwd=tmp_path)
    assert res_empty.returncode == 2


def test_cli_check_human_and_json_and_inactive_overlays(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        """!yamtype
model:
  lr: !float(0.0;1.0) 0.1
secrets:
  port: !env(int(1;65535)) APP_PORT
""",
        encoding="utf-8",
    )
    (tmp_path / "config.prod.yaml").write_text("model:\n  lr: 0.01\n", encoding="utf-8")

    env = dict(os.environ)
    env["YAMTYPE_ROOT"] = str(tmp_path)
    env.pop("YAMTYPE_ENV", None)
    env.pop("APP_PORT", None)

    # Without --strict-env, missing APP_PORT is allowed
    res_ok = _run_cli(["check"], cwd=tmp_path, env=env)
    assert res_ok.returncode == 0
    assert "Checked config.yaml" in res_ok.stdout

    # --json output on success
    res_json_ok = _run_cli(["check", "--json"], cwd=tmp_path, env=env)
    assert res_json_ok.returncode == 0
    payload = json.loads(res_json_ok.stdout)
    assert payload["ok"] is True
    assert payload["diagnostics"] == []

    # --strict-env fails with E005 when APP_PORT is missing
    res_strict = _run_cli(["check", "--strict-env", "--json"], cwd=tmp_path, env=env)
    assert res_strict.returncode == 1
    p_strict = json.loads(res_strict.stdout)
    assert p_strict["ok"] is False
    assert p_strict["diagnostics"][0]["code"] == "E005"
    assert p_strict["diagnostics"][0]["value"] == "APP_PORT"
    assert "'APP_PORT'" in p_strict["diagnostics"][0]["message"]
    assert p_strict["diagnostics"][0]["line"] == 5
    assert p_strict["diagnostics"][0]["col"] >= 1
    assert p_strict["diagnostics"][0]["key"] == "secrets.port"
    assert p_strict["diagnostics"][0]["tag"] == "!env(int(1;65535))"

    # --strict-env redacts bad secret value in JSON output
    bad_secret = "SUPER_SECRET_INVALID_PORT"
    env_bad_secret = dict(env, APP_PORT=bad_secret)
    res_bad_secret = _run_cli(["check", "--strict-env", "--json"], cwd=tmp_path, env=env_bad_secret)
    assert res_bad_secret.returncode == 1
    assert bad_secret not in res_bad_secret.stdout
    assert bad_secret not in res_bad_secret.stderr
    p_bad = json.loads(res_bad_secret.stdout)
    assert p_bad["diagnostics"][0]["code"] == "E002"
    assert p_bad["diagnostics"][0]["value"] == "<$APP_PORT>"

    # Inactive bad overlay fails yamtype check even when YAMTYPE_ENV is unset
    (tmp_path / "config.broken.yaml").write_text("model:\n  typo_key: 1\n", encoding="utf-8")
    res_ov = _run_cli(["check", "--json"], cwd=tmp_path, env=env)
    assert res_ov.returncode == 1
    p_ov = json.loads(res_ov.stdout)
    assert p_ov["diagnostics"][0]["code"] == "E010"
    assert p_ov["diagnostics"][0]["file"].endswith("config.broken.yaml")


def test_cli_check_missing_root_exits_2(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    env = dict(os.environ)
    env["YAMTYPE_ROOT"] = str(empty)
    res = _run_cli(["check"], cwd=empty, env=env)
    assert res.returncode == 2


def test_cli_sync_out_check_and_venv_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "config.yaml").write_text("!yamtype\nmodel:\n  lr: !float 0.01\n", encoding="utf-8")

    stub_out = tmp_path / "out" / "__init__.pyi"
    env = dict(os.environ)
    env["YAMTYPE_ROOT"] = str(proj)
    env.pop("YAMTYPE_ENV", None)

    # --check fails with E007 before sync
    res_missing = _run_cli(["sync", "--check", "--out", str(stub_out)], cwd=proj, env=env)
    assert res_missing.returncode == 1
    assert "E007" in res_missing.stderr

    # sync writes stub
    res_write = _run_cli(["sync", "--out", str(stub_out)], cwd=proj, env=env)
    assert res_write.returncode == 0
    assert stub_out.is_file()
    baseline_stub = stub_out.read_text(encoding="utf-8")

    # --check passes immediately after sync
    res_fresh = _run_cli(["sync", "--check", "--out", str(stub_out)], cwd=proj, env=env)
    assert res_fresh.returncode == 0

    # yamtype sync and sync --check ignore YAMTYPE_ENV (valid or nonexistent env),
    # while validating all sibling overlays so broken overlays fail with exit 1
    (proj / "config.prod.yaml").write_text("model:\n  lr: 0.99\n", encoding="utf-8")
    for env_val in ("prod", "does_not_exist"):
        env_with_ov = dict(env, YAMTYPE_ENV=env_val)
        res_sync_ov = _run_cli(["sync", "--out", str(stub_out)], cwd=proj, env=env_with_ov)
        assert res_sync_ov.returncode == 0, res_sync_ov.stderr
        assert stub_out.read_text(encoding="utf-8") == baseline_stub
        res_chk_ov = _run_cli(
            ["sync", "--check", "--out", str(stub_out)], cwd=proj, env=env_with_ov
        )
        assert res_chk_ov.returncode == 0, res_chk_ov.stderr
    (proj / "config.broken.yaml").write_text("unknown_key: !int 1\n", encoding="utf-8")
    res_sync_broken = _run_cli(["sync", "--out", str(stub_out)], cwd=proj, env=env)
    assert res_sync_broken.returncode == 1
    assert "E010" in res_sync_broken.stderr
    (proj / "config.prod.yaml").unlink()
    (proj / "config.broken.yaml").unlink()

    # Any 1-char drift causes --check to exit 1 with E007
    stub_out.write_text(stub_out.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    res_stale = _run_cli(["sync", "--check", "--out", str(stub_out)], cwd=proj, env=env)
    assert res_stale.returncode == 1
    assert "E007" in res_stale.stderr

    # Simulated uvx / mismatched VIRTUAL_ENV exits 2 when --out is not passed
    fake_venv = tmp_path / "other_project_venv"
    fake_venv.mkdir()
    env_mismatch = dict(env, VIRTUAL_ENV=str(fake_venv))
    res_mismatch = _run_cli(["sync"], cwd=proj, env=env_mismatch)
    assert res_mismatch.returncode == 2
    assert "uv run yamtype sync" in res_mismatch.stderr
    assert "--out" in res_mismatch.stderr

    # Passing --out bypasses VIRTUAL_ENV mismatch guard
    res_out_ok = _run_cli(["sync", "--out", str(stub_out)], cwd=proj, env=env_mismatch)
    assert res_out_ok.returncode == 0

    # Direct in-process main() smoke check
    monkeypatch.setenv("YAMTYPE_ROOT", str(proj))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    assert main(["check"]) == 0
    assert main(["sync", "--check", "--out", str(stub_out)]) == 0

    # --out pointing to an existing directory exits 2 cleanly
    existing_dir = tmp_path / "already_a_dir"
    existing_dir.mkdir()
    res_dir = _run_cli(["sync", "--out", str(existing_dir)], cwd=proj, env=env)
    assert res_dir.returncode == 2
    assert "error:" in res_dir.stderr

    # Corrupt non-UTF-8 stub file is reported as stale E007 (exit 1)
    stub_out.write_bytes(b"\xff\xfe\x00")
    res_corrupt = _run_cli(["sync", "--check", "--out", str(stub_out)], cwd=proj, env=env)
    assert res_corrupt.returncode == 1
    assert "E007" in res_corrupt.stderr

    # Invalid UTF-8 config.yaml emits structured E006 JSON (exit 1)
    bad_proj = tmp_path / "bad_utf8"
    bad_proj.mkdir()
    (bad_proj / "config.yaml").write_bytes(b"!yamtype\na: !str \xff\xfe\n")
    env_bad = dict(env, YAMTYPE_ROOT=str(bad_proj))
    res_bad_utf8 = _run_cli(["check", "--json"], cwd=bad_proj, env=env_bad)
    assert res_bad_utf8.returncode == 1
    p_utf8 = json.loads(res_bad_utf8.stdout)
    assert p_utf8["ok"] is False
    assert p_utf8["diagnostics"][0]["code"] == "E006"


def test_cli_main_in_process_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "config.yaml").write_text("!yamtype\nx: !int 1\n", encoding="utf-8")
    monkeypatch.setenv("YAMTYPE_ROOT", str(proj))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)

    # 0, 1, and 2 overlays human + json messages
    assert main(["check"]) == 0
    assert "Checked config.yaml" in capsys.readouterr().out
    assert main(["check", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    (proj / "config.dev.yaml").write_text("x: 2\n", encoding="utf-8")
    assert main(["check"]) == 0
    assert "+ 1 overlay" in capsys.readouterr().out

    (proj / "config.prod.yaml").write_text("x: 3\n", encoding="utf-8")
    assert main(["check"]) == 0
    assert "+ 2 overlays" in capsys.readouterr().out

    # Human error output on stderr
    (proj / "config.broken.yaml").write_text("unknown_key: 1\n", encoding="utf-8")
    assert main(["check"]) == 1
    assert "E010" in capsys.readouterr().err
    (proj / "config.broken.yaml").unlink()

    # Invalid .yamtype TOML triggers YamtypeError catch path in _cmd_check
    (proj / ".yamtype").write_text("dotenv = [broken\n", encoding="utf-8")
    assert main(["check", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["diagnostics"][0]["code"] == "E006"
    (proj / ".yamtype").unlink()

    # Missing root -> exit 2
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("YAMTYPE_ROOT", str(empty))
    assert main(["check"]) == 2
    assert "error:" in capsys.readouterr().err

    # sync in-process: write, check ok, check stale, invalid config, dir error, no subcommand
    monkeypatch.setenv("YAMTYPE_ROOT", str(proj))
    out_stub = tmp_path / "inproc.pyi"
    assert main(["sync", "--check", "--out", str(out_stub)]) == 1
    assert "E007" in capsys.readouterr().err
    assert main(["sync", "--out", str(out_stub)]) == 0
    assert "Synced 1 key" in capsys.readouterr().out
    assert main(["sync", "--out", str(out_stub)]) == 0
    assert "already up to date" in capsys.readouterr().out
    assert main(["sync", "--check", "--out", str(out_stub)]) == 0
    assert "up to date" in capsys.readouterr().out

    assert main(["sync", "--out", str(empty)]) == 2
    assert "error:" in capsys.readouterr().err

    (proj / "config.yaml").write_text("!yamtype\nbad: 123\n", encoding="utf-8")
    assert main(["sync", "--out", str(out_stub)]) == 1
    assert "E001" in capsys.readouterr().err

    assert main([]) == 2
    assert "usage:" in capsys.readouterr().err


def test_cli_multifile_check_json_collisions_and_sync(tmp_path: Path) -> None:
    proj = tmp_path / "multi"
    (proj / "src" / "pricing").mkdir(parents=True)
    (proj / "config.yaml").write_text(
        "!yamtype\nmodel:\n  lr: !float(0.0;1.0) 0.1\n",
        encoding="utf-8",
    )
    (proj / "src" / "pricing" / "promos.yaml").write_text(
        "!yamtype(promos)\n# Buy one get one free\nbogof: !bool true\n",
        encoding="utf-8",
    )
    (proj / "src" / "pricing" / "promos.prod.yaml").write_text("bogof: false\n", encoding="utf-8")
    (proj / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")

    env = dict(os.environ)
    env["YAMTYPE_ROOT"] = str(proj)
    env.pop("YAMTYPE_ENV", None)

    res_ok = _run_cli(["check"], cwd=proj, env=env)
    assert res_ok.returncode == 0
    assert "Checked 2 files (+ 1 overlay, 2 keys)" in res_ok.stdout

    res_json = _run_cli(["check", "--json"], cwd=proj, env=env)
    assert res_json.returncode == 0
    payload = json.loads(res_json.stdout)
    assert payload["ok"] is True
    assert len(payload["files"]) == 2
    assert len(payload["overlays"]) == 1

    stub_out = tmp_path / "multi_stub.pyi"
    res_sync = _run_cli(["sync", "--out", str(stub_out)], cwd=proj, env=env)
    assert res_sync.returncode == 0
    stub_text = stub_out.read_text(encoding="utf-8")
    assert "src/pricing/promos.yaml:3" in stub_text
    assert "config.yaml:3" in stub_text
    assert _run_cli(["sync", "--check", "--out", str(stub_out)], cwd=proj, env=env).returncode == 0

    # Cross-file collision emits E013 JSON with exit code 1
    (proj / "dup.yaml").write_text("!yamtype(promos)\nflag: !bool false\n", encoding="utf-8")
    res_dup = _run_cli(["check", "--json"], cwd=proj, env=env)
    assert res_dup.returncode == 1
    dup_payload = json.loads(res_dup.stdout)
    assert dup_payload["ok"] is False
    assert dup_payload["diagnostics"][0]["code"] == "E013"
    assert "dup.yaml" in dup_payload["diagnostics"][0]["message"]
    assert "src/pricing/promos.yaml" in dup_payload["diagnostics"][0]["message"]


def test_cli_tree_multifile_env_masking_overlays_and_json_types(tmp_path: Path) -> None:
    proj = tmp_path / "pricing_engine"
    (proj / "src" / "forecasting").mkdir(parents=True)
    (proj / "src" / "pricing").mkdir(parents=True)

    abs_external = (tmp_path / "external_logs").resolve()

    (proj / "config.yaml").write_text(
        "!yamtype\n"
        "app:\n"
        "  market: !str NO\n"
        "  as_of_date: !date 2027-01-01\n"
        "  as_of_ts: !datetime 2027-01-01T14:30:00Z\n"
        "  output_dir: !path data/outputs\n"
        f"  abs_dir: !path {json.dumps(str(abs_external))}\n"
        "  note: !str? null\n"
        '  long_msg: !str "This is a very long message that exceeds twenty-eight chars\\nline2"\n'
        "io:\n"
        "  warehouse_url: !url https://analytics.internal.example.com/v1/warehouse\n"
        "  api_key: !env(str) PRICING_API_KEY\n"
        "  max_workers: !env(int(1;64);default=4) MAX_WORKERS\n"
        "  empty_def: !env(str(min=0);default=) EMPTY_DEF_VAR\n"
        "  debug_tag: !env(str)? DEBUG_TAG\n",
        encoding="utf-8",
    )
    (proj / "src" / "forecasting" / "model.yaml").write_text(
        "!yamtype(model)\n"
        "# Minimum confidence score before flagging a SKU\n"
        "threshold: !float(0.0;1.0) 0.72\n"
        "quantiles: !list(float(0.0;1.0);min=1)\n"
        "  - 0.1\n"
        "  - 0.5\n"
        "  - 0.9\n"
        "big_list: !list(int) [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]\n"
        "priors:\n"
        "  dist: !enum(normal;half_normal;student_t;log_normal) normal\n"
        "  opt_dist: !enum(normal;half_normal;student_t;log_normal)? null\n",
        encoding="utf-8",
    )
    (proj / "src" / "forecasting" / "model.prod.yaml").write_text(
        "threshold: 0.85\nquantiles:\n  - 0.2\n  - 0.8\n",
        encoding="utf-8",
    )
    (proj / "src" / "pricing" / "promos.yaml").write_text(
        "!yamtype(promos)\n"
        "enabled: !bool true\n"
        "max_discount: !float(0.0;0.75) 0.4\n"
        "channel_caps: !dict(str;int(ge=0))\n"
        "  web: 500\n"
        "  app: 1000\n"
        "  retail: 250\n"
        "  wholesale: 50\n"
        "int_keys: !dict(int;str)\n"
        "  1: one\n"
        "  2: two\n"
        "date_keys: !dict(date;path)\n"
        "  2027-01-01: data/jan.csv\n",
        encoding="utf-8",
    )
    (proj / "src" / "pricing" / "promos.prod.yaml").write_text("enabled: false\n", encoding="utf-8")
    # Also test overlaid !env literal stays redacted in prod overlay!
    overlay_secret = "PROD_LITERAL_SECRET_DO_NOT_PRINT_999"
    (proj / "config.prod.yaml").write_text(
        f"io:\n  api_key: {overlay_secret}\n",
        encoding="utf-8",
    )
    # Plant a corrupt .env + dotenv = true to prove `yamtype tree` NEVER opens .env!
    (proj / ".yamtype").write_text("dotenv = true\n", encoding="utf-8")
    (proj / ".env").write_bytes(b"PRICING_API_KEY=\xff\xfe\n")

    env_unset = dict(os.environ)
    env_unset["YAMTYPE_ROOT"] = str(proj)
    env_unset.pop("YAMTYPE_ENV", None)
    env_unset.pop("PRICING_API_KEY", None)
    env_unset.pop("MAX_WORKERS", None)
    env_unset.pop("EMPTY_DEF_VAR", None)
    env_unset.pop("DEBUG_TAG", None)

    # 1. Base human output with unset env vars
    res_base = _run_cli(["tree"], cwd=proj, env=env_unset)
    assert res_base.returncode == 0, res_base.stderr
    assert res_base.stdout.startswith("env: base · 3 files · 22 keys\n\n")
    assert "yp.app.market" in res_base.stdout
    assert '"NO"' in res_base.stdout
    assert "2027-01-01" in res_base.stdout
    assert "data/outputs" in res_base.stdout
    assert "<$PRICING_API_KEY>" in res_base.stdout
    assert "<$MAX_WORKERS>" in res_base.stdout
    assert "<$DEBUG_TAG>" in res_base.stdout
    assert "config.yaml:12" in res_base.stdout
    assert "src/forecasting/model.yaml:3" in res_base.stdout
    assert "[0.1, 0.5, 0.9]" in res_base.stdout
    assert "[12 items]" in res_base.stdout
    assert "{web: 500, app: 1000, …}" in res_base.stdout
    assert "src/pricing/promos.yaml:2" in res_base.stdout
    # Long tags & strings truncated cleanly with ellipsis in human mode
    assert "…)" in res_base.stdout
    assert "…)?" in res_base.stdout
    assert "…" in res_base.stdout
    # Multiline strings never break single-line table row layout
    table_lines = res_base.stdout.splitlines()[2:]
    assert table_lines[0].startswith("┌") and table_lines[0].endswith("┐")
    assert table_lines[1].startswith("│ key") and "│ source" in table_lines[1]
    assert table_lines[2].startswith("├") and table_lines[2].endswith("┤")
    assert table_lines[-1].startswith("└") and table_lines[-1].endswith("┘")
    data_rows = table_lines[3:-1]
    assert data_rows
    assert all(ln.startswith("│ yp.") and ln.endswith("│") for ln in data_rows)

    # 2. Live secret set in os.environ NEVER leaks in human or --json output
    live_secret = "LIVE_PROD_SECRET_CANARY_XYZ_777"
    env_set = dict(env_unset, PRICING_API_KEY=live_secret, DEBUG_TAG="SECRET_TAG_CANARY")
    for tree_args in (["tree"], ["tree", "--json"]):
        res_sec = _run_cli(tree_args, cwd=proj, env=env_set)
        assert res_sec.returncode == 0, res_sec.stderr
        assert live_secret not in res_sec.stdout
        assert live_secret not in res_sec.stderr
        assert "SECRET_TAG_CANARY" not in res_sec.stdout
        assert "SECRET_TAG_CANARY" not in res_sec.stderr
        assert "<$PRICING_API_KEY>" in res_sec.stdout

    # 3. Base --json schema: full untruncated tags/values, non-JSON types, env metadata
    res_base_json = _run_cli(["tree", "--json"], cwd=proj, env=env_set)
    assert res_base_json.returncode == 0, res_base_json.stderr
    base_data = json.loads(res_base_json.stdout)
    assert base_data["ok"] is True
    assert base_data["root"] == str(proj.resolve())
    assert base_data["env"] is None
    assert base_data["base_files"] == [
        "config.yaml",
        "src/forecasting/model.yaml",
        "src/pricing/promos.yaml",
    ]
    assert base_data["overlay_files"] == []

    by_key = {e["key"]: e for e in base_data["entries"]}
    assert by_key["app.as_of_date"]["value"] == "2027-01-01"
    assert by_key["app.as_of_ts"]["value"] == "2027-01-01T14:30:00+00:00"
    assert by_key["app.output_dir"]["value"] == "data/outputs"
    assert by_key["app.abs_dir"]["value"] == abs_external.as_posix()
    assert by_key["app.note"]["value"] is None
    assert (
        by_key["app.long_msg"]["value"]
        == "This is a very long message that exceeds twenty-eight chars\nline2"
    )
    assert by_key["io.api_key"] == {
        "key": "io.api_key",
        "access": "yp.io.api_key",
        "tag": "!env(str)",
        "value": "<$PRICING_API_KEY>",
        "is_env": True,
        "env_var": "PRICING_API_KEY",
        "env_default": None,
        "overridden": False,
        "file": "config.yaml",
        "line": 12,
        "base_file": "config.yaml",
        "base_line": 12,
        "doc": None,
    }
    assert by_key["io.max_workers"]["env_default"] == "4"
    assert by_key["io.empty_def"]["env_default"] == ""
    assert by_key["model.threshold"]["doc"] == "Minimum confidence score before flagging a SKU"
    assert by_key["model.quantiles"]["value"] == [0.1, 0.5, 0.9]
    assert by_key["model.big_list"]["value"] == list(range(1, 13))
    assert by_key["model.priors.dist"]["tag"] == "!enum(normal;half_normal;student_t;log_normal)"
    assert by_key["promos.channel_caps"]["value"] == {
        "web": 500,
        "app": 1000,
        "retail": 250,
        "wholesale": 50,
    }
    assert by_key["promos.int_keys"]["value"] == {"1": "one", "2": "two"}
    assert by_key["promos.date_keys"]["value"] == {"2027-01-01": "data/jan.csv"}

    # 4. --env prod applies overlays, marks *, preserves base_file/base_line,
    #    reflects literal-overridden !env value, while genuine !env keys stay masked
    env_other = dict(env_set, YAMTYPE_ENV="nonexistent_should_be_overridden")
    res_prod = _run_cli(["tree", "--env", "prod"], cwd=proj, env=env_other)
    assert res_prod.returncode == 0, res_prod.stderr
    assert res_prod.stdout.startswith("env: prod · 3 base + 3 overlays · 22 keys\n\n")
    assert "* overridden by prod overlay" in res_prod.stdout
    assert "0.85" in res_prod.stdout
    assert "src/forecasting/model.prod.yaml:1 *" in res_prod.stdout
    assert "src/forecasting/model.prod.yaml:2 *" in res_prod.stdout
    assert "config.prod.yaml:2 *" in res_prod.stdout
    assert "<$PRICING_API_KEY>" not in res_prod.stdout
    assert "<$MAX_WORKERS>" in res_prod.stdout
    assert live_secret not in res_prod.stdout
    assert live_secret not in res_prod.stderr

    res_prod_json = _run_cli(["tree", "--env", "prod", "--json"], cwd=proj, env=env_other)
    assert res_prod_json.returncode == 0, res_prod_json.stderr
    assert live_secret not in res_prod_json.stdout
    prod_data = json.loads(res_prod_json.stdout)
    assert prod_data["env"] == "prod"
    assert prod_data["overlay_files"] == [
        "config.prod.yaml",
        "src/forecasting/model.prod.yaml",
        "src/pricing/promos.prod.yaml",
    ]
    prod_by_key = {e["key"]: e for e in prod_data["entries"]}
    assert prod_by_key["model.threshold"] == {
        "key": "model.threshold",
        "access": "yp.model.threshold",
        "tag": "!float(0.0;1.0)",
        "value": 0.85,
        "is_env": False,
        "env_var": None,
        "env_default": None,
        "overridden": True,
        "file": "src/forecasting/model.prod.yaml",
        "line": 1,
        "base_file": "src/forecasting/model.yaml",
        "base_line": 3,
        "doc": "Minimum confidence score before flagging a SKU",
    }
    assert prod_by_key["model.quantiles"]["file"] == "src/forecasting/model.prod.yaml"
    assert prod_by_key["model.quantiles"]["line"] == 2
    assert prod_by_key["model.quantiles"]["base_line"] == 4
    assert prod_by_key["io.api_key"]["value"] == overlay_secret
    assert prod_by_key["io.api_key"]["is_env"] is False
    assert prod_by_key["io.api_key"]["env_var"] is None
    assert prod_by_key["io.api_key"]["env_default"] is None
    assert prod_by_key["io.api_key"]["overridden"] is True
    assert prod_by_key["io.api_key"]["file"] == "config.prod.yaml"
    assert prod_by_key["io.api_key"]["line"] == 2
    assert prod_by_key["io.api_key"]["base_file"] == "config.yaml"
    assert prod_by_key["io.api_key"]["base_line"] == 12
    # Non-overridden !env key in same section remains masked
    assert prod_by_key["io.max_workers"]["is_env"] is True
    assert prod_by_key["io.max_workers"]["value"] == "<$MAX_WORKERS>"

    # 5. YAMTYPE_ENV=prod without --env also activates prod overlay
    env_prod_var = dict(env_unset, YAMTYPE_ENV="prod")
    res_from_env = _run_cli(["tree", "--json"], cwd=proj, env=env_prod_var)
    assert res_from_env.returncode == 0, res_from_env.stderr
    assert json.loads(res_from_env.stdout)["env"] == "prod"

    # 6. Single overlay grammar ("1 overlay", singular) + running from subdirectory ("root: ..")
    (proj / "config.prod.yaml").unlink()
    (proj / "src" / "pricing" / "promos.prod.yaml").unlink()
    res_sub = _run_cli(["tree", "--env", "prod"], cwd=proj / "src", env=env_unset)
    assert res_sub.returncode == 0, res_sub.stderr
    assert res_sub.stdout.startswith("root: .. · env: prod · 3 base + 1 overlay · 22 keys")

    # 7. --env nonexistent and --env "" exit 1 with E012 (both human and --json)
    for bad_env in ("nonexistent", ""):
        res_bad_h = _run_cli(["tree", "--env", bad_env], cwd=proj, env=env_unset)
        assert res_bad_h.returncode == 1
        assert "E012" in res_bad_h.stderr

        res_bad_j = _run_cli(["tree", "--env", bad_env, "--json"], cwd=proj, env=env_unset)
        assert res_bad_j.returncode == 1
        bad_payload = json.loads(res_bad_j.stdout)
        assert bad_payload["ok"] is False
        assert bad_payload["diagnostics"][0]["code"] == "E012"

    # 8. --reveal-env intentionally does not exist (argparse exits 2)
    res_reveal = _run_cli(["tree", "--reveal-env"], cwd=proj, env=env_unset)
    assert res_reveal.returncode == 2


def test_cli_tree_edge_cases_errors_empty_and_in_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Missing root / zero !yamtype files exits 2
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    monkeypatch.setenv("YAMTYPE_ROOT", str(empty_dir))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    assert main(["tree"]) == 2
    assert "error:" in capsys.readouterr().err

    # 2. Empty valid !yamtype mapping exits 0 cleanly
    proj = tmp_path / "empty_map"
    proj.mkdir()
    (proj / "config.yaml").write_text("!yamtype\n{}\n", encoding="utf-8")
    monkeypatch.setenv("YAMTYPE_ROOT", str(proj))
    monkeypatch.chdir(proj)
    assert main(["tree"]) == 0
    assert capsys.readouterr().out.strip() == "env: base · 1 file · 0 keys"
    assert main(["tree", "--json"]) == 0
    empty_payload = json.loads(capsys.readouterr().out)
    assert empty_payload["ok"] is True
    assert empty_payload["entries"] == []

    # 3. Validation error in base config exits 1 with same JSON format as check --json
    (proj / "config.yaml").write_text("!yamtype\nbad: 123\n", encoding="utf-8")
    assert main(["tree"]) == 1
    assert "E001" in capsys.readouterr().err
    assert main(["tree", "--json"]) == 1
    err_payload = json.loads(capsys.readouterr().out)
    assert err_payload["ok"] is False
    assert err_payload["diagnostics"][0]["code"] == "E001"

    # 4. Verify `yamtype tree` literally never opens .env even when dotenv = true
    audit_proj = tmp_path / "audit_proj"
    audit_proj.mkdir()
    (audit_proj / ".yamtype").write_text("dotenv = true\n", encoding="utf-8")
    (audit_proj / ".env").write_text("API_KEY=SUPER_SECRET_NEVER_OPEN\n", encoding="utf-8")
    (audit_proj / "config.yaml").write_text(
        "!yamtype\nkey: !env(str) API_KEY\n",
        encoding="utf-8",
    )
    audit_script = """
import sys
from yamtype._cli import main

env_opens = []
def hook(event, args):
    if event == "open" and ".env" in str(args[0]):
        env_opens.append(str(args[0]))

sys.addaudithook(hook)
rc = main(["tree", "--json"])
assert rc == 0
assert env_opens == [], f"Unexpected .env open: {env_opens}"
"""
    sub_env = dict(os.environ)
    sub_env["YAMTYPE_ROOT"] = str(audit_proj)
    sub_env.pop("YAMTYPE_ENV", None)
    sub_env.pop("API_KEY", None)
    proc = subprocess.run(
        [sys.executable, "-c", audit_script],
        cwd=audit_proj,
        env=sub_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "SUPER_SECRET_NEVER_OPEN" not in proc.stdout
    assert "SUPER_SECRET_NEVER_OPEN" not in proc.stderr


def test_tree_formatting_edge_cases_collections_escaping_and_root_display(tmp_path: Path) -> None:
    from yamtype._loader import load_config_ir
    from yamtype._tree import format_tree_human, format_tree_json

    proj = tmp_path / "nested" / "proj"
    proj.mkdir(parents=True)
    big_dict_lines = "\n".join(f"  k{i}: {i}" for i in range(12))
    backslash_boundary = "a" * 26 + "\n" + "b"
    double_bs_boundary = "a" * 25 + "\\" + "b" * 5
    long_rel_path = "very/deeply/nested/directory/name/file.csv"

    (proj / "config.yaml").write_text(
        "!yamtype\n"
        "empty_list: !list(int) []\n"
        "empty_dict: !dict(str;int) {}\n"
        "nested_lists: !list(list(int)) [[1, 2, 3, 4], [5, 6, 7, 8]]\n"
        f"big_dict: !dict(str;int)\n{big_dict_lines}\n"
        'spaced_dict: !dict(str;int)\n  "hello world": 1\n  "a:b": 2\n'
        "bool_dict: !dict(bool;str)\n  true: yes\n  false: no\n"
        f"bs_nl: !str {json.dumps(backslash_boundary)}\n"
        f"bs_esc: !str {json.dumps(double_bs_boundary)}\n"
        f"long_path: !path {long_rel_path}\n",
        encoding="utf-8",
    )

    loaded = load_config_ir(root_env=str(proj), env_name=None)

    # Human rendering from parent dir ("nested/proj") and unrelated dir (abs POSIX path)
    human_parent = format_tree_human(loaded, cwd=tmp_path)
    assert human_parent.startswith("root: nested/proj · env: base · 1 file · 9 keys")
    assert "[]" in human_parent
    assert "{}" in human_parent
    assert "[[4 items], [4 items]]" in human_parent
    assert "{12 entries}" in human_parent
    assert '{"hello world": 1, "a:b": 2}' in human_parent
    assert '{true: "yes", false: "no"}' in human_parent
    # No dangling single backslash right before ellipsis
    assert f'"{("a" * 26)}…"' in human_parent
    assert f'"{("a" * 25)}\\\\…"' in human_parent
    assert "very/deeply/nested/director…" in human_parent

    unrelated = tmp_path / "elsewhere"
    unrelated.mkdir()
    human_unrelated = format_tree_human(loaded, cwd=unrelated)
    assert f"root: {proj.resolve().as_posix()} · env: base · 1 file · 9 keys" in human_unrelated

    # JSON output never truncates and serializes all key types cleanly
    payload = json.loads(format_tree_json(loaded))
    by_key = {e["key"]: e["value"] for e in payload["entries"]}
    assert by_key["empty_list"] == []
    assert by_key["empty_dict"] == {}
    assert by_key["nested_lists"] == [[1, 2, 3, 4], [5, 6, 7, 8]]
    assert len(by_key["big_dict"]) == 12
    assert by_key["bool_dict"] == {"true": "yes", "false": "no"}
    assert by_key["bs_nl"] == backslash_boundary
    assert by_key["bs_esc"] == double_bs_boundary
    assert by_key["long_path"] == long_rel_path


def test_tree_control_chars_singular_collections_and_ascii_stdout(tmp_path: Path) -> None:
    proj = tmp_path / "escape_proj"
    proj.mkdir()
    ansi_boundary = "a" * 24 + "\x1b[31mred"
    c1_and_bidi = "hello\x9b31mworld\u202ebidi\u2028line2"
    non_bmp_cf = "tag\U000e0001end"
    path_nl = "a" * 26 + "\n" + "b"

    (proj / "config.yaml").write_text(
        "!yamtype\n"
        f"ansi_str: !str {json.dumps(ansi_boundary)}\n"
        f"c1_str: !str {json.dumps(c1_and_bidi)}\n"
        f"non_bmp_str: !str {json.dumps(non_bmp_cf, ensure_ascii=False)}\n"
        'surrogate_str: !str "bad\\ud800sur"\n'
        f"path_nl: !path {json.dumps(path_nl)}\n"
        "one_dict: !dict(str;str)\n"
        "  very_long_key_name_12345: very_long_value_string_67890\n"
        "one_list: !list(list(str))\n"
        '  - ["abcdefghijkl", "mnopqrstuvwx"]\n'
        "two_list: !list(str)\n"
        "  - short\n"
        "  - a_very_long_second_element_that_overflows_32\n"
        "long_tag: !enum(normal;half_normal;student_t;log_normal)? normal\n",
        encoding="utf-8",
    )

    env = dict(os.environ, YAMTYPE_ROOT=str(proj))
    env.pop("YAMTYPE_ENV", None)

    res_utf8 = _run_cli(["tree"], cwd=proj, env=env)
    assert res_utf8.returncode == 0, res_utf8.stderr
    # Never slices \u001b in half, never emits raw C1/BiDi/Unicode line-sep/surrogate chars,
    # never leaves a dangling backslash on Path, and uses proper singular/plural
    assert '"aaaaaaaaaaaaaaaaaaaaaaaa…"' in res_utf8.stdout
    assert "\\u0…" not in res_utf8.stdout
    assert "\x9b" not in res_utf8.stdout
    assert "\u202e" not in res_utf8.stdout
    assert "\u2028" not in res_utf8.stdout
    assert "\U000e0001" not in res_utf8.stdout
    assert "\\u009b" in res_utf8.stdout
    assert "\\u202e" in res_utf8.stdout
    assert '"tag\\U000e0001end"' in res_utf8.stdout
    assert '"bad\\ud800sur"' in res_utf8.stdout
    assert f"{'a' * 26}…" in res_utf8.stdout
    assert f"{'a' * 26}\\…" not in res_utf8.stdout
    assert "{1 entry}" in res_utf8.stdout
    assert "[1 item]" in res_utf8.stdout
    assert '["short", …]' in res_utf8.stdout
    table_lines = res_utf8.stdout.splitlines()[2:]
    assert table_lines[0].startswith("┌") and table_lines[-1].endswith("┘")
    rows = table_lines[3:-1]
    assert len(rows) == 9
    assert all(ln.startswith("│ yp.") and ln.endswith("│") for ln in rows)

    # Non-UTF-8 (ASCII) stdout gracefully falls back from '…' to '...' without UnicodeEncodeError
    env_ascii = dict(env, PYTHONIOENCODING="ascii")
    res_ascii = _run_cli(["tree"], cwd=proj, env=env_ascii)
    assert res_ascii.returncode == 0, res_ascii.stderr
    assert "…" not in res_ascii.stdout
    assert '"aaaaaaaaaaaaaaaaaaaaaaaa..."' in res_ascii.stdout
    assert '["short", ...]' in res_ascii.stdout
    assert "...)? " in res_ascii.stdout


def test_tree_non_ascii_on_ascii_and_cp1252_stdout_and_e012_env_source(tmp_path: Path) -> None:
    from yamtype._loader import load_config_ir
    from yamtype._tree import format_tree_human

    proj = tmp_path / "proj_ü"
    (proj / "src" / "café").mkdir(parents=True)
    (proj / "config.yaml").write_text(
        "!yamtype\n"
        'city: !str "Zürich"\n'
        'tokyo: !str "東京"\n'
        'rocket: !str "🚀"\n'
        f'cut_boundary: !str "{"a" * 23}ü"\n'
        "data_file: !path data/zürich.csv\n"
        "café:\n"
        "  größe: !float 1.5\n"
        "labels: !dict(str;str)\n"
        '  "Zürich": "Schön"\n'
        f"long_enum: !enum({'a' * 25};bbb) bbb\n"
        "secret: !env(str;default=Z%C3%BCrich) CAFÉ_KEY\n",
        encoding="utf-8",
    )
    (proj / "config.zürich.yaml").write_text('city: "Genève"\n', encoding="utf-8")
    (proj / "src" / "café" / "notes.yaml").write_text(
        '!yamtype(notes)\nauthor: !str "Søren"\n',
        encoding="utf-8",
    )

    env_base = dict(os.environ, YAMTYPE_ROOT=str(proj))
    env_base.pop("YAMTYPE_ENV", None)
    env_base.pop("CAFÉ_KEY", None)

    # 1. PYTHONIOENCODING=ascii never crashes with UnicodeEncodeError on non-ASCII output
    env_ascii = dict(env_base, PYTHONIOENCODING="ascii")
    res_ascii = _run_cli(["tree", "--env", "zürich"], cwd=tmp_path, env=env_ascii)
    assert res_ascii.returncode == 0, res_ascii.stderr
    assert res_ascii.stdout.isascii()
    assert "root: proj_\\u00fc" in res_ascii.stdout
    assert "env: z\\u00fcrich" in res_ascii.stdout
    assert '"Gen\\u00e8ve"' in res_ascii.stdout
    assert '"\\u6771\\u4eac"' in res_ascii.stdout
    assert '"\\U0001f680"' in res_ascii.stdout
    assert '"aaaaaaaaaaaaaaaaaaaaaaa..."' in res_ascii.stdout
    assert "\\u00..." not in res_ascii.stdout
    assert "data/z\\u00fcrich.csv" in res_ascii.stdout
    assert "yp.caf\\u00e9.gr\\u00f6\\u00dfe" in res_ascii.stdout
    assert '{"Z\\u00fcrich": "Sch\\u00f6n"}' in res_ascii.stdout
    assert f"!enum({'a' * 22}...)" in res_ascii.stdout
    assert "<$CAF\\u00c9_KEY>" in res_ascii.stdout
    assert "src/caf\\u00e9/notes.yaml:2" in res_ascii.stdout
    assert '"S\\u00f8ren"' in res_ascii.stdout
    assert "config.z\\u00fcrich.yaml:1 *" in res_ascii.stdout

    # Verify columns & ASCII table borders stay aligned after ASCII escaping
    ascii_lines = res_ascii.stdout.splitlines()[2:]
    assert ascii_lines[-1] == "* overridden by z\\u00fcrich overlay"
    ascii_table = ascii_lines[:-1]
    assert ascii_table[0].startswith("+") and ascii_table[0].endswith("+")
    assert ascii_table[2].startswith("+-") and ascii_table[2].endswith("+")
    assert ascii_table[-1].startswith("+") and ascii_table[-1].endswith("+")
    assert len({len(ln) for ln in ascii_table}) == 1
    ascii_rows = ascii_table[3:-1]
    loc_starts = {ln.index("config.") if "config." in ln else ln.index("src/") for ln in ascii_rows}
    assert len(loc_starts) == 1

    # 2. PYTHONIOENCODING=cp1252 preserves cp1252 chars (ü, é, …) while escaping CJK & emoji
    cli_bin = shutil.which("yamtype", path=str(_VENV_BIN))
    cmd_cp1252 = (
        [cli_bin, "tree"] if cli_bin is not None else [sys.executable, "-m", "yamtype._cli", "tree"]
    )
    env_cp1252 = dict(env_base, PYTHONIOENCODING="cp1252")
    proc_cp = subprocess.run(
        cmd_cp1252,
        cwd=proj,
        env=env_cp1252,
        capture_output=True,
        check=False,
    )
    assert proc_cp.returncode == 0, proc_cp.stderr.decode("cp1252", errors="replace")
    out_cp = proc_cp.stdout.decode("cp1252")
    assert '"Zürich"' in out_cp
    assert "yp.café.größe" in out_cp
    assert '"\\u6771\\u4eac"' in out_cp
    assert '"\\U0001f680"' in out_cp

    # 3. Unknown, non-text, and special codec names degrade cleanly to ASCII
    loaded = load_config_ir(root_env=str(proj), env_name=None)
    for weird_enc in ("no-such-codec-xyz", "hex", "base64", "rot_13", "bz2", "undefined", "idna"):
        fallback_out = format_tree_human(loaded, encoding=weird_enc)
        assert fallback_out.isascii(), f"Non-ASCII output for encoding={weird_enc!r}"
        assert '"Z\\u00fcrich"' in fallback_out

    # Direct formatting helpers also normalize encoding & degrade ellipsis consistently
    from yamtype._tree import (
        _escape_and_truncate,
        _format_human_value,
        _truncate_tag,
        build_tree_payload,
        iter_tree_entries,
    )

    assert _truncate_tag("!enum(alpha;beta;gamma;delta;epsilon;zeta)", encoding="ascii").isascii()
    assert _escape_and_truncate("a" * 40, quote=True, encoding="ascii").isascii()
    assert _truncate_tag("ü", encoding="no-such-codec-xyz") == "\\u00fc"
    assert (
        _format_human_value(
            ["short", "a_very_long_second_element_that_overflows_32"],
            proj,
            encoding="ascii",
        )
        == '["short", ...]'
    )
    assert (
        _format_human_value(
            ("short", "a_very_long_second_element_that_overflows_32"),
            proj,
            encoding="ascii",
        )
        == '["short", ...]'
    )

    # Unresolved symlinked root_path still formats !path values relative to root
    sym_proj = tmp_path / "sym_proj"
    try:
        sym_proj.symlink_to(proj, target_is_directory=True)
    except (OSError, NotImplementedError):
        sym_proj = None
    if sym_proj is not None:
        loaded_sym = loaded._replace(root_path=sym_proj)
        assert "data/zürich.csv" in format_tree_human(loaded_sym, cwd=sym_proj)
        sym_entries = {e["key"]: e["value"] for e in build_tree_payload(loaded_sym)["entries"]}  # type: ignore[index]
        assert sym_entries["data_file"] == "data/zürich.csv"

    # Malformed EnvSpec leaf missing env_var/EnvBindingIR raises ValueError (safe under -O)
    from yamtype._grammar import EnvSpec, StrSpec
    from yamtype._loader import LeafIR, SectionIR
    from yamtype._validator import NodeContext

    bad_env_section = SectionIR(
        name="",
        path=(),
        entries=(
            LeafIR(
                name="k",
                path=("k",),
                spec=EnvSpec(inner=StrSpec()),
                raw_tag="!env(str)",
                value="literal_without_env_var",
                doc=None,
                ctx=NodeContext(None, None, None, "k", "!env(str)"),
            ),
        ),
        doc=None,
    )
    with pytest.raises(ValueError, match="missing env_var"):
        list(iter_tree_entries(bad_env_section))

    # _safe_print and main(["tree"]) recover on strict ASCII streams with missing/weird encoding
    import io

    from yamtype._cli import _safe_print

    class _StrictAsciiStream(io.StringIO):
        def __init__(self, enc: str | None) -> None:
            super().__init__()
            self._enc = enc

        @property
        def encoding(self) -> str | None:  # type: ignore[override]
            return self._enc

        def write(self, s: str) -> int:
            if not s.isascii():
                raise UnicodeEncodeError("ascii", s, 0, 1, "mock strict ascii")
            return super().write(s)

    for enc_name in (None, "undefined", "hex", "utf-8"):
        buf = _StrictAsciiStream(enc_name)
        _safe_print("Zürich 🚀", file=buf)
        assert buf.getvalue().isascii()
        assert "\\xfc" in buf.getvalue() or "\\u00fc" in buf.getvalue()

    tree_stream = _StrictAsciiStream(None)
    old_stdout = sys.stdout
    old_root = os.environ.get("YAMTYPE_ROOT")
    old_env = os.environ.get("YAMTYPE_ENV")
    try:
        sys.stdout = tree_stream
        os.environ["YAMTYPE_ROOT"] = str(proj)
        os.environ.pop("YAMTYPE_ENV", None)
        assert main(["tree"]) == 0
    finally:
        sys.stdout = old_stdout
        if old_root is None:
            os.environ.pop("YAMTYPE_ROOT", None)
        else:
            os.environ["YAMTYPE_ROOT"] = old_root
        if old_env is None:
            os.environ.pop("YAMTYPE_ENV", None)
        else:
            os.environ["YAMTYPE_ENV"] = old_env
    tree_out = tree_stream.getvalue()
    assert tree_out.isascii()
    assert '"Z\\u00fcrich"' in tree_out

    # 4. E012 triggered via CLI `--env` cites `--env` (never misleading `YAMTYPE_ENV`),
    #    including non-ASCII --env names under PYTHONIOENCODING=ascii
    for bad_flag in ("nonexistent", "", "../escape", "münchen"):
        res_h = _run_cli(["tree", "--env", bad_flag], cwd=proj, env=env_ascii)
        assert res_h.returncode == 1
        assert "E012" in res_h.stderr
        assert "--env" in res_h.stderr
        assert "YAMTYPE_ENV" not in res_h.stderr

        res_j = _run_cli(["tree", "--env", bad_flag, "--json"], cwd=proj, env=env_ascii)
        assert res_j.returncode == 1
        diag_msg = json.loads(res_j.stdout)["diagnostics"][0]["message"]
        assert "--env" in diag_msg
        assert "YAMTYPE_ENV" not in diag_msg

    # 5. E012 triggered via `YAMTYPE_ENV` (without `--env`) still cites `YAMTYPE_ENV`
    for bad_env_var in ("nonexistent", "", "../escape"):
        env_var_bad = dict(env_base, YAMTYPE_ENV=bad_env_var)
        res_env_j = _run_cli(["tree", "--json"], cwd=proj, env=env_var_bad)
        assert res_env_j.returncode == 1
        diag = json.loads(res_env_j.stdout)["diagnostics"][0]
        assert diag["code"] == "E012"
        assert "YAMTYPE_ENV" in diag["message"]
        assert "--env" not in diag["message"]

    # 6. `yamtype check` and `yamtype sync` handle non-ASCII paths/errors under ASCII stdout/stderr
    res_chk = _run_cli(["check"], cwd=proj, env=env_ascii)
    assert res_chk.returncode == 0, res_chk.stderr
    assert res_chk.stdout.isascii()
    res_sync = _run_cli(["sync", "--out", str(proj / "stub_ü.pyi")], cwd=proj, env=env_ascii)
    assert res_sync.returncode == 0, res_sync.stderr
    assert res_sync.stdout.isascii()


def test_cli_check_near_miss_warnings_and_allowed_environments_e014(tmp_path: Path) -> None:
    proj = tmp_path / "typo_cli"
    proj.mkdir()
    (proj / ".yamtype").write_text('environments = ["dev", "prod"]\n', encoding="utf-8")
    (proj / "config.yaml").write_text("!yamtype\nmodel:\n  lr: !float 0.1\n", encoding="utf-8")
    (proj / "config.prod.yaml").write_text("model:\n  lr: 0.01\n", encoding="utf-8")
    (proj / "promos.yaml").write_text("!yamltype(promos)\nbogof: !bool true\n", encoding="utf-8")

    env = dict(os.environ, YAMTYPE_ROOT=str(proj))
    env.pop("YAMTYPE_ENV", None)

    # 1. Near-miss header warns via stderr + OK (1 warning) and JSON `warnings` with exit 0
    res_warn = _run_cli(["check"], cwd=proj, env=env)
    assert res_warn.returncode == 0
    assert "[W001]" in res_warn.stderr
    assert "!yamltype(promos)" in res_warn.stderr
    assert "(1 warning)" in res_warn.stdout

    res_warn_json = _run_cli(["check", "--json"], cwd=proj, env=env)
    assert res_warn_json.returncode == 0
    warn_payload = json.loads(res_warn_json.stdout)
    assert warn_payload["ok"] is True
    assert warn_payload["diagnostics"] == []
    assert len(warn_payload["warnings"]) == 1
    assert warn_payload["warnings"][0]["code"] == "W001"
    assert warn_payload["warnings"][0]["tag"] == "!yamltype(promos)"

    # 2. Unlisted overlay file `config.prdo.yaml` fails `yamtype check` with E014 + suggestion
    (proj / "config.prdo.yaml").write_text("model:\n  lr: 0.02\n", encoding="utf-8")
    res_e014 = _run_cli(["check"], cwd=proj, env=env)
    assert res_e014.returncode == 1
    assert "[E014]" in res_e014.stderr
    assert "did you mean 'prod'?" in res_e014.stderr
    assert "[W001]" in res_e014.stderr

    res_e014_json = _run_cli(["check", "--json"], cwd=proj, env=env)
    assert res_e014_json.returncode == 1
    e014_payload = json.loads(res_e014_json.stdout)
    assert e014_payload["ok"] is False
    assert [d["code"] for d in e014_payload["diagnostics"]] == ["E014"]
    assert "did you mean 'prod'?" in e014_payload["diagnostics"][0]["message"]
    assert [w["code"] for w in e014_payload["warnings"]] == ["W001"]

    # 3. `yamtype tree --env prdo` fails with E014 citing `--env`
    res_tree = _run_cli(["tree", "--env", "prdo", "--json"], cwd=proj, env=env)
    assert res_tree.returncode == 1
    tree_payload = json.loads(res_tree.stdout)
    assert tree_payload["ok"] is False
    assert tree_payload["diagnostics"][0]["code"] == "E014"
    assert "--env 'prdo'" in tree_payload["diagnostics"][0]["message"]
    assert "did you mean 'prod'?" in tree_payload["diagnostics"][0]["message"]


def test_cli_check_reports_skipped_monorepo_subprojects(tmp_path: Path) -> None:
    mono = tmp_path / "mono"
    (mono / "packages" / "billing").mkdir(parents=True)
    (mono / "services" / "pricing").mkdir(parents=True)
    (mono / "worktrees" / "feat").mkdir(parents=True)

    (mono / "pyproject.toml").write_text('[project]\nname = "mono"\n', encoding="utf-8")
    (mono / "packages" / "billing" / "pyproject.toml").write_text(
        '[project]\nname = "billing"\n', encoding="utf-8"
    )
    (mono / "packages" / "billing" / "billing.yaml").write_text(
        "!yamtype(billing)\nrate: !float 0.2\n", encoding="utf-8"
    )
    (mono / "services" / "pricing" / ".yamtype").write_text("", encoding="utf-8")
    (mono / "services" / "pricing" / "pricing.yaml").write_text(
        "!yamtype(pricing)\nmargin: !float 0.3\n", encoding="utf-8"
    )
    # Nested .git worktree is silently skipped (not listed as a monorepo sub-project)
    (mono / "worktrees" / "feat" / ".git").write_text("gitdir: ../../.git/worktrees/feat\n")
    (mono / "worktrees" / "feat" / "pyproject.toml").write_text('[project]\nname = "wt"\n')

    env = dict(os.environ, YAMTYPE_ROOT=str(mono))
    env.pop("YAMTYPE_ENV", None)

    # 1. Zero root !yamtype files -> exit 2 error message mentions skipped sub-projects
    res_empty = _run_cli(["check"], cwd=mono, env=env)
    assert res_empty.returncode == 2
    assert "packages/billing" in res_empty.stderr
    assert "services/pricing" in res_empty.stderr
    assert "worktrees/feat" not in res_empty.stderr

    # 2. With root config -> check prints a note and JSON reports skipped_subprojects
    (mono / "config.yaml").write_text("!yamtype\napp_name: !str mono\n", encoding="utf-8")
    res_ok = _run_cli(["check"], cwd=mono, env=env)
    assert res_ok.returncode == 0
    assert "Checked config.yaml" in res_ok.stdout
    assert "note: skipped sub-project(s)" in res_ok.stdout
    assert "packages/billing" in res_ok.stdout
    assert "services/pricing" in res_ok.stdout
    assert "worktrees/feat" not in res_ok.stdout

    res_json = _run_cli(["check", "--json"], cwd=mono, env=env)
    assert res_json.returncode == 0
    payload = json.loads(res_json.stdout)
    assert payload["skipped_subprojects"] == ["packages/billing", "services/pricing"]

    # 3. Adding to include / exclude clears the note
    (mono / ".yamtype").write_text(
        'include = ["config.yaml", "packages/billing"]\nexclude = ["services/pricing"]\n',
        encoding="utf-8",
    )
    res_inc = _run_cli(["check"], cwd=mono, env=env)
    assert res_inc.returncode == 0
    assert "note: skipped sub-project(s)" not in res_inc.stdout
    res_inc_json = _run_cli(["check", "--json"], cwd=mono, env=env)
    assert json.loads(res_inc_json.stdout)["skipped_subprojects"] == []


def test_cli_check_missing_dotenv_note_and_zero_runtime_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import warnings

    import yamtype as yp

    proj = tmp_path / "dotenv_note"
    proj.mkdir()
    (proj / "config.yaml").write_text(
        "!yamtype\nsecrets:\n  api_key: !env(str) NOTE_API_KEY\n",
        encoding="utf-8",
    )
    (proj / "pyproject.toml").write_text(
        '[tool.yamtype]\ndotenv = ".env.lcoal"\n',
        encoding="utf-8",
    )

    env = dict(os.environ, YAMTYPE_ROOT=str(proj))
    env.pop("YAMTYPE_ENV", None)
    env.pop("YAMTYPE_DOTENV", None)
    env.pop("NOTE_API_KEY", None)

    # 1. `yamtype check` succeeds with exit 0 and emits a CLI-only note (NOT a W001 warning)
    res_ok = _run_cli(["check"], cwd=proj, env=env)
    assert res_ok.returncode == 0
    assert "Checked config.yaml" in res_ok.stdout
    assert "note: configured dotenv file '.env.lcoal' not found" in res_ok.stdout
    assert res_ok.stderr == ""

    res_json = _run_cli(["check", "--json"], cwd=proj, env=env)
    assert res_json.returncode == 0
    payload = json.loads(res_json.stdout)
    assert payload["ok"] is True
    assert payload["warnings"] == []
    assert payload["missing_dotenv"] == ".env.lcoal"

    # 2. `yamtype check --strict-env` failure with E005 surfaces the note on stderr and in JSON
    res_strict = _run_cli(["check", "--strict-env"], cwd=proj, env=env)
    assert res_strict.returncode == 1
    assert "[E005]" in res_strict.stderr
    assert "note: configured dotenv file '.env.lcoal' not found" in res_strict.stderr

    res_strict_json = _run_cli(["check", "--strict-env", "--json"], cwd=proj, env=env)
    assert res_strict_json.returncode == 1
    strict_payload = json.loads(res_strict_json.stdout)
    assert strict_payload["ok"] is False
    assert [d["code"] for d in strict_payload["diagnostics"]] == ["E005"]
    assert strict_payload["missing_dotenv"] == ".env.lcoal"

    # 2b. Unrelated YAML errors (E001, E014) suppress human missing-dotenv note noise on stderr,
    #     while --json still reports missing_dotenv accurately and E001+E005 still prints the note
    (proj / "config.yaml").write_text(
        "!yamtype\nbad_untagged: 123\nsecrets:\n  api_key: !env(str) NOTE_API_KEY\n",
        encoding="utf-8",
    )
    res_e001 = _run_cli(["check"], cwd=proj, env=env)
    assert res_e001.returncode == 1
    assert "[E001]" in res_e001.stderr
    assert "note: configured dotenv file" not in res_e001.stderr
    e001_payload = json.loads(_run_cli(["check", "--json"], cwd=proj, env=env).stdout)
    assert [d["code"] for d in e001_payload["diagnostics"]] == ["E001"]
    assert e001_payload["missing_dotenv"] == ".env.lcoal"

    res_e001_and_e005 = _run_cli(["check", "--strict-env"], cwd=proj, env=env)
    assert res_e001_and_e005.returncode == 1
    assert "[E001]" in res_e001_and_e005.stderr
    assert "[E005]" in res_e001_and_e005.stderr
    assert "note: configured dotenv file '.env.lcoal' not found" in res_e001_and_e005.stderr

    (proj / "config.yaml").write_text(
        "!yamtype\nsecrets:\n  api_key: !env(str) NOTE_API_KEY\n",
        encoding="utf-8",
    )
    (proj / "pyproject.toml").write_text(
        '[tool.yamtype]\ndotenv = ".env.lcoal"\nenvironments = ["prod"]\n',
        encoding="utf-8",
    )
    (proj / "config.prdo.yaml").write_text("secrets:\n  api_key: x\n", encoding="utf-8")
    res_e014 = _run_cli(["check"], cwd=proj, env=env)
    assert res_e014.returncode == 1
    assert "[E014]" in res_e014.stderr
    assert "note: configured dotenv file" not in res_e014.stderr
    (proj / "config.prdo.yaml").unlink()
    (proj / "pyproject.toml").write_text(
        '[tool.yamtype]\ndotenv = ".env.lcoal"\n',
        encoding="utf-8",
    )

    # 3. YAMTYPE_DOTENV=0 silences the note completely (and keeps missing_dotenv: null on failures)
    env_off = dict(env, YAMTYPE_DOTENV="0")
    res_off = _run_cli(["check"], cwd=proj, env=env_off)
    assert res_off.returncode == 0
    assert "note:" not in res_off.stdout
    assert res_off.stderr == ""
    assert (
        json.loads(_run_cli(["check", "--json"], cwd=proj, env=env_off).stdout)["missing_dotenv"]
        is None
    )
    res_off_fail = _run_cli(["check", "--strict-env", "--json"], cwd=proj, env=env_off)
    assert res_off_fail.returncode == 1
    off_fail_payload = json.loads(res_off_fail.stdout)
    assert off_fail_payload["ok"] is False
    assert "missing_dotenv" in off_fail_payload
    assert off_fail_payload["missing_dotenv"] is None

    # 4. Python yp.check() emits ZERO UserWarnings (safe under pytest -W error / prod logs)
    monkeypatch.setenv("YAMTYPE_ROOT", str(proj))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)
    monkeypatch.setenv("NOTE_API_KEY", "prod-env-secret")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        yp.check(strict_env=False)
        yp.check(strict_env=True)

    # 5. Once the file exists, note disappears
    (proj / ".env.lcoal").write_text("NOTE_API_KEY=local-secret\n", encoding="utf-8")
    res_present = _run_cli(["check"], cwd=proj, env=env)
    assert res_present.returncode == 0
    assert "note:" not in res_present.stdout
    assert (
        json.loads(_run_cli(["check", "--json"], cwd=proj, env=env).stdout)["missing_dotenv"]
        is None
    )

    # 6. dotenv = false (default) produces no note; YAMTYPE_DOTENV=1 with missing .env notes '.env'
    (proj / "pyproject.toml").write_text("[tool.yamtype]\ndotenv = false\n", encoding="utf-8")
    res_default = _run_cli(["check"], cwd=proj, env=env)
    assert res_default.returncode == 0
    assert "note:" not in res_default.stdout
    assert (
        json.loads(_run_cli(["check", "--json"], cwd=proj, env=env).stdout)["missing_dotenv"]
        is None
    )

    env_on = dict(env, YAMTYPE_DOTENV="1")
    res_on = _run_cli(["check"], cwd=proj, env=env_on)
    assert res_on.returncode == 0
    assert "note: configured dotenv file '.env' not found" in res_on.stdout
    assert (
        json.loads(_run_cli(["check", "--json"], cwd=proj, env=env_on).stdout)["missing_dotenv"]
        == ".env"
    )

    # 7. Escaped control chars in configured dotenv path cannot inject raw ANSI sequences
    (proj / ".yamtype").write_text('dotenv = ".env.\\u001b[31mevil"\n', encoding="utf-8")
    res_ansi = _run_cli(["check"], cwd=proj, env=env)
    assert res_ansi.returncode == 0
    assert "\x1b" not in res_ansi.stdout
    assert "\\x1b[31mevil" in res_ansi.stdout

    # 8. Nested relative dotenv path reports relative path; broken internal symlink is NOT
    # misreported as "not found" and still fails E006 under --strict-env
    (proj / ".yamtype").write_text('dotenv = "sub/dir/.env.lcoal"\n', encoding="utf-8")
    res_nested = _run_cli(["check", "--json"], cwd=proj, env=env)
    assert res_nested.returncode == 0
    assert json.loads(res_nested.stdout)["missing_dotenv"] == "sub/dir/.env.lcoal"

    broken_link = proj / ".env.broken"
    broken_link.symlink_to(proj / "nonexistent_target")
    (proj / ".yamtype").write_text('dotenv = ".env.broken"\n', encoding="utf-8")
    res_broken = _run_cli(["check", "--json"], cwd=proj, env=env)
    assert res_broken.returncode == 0
    assert json.loads(res_broken.stdout)["missing_dotenv"] is None
    res_broken_strict = _run_cli(["check", "--strict-env", "--json"], cwd=proj, env=env)
    assert res_broken_strict.returncode == 1
    broken_payload = json.loads(res_broken_strict.stdout)
    assert [d["code"] for d in broken_payload["diagnostics"]] == ["E006"]
    assert "missing_dotenv" in broken_payload
    assert broken_payload["missing_dotenv"] is None

    # 9. Settings parse YamtypeError includes missing_dotenv: null on check --json,
    # whereas `yamtype tree --json` error payload omits check-only keys
    (proj / ".yamtype").write_text("dotenv = [broken\n", encoding="utf-8")
    res_bad_toml = _run_cli(["check", "--json"], cwd=proj, env=env)
    assert res_bad_toml.returncode == 1
    bad_toml_payload = json.loads(res_bad_toml.stdout)
    assert bad_toml_payload["ok"] is False
    assert bad_toml_payload["missing_dotenv"] is None
    res_tree_err = _run_cli(["tree", "--json"], cwd=proj, env=env)
    assert res_tree_err.returncode == 1
    assert "missing_dotenv" not in json.loads(res_tree_err.stdout)


def test_cli_astral_styling_colors_snippets_and_dotenv_safety(tmp_path: Path) -> None:
    proj = tmp_path / "styled_proj"
    proj.mkdir()
    (proj / "config.yaml").write_text(
        "!yamtype\ndata:\n  threshold: !float(0.0;1.0) 0.5\n  secret: !env(str) MY_SECRET\n",
        encoding="utf-8",
    )
    (proj / "config.prod.yaml").write_text("data:\n  threshold: 0.9\n", encoding="utf-8")
    stub_out = proj / "stubs" / "__init__.pyi"

    env_base = dict(os.environ, YAMTYPE_ROOT=str(proj))
    env_base.pop("YAMTYPE_ENV", None)
    env_base.pop("NO_COLOR", None)
    env_base.pop("FORCE_COLOR", None)
    env_base.pop("CLICOLOR_FORCE", None)

    # 1. Piped non-TTY emits zero ANSI escapes; FORCE_COLOR=1 enables ANSI; NO_COLOR=1 overrides
    res_plain = _run_cli(["tree", "--env", "prod"], cwd=proj, env=env_base)
    assert res_plain.returncode == 0
    assert "\x1b[" not in res_plain.stdout
    assert "* overridden by prod overlay" in res_plain.stdout

    env_color = dict(env_base, FORCE_COLOR="1")
    res_color = _run_cli(["tree", "--env", "prod"], cwd=proj, env=env_color)
    assert res_color.returncode == 0
    assert "\x1b[" in res_color.stdout
    assert "overridden by prod overlay" in res_color.stdout

    env_no_color = dict(env_color, NO_COLOR="1")
    res_no_color = _run_cli(["tree", "--env", "prod"], cwd=proj, env=env_no_color)
    assert res_no_color.returncode == 0
    assert "\x1b[" not in res_no_color.stdout

    # 2. `yamtype sync` prints Synced first time, then Stub already up to date with relative path
    res_sync1 = _run_cli(["sync", "--out", str(stub_out)], cwd=proj, env=env_base)
    assert res_sync1.returncode == 0
    assert "Synced 2 keys (1 file + 1 overlay)" in res_sync1.stdout
    assert "stubs/__init__.pyi" in res_sync1.stdout

    res_sync2 = _run_cli(["sync", "--out", str(stub_out)], cwd=proj, env=env_base)
    assert res_sync2.returncode == 0
    assert "Stub already up to date (2 keys, 1 file + 1 overlay)" in res_sync2.stdout

    # 3. Ruff-style diagnostic snippet renders source line, caret, hint, and error count
    (proj / "config.yaml").write_text(
        "!yamtype\ndata:\n  threshold: 0.5\n",
        encoding="utf-8",
    )
    res_err = _run_cli(["check"], cwd=proj, env=env_base)
    assert res_err.returncode == 1
    assert "error[E001]:" in res_err.stderr
    assert "--> config.yaml:3:" in res_err.stderr
    assert "3 |   threshold: 0.5" in res_err.stderr
    assert "^" in res_err.stderr
    assert "hint:" in res_err.stderr
    assert "Found 1 error." in res_err.stderr

    # 4. Malformed .env file NEVER leaks .env contents in CLI diagnostic snippets
    (proj / "config.yaml").write_text(
        "!yamtype\ndata:\n  secret: !env(str) MY_SECRET\n",
        encoding="utf-8",
    )
    (proj / "config.prod.yaml").unlink()
    (proj / ".yamtype").write_text("dotenv = true\n", encoding="utf-8")
    canary = "SUPER_SECRET_DOTENV_CANARY_999"
    (proj / ".env").write_text(f"MALFORMED LINE {canary}\n", encoding="utf-8")
    res_dotenv = _run_cli(["check", "--strict-env"], cwd=proj, env=env_base)
    assert res_dotenv.returncode == 1
    assert "error[E006]:" in res_dotenv.stderr
    assert canary not in res_dotenv.stderr
    assert canary not in res_dotenv.stdout
