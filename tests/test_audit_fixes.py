from __future__ import annotations

import datetime as dt
import functools
import json
import os
import pickle
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import yamtype as yp
from yamtype import YamtypeError
from yamtype._cli import main as cli_main
from yamtype._grammar import TagParseError, UrlSpec, parse_tag
from yamtype._loader import check_project, load_config_ir
from yamtype._stubs import generate_stub


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


# ---------------------------------------------------------------------------
# P0-1: Overlay literals overriding !env
# ---------------------------------------------------------------------------


def test_p0_1_overlay_literal_overriding_env_across_all_surfaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(
        tmp_path / "config.yaml",
        "!yamtype\n"
        "router:\n"
        "  temperature: !env(float(0.0;2.0);default=0.7) DEFAULT_TEMPERATURE\n"
        "  api_key: !env(str) LIVE_API_KEY\n",
    )
    _write(tmp_path / "config.prod.yaml", "router:\n  temperature: 0.1\n")

    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.setenv("YAMTYPE_ENV", "prod")
    monkeypatch.setenv("DEFAULT_TEMPERATURE", "999.9")
    monkeypatch.setenv("LIVE_API_KEY", "SUPER_SECRET_LIVE_KEY_999")
    yp.reload()

    # Runtime, to_dict(), and repr() reflect active literal 0.1 while LIVE_API_KEY stays masked
    assert yp.router.temperature == 0.1  # type: ignore[attr-defined]
    assert yp.to_dict(yp.router) == {  # type: ignore[attr-defined]
        "temperature": 0.1,
        "api_key": "<$LIVE_API_KEY>",
    }
    r = repr(yp.router)  # type: ignore[attr-defined]
    assert "temperature=0.1" in r
    assert "api_key=<$LIVE_API_KEY>" in r
    assert "SUPER_SECRET_LIVE_KEY_999" not in r
    assert "999.9" not in r

    # yamtype tree --env prod (text & --json) reflects active literal and non-env metadata
    assert cli_main(["tree", "--env", "prod"]) == 0
    tree_txt = capsys.readouterr().out
    assert "0.1" in tree_txt
    assert "<$DEFAULT_TEMPERATURE>" not in tree_txt
    assert "<$LIVE_API_KEY>" in tree_txt
    assert "SUPER_SECRET_LIVE_KEY_999" not in tree_txt

    assert cli_main(["tree", "--env", "prod", "--json"]) == 0
    tree_data = json.loads(capsys.readouterr().out)
    entries = {e["key"]: e for e in tree_data["entries"]}
    assert entries["router.temperature"]["is_env"] is False
    assert entries["router.temperature"]["env_var"] is None
    assert entries["router.temperature"]["env_default"] is None
    assert entries["router.temperature"]["value"] == 0.1
    assert entries["router.temperature"]["overridden"] is True
    assert entries["router.api_key"]["is_env"] is True
    assert entries["router.api_key"]["value"] == "<$LIVE_API_KEY>"

    # Invalid literal in overlay reports the literal value, never <$DEFAULT_TEMPERATURE>
    _write(tmp_path / "config.prod.yaml", "router:\n  temperature: 5.0\n")
    assert cli_main(["check", "--json"]) == 1
    chk_data = json.loads(capsys.readouterr().out)
    diag = chk_data["diagnostics"][0]
    assert diag["code"] == "E002"
    assert "5.0" in diag["message"]
    assert "<$DEFAULT_TEMPERATURE>" not in diag["message"]
    assert diag["value"] == "5.0"


# ---------------------------------------------------------------------------
# P0-2: yp.to_kwargs(section) TypedDict unpacking + __getitem__ typo rejection
# ---------------------------------------------------------------------------


def test_p0_2_to_kwargs_runtime_reservation_and_stub_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(
        tmp_path / "config.yaml",
        "!yamtype\n"
        "model:\n"
        "  optimizer: !enum(sgd;adam) adam\n"
        "  lr: !float(0.0;1.0) 0.01\n"
        "  epochs: !int(1;1000) 50\n"
        "model_kwargs:\n"
        "  to_kwargs: !str allowed_inside_section\n",
    )
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    yp.reload()

    kw = yp.to_kwargs(yp.model)  # type: ignore[attr-defined]
    assert kw == {"optimizer": "adam", "lr": 0.01, "epochs": 50}
    with pytest.raises(TypeError, match="to_kwargs"):
        yp.to_kwargs(123)
    with pytest.raises(TypeError, match="to_kwargs"):
        yp.to_kwargs(None)

    # Disambiguated TypedDict names when `model` and `model_kwargs` coexist
    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    stub = generate_stub(loaded.root)
    assert "class _ModelKwargs(_supports_keys_and_getitem[" in stub
    assert "class _ModelKwargs2(_typed_dict):" in stub
    assert "class _ModelKwargsKwargs(_typed_dict):" in stub

    # Top-level `to_kwargs` is reserved (E004)
    _write(tmp_path / "config.yaml", "!yamtype\nto_kwargs: !int 1\n")
    res = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res.diagnostics] == ["E004"]

    # 0-section and 1-section projects generate valid stubs without invalid single @overload
    _write(tmp_path / "config.yaml", "!yamtype\nflat_key: !int 1\n")
    stub0 = generate_stub(load_config_ir(root_env=str(tmp_path), env_name=None).root)
    assert "def to_kwargs(section: _never)" in stub0

    _write(tmp_path / "config.yaml", "!yamtype\nonly_sec:\n  x: !int 1\n")
    stub1 = generate_stub(load_config_ir(root_env=str(tmp_path), env_name=None).root)
    assert "def to_kwargs(section: _OnlySec) -> _OnlySecKwargs: ..." in stub1
    assert "@_overload\ndef to_kwargs(" not in stub1


