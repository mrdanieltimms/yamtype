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
        """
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
    assert "OK:" in res_ok.stdout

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
    assert p_strict["diagnostics"][0]["value"] == "<$APP_PORT>"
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
    (proj / "config.yaml").write_text("model:\n  lr: !float 0.01\n", encoding="utf-8")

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

    # yamtype sync and sync --check ignore YAMTYPE_ENV (active, broken, or nonexistent overlay)
    (proj / "config.prod.yaml").write_text("model:\n  lr: 0.99\n", encoding="utf-8")
    (proj / "config.broken.yaml").write_text("unknown_key: !int 1\n", encoding="utf-8")
    for env_val in ("prod", "broken", "does_not_exist"):
        env_with_ov = dict(env, YAMTYPE_ENV=env_val)
        res_sync_ov = _run_cli(["sync", "--out", str(stub_out)], cwd=proj, env=env_with_ov)
        assert res_sync_ov.returncode == 0, res_sync_ov.stderr
        assert stub_out.read_text(encoding="utf-8") == baseline_stub
        res_chk_ov = _run_cli(
            ["sync", "--check", "--out", str(stub_out)], cwd=proj, env=env_with_ov
        )
        assert res_chk_ov.returncode == 0, res_chk_ov.stderr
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
    (bad_proj / "config.yaml").write_bytes(b"a: !str \xff\xfe\n")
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
    (proj / "config.yaml").write_text("x: !int 1\n", encoding="utf-8")
    monkeypatch.setenv("YAMTYPE_ROOT", str(proj))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)

    # 0, 1, and 2 overlays human + json messages
    assert main(["check"]) == 0
    assert "config.yaml valid" in capsys.readouterr().out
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
    assert "Synced stub" in capsys.readouterr().out
    assert main(["sync", "--check", "--out", str(out_stub)]) == 0
    assert "up to date" in capsys.readouterr().out

    assert main(["sync", "--out", str(empty)]) == 2
    assert "error:" in capsys.readouterr().err

    (proj / "config.yaml").write_text("bad: 123\n", encoding="utf-8")
    assert main(["sync", "--out", str(out_stub)]) == 1
    assert "E001" in capsys.readouterr().err

    assert main([]) == 2
    assert "usage:" in capsys.readouterr().err