# ---------------------------------------------------------------------------
# P0-3: Unquoted NULL / Null rejected on !str?, !str, !int?, and overlays
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("yaml_body", "expect_hint"),
    [
        ("x: !str? NULL\n", "quote"),
        ("x: !str? Null\n", "quote"),
        ("x: !str NULL\n", "quote"),
        ("x: !str Null\n", "quote"),
        ("x: !int? NULL\n", "lowercase 'null' or '~'"),
        ("x: !date? Null\n", "lowercase 'null' or '~'"),
    ],
)
def test_p0_3_unquoted_null_and_Null_rejected(
    tmp_path: Path, yaml_body: str, expect_hint: str
) -> None:
    _write(tmp_path / "config.yaml", f"!yamtype\n{yaml_body}")
    res = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res.diagnostics] == ["E002"]
    assert expect_hint in res.diagnostics[0].message


def test_p0_3_quoted_NULL_allowed_and_overlay_unquoted_NULL_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(
        tmp_path / "config.yaml",
        '!yamtype\na: !str? "NULL"\nb: !str "Null"\nc: !str? null\nd: !env(str)? OPT_S\n',
    )
    _write(tmp_path / "config.ok.yaml", 'c: "NULL"\nd: "Null"\n')
    _write(tmp_path / "config.bad.yaml", "c: NULL\n")
    _write(tmp_path / "config.bad2.yaml", "d: Null\n")

    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.setenv("YAMTYPE_ENV", "ok")
    yp.reload()
    assert yp.a == "NULL"  # type: ignore[attr-defined]
    assert yp.b == "Null"  # type: ignore[attr-defined]
    assert yp.c == "NULL"  # type: ignore[attr-defined]
    assert yp.d == "Null"  # type: ignore[attr-defined]

    for env_name in ("bad", "bad2"):
        with pytest.raises(YamtypeError) as exc_info:
            load_config_ir(root_env=str(tmp_path), env_name=env_name)
        assert [d.code for d in exc_info.value.diagnostics] == ["E002"]
        assert "lowercase 'null' or '~'" in exc_info.value.diagnostics[0].message


# ---------------------------------------------------------------------------
# P0-4: Stable CLI --json contracts across exit codes 0, 1, 2 + .env E006 line
# ---------------------------------------------------------------------------


def test_p0_4_stable_json_envelopes_across_exit_codes_0_1_2_and_dotenv_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    check_keys = {
        "ok",
        "root",
        "files",
        "overlays",
        "diagnostics",
        "warnings",
        "skipped_subprojects",
        "missing_dotenv",
    }
    tree_keys = {"ok", "root", "env", "base_files", "overlay_files", "entries", "diagnostics"}

    # Exit 2: zero !yamtype files -> valid JSON on stdout with exact top-level keys
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("YAMTYPE_ROOT", str(empty))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)

    assert cli_main(["check", "--json"]) == 2
    p_chk2 = json.loads(capsys.readouterr().out)
    assert set(p_chk2.keys()) == check_keys
    assert p_chk2["ok"] is False
    assert p_chk2["files"] == []
    assert len(p_chk2["diagnostics"]) == 1

    assert cli_main(["tree", "--json"]) == 2
    p_tree2 = json.loads(capsys.readouterr().out)
    assert set(p_tree2.keys()) == tree_keys
    assert p_tree2["ok"] is False
    assert p_tree2["entries"] == []
    assert len(p_tree2["diagnostics"]) == 1

    # Exit 0: valid project -> relative POSIX paths in both check --json and tree --json
    proj = tmp_path / "proj"
    _write(proj / "configs" / "app.yaml", "!yamtype\nval: !int 1\nsecret: !env(str) S_KEY\n")
    _write(proj / "configs" / "app.prod.yaml", "val: 2\n")
    monkeypatch.setenv("YAMTYPE_ROOT", str(proj))

    assert cli_main(["check", "--json"]) == 0
    p_chk0 = json.loads(capsys.readouterr().out)
    assert set(p_chk0.keys()) == check_keys
    assert p_chk0["ok"] is True
    assert p_chk0["files"] == ["configs/app.yaml"]
    assert p_chk0["overlays"] == ["configs/app.prod.yaml"]

    assert cli_main(["tree", "--json"]) == 0
    p_tree0 = json.loads(capsys.readouterr().out)
    assert set(p_tree0.keys()) == tree_keys
    assert p_tree0["ok"] is True
    assert p_tree0["base_files"] == ["configs/app.yaml"]
    assert p_tree0["diagnostics"] == []

    # Exit 1: validation error preserves ALL top-level keys (files, overlays, skipped_subprojects)
    _write(proj / "configs" / "app.prod.yaml", "typo_key: 99\n")
    assert cli_main(["check", "--json"]) == 1
    p_chk1 = json.loads(capsys.readouterr().out)
    assert set(p_chk1.keys()) == check_keys
    assert p_chk1["ok"] is False
    assert p_chk1["files"] == ["configs/app.yaml"]
    assert p_chk1["overlays"] == ["configs/app.prod.yaml"]

    assert cli_main(["tree", "--env", "prod", "--json"]) == 1
    p_tree1 = json.loads(capsys.readouterr().out)
    assert set(p_tree1.keys()) == tree_keys
    assert p_tree1["ok"] is False
    assert p_tree1["env"] == "prod"
    assert p_tree1["diagnostics"][0]["code"] == "E010"

    # Malformed .env E006 populates exact "line" without leaking secret text
    _write(proj / "configs" / "app.prod.yaml", "val: 2\n")
    _write(proj / ".yamtype", "dotenv = true\n")
    _write(proj / ".env", "# ok comment\n\nBROKEN_SECRET_LINE_NO_EQUALS\n")
    monkeypatch.delenv("S_KEY", raising=False)
    assert cli_main(["check", "--strict-env", "--json"]) == 1
    p_dotenv = json.loads(capsys.readouterr().out)
    assert set(p_dotenv.keys()) == check_keys
    assert p_dotenv["diagnostics"][0]["code"] == "E006"
    assert p_dotenv["diagnostics"][0]["line"] == 3
    assert "BROKEN_SECRET_LINE_NO_EQUALS" not in json.dumps(p_dotenv)


# ---------------------------------------------------------------------------
# P0-5: Public YamtypeError (ValueError subclass, zero-I/O hasattr, reserved)
# ---------------------------------------------------------------------------


def test_p0_5_public_yamtype_error_zero_io_and_reserved(tmp_path: Path) -> None:
    assert yp.YamtypeError is YamtypeError
    assert issubclass(YamtypeError, ValueError)
    assert "YamtypeError" in yp.__all__

    # Subprocess audit hook: hasattr(yp, "YamtypeError") & yp.YamtypeError do ZERO I/O
    # even when the project has broken YAML that would crash on load!
    _write(tmp_path / "config.yaml", "!yamtype\nbad: 123\n")
    script = (
        "import sys\n"
        "opened = []\n"
        "def hook(event, args):\n"
        "    if event == 'open' and any(s in str(args[0]) for s in ('.yaml', '.yml')):\n"
        "        opened.append(str(args[0]))\n"
        "sys.addaudithook(hook)\n"
        "import yamtype as yp\n"
        "from yamtype import YamtypeError\n"
        "assert hasattr(yp, 'YamtypeError')\n"
        "assert yp.YamtypeError is YamtypeError\n"
        "assert issubclass(YamtypeError, ValueError)\n"
        "assert opened == [], opened\n"
    )
    env = dict(os.environ, YAMTYPE_ROOT=str(tmp_path))
    proc = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr

    # Top-level YAML key `YamtypeError` rejected with E004
    _write(tmp_path / "config.yaml", "!yamtype\nYamtypeError: !str nope\n")
    res = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res.diagnostics] == ["E004"]


# ---------------------------------------------------------------------------
# P0-6: yamtype sync overlay validation & YAMTYPE_ENV scoping in check
# ---------------------------------------------------------------------------


def test_p0_6_sync_validates_overlays_and_check_handles_yamtype_env_consistently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(
        tmp_path / "config.yaml",
        "!yamtype\nrouter:\n  temperature: !env(float(0.0;2.0);default=0.7) DEFAULT_TEMPERATURE\n",
    )
    _write(tmp_path / "config.prod.yaml", "router:\n  temperature: 0.1\n")

    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))

    # Stray shell YAMTYPE_ENV=bogus does NOT break check or sync (consistent!)
    monkeypatch.setenv("YAMTYPE_ENV", "bogus")
    monkeypatch.delenv("DEFAULT_TEMPERATURE", raising=False)
    assert cli_main(["check"]) == 0
    _ = capsys.readouterr()
    out_stub = tmp_path / "out.pyi"
    assert cli_main(["sync", "--out", str(out_stub)]) == 0
    _ = capsys.readouterr()

    # Shell YAMTYPE_ENV=prod + broken DEFAULT_TEMPERATURE=999.9 MUST fail `check --strict-env`
    monkeypatch.setenv("YAMTYPE_ENV", "prod")
    monkeypatch.setenv("DEFAULT_TEMPERATURE", "999.9")
    assert cli_main(["check", "--strict-env"]) == 1
    assert "E002" in capsys.readouterr().err

    # Explicit `--env prod --strict-env` scopes to prod and labels banner with `env: prod`
    assert cli_main(["check", "--env", "prod", "--strict-env"]) == 0
    assert "env: prod" in capsys.readouterr().out

    # Broken sibling overlay fails `yamtype sync` with exit 1
    _write(tmp_path / "config.staging.yaml", "router:\n  typo_key: 1\n")
    assert cli_main(["sync", "--out", str(out_stub)]) == 1
    assert "E010" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# P1-1: Nullable !env(T)? empty string -> None & clear E002 on VAR=""
# ---------------------------------------------------------------------------


def test_p1_1_nullable_env_empty_string_and_clear_default_override_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(
        tmp_path / "config.yaml",
        "!yamtype\n"
        "opt_url: !env(url)? OPT_URL\n"
        "opt_int: !env(int)? OPT_INT\n"
        "opt_enum: !env(enum(a;b))? OPT_ENUM\n"
        "opt_str: !env(str)? OPT_STR\n"
        "opt_min0: !env(str(min=0))? OPT_MIN0\n"
        "req_def_str: !env(str;default=local) REQ_DEF_STR\n"
        "req_def_int: !env(int(1;10);default=4) REQ_DEF_INT\n",
    )
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    for var in ("OPT_URL", "OPT_INT", "OPT_ENUM", "OPT_STR", "OPT_MIN0"):
        monkeypatch.setenv(var, "")
    monkeypatch.setenv("REQ_DEF_STR", "")
    monkeypatch.setenv("REQ_DEF_INT", "")
    yp.reload()

    assert yp.opt_url is None  # type: ignore[attr-defined]
    assert yp.opt_int is None  # type: ignore[attr-defined]
    assert yp.opt_enum is None  # type: ignore[attr-defined]
    assert yp.opt_str is None  # type: ignore[attr-defined]
    assert yp.opt_min0 == ""  # type: ignore[attr-defined]

    with pytest.raises(YamtypeError) as exc_s:
        _ = yp.req_def_str  # type: ignore[attr-defined]
    assert "overriding default='local'" in exc_s.value.diagnostics[0].message
    assert "min=0" in exc_s.value.diagnostics[0].message

    with pytest.raises(YamtypeError) as exc_i:
        _ = yp.req_def_int  # type: ignore[attr-defined]
    assert "overriding default='4'" in exc_i.value.diagnostics[0].message


# ---------------------------------------------------------------------------
# P1-2: Zero overlays allowed when env is declared in `environments` + empty overlays
# ---------------------------------------------------------------------------


def test_p1_2_declared_environment_allows_zero_overlays_and_comment_only_overlays(
    tmp_path: Path,
) -> None:
    _write(tmp_path / ".yamtype", 'environments = ["dev", "staging", "prod"]\n')
    _write(tmp_path / "config.yaml", "!yamtype\nworkers: !int 4\n")
    _write(tmp_path / "config.prod.yaml", "workers: 16\n")
    _write(tmp_path / "config.staging.yaml", "# comment-only staging overlay\n")

    # dev has 0 overlay files, but is listed in `environments` -> succeeds using base defaults
    loaded_dev = load_config_ir(root_env=str(tmp_path), env_name="dev")
    assert loaded_dev.active_env == "dev"
    assert loaded_dev.active_overlays == ()

    # comment-only staging overlay succeeds cleanly as {}
    loaded_stg = load_config_ir(root_env=str(tmp_path), env_name="staging")
    assert loaded_stg.active_env == "staging"
    assert len(loaded_stg.active_overlays) == 1

    # unlisted env still fails with E014
    with pytest.raises(YamtypeError) as exc_qa:
        load_config_ir(root_env=str(tmp_path), env_name="qa")
    assert [d.code for d in exc_qa.value.diagnostics] == ["E014"]


# ---------------------------------------------------------------------------
# P1-3: Section iteration yields keys without resolving unset !env
# ---------------------------------------------------------------------------


def test_p1_3_section_iter_mapping_contract_and_lazy_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(
        tmp_path / "config.yaml",
        "!yamtype\nsec:\n  a: !int 1\n  secret: !env(str) UNSET_ITER_SECRET\n",
    )
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.delenv("UNSET_ITER_SECRET", raising=False)
    yp.reload()

    assert list(yp.sec) == ["a", "secret"]  # type: ignore[arg-type]
    assert all(k in yp.sec for k in yp.sec)  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# P1-4: W001 catches # !yamtype, #!yamtype, !yamtypes + --fail-on-warnings
# ---------------------------------------------------------------------------


def test_p1_4_w001_commented_and_yamtypes_and_fail_on_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tmp_path / "config.yaml", "# !yamtype doc note\n!yamtype\nok: !bool true\n")
    _write(tmp_path / "commented1.yaml", "# !yamtype\nfoo: !str bar\n")
    _write(tmp_path / "commented2.yaml", "#!yamtype(extra)\nfoo: !str bar\n")
    _write(tmp_path / "plural_typo.yaml", "!yamtypes\nfoo: !str bar\n")

    res = check_project(root_env=str(tmp_path), env_name=None)
    assert res.diagnostics == ()
    warn_files = {Path(w.file or "").name: w.tag for w in res.warnings}
    assert warn_files == {
        "commented1.yaml": "# !yamtype",
        "commented2.yaml": "#!yamtype(extra)",
        "plural_typo.yaml": "!yamtypes",
    }

    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)

    assert cli_main(["check"]) == 0
    _ = capsys.readouterr()

    assert cli_main(["check", "--fail-on-warnings"]) == 1
    assert "error: 3 warnings treated as error" in capsys.readouterr().err

    assert cli_main(["check", "--fail-on-warnings", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert len(payload["warnings"]) == 3


# ---------------------------------------------------------------------------
# P1-5: yamtype sync --no-line-numbers and --check --semantic
# ---------------------------------------------------------------------------


def test_p1_5_sync_no_line_numbers_and_semantic_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "config.yaml"
    _write(cfg, "!yamtype\nmodel:\n  lr: !float 0.01\n")
    stub_noline = tmp_path / "noline.pyi"
    stub_full = tmp_path / "full.pyi"
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)

    assert cli_main(["sync", "--out", str(stub_noline), "--no-line-numbers"]) == 0
    assert cli_main(["sync", "--out", str(stub_full)]) == 0
    _ = capsys.readouterr()
    assert "config.yaml:3" not in stub_noline.read_text(encoding="utf-8")
    assert "config.yaml" in stub_noline.read_text(encoding="utf-8")

    # Add blank line + comment -> --no-line-numbers passes on blank line, --semantic passes on both
    _write(cfg, "!yamtype\n\nmodel:\n\n  lr: !float 0.01\n")
    assert cli_main(["sync", "--check", "--out", str(stub_noline), "--no-line-numbers"]) == 0
    assert cli_main(["sync", "--check", "--out", str(stub_full), "--semantic"]) == 0
    assert cli_main(["sync", "--check", "--out", str(stub_full)]) == 1
    _ = capsys.readouterr()

    _write(cfg, "!yamtype\n# New comment\nmodel:\n  # Field doc\n  lr: !float 0.01\n")
    assert cli_main(["sync", "--check", "--out", str(stub_full), "--semantic"]) == 0
    _ = capsys.readouterr()

    # Actual type drift fails --semantic with E007
    _write(cfg, "!yamtype\nmodel:\n  lr: !int 1\n")
    assert cli_main(["sync", "--check", "--out", str(stub_full), "--semantic"]) == 1
    assert "E007" in capsys.readouterr().err

    # --semantic without --check exits 2
    assert cli_main(["sync", "--out", str(stub_full), "--semantic"]) == 2
    _ = capsys.readouterr()


# ---------------------------------------------------------------------------
# P1-6: _FrozenNode hashable (works with @functools.lru_cache)
# ---------------------------------------------------------------------------


def test_p1_6_frozen_node_hashable_and_lru_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(
        tmp_path / "config.yaml",
        "!yamtype\n"
        "svc:\n"
        "  name: !str orders\n"
        "  tags: !list(str) [a, b]\n"
        "  limits: !dict(str;int)\n"
        "    cpu: 4\n"
        "    mem: 16\n"
        "  secret: !env(str) UNSET_HASH_SECRET\n",
    )
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.delenv("UNSET_HASH_SECRET", raising=False)
    yp.reload()

    calls = 0

    @functools.lru_cache(maxsize=8)
    def build_client(cfg: object) -> str:
        nonlocal calls
        calls += 1
        return f"client-{calls}"

    first_node = yp.svc  # type: ignore[attr-defined]
    assert build_client(first_node) == "client-1"
    assert build_client(yp.svc) == "client-1"  # type: ignore[attr-defined]
    assert calls == 1

    # Hash equality preserved across reload and pickle round-trip without resolving unset !env
    yp.reload()
    reloaded_node = yp.svc  # type: ignore[attr-defined]
    assert reloaded_node == first_node
    assert hash(reloaded_node) == hash(first_node)
    assert build_client(reloaded_node) == "client-1"
    unpickled = pickle.loads(pickle.dumps(first_node))
    assert hash(unpickled) == hash(first_node)

    # Hash/equality invariant: _EnvCell vs literal overlay override and distinct _EnvCells
    _write(
        tmp_path / "config.prod.yaml",
        "svc:\n  secret: matched-secret-val\n",
    )
    monkeypatch.setenv("UNSET_HASH_SECRET", "matched-secret-val")
    monkeypatch.setenv("YAMTYPE_ENV", "prod")
    yp.reload()
    prod_node = yp.svc  # type: ignore[attr-defined]
    assert first_node == prod_node
    assert hash(first_node) == hash(prod_node)
    assert prod_node in {first_node}
    assert {first_node: "hit"}[prod_node] == "hit"
    assert build_client(prod_node) == "client-1"

    from yamtype._grammar import EnvSpec, StrSpec
    from yamtype._runtime import _EnvCell, _FrozenNode

    monkeypatch.setenv("EQ_HASH_A", "same-val")
    monkeypatch.setenv("EQ_HASH_B", "same-val")
    n_a = _FrozenNode({"k": _EnvCell("EQ_HASH_A", EnvSpec(inner=StrSpec()), str(tmp_path), False)})
    n_b = _FrozenNode({"k": _EnvCell("EQ_HASH_B", EnvSpec(inner=StrSpec()), str(tmp_path), False)})
    n_lit = _FrozenNode({"k": "same-val"})
    assert n_a == n_b == n_lit
    assert hash(n_a) == hash(n_b) == hash(n_lit)

    # Changed literal value causes lru_cache miss even with identical keys
    _write(
        tmp_path / "config.prod.yaml",
        "svc:\n  name: billing\n  secret: matched-secret-val\n",
    )
    yp.reload()
    changed_node = yp.svc  # type: ignore[attr-defined]
    assert changed_node != first_node
    assert build_client(changed_node) == "client-2"
    assert calls == 2


# ---------------------------------------------------------------------------
# P1-7: Jupyter notebook auto-reload discovers newly created !yamtype files
# ---------------------------------------------------------------------------


def test_p1_7_ipython_auto_reload_discovers_new_yamtype_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yamtype._runtime as rt

    _write(tmp_path / "config.yaml", "!yamtype\nbase_val: !int 1\n")

    callbacks: list[object] = []

    class FakeEvents:
        def register(self, event: str, fn: object) -> None:
            if event == "pre_run_cell":
                callbacks.append(fn)

    fake_shell = SimpleNamespace(events=FakeEvents())
    fake_ipython = SimpleNamespace(get_ipython=lambda: fake_shell)
    monkeypatch.setitem(sys.modules, "IPython", fake_ipython)
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)

    yp.reload()
    assert yp.base_val == 1  # type: ignore[attr-defined]
    assert callbacks

    # Writing an unrelated non-YAML file should NOT invalidate cache
    (tmp_path / "metrics.json").write_text("{}\n", encoding="utf-8")
    before_entry = rt._CACHE[(str(tmp_path), None)]
    rt._ipython_pre_run_cell()
    assert rt._CACHE.get((str(tmp_path), None)) is before_entry

    # Creating a brand-new !yamtype(extra) file in root triggers reload on next cell
    _write(tmp_path / "extra.yaml", "!yamtype(extra)\nflag: !bool true\n")
    rt._ipython_pre_run_cell()
    assert yp.extra.flag is True  # type: ignore[attr-defined]

    # Creating a brand-new subdirectory with a !yamtype(sub) file also triggers reload
    _write(tmp_path / "sub" / "nested.yaml", "!yamtype(sub)\nnum: !int 42\n")
    rt._ipython_pre_run_cell()
    assert yp.sub.num == 42  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# P1-8: !path tilde rejection, !datetime lowercase t/z, !url(...) schemes
# ---------------------------------------------------------------------------


def test_p1_8_path_tilde_datetime_lowercase_and_url_schemes(tmp_path: Path) -> None:
    assert parse_tag("!url(s3;gs;postgresql)") == UrlSpec(schemes=("s3", "gs", "postgresql"))
    assert parse_tag("!url(s3)?") == UrlSpec(schemes=("s3",), nullable=True)

    _write(
        tmp_path / "config.yaml",
        "!yamtype\n"
        "ts_lower: !datetime 2026-03-01t02:30:00z\n"
        "lake: !url(s3;gs) s3://company-lake/bronze/orders/\n"
        "db: !url(postgresql) postgresql://analytics@db.internal:5432/warehouse\n"
        "duck: !url(duckdb) duckdb:///tmp/local.duckdb\n"
        "broker: !url(kafka) kafka://broker1.internal:9092/orders\n"
        "null_path: !path? ~\n",
    )
    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    vals = {e.name: e.value for e in loaded.root.entries}  # type: ignore[union-attr]
    assert vals["ts_lower"] == dt.datetime(2026, 3, 1, 2, 30, 0, tzinfo=dt.UTC)
    assert vals["lake"] == "s3://company-lake/bronze/orders/"
    assert vals["db"] == "postgresql://analytics@db.internal:5432/warehouse"
    assert vals["duck"] == "duckdb:///tmp/local.duckdb"
    assert vals["broker"] == "kafka://broker1.internal:9092/orders"
    assert vals["null_path"] is None

    # !path ~/... and "~" rejected with E002 (never creates ./~/)
    for bad_path in ("p: !path ~/data/orders.csv\n", 'p: !path "~"\n'):
        _write(tmp_path / "config.yaml", f"!yamtype\n{bad_path}")
        res = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res.diagnostics] == ["E002"]
        assert "~" in res.diagnostics[0].message

    # Disallowed URL scheme rejected with E002 citing allowed schemes
    _write(tmp_path / "config.yaml", "!yamtype\nu: !url(s3;gs) https://example.com\n")
    res_url = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_url.diagnostics] == ["E002"]
    assert "s3/gs" in res_url.diagnostics[0].message


# ---------------------------------------------------------------------------
# P1-9 & P2-8: W002 shadowing, unused &anchor E011, E005 .env hint, error hints
# ---------------------------------------------------------------------------


def test_p1_9_shadowed_pyproject_w002_unused_anchor_e011_and_e005_dotenv_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # W002 when .yamtype shadows [tool.yamtype] in pyproject.toml
    _write(tmp_path / ".yamtype", "dotenv = false\n")
    _write(tmp_path / "pyproject.toml", "[tool.yamtype]\ndotenv = true\n")
    _write(tmp_path / "config.yaml", "!yamtype\nx: !int 1\n")
    res = check_project(root_env=str(tmp_path), env_name=None)
    assert res.diagnostics == ()
    assert [w.code for w in res.warnings] == ["W002"]

    # Unused &anchor fails E011 at definition site (base and overlay)
    _write(tmp_path / "config.yaml", "!yamtype\nx: &unused !int 42\n")
    res_anc = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_anc.diagnostics] == ["E011"]
    assert "&unused" in res_anc.diagnostics[0].message

    _write(tmp_path / "config.yaml", "!yamtype\nx: !int 42\n")
    _write(tmp_path / "config.prod.yaml", "x: &ov_unused 99\n")
    res_ov_anc = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_ov_anc.diagnostics] == ["E011"]
    assert "&ov_unused" in res_ov_anc.diagnostics[0].message
    (tmp_path / "config.prod.yaml").unlink()

    # E005 prints 'VAR_NAME' + local .env hint without opening .env
    _write(tmp_path / ".env", "MY_MISSING_SECRET=should_not_be_opened\n")
    _write(tmp_path / "config.yaml", "!yamtype\ns: !env(str) MY_MISSING_SECRET\n")
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)
    monkeypatch.delenv("MY_MISSING_SECRET", raising=False)
    res_e005 = check_project(root_env=str(tmp_path), env_name=None, strict_env=True)
    assert [d.code for d in res_e005.diagnostics] == ["E005"]
    msg = res_e005.diagnostics[0].message
    assert "'MY_MISSING_SECRET'" in msg
    assert "<$MY_MISSING_SECRET>" not in msg
    assert "YAMTYPE_DOTENV=1" in msg


def test_p2_8_actionable_error_hints_and_difflib_runtime_typos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # !float(0.0;) and !float(;1.0) hint ge=/le=
    for raw in ("!float(0.0;)", "!float(;1.0)", "!int(0;)"):
        with pytest.raises(TagParseError, match=r"ge=.*le="):
            parse_tag(raw)

    # !env(list(str)) clarifies scalar inner types only
    with pytest.raises(TagParseError, match=r"!env\(\.\.\.\) supports scalar inner types only"):
        parse_tag("!env(list(str))")

    # !int 1e5 hints scientific notation is !float-only
    _write(tmp_path / "config.yaml", "!yamtype\nsteps: !int 1e5\n")
    res_sci = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_sci.diagnostics] == ["E002"]
    assert "scientific notation is only valid on '!float'" in res_sci.diagnostics[0].message

    # Runtime AttributeError suggests close matches via difflib
    _write(tmp_path / "config.yaml", "!yamtype\nrouter:\n  temperature: !float 0.7\n")
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    yp.reload()

    with pytest.raises(AttributeError, match=r"did you mean 'temperature'\?"):
        _ = yp.router.temperture  # type: ignore[attr-defined]
    with pytest.raises(AttributeError, match=r"did you mean 'router'\?"):
        _ = yp.routre  # type: ignore[attr-defined]

    # Nested descendant hints when a section prefix is omitted (root & nested sections)
    _write(
        tmp_path / "config.yaml",
        "!yamtype\n"
        "data:\n"
        "  number: !int 1\n"
        "model:\n"
        "  optimizer:\n"
        "    lr: !float 0.01\n"
        "train:\n"
        "  batch_size: !int 32\n"
        "eval:\n"
        "  batch_size: !int 64\n"
        "a:\n"
        "  shared: !int 1\n"
        "b:\n"
        "  shared: !int 2\n"
        "c:\n"
        "  shared: !int 3\n"
        "d:\n"
        "  shared: !int 4\n"
        "secrets:\n"
        "  api_key: !env(str) UNSET_HINT_SECRET\n",
    )
    monkeypatch.delenv("UNSET_HINT_SECRET", raising=False)
    yp.reload()

    with pytest.raises(AttributeError, match=r"did you mean 'yp\.data\.number'\?"):
        _ = yp.number  # type: ignore[attr-defined]
    with pytest.raises(AttributeError, match=r"did you mean 'yp\.model\.optimizer'\?"):
        _ = yp.optimizer  # type: ignore[attr-defined]
    with pytest.raises(AttributeError, match=r"did you mean 'yp\.model\.optimizer\.lr'\?"):
        _ = yp.model.lr  # type: ignore[attr-defined]
    with pytest.raises(
        AttributeError, match=r"did you mean 'yp\.train\.batch_size' or 'yp\.eval\.batch_size'\?"
    ):
        _ = yp.batch_size  # type: ignore[attr-defined]
    with pytest.raises(
        AttributeError,
        match=r"did you mean 'yp\.a\.shared', 'yp\.b\.shared', 'yp\.c\.shared', \.\.\.\?",
    ):
        _ = yp.shared  # type: ignore[attr-defined]
    # High-confidence typo of a nested key also suggests the nested path
    with pytest.raises(AttributeError, match=r"did you mean 'yp\.data\.number'\?"):
        _ = yp.numbr  # type: ignore[attr-defined]
    # Hinting an unset !env leaf never triggers env resolution (no YamtypeError)
    with pytest.raises(AttributeError, match=r"did you mean 'yp\.secrets\.api_key'\?"):
        _ = yp.api_key  # type: ignore[attr-defined]
    # Unrelated attribute emits no spurious hint
    with pytest.raises(AttributeError, match=r"^module 'yamtype' has no attribute 'zzzz_nope'$"):
        _ = yp.zzzz_nope  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Hardening regression tests: secret scrubbing in to_kwargs, W001 doc-start &
# chunk splits, Jupyter plain->!yamtype edits, !url edge cases, JSON root
# ---------------------------------------------------------------------------


def test_to_kwargs_scrubs_partial_secrets_on_error_and_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gc
    from types import FrameType

    canary = "TO_KWARGS_CANARY_SECRET_887766"
    _write(
        tmp_path / "config.yaml",
        "!yamtype\ns:\n  secret: !env(str) TK_SECRET\n  port: !env(int) TK_PORT\n",
    )
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.setenv("TK_SECRET", canary)
    monkeypatch.setenv("TK_PORT", "not_an_int")
    yp.reload()

    src_root = str(Path(yp.__file__).resolve().parent)
    with pytest.raises(YamtypeError) as exc_info:
        yp.to_kwargs(yp.s)  # type: ignore[attr-defined]
    assert exc_info.value.diagnostics[0].code == "E002"
    tb = exc_info.value.__traceback__
    checked_yamtype_frames = 0
    while tb is not None:
        if str(Path(tb.tb_frame.f_code.co_filename).resolve()).startswith(src_root):
            checked_yamtype_frames += 1
            for _k, v in list(tb.tb_frame.f_locals.items()):
                assert canary not in repr(v)
            for obj in gc.get_referents(tb.tb_frame):
                if isinstance(obj, (dict, str)):
                    assert canary not in repr(obj)
        tb = tb.tb_next
    assert checked_yamtype_frames > 0

    # Also verify KeyboardInterrupt mid-to_kwargs scrubs partial dict and val locals
    monkeypatch.setenv("TK_PORT", "8080")
    fired = False

    def _tracer(frame: FrameType, event: str, arg: object) -> object:
        nonlocal fired
        del arg
        if (
            not fired
            and event == "line"
            and frame.f_code.co_name == "to_kwargs"
            and frame.f_locals.get("val") == canary
        ):
            fired = True
            raise KeyboardInterrupt("simulated mid-to_kwargs interrupt")
        return _tracer

    sys.settrace(_tracer)
    try:
        with pytest.raises(KeyboardInterrupt) as ki_exc:
            yp.to_kwargs(yp.s)  # type: ignore[attr-defined]
    finally:
        sys.settrace(None)
    assert fired
    tb_ki = ki_exc.value.__traceback__
    checked_tk = False
    while tb_ki is not None:
        if tb_ki.tb_frame.f_code.co_name == "to_kwargs":
            checked_tk = True
            for _k, v in list(tb_ki.tb_frame.f_locals.items()):
                assert canary not in repr(v)
        tb_ki = tb_ki.tb_next
    assert checked_tk


def test_w001_doc_start_comment_and_chunk_boundary_splits(tmp_path: Path) -> None:
    _write(tmp_path / "ok.yaml", "!yamtype\nx: !int 1\n")
    _write(tmp_path / "doc_comment.yaml", "--- # !yamtype\nfoo: !str bar\n")
    _write(tmp_path / "doc_comment2.yaml", "--- #!yamtype(extra)\nfoo: !str bar\n")
    # Place `# !yamtype` and `--- # !yamtype` right across a 4096-byte prefilter chunk boundary
    pad = "# " + ("a" * 4091) + "\n"
    assert len(pad.encode("utf-8")) == 4094
    _write(tmp_path / "chunk_comment.yaml", f"{pad}# !yamtype\nfoo: !str bar\n")
    pad_doc = "# " + ("b" * 4087) + "\n"
    assert len(pad_doc.encode("utf-8")) == 4090
    _write(tmp_path / "chunk_doc_comment.yaml", f"{pad_doc}--- # !yamtype\nfoo: !str bar\n")
    # Followed by a genuine !yamtype after `--- # !yamtype` -> NOT a warning
    _write(tmp_path / "doc_then_real.yaml", "--- # !yamtype\n!yamtype(real)\ny: !int 2\n")

    res = check_project(root_env=str(tmp_path), env_name=None)
    assert res.diagnostics == ()
    warn_by_file = {Path(w.file or "").name: w.tag for w in res.warnings}
    assert warn_by_file == {
        "doc_comment.yaml": "# !yamtype",
        "doc_comment2.yaml": "#!yamtype(extra)",
        "chunk_comment.yaml": "# !yamtype",
        "chunk_doc_comment.yaml": "# !yamtype",
    }


def test_jupyter_auto_reload_detects_plain_yaml_promoted_to_yamtype(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yamtype._runtime as rt

    _write(tmp_path / "config.yaml", "!yamtype\nbase_val: !int 1\n")
    draft = tmp_path / "draft.yaml"
    _write(draft, "x: 1\n")

    fake_shell = SimpleNamespace(events=SimpleNamespace(register=lambda *_a: None))
    monkeypatch.setitem(sys.modules, "IPython", SimpleNamespace(get_ipython=lambda: fake_shell))
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    yp.reload()
    assert yp.base_val == 1  # type: ignore[attr-defined]

    # Promoting an already-existing plain YAML file to !yamtype triggers reload on next cell
    _write(draft, "!yamtype(draft)\nx: !int 99\n")
    rt._ipython_pre_run_cell()
    assert yp.draft.x == 99  # type: ignore[attr-defined]


def test_url_scheme_edge_cases_and_messages(tmp_path: Path) -> None:
    _write(
        tmp_path / "config.yaml",
        "!yamtype\n"
        "pg_drv: !url(postgresql+psycopg) postgresql+psycopg://user:pass@[::1]:5432/db\n"
        'sq_mem: !url(sqlite) "sqlite:///:memory:"\n'
        'dk_mem: !url(duckdb) "duckdb::memory:"\n'
        "file_root: !url(file) file:///\n",
    )
    res_ok = check_project(root_env=str(tmp_path), env_name=None)
    assert res_ok.diagnostics == ()

    # Path-only scheme mismatch says non-empty path (not non-empty host)
    _write(tmp_path / "config.yaml", "!yamtype\ndb: !url(sqlite) http://example.com\n")
    res_sq = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_sq.diagnostics] == ["E002"]
    assert "non-empty path" in res_sq.diagnostics[0].message
    assert "non-empty host" not in res_sq.diagnostics[0].message

    # Empty path on sqlite:/// or duckdb:/// and empty host on s3:///bucket fail E002
    for bad in (
        "db: !url(sqlite) sqlite:///\n",
        "db: !url(duckdb) duckdb:///\n",
        "lake: !url(s3) s3:///bucket\n",
    ):
        _write(tmp_path / "config.yaml", f"!yamtype\n{bad}")
        res_bad = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res_bad.diagnostics] == ["E002"], bad


def test_json_root_populated_on_error_when_root_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Existing empty root -> exit 2 still populates "root" in both check --json and tree --json
    empty = tmp_path / "empty_root"
    empty.mkdir()
    monkeypatch.setenv("YAMTYPE_ROOT", str(empty))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)

    assert cli_main(["check", "--json"]) == 2
    p_chk2 = json.loads(capsys.readouterr().out)
    assert p_chk2["root"] == str(empty.resolve())

    assert cli_main(["tree", "--json"]) == 2
    p_tree2 = json.loads(capsys.readouterr().out)
    assert p_tree2["root"] == str(empty.resolve())

    # Broken YAML -> exit 1 populates "root" in tree --json too
    _write(empty / "bad.yaml", "!yamtype\nx: !int nope\n")
    assert cli_main(["tree", "--json"]) == 1
    p_tree1 = json.loads(capsys.readouterr().out)
    assert p_tree1["root"] == str(empty.resolve())

    # Missing root -> "root" is null
    missing = tmp_path / "does_not_exist"
    monkeypatch.setenv("YAMTYPE_ROOT", str(missing))
    assert cli_main(["tree", "--json"]) == 2
    p_missing = json.loads(capsys.readouterr().out)
    assert p_missing["root"] is None
