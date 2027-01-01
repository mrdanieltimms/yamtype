from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import traceback
import zipfile
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

from yamtype._env import (
    MAX_CONFIG_FILE_BYTES,
    _RedactedEnvMap,
    load_dotenv_map,
    load_project_settings,
    resolve_dotenv_path,
    safe_read_file_bytes,
)
from yamtype._grammar import TagParseError, YamtypeError, parse_tag
from yamtype._loader import check_project, find_config_root, load_config_ir
from yamtype._stubs import VenvMismatchError, check_venv_match, sync_stubs
from yamtype._validator import resolve_env_value

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_PKG = _REPO_ROOT / "src" / "yamtype"


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _write_cfg(path: Path, text: str) -> Path:
    body = text if text.lstrip().startswith("!yamtype") else f"!yamtype\n{text}"
    path.write_text(body, encoding="utf-8")
    return path


def _symlink_or_skip(link: Path, target: Path | str, *, target_is_directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except OSError:
        if os.name == "nt":
            pytest.skip("Symlink creation requires elevated privileges on Windows")
        raise


def _assert_no_secret_in_exception(exc: BaseException, *secrets: str) -> None:
    """Assert secrets never appear in exc str, __context__, TracebackException locals, or frames."""
    assert exc.__cause__ is None
    assert exc.__context__ is None
    assert exc.__suppress_context__ is True

    # Strip only the outermost pytest test frame (which holds the test's own `secret` variable)
    # and run full TracebackException(..., capture_locals=True) over every inner frame.
    inner_tb = exc.__traceback__.tb_next if exc.__traceback__ is not None else None
    assert inner_tb is not None
    tb_exc = traceback.TracebackException(type(exc), exc, inner_tb, capture_locals=True)
    formatted_locals = "".join(tb_exc.format())
    assert len(tb_exc.stack) >= 1

    for secret in secrets:
        assert secret not in str(exc), f"Secret leaked in str(exc): {exc}"
        assert secret not in formatted_locals, (
            f"Secret leaked in TracebackException(capture_locals=True):\n{formatted_locals}"
        )

    inspected_yamtype_frames = 0
    tb = exc.__traceback__
    while tb is not None:
        filename = tb.tb_frame.f_code.co_filename
        if "yamtype" in filename and "tests" not in filename:
            inspected_yamtype_frames += 1
            for local_name, local_val in tb.tb_frame.f_locals.items():
                rendered = repr(local_val)
                for secret in secrets:
                    assert secret not in rendered, (
                        f"Secret leaked in f_locals[{local_name!r}] of "
                        f"{tb.tb_frame.f_code.co_name}: {rendered}"
                    )
        tb = tb.tb_next
    assert inspected_yamtype_frames >= 1


# ---------------------------------------------------------------------------
# CRITICAL-1: Stack-frame f_locals & exc.__context__ zero-leak guarantees
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tag", "secret"),
    [
        ("!env(str(min=100))", "SHORT_SECRET_CANARY_111"),
        ("!env(str(max=3))", "LONG_SECRET_CANARY_222"),
        ("!env(int(1;10))", "987654321"),
        ("!env(int(1;10))", "NOT_AN_INT_SECRET_333"),
        ("!env(float(0.0;1.0))", "99999.12345"),
        ("!env(float(0.0;1.0))", "NOT_A_FLOAT_SECRET_444"),
        ("!env(bool)", "SECRET_BOOL_CANARY_555"),
        ("!env(enum(a;b))", "SECRET_ENUM_CANARY_666"),
        ("!env(date)", "SECRET_DATE_CANARY_777"),
        ("!env(datetime)", "SECRET_DATETIME_CANARY_888"),
        ("!env(path(exists))", "/nonexistent/SECRET_PATH_CANARY_999"),
        ("!env(url)", "ftp://SECRET_URL_CANARY_000.example.com"),
    ],
)
def test_critical1_lazy_env_errors_have_zero_locals_and_context_leaks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tag: str,
    secret: str,
) -> None:
    unrelated_secret = "UNRELATED_DOTENV_SECRET_CANARY_XYZ"
    _write_cfg(tmp_path / "config.yaml", f"secrets:\n  target: {tag} TARGET_SECRET\n")
    _write(
        tmp_path / ".env",
        f"TARGET_SECRET={secret}\nOTHER_AWS_KEY={unrelated_secret}\n",
    )

    # 1. Test via os.environ source and runtime yp.secrets.target access
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)
    monkeypatch.setenv("TARGET_SECRET", secret)

    import yamtype as yp

    with pytest.raises(YamtypeError) as exc_env:
        _ = yp.secrets.target  # type: ignore[attr-defined]
    assert exc_env.value.diagnostics[0].code == "E002"
    assert exc_env.value.diagnostics[0].value == "<$TARGET_SECRET>"
    _assert_no_secret_in_exception(exc_env.value, secret, unrelated_secret)

    # 2. Test via .env fallback source directly in resolve_env_value
    monkeypatch.delenv("TARGET_SECRET", raising=False)
    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    from yamtype._loader import EnvBindingIR, LeafIR, SectionIR

    sec = loaded.root.entries[0]
    assert isinstance(sec, SectionIR)
    leaf = sec.entries[0]
    assert isinstance(leaf, LeafIR) and isinstance(leaf.value, EnvBindingIR)

    with pytest.raises(YamtypeError) as exc_dotenv:
        resolve_env_value(
            leaf.value.var_name,
            leaf.value.spec,
            tmp_path,
            True,
            ctx=leaf.value.ctx,
        )
    assert exc_dotenv.value.diagnostics[0].code == "E002"
    _assert_no_secret_in_exception(exc_dotenv.value, secret, unrelated_secret)

    # 3. Even if an external caller passes a raw plain dict as dotenv_map, f_locals stays clean
    raw_plain_dict = {"TARGET_SECRET": secret, "OTHER_AWS_KEY": unrelated_secret}
    with pytest.raises(YamtypeError) as exc_raw_map:
        resolve_env_value(
            leaf.value.var_name,
            leaf.value.spec,
            tmp_path,
            True,
            ctx=leaf.value.ctx,
            dotenv_map=raw_plain_dict,
        )
    assert exc_raw_map.value.diagnostics[0].code == "E002"
    _assert_no_secret_in_exception(exc_raw_map.value, secret, unrelated_secret)


def test_critical1_end_to_end_subprocess_full_traceback_capture_locals(tmp_path: Path) -> None:
    """Simulate APM/Sentry capturing full TracebackException(capture_locals=True) in prod."""
    secret = "PROD_SENTRY_CANARY_999999"
    unrelated = "PROD_OTHER_SECRET_CANARY_888888"
    _write_cfg(tmp_path / "config.yaml", "secrets:\n  port: !env(int(1;65535)) APP_PORT\n")
    _write(tmp_path / ".yamtype", "dotenv = true\n")
    _write(tmp_path / ".env", f"APP_PORT={secret}\nAWS_SECRET_ACCESS_KEY={unrelated}\n")

    app_script = """
import traceback
import yamtype as yp
from yamtype._grammar import YamtypeError

try:
    _ = yp.secrets.port
except YamtypeError as exc:
    assert exc.__cause__ is None
    assert exc.__context__ is None
    assert exc.__suppress_context__ is True
    dump = "".join(traceback.TracebackException.from_exception(exc, capture_locals=True).format())
    print(dump)
else:
    raise AssertionError("Expected YamtypeError")
"""
    env = dict(os.environ)
    env["YAMTYPE_ROOT"] = str(tmp_path)
    env.pop("YAMTYPE_ENV", None)
    env.pop("YAMTYPE_DOTENV", None)
    env.pop("APP_PORT", None)
    proc = subprocess.run(
        [sys.executable, "-c", app_script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "<$APP_PORT>" in proc.stdout
    assert secret not in proc.stdout
    assert secret not in proc.stderr
    assert unrelated not in proc.stdout
    assert unrelated not in proc.stderr


def test_critical1_sentry_mapping_traversal_and_unexpected_exception_clear_locals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even if an APM serializer iterates Mapping locals (like Sentry) or lookup fails, no leak."""
    secret = "SENTRY_MAP_SECRET_CANARY_101"
    unrelated = "SENTRY_MAP_OTHER_CANARY_202"
    _write_cfg(tmp_path / "config.yaml", "secrets:\n  port: !env(int(1;10)) APP_PORT\n")
    _write(tmp_path / ".yamtype", "dotenv = true\n")
    _write(tmp_path / ".env", f"APP_PORT={secret}\nAWS_SECRET={unrelated}\n")

    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)
    monkeypatch.delenv("APP_PORT", raising=False)

    def _sentry_serialize(obj: object, depth: int = 0) -> str:
        if depth > 4:
            return "<max-depth>"
        if isinstance(obj, (str, int, float, bool, type(None))):
            return repr(obj)
        if isinstance(obj, Mapping):
            parts = [f"{k!r}: {_sentry_serialize(v, depth + 1)}" for k, v in obj.items()]
            return "{" + ", ".join(parts) + "}"
        if isinstance(obj, (list, tuple, set, frozenset)):
            return "[" + ", ".join(_sentry_serialize(x, depth + 1) for x in obj) + "]"
        return repr(obj)

    def _assert_sentry_clean(exc: BaseException) -> None:
        tb = exc.__traceback__
        while tb is not None:
            fname = tb.tb_frame.f_code.co_filename
            if "yamtype" in fname and "tests" not in fname:
                for local_name, local_val in tb.tb_frame.f_locals.items():
                    rendered = _sentry_serialize(local_val)
                    assert secret not in rendered, (
                        f"Secret leaked to Sentry serializer in "
                        f"{tb.tb_frame.f_code.co_name}.{local_name}"
                    )
                    assert unrelated not in rendered, (
                        f"Unrelated secret leaked to Sentry serializer in "
                        f"{tb.tb_frame.f_code.co_name}.{local_name}"
                    )
            tb = tb.tb_next

    import yamtype as yp

    # 1. yp.check(strict_env=True) clears __context__/__suppress_context__ and never holds maps
    with pytest.raises(YamtypeError) as exc_chk:
        yp.check(strict_env=True)
    assert exc_chk.value.__context__ is None
    assert exc_chk.value.__suppress_context__ is True
    _assert_sentry_clean(exc_chk.value)

    # 2. If a custom Mapping raises unexpectedly during lookup, dotenv_map is still cleared in
    #    resolve_env_value / _try_resolve_env_scalar / lookup_dotenv_raw_with_sig via finally blocks
    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    from yamtype._loader import EnvBindingIR, LeafIR, SectionIR

    sec = loaded.root.entries[0]
    assert isinstance(sec, SectionIR)
    leaf = sec.entries[0]
    assert isinstance(leaf, LeafIR) and isinstance(leaf.value, EnvBindingIR)

    class _ExplodingMap(Mapping[str, str]):
        def __init__(self, data: dict[str, str]) -> None:
            self._d = data

        def __getitem__(self, key: str) -> str:
            if key == "APP_PORT":
                raise RuntimeError("injected lookup failure")
            return self._d[key]

        def __iter__(self) -> Iterator[str]:
            return iter(self._d)

        def __len__(self) -> int:
            return len(self._d)

    with pytest.raises(RuntimeError) as exc_boom:
        resolve_env_value(
            leaf.value.var_name,
            leaf.value.spec,
            tmp_path,
            True,
            ctx=leaf.value.ctx,
            dotenv_map=_ExplodingMap({"APP_PORT": secret, "AWS_SECRET": unrelated}),
        )
    _assert_sentry_clean(exc_boom.value)


def test_critical1_reactive_env_update_to_invalid_value_zero_leaks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutating a resolved !env var to an invalid value must leak neither old nor new secret."""
    import pickle

    import yamtype as yp

    old_secret = "OLD_VALID_SECRET_CANARY_ALPHA_12345"
    new_bad_secret = "BAD_SHORT"
    old_port_secret = "8080"
    new_bad_port = "INVALID_PORT_SECRET_CANARY_98765"
    unrelated_dotenv_secret = "UNRELATED_DOTENV_CANARY_ZZZ"

    _write_cfg(
        tmp_path / "config.yaml",
        (
            "secrets:\n"
            "  token: !env(str(min=20)) REACTIVE_SEC_TOKEN\n"
            "  port: !env(int(1;65535)) REACTIVE_SEC_PORT\n"
        ),
    )
    _write(tmp_path / ".yamtype", "dotenv = true\n")
    _write(
        tmp_path / ".env",
        f"REACTIVE_SEC_PORT={old_port_secret}\nOTHER_KEY={unrelated_dotenv_secret}\n",
    )

    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)
    monkeypatch.setenv("REACTIVE_SEC_TOKEN", old_secret)
    monkeypatch.delenv("REACTIVE_SEC_PORT", raising=False)

    # 1. Resolve valid secrets first so both _EnvCells populate their internal _cache
    assert yp.secrets.token == old_secret  # type: ignore[attr-defined]
    assert yp.secrets.port == 8080  # type: ignore[attr-defined]

    # 2. Mutate os.environ secret to an invalid value -> E002 with zero leaks of old OR new secret
    monkeypatch.setenv("REACTIVE_SEC_TOKEN", new_bad_secret)
    with pytest.raises(YamtypeError) as exc_env:
        _ = yp.secrets.token  # type: ignore[attr-defined]
    assert exc_env.value.diagnostics[0].code == "E002"
    assert exc_env.value.diagnostics[0].value == "<$REACTIVE_SEC_TOKEN>"
    _assert_no_secret_in_exception(exc_env.value, new_bad_secret, old_secret)

    node_repr = repr(yp.secrets)  # type: ignore[attr-defined]
    assert old_secret not in node_repr
    assert new_bad_secret not in node_repr
    blob = pickle.dumps(yp.secrets)  # type: ignore[attr-defined]
    assert old_secret.encode("utf-8") not in blob
    assert new_bad_secret.encode("utf-8") not in blob

    # 3. Mutate .env file from valid port to invalid secret -> E002 with zero leaks
    dotenv_path = tmp_path / ".env"
    _write(
        dotenv_path,
        f"REACTIVE_SEC_PORT={new_bad_port}\nOTHER_KEY={unrelated_dotenv_secret}\n",
    )
    st = os.stat(dotenv_path)
    os.utime(dotenv_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    with pytest.raises(YamtypeError) as exc_dotenv:
        _ = yp.secrets.port  # type: ignore[attr-defined]
    assert exc_dotenv.value.diagnostics[0].code == "E002"
    assert exc_dotenv.value.diagnostics[0].value == "<$REACTIVE_SEC_PORT>"
    _assert_no_secret_in_exception(
        exc_dotenv.value, new_bad_port, old_port_secret, unrelated_dotenv_secret
    )

    # 3b. Re-resolve a valid .env secret, then corrupt .env (unclosed quote & invalid UTF-8)
    #     -> E006 with zero leaks of old valid secret, new malformed secret, or unrelated secret
    _write(
        dotenv_path,
        f"REACTIVE_SEC_PORT=7070\nOTHER_KEY={unrelated_dotenv_secret}\n",
    )
    st_ok = os.stat(dotenv_path)
    os.utime(dotenv_path, ns=(st_ok.st_atime_ns, st_ok.st_mtime_ns + 2_000_000_000))
    assert yp.secrets.port == 7070  # type: ignore[attr-defined]

    unclosed_secret = "UNCLOSED_REACTIVE_SECRET_CANARY_555"
    _write(
        dotenv_path,
        f'REACTIVE_SEC_PORT="{unclosed_secret}\nOTHER_KEY={unrelated_dotenv_secret}\n',
    )
    st_syn = os.stat(dotenv_path)
    os.utime(dotenv_path, ns=(st_syn.st_atime_ns, st_syn.st_mtime_ns + 3_000_000_000))
    with pytest.raises(YamtypeError) as exc_syntax:
        _ = yp.secrets.port  # type: ignore[attr-defined]
    assert exc_syntax.value.diagnostics[0].code == "E006"
    _assert_no_secret_in_exception(
        exc_syntax.value, unclosed_secret, "7070", unrelated_dotenv_secret
    )

    dotenv_path.write_bytes(
        f"OTHER_KEY={unrelated_dotenv_secret}\nREACTIVE_SEC_PORT=".encode() + b"\xff\xfe\n"
    )
    st_utf8 = os.stat(dotenv_path)
    os.utime(dotenv_path, ns=(st_utf8.st_atime_ns, st_utf8.st_mtime_ns + 4_000_000_000))
    with pytest.raises(YamtypeError) as exc_utf8:
        _ = yp.secrets.port  # type: ignore[attr-defined]
    assert exc_utf8.value.diagnostics[0].code == "E006"
    _assert_no_secret_in_exception(exc_utf8.value, unrelated_dotenv_secret)

    # 3c. Unexpected exception after validate_scalar_text() succeeds in _try_resolve_env_scalar
    #     must NOT leave res (containing the plaintext secret) in stack-frame f_locals
    import yamtype._validator as val_mod

    post_val_secret = "POST_VALIDATE_SECRET_CANARY_77777"
    monkeypatch.setenv("REACTIVE_SEC_TOKEN", post_val_secret)

    def _boom_hash(_raw: str) -> bytes:
        raise RuntimeError("injected hash failure")

    monkeypatch.setattr(val_mod, "_hash_env_raw", _boom_hash)
    with pytest.raises(RuntimeError) as exc_post_val:
        _ = yp.secrets.token  # type: ignore[attr-defined]
    tb = exc_post_val.value.__traceback__
    seen_try_frame = False
    while tb is not None:
        fname = tb.tb_frame.f_code.co_filename
        if "yamtype" in fname and "tests" not in fname:
            if tb.tb_frame.f_code.co_name == "_try_resolve_env_scalar":
                seen_try_frame = True
            for local_name, local_val in tb.tb_frame.f_locals.items():
                assert post_val_secret not in repr(local_val), (
                    f"Secret leaked in {tb.tb_frame.f_code.co_name}.{local_name}"
                )
        tb = tb.tb_next
    assert seen_try_frame
    monkeypatch.undo()

    # Restore env for step 4
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)

    # 4. Recover cleanly when env vars return to valid values
    recovered_secret = "RECOVERED_VALID_SECRET_CANARY_54321"
    monkeypatch.setenv("REACTIVE_SEC_TOKEN", recovered_secret)
    monkeypatch.setenv("REACTIVE_SEC_PORT", "9090")
    assert yp.secrets.token == recovered_secret  # type: ignore[attr-defined]
    assert yp.secrets.port == 9090  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# CRITICAL-2: PathSpec symlink loop RuntimeError & _RedactedEnvMap protection
# ---------------------------------------------------------------------------


def test_critical2_pathspec_symlink_loop_returns_redacted_e002_and_redacted_env_map(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop_a = tmp_path / "secret_loop_a"
    loop_b = tmp_path / "secret_loop_b"
    _symlink_or_skip(loop_a, "secret_loop_b")
    _symlink_or_skip(loop_b, "secret_loop_a")

    # Static !path and !path(exists) on symlink loops produce E002 on Python 3.11-3.15+
    _write_cfg(
        tmp_path / "config.yaml",
        (
            "p1: !path secret_loop_a\n"
            "p2: !path(exists) secret_loop_a\n"
            "p3: !path secret_loop_a/sub/child\n"
        ),
    )
    res_static = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_static.diagnostics] == ["E002", "E002", "E002"]

    # Symlink loop configured as dotenv path fails eagerly with E006 on Python 3.11-3.15+
    _write(tmp_path / ".yamtype", 'dotenv = "secret_loop_a"\n')
    with pytest.raises(YamtypeError) as exc_dotenv_loop:
        load_dotenv_map(tmp_path, "secret_loop_a")
    assert exc_dotenv_loop.value.diagnostics[0].code == "E006"
    (tmp_path / ".yamtype").unlink()

    # Lazy !env(path) and !env(path(exists)) on symlink loop return redacted E002 with zero leaks
    unrelated = "OTHER_DOTENV_SECRET_LOOP_CANARY"
    _write_cfg(
        tmp_path / "config.yaml",
        """
p_rel: !env(path) LOOP_VAR
p_exists: !env(path(exists)) LOOP_VAR
""",
    )
    _write(tmp_path / ".env", f"LOOP_VAR=secret_loop_a\nUNRELATED_KEY={unrelated}\n")
    monkeypatch.delenv("LOOP_VAR", raising=False)
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)

    env_map = load_dotenv_map(tmp_path, True)
    assert isinstance(env_map, _RedactedEnvMap)
    assert repr(env_map) == "<_RedactedEnvMap(2 keys)>"
    assert str(env_map) == "<_RedactedEnvMap(2 keys)>"
    assert "LOOP_VAR" not in repr(env_map)
    assert "UNRELATED_KEY" not in repr(env_map)
    assert unrelated not in repr(env_map)
    assert len(env_map) == 2
    assert "LOOP_VAR" in env_map
    assert env_map["LOOP_VAR"] == "secret_loop_a"
    with pytest.raises(TypeError):
        env_map["NEW"] = "X"  # type: ignore[index]
    with pytest.raises(AttributeError):
        env_map.extra = 1  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        del env_map.extra  # type: ignore[attr-defined]

    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    from yamtype._loader import EnvBindingIR, LeafIR

    for entry in loaded.root.entries:
        assert isinstance(entry, LeafIR) and isinstance(entry.value, EnvBindingIR)
        with pytest.raises(YamtypeError) as exc_info:
            resolve_env_value(
                entry.value.var_name,
                entry.value.spec,
                tmp_path,
                True,
                ctx=entry.value.ctx,
            )
        assert exc_info.value.diagnostics[0].code == "E002"
        assert exc_info.value.diagnostics[0].value == "<$LOOP_VAR>"
        _assert_no_secret_in_exception(exc_info.value, "secret_loop_a", unrelated)


# ---------------------------------------------------------------------------
# CRITICAL-3: UnicodeDecodeError.__context__.object raw .env bytes leak
# ---------------------------------------------------------------------------


def test_critical3_dotenv_decode_and_syntax_errors_never_leak_raw_bytes_or_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_before = "AWS_SECRET_ACCESS_KEY_RAW_CANARY_888"
    secret_unclosed = "UNCLOSED_SECRET_VALUE_CANARY_777"
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)

    # 1. Invalid UTF-8 bytes in .env
    (tmp_path / ".env").write_bytes(
        f"AWS_SECRET={secret_before}\nBROKEN=".encode() + b"\xff\xfe\x80\n"
    )
    with pytest.raises(YamtypeError) as exc_decode:
        load_dotenv_map(tmp_path, True)
    assert exc_decode.value.diagnostics[0].code == "E006"
    _assert_no_secret_in_exception(exc_decode.value, secret_before)

    # Also through lazy runtime attribute access (when opted in to .env)
    _write_cfg(tmp_path / "config.yaml", "secrets:\n  tok: !env(str) SOME_TOKEN\n")
    _write(tmp_path / ".yamtype", "dotenv = true\n")
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.delenv("SOME_TOKEN", raising=False)
    import yamtype as yp

    with pytest.raises(YamtypeError) as exc_lazy:
        _ = yp.secrets.tok  # type: ignore[attr-defined]
    assert exc_lazy.value.diagnostics[0].code == "E006"
    _assert_no_secret_in_exception(exc_lazy.value, secret_before)

    # 2. Malformed unclosed quote in .env (redacted via load_dotenv_map)
    _write(
        tmp_path / ".env",
        f'AWS_SECRET={secret_before}\nBAD_KEY="{secret_unclosed}\n',
    )
    with pytest.raises(YamtypeError) as exc_unclosed:
        load_dotenv_map(tmp_path, True)
    assert exc_unclosed.value.diagnostics[0].code == "E006"
    _assert_no_secret_in_exception(exc_unclosed.value, secret_before, secret_unclosed)


# ---------------------------------------------------------------------------
# CRITICAL-4 / HIGH-1: Strict config_root containment, regular files, size cap
# ---------------------------------------------------------------------------


def test_critical4_config_yaml_symlink_escape_rejected_without_exfiltration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside_creds = tmp_path / "application_default_credentials.json"
    cred_canary = "GCLOUD_SECRET_REFRESH_TOKEN_CANARY_42"
    _write(outside_creds, json.dumps({"refresh_token": cred_canary}))
    outside_yt = tmp_path / "outside_yamtype.yaml"
    _write(outside_yt, f"!yamtype\nleaked: !str {cred_canary}\n")
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    _write(outside_dir / "escape.yaml", f"!yamtype(escaped)\nsecret: !str {cred_canary}\n")

    proj = tmp_path / "proj"
    proj.mkdir()
    _symlink_or_skip(proj / "config.yaml", outside_creds)
    _symlink_or_skip(proj / "evil_yt.yaml", outside_yt)
    _symlink_or_skip(proj / "linked_dir", outside_dir, target_is_directory=True)

    # Escaping file & directory symlinks are NEVER opened; loading fails closed with zero leak
    with pytest.raises(FileNotFoundError) as exc_load:
        load_config_ir(root_env=str(proj), env_name=None)
    assert cred_canary not in str(exc_load.value)

    # CLI `yamtype check --json` exits 2 and NEVER leaks host credentials
    env = dict(os.environ)
    env["YAMTYPE_ROOT"] = str(proj)
    env.pop("YAMTYPE_ENV", None)
    proc = subprocess.run(
        [sys.executable, "-m", "yamtype._cli", "check", "--json"],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert cred_canary not in proc.stdout
    assert cred_canary not in proc.stderr

    # Even when a valid !yamtype file coexists, escaping symlinks are completely ignored
    _write_cfg(proj / "safe.yaml", "ok: !bool true\n")
    loaded_safe = load_config_ir(root_env=str(proj), env_name=None)
    assert [p.name for p in loaded_safe.config_files] == ["safe.yaml"]
    assert [e.name for e in loaded_safe.root.entries] == ["ok"]

    # Upward walk from nested subdir rejects escaping .yamtype symlink with E006
    proj_rc_esc = tmp_path / "proj_rc_esc"
    sub = proj_rc_esc / "sub"
    sub.mkdir(parents=True)
    _symlink_or_skip(proj_rc_esc / ".yamtype", outside_creds)
    _write_cfg(proj_rc_esc / "app.yaml", "x: !int 1\n")
    monkeypatch.delenv("YAMTYPE_ROOT", raising=False)
    monkeypatch.chdir(sub)
    with pytest.raises(YamtypeError) as exc_walk:
        load_config_ir(env_name=None)
    assert exc_walk.value.diagnostics[0].code == "E006"
    assert cred_canary not in str(exc_walk.value)

    # Symlink loop and dangling symlink at config.yaml are safely skipped (fail closed)
    proj_loop = tmp_path / "proj_loop"
    proj_loop.mkdir()
    _symlink_or_skip(proj_loop / "config.yaml", "config.yaml")
    with pytest.raises(FileNotFoundError):
        load_config_ir(root_env=str(proj_loop), env_name=None)

    proj_dangling = tmp_path / "proj_dangling"
    proj_dangling.mkdir()
    _symlink_or_skip(proj_dangling / "config.yaml", tmp_path / "does_not_exist.yaml")
    with pytest.raises(FileNotFoundError):
        load_config_ir(root_env=str(proj_dangling), env_name=None)


def test_critical4_settings_and_dotenv_containment_and_k8s_internal_symlinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)
    outside_toml = tmp_path / "outside.toml"
    _write(outside_toml, "dotenv = false\n")
    outside_env = tmp_path / "outside.env"
    _write(outside_env, "SECRET=EXFILTRATED_HOST_SECRET\n")

    proj = tmp_path / "proj"
    proj.mkdir()
    _write_cfg(proj / "config.yaml", "tok: !env(str) SECRET\n")

    # Escaping .yamtype symlink -> E006
    _symlink_or_skip(proj / ".yamtype", outside_toml)
    with pytest.raises(YamtypeError) as exc_rc:
        load_project_settings(proj)
    assert exc_rc.value.diagnostics[0].code == "E006"
    (proj / ".yamtype").unlink()

    # Escaping pyproject.toml symlink -> E006
    _symlink_or_skip(proj / "pyproject.toml", outside_toml)
    with pytest.raises(YamtypeError) as exc_py:
        load_project_settings(proj)
    assert exc_py.value.diagnostics[0].code == "E006"
    (proj / "pyproject.toml").unlink()

    # Escaping .env symlink -> E006
    _symlink_or_skip(proj / ".env", outside_env)
    with pytest.raises(YamtypeError) as exc_env_link:
        load_dotenv_map(proj, True)
    assert exc_env_link.value.diagnostics[0].code == "E006"
    (proj / ".env").unlink()

    # Symlink loop at .env -> E006
    _symlink_or_skip(proj / ".env", ".env")
    with pytest.raises(YamtypeError) as exc_env_loop:
        load_dotenv_map(proj, True)
    assert exc_env_loop.value.diagnostics[0].code == "E006"
    (proj / ".env").unlink()

    # Custom dotenv path traversal, null byte, and outside absolute path -> E006
    for bad_dotenv in (
        "../outside.env",
        "sub/../../outside.env",
        str(outside_env),
        ".env\x00evil",
    ):
        with pytest.raises(YamtypeError) as exc_bad_path:
            resolve_dotenv_path(proj, bad_dotenv)
        assert exc_bad_path.value.diagnostics[0].code == "E006", f"Failed on {bad_dotenv!r}"

        _write(proj / ".yamtype", f"dotenv = {json.dumps(bad_dotenv)}\n")
        with pytest.raises(YamtypeError) as exc_toml_path:
            load_project_settings(proj)
        assert exc_toml_path.value.diagnostics[0].code == "E006", f"Failed in TOML: {bad_dotenv!r}"
    (proj / ".yamtype").unlink()

    # Intermediate directory symlink escape (sub -> outside) via dotenv = "sub/outside.env" -> E006
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    _write(outside_dir / "host.env", "SECRET=ESCAPED_VIA_DIR_SYMLINK\n")
    _symlink_or_skip(proj / "linked_dir", outside_dir, target_is_directory=True)
    with pytest.raises(YamtypeError) as exc_dir_link:
        resolve_dotenv_path(proj, "linked_dir/host.env")
    assert exc_dir_link.value.diagnostics[0].code == "E006"
    (proj / "linked_dir").unlink()

    # K8s ..data internal symlinks for config.yaml, .yamtype, and .env all succeed!
    k8s = tmp_path / "k8s"
    k8s.mkdir()
    snap = k8s / "..2026_05_01_00_00_00"
    snap.mkdir()
    _write_cfg(snap / "config.yaml", "tok: !env(str) K8S_TOK\n")
    _write(snap / ".yamtype", 'dotenv = "..data/.env"\n')
    _write(snap / ".env", "K8S_TOK=k8s-internal-secret\n")
    _symlink_or_skip(k8s / "..data", snap.name, target_is_directory=True)
    _symlink_or_skip(k8s / "config.yaml", "..data/config.yaml")
    _symlink_or_skip(k8s / ".yamtype", "..data/.yamtype")
    _symlink_or_skip(k8s / ".env", "..data/.env")

    monkeypatch.delenv("K8S_TOK", raising=False)
    loaded = load_config_ir(root_env=str(k8s), env_name=None)
    assert loaded.dotenv_setting == "..data/.env"
    env_map = load_dotenv_map(k8s, loaded.dotenv_setting)
    assert env_map["K8S_TOK"] == "k8s-internal-secret"
    res = check_project(root_env=str(k8s), env_name=None, strict_env=True)
    assert res.diagnostics == ()


def test_critical4_special_files_and_size_cap_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)

    # 1. FIFO special files must fail immediately without blocking/hanging
    if hasattr(os, "mkfifo"):
        fifo_cfg_dir = tmp_path / "fifo_cfg"
        fifo_cfg_dir.mkdir()
        os.mkfifo(fifo_cfg_dir / "config.yaml")
        with pytest.raises(FileNotFoundError):
            load_config_ir(root_env=str(fifo_cfg_dir), env_name=None)

        fifo_env_dir = tmp_path / "fifo_env"
        fifo_env_dir.mkdir()
        _write_cfg(fifo_env_dir / "config.yaml", "x: !env(str) FIFO_VAR\n")
        os.mkfifo(fifo_env_dir / ".env")
        with pytest.raises(YamtypeError) as exc_fifo_env:
            load_dotenv_map(fifo_env_dir, True)
        assert exc_fifo_env.value.diagnostics[0].code == "E006"

        fifo_toml_dir = tmp_path / "fifo_toml"
        fifo_toml_dir.mkdir()
        _write_cfg(fifo_toml_dir / "config.yaml", "x: !int 1\n")
        os.mkfifo(fifo_toml_dir / ".yamtype")
        with pytest.raises(YamtypeError) as exc_fifo_toml:
            load_project_settings(fifo_toml_dir)
        assert exc_fifo_toml.value.diagnostics[0].code == "E006"

    # 2. Oversized files (> MAX_CONFIG_FILE_BYTES) rejected with E006
    oversize_bytes = b"#" * (MAX_CONFIG_FILE_BYTES + 1)

    big_cfg = tmp_path / "big_cfg"
    big_cfg.mkdir()
    (big_cfg / "config.yaml").write_bytes(b"!yamtype\n" + oversize_bytes)
    res_big_cfg = check_project(root_env=str(big_cfg), env_name=None)
    assert [d.code for d in res_big_cfg.diagnostics] == ["E006"]

    big_ov = tmp_path / "big_ov"
    big_ov.mkdir()
    _write_cfg(big_ov / "config.yaml", "x: !int 1\n")
    (big_ov / "config.huge.yaml").write_bytes(oversize_bytes)
    res_big_ov = check_project(root_env=str(big_ov), env_name=None)
    assert [d.code for d in res_big_ov.diagnostics] == ["E006"]

    big_env = tmp_path / "big_env"
    big_env.mkdir()
    _write_cfg(big_env / "config.yaml", "x: !env(str) BIG_VAR\n")
    (big_env / ".env").write_bytes(oversize_bytes)
    with pytest.raises(YamtypeError) as exc_big_env:
        load_dotenv_map(big_env, True)
    assert exc_big_env.value.diagnostics[0].code == "E006"

    big_toml = tmp_path / "big_toml"
    big_toml.mkdir()
    (big_toml / ".yamtype").write_bytes(oversize_bytes)
    with pytest.raises(YamtypeError) as exc_big_toml:
        load_project_settings(big_toml)
    assert exc_big_toml.value.diagnostics[0].code == "E006"

    # 3. Pseudo-files reporting st_size == 0 (like Linux /proc/*) still respect read size cap
    pseudo_dir = tmp_path / "pseudo_zero_stat"
    pseudo_dir.mkdir()
    pseudo_file = pseudo_dir / "config.yaml"
    pseudo_file.write_bytes(b"a" * 128)
    real_stat = os.stat
    real_fstat = os.fstat

    class _ZeroSizeStat:
        def __init__(self, inner: os.stat_result) -> None:
            self.st_mode = inner.st_mode
            self.st_size = 0

    monkeypatch.setattr(os, "stat", lambda p, *a, **kw: _ZeroSizeStat(real_stat(p, *a, **kw)))
    monkeypatch.setattr(os, "fstat", lambda fd: _ZeroSizeStat(real_fstat(fd)))
    raw_bytes, err_msg = safe_read_file_bytes(pseudo_file, pseudo_dir, label="pseudo", max_bytes=64)
    assert raw_bytes is None
    assert err_msg is not None and "exceeds maximum size" in err_msg

    # 4. YAMTYPE_ROOT pointing to a symlink loop fails cleanly with FileNotFoundError (CLI exit 2)
    monkeypatch.undo()
    loop_root = tmp_path / "loop_root"
    _symlink_or_skip(loop_root, "loop_root")
    with pytest.raises(FileNotFoundError):
        find_config_root(str(loop_root))
    env_loop = dict(os.environ)
    env_loop["YAMTYPE_ROOT"] = str(loop_root)
    env_loop.pop("YAMTYPE_ENV", None)
    proc_loop = subprocess.run(
        [sys.executable, "-m", "yamtype._cli", "check"],
        cwd=tmp_path,
        env=env_loop,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_loop.returncode == 2


# ---------------------------------------------------------------------------
# HIGH-2: Fail-closed env vars, lazy .env reads, .gitignore, Hatchling excludes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("false_val", ["0", "false", "FALSE", "False", "no", "NO", "off", "OFF"])
def test_high2_yamtype_dotenv_strict_false_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    false_val: str,
) -> None:
    monkeypatch.setenv("YAMTYPE_DOTENV", false_val)
    assert resolve_dotenv_path(tmp_path, True) is None


@pytest.mark.parametrize("true_val", ["1", "true", "TRUE", "True", "yes", "YES", "on", "ON"])
def test_high2_yamtype_dotenv_strict_true_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    true_val: str,
) -> None:
    monkeypatch.setenv("YAMTYPE_DOTENV", true_val)
    assert resolve_dotenv_path(tmp_path, False) == tmp_path / ".env"
    assert resolve_dotenv_path(tmp_path, True) == tmp_path / ".env"
    assert resolve_dotenv_path(tmp_path, ".env.local") == tmp_path / ".env.local"


def test_high2_dotenv_disabled_by_default_opt_in_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stray .env files are ignored by default unless explicitly opted in."""
    _write_cfg(tmp_path / "config.yaml", "tok: !env(str) STRAY_ENV_SECRET\n")
    _write(tmp_path / ".env", "STRAY_ENV_SECRET=should-not-load-by-default\n")
    monkeypatch.delenv("STRAY_ENV_SECRET", raising=False)
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)

    assert load_project_settings(tmp_path).dotenv is False
    res_default = check_project(root_env=str(tmp_path), env_name=None, strict_env=True)
    assert [d.code for d in res_default.diagnostics] == ["E005"]

    # Opting in via YAMTYPE_DOTENV=1 loads .env cleanly
    monkeypatch.setenv("YAMTYPE_DOTENV", "1")
    res_opt_in_env = check_project(root_env=str(tmp_path), env_name=None, strict_env=True)
    assert res_opt_in_env.diagnostics == ()

    # Opting in via .yamtype dotenv = true loads .env cleanly (and YAMTYPE_DOTENV=0 overrides off)
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)
    _write(tmp_path / ".yamtype", "dotenv = true\n")
    res_opt_in_rc = check_project(root_env=str(tmp_path), env_name=None, strict_env=True)
    assert res_opt_in_rc.diagnostics == ()

    monkeypatch.setenv("YAMTYPE_DOTENV", "false")
    res_killed = check_project(root_env=str(tmp_path), env_name=None, strict_env=True)
    assert [d.code for d in res_killed.diagnostics] == ["E005"]


@pytest.mark.parametrize("bad_val", ["", " ", "maybe", "2", "disabled", "flase", "false "])
def test_high2_yamtype_dotenv_invalid_values_fail_closed_e006(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_val: str,
) -> None:
    _write_cfg(tmp_path / "config.yaml", "x: !int 1\n")
    monkeypatch.setenv("YAMTYPE_DOTENV", bad_val)

    with pytest.raises(YamtypeError) as exc_path:
        resolve_dotenv_path(tmp_path, True)
    assert exc_path.value.diagnostics[0].code == "E006"

    with pytest.raises(YamtypeError) as exc_check:
        check_project(root_env=str(tmp_path), env_name=None)
    assert exc_check.value.diagnostics[0].code == "E006"


def test_high2_empty_yamtype_env_and_root_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_cfg(tmp_path / "config.yaml", "x: !int 1\n")

    # YAMTYPE_ENV="" fails closed with E012 across loader, check_project, runtime, CLI
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.setenv("YAMTYPE_ENV", "")
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)

    with pytest.raises(YamtypeError) as exc_load:
        load_config_ir()
    assert exc_load.value.diagnostics[0].code == "E012"

    res_empty_env = check_project()
    assert [d.code for d in res_empty_env.diagnostics] == ["E012"]

    import yamtype as yp

    with pytest.raises(YamtypeError) as exc_rt:
        _ = yp.x  # type: ignore[attr-defined]
    assert exc_rt.value.diagnostics[0].code == "E012"

    with pytest.raises(YamtypeError) as exc_chk:
        yp.check()
    assert exc_chk.value.diagnostics[0].code == "E012"

    # sync_stubs still ignores YAMTYPE_ENV="" via ignore_overlay=True
    stub_out = tmp_path / "out.pyi"
    sync_res = sync_stubs(out=stub_out)
    assert sync_res.up_to_date

    # YAMTYPE_ROOT="" fails closed with FileNotFoundError even when CWD has config.yaml
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("YAMTYPE_ROOT", "")
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)

    with pytest.raises(FileNotFoundError):
        find_config_root()
    with pytest.raises(FileNotFoundError):
        load_config_ir()
    with pytest.raises(FileNotFoundError):
        check_project()
    with pytest.raises(FileNotFoundError):
        _ = yp.x  # type: ignore[attr-defined]
    with pytest.raises(FileNotFoundError):
        yp.check()

    # CLI check exits 2 on YAMTYPE_ROOT=""
    env = dict(os.environ)
    env["YAMTYPE_ROOT"] = ""
    env.pop("YAMTYPE_ENV", None)
    proc = subprocess.run(
        [sys.executable, "-m", "yamtype._cli", "check"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2


def test_high2_check_project_reads_dotenv_lazily(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)

    # Explicitly opt in to dotenv and plant an invalid-UTF-8 .env (E006 if eagerly read)
    _write(tmp_path / ".yamtype", "dotenv = true\n")
    (tmp_path / ".env").write_bytes(b"SECRET=\xff\xfe\n")

    # Case 1: config.yaml has zero !env tags -> .env is NEVER opened
    _write_cfg(tmp_path / "config.yaml", "x: !int 1\n")
    res_no_env = check_project(root_env=str(tmp_path), env_name=None, strict_env=True)
    assert res_no_env.diagnostics == ()

    # Case 2: all !env vars are already present in os.environ -> .env is NEVER opened
    _write_cfg(tmp_path / "config.yaml", "tok: !env(str) ALREADY_SET_VAR\n")
    monkeypatch.setenv("ALREADY_SET_VAR", "from-os-environ")
    res_all_set = check_project(root_env=str(tmp_path), env_name=None, strict_env=True)
    assert res_all_set.diagnostics == ()

    # Verify via sys.addaudithook in a subprocess that .env is literally never opened
    audit_script = f"""
import sys
from pathlib import Path
from yamtype._loader import check_project

env_opens = []
def hook(event, args):
    if event == "open" and ".env" in str(args[0]):
        env_opens.append(str(args[0]))

sys.addaudithook(hook)
res = check_project(root_env={str(tmp_path)!r}, env_name=None, strict_env=True)
assert res.diagnostics == ()
assert env_opens == [], f"Unexpected .env open: {{env_opens}}"
"""
    sub_env = dict(os.environ)
    sub_env["ALREADY_SET_VAR"] = "from-os-environ"
    sub_env.pop("YAMTYPE_DOTENV", None)
    proc = subprocess.run(
        [sys.executable, "-c", audit_script],
        cwd=tmp_path,
        env=sub_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    # Case 3: overlay overrides the only !env binding with a literal -> .env is NEVER opened
    _write(tmp_path / "config.prod.yaml", "tok: literal-prod-override\n")
    monkeypatch.delenv("ALREADY_SET_VAR", raising=False)
    res_ov_lit = check_project(root_env=str(tmp_path), env_name="prod", strict_env=True)
    assert res_ov_lit.diagnostics == ()
    (tmp_path / "config.prod.yaml").unlink()

    # Case 4: once the !env var is missing from os.environ, .env IS read (triggering E006)
    res_missing = check_project(root_env=str(tmp_path), env_name=None, strict_env=True)
    assert [d.code for d in res_missing.diagnostics] == ["E006"]


def test_high2_gitignore_and_hatchling_wheel_sdist_excludes(tmp_path: Path) -> None:
    gitignore = (_REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".env" in gitignore
    assert ".env.*" in gitignore

    # Copy project to an isolated non-git directory and plant forbidden files
    staging = tmp_path / "pkg_staging"
    staging.mkdir()
    for fname in ("pyproject.toml", "README.md", "LICENSE", ".gitignore"):
        shutil.copy2(_REPO_ROOT / fname, staging / fname)
    shutil.copytree(_REPO_ROOT / "src", staging / "src")

    # Plant .env, .env.*, .env_prod, .env-local, src/yamtype/.env*, and src/yamtype/__init__.pyi
    _write(staging / ".env", "ROOT_SECRET=do_not_ship\n")
    _write(staging / ".env.production", "PROD_SECRET=do_not_ship\n")
    _write(staging / ".env_prod", "UNDERSCORE_SECRET=do_not_ship\n")
    _write(staging / ".env-local", "DASH_SECRET=do_not_ship\n")
    _write(staging / "src" / "yamtype" / ".env", "PKG_SECRET=do_not_ship\n")
    _write(staging / "src" / "yamtype" / ".env_secret", "PKG_SECRET2=do_not_ship\n")
    _write(staging / "src" / "yamtype" / ".env.local", "PKG_SECRET3=do_not_ship\n")
    _write(staging / "src" / "yamtype" / "__init__.pyi", "# stale generated stub\n")

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    build_script = """
import sys
from hatchling.build import build_sdist, build_wheel
out = sys.argv[1]
print(build_wheel(out))
print(build_sdist(out))
"""
    proc = subprocess.run(
        [sys.executable, "-c", build_script, str(dist_dir)],
        cwd=staging,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    wheels = list(dist_dir.glob("yamtype-*.whl"))
    sdists = list(dist_dir.glob("yamtype-*.tar.gz"))
    assert len(wheels) == 1
    assert len(sdists) == 1

    with zipfile.ZipFile(wheels[0]) as zf:
        wheel_names = zf.namelist()
    assert "yamtype/__init__.py" in wheel_names
    assert "yamtype/py.typed" in wheel_names
    for name in wheel_names:
        base = Path(name).name
        assert base != "__init__.pyi", f"__init__.pyi leaked into wheel: {name}"
        assert not base.startswith(".env"), f".env* leaked into wheel: {name}"

    with tarfile.open(sdists[0], "r:gz") as tf:
        sdist_names = tf.getnames()
    for name in sdist_names:
        base = Path(name).name
        assert base != "__init__.pyi", f"__init__.pyi leaked into sdist: {name}"
        assert not base.startswith(".env"), f".env* leaked into sdist: {name}"


# ---------------------------------------------------------------------------
# HIGH-3: parse_dotenv hardening (space-#, PEM, GCP JSON, Unicode sep, quotes)
# ---------------------------------------------------------------------------


def test_high3_parse_dotenv_hardening(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)

    def _parse(text: str) -> dict[str, str]:
        (tmp_path / ".env").write_bytes(text.encode("utf-8"))
        return dict(load_dotenv_map(tmp_path, True))

    pem_key = (
        "-----BEGIN PRIVATE KEY-----\n"
        "MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgwggSkAgEAAoIBAQC\n"
        "-----END PRIVATE KEY-----"
    )
    gcp_json = (
        "{\n"
        '  "type": "service_account",\n'
        '  "project_id": "prod-gcp-123",\n'
        '  "private_key": "-----BEGIN PRIVATE KEY-----\\nABC\\n-----END PRIVATE KEY-----\\n"\n'
        "}"
    )

    content = (
        "PASS = '#s3cr3t!'\r\n"
        "PASS_WITH_COMMENT=#s3cr3t!  # inline note\r"
        f'TLS_PEM="{pem_key}"\n'
        f"GCP_SA_JSON='{gcp_json}' # trailing comment\n"
        'ESCAPED_END="value\\\\" # trailing escaped backslash\n'
        'EMPTY_DQ=""\n'
        "EMPTY_SQ=''\n"
    )
    parsed = _parse(content)
    assert parsed["PASS"] == "#s3cr3t!"
    assert parsed["PASS_WITH_COMMENT"] == "#s3cr3t!"
    assert parsed["TLS_PEM"] == pem_key
    assert parsed["GCP_SA_JSON"] == gcp_json
    assert json.loads(parsed["GCP_SA_JSON"])["project_id"] == "prod-gcp-123"
    assert parsed["ESCAPED_END"] == "value\\"
    assert parsed["EMPTY_DQ"] == ""
    assert parsed["EMPTY_SQ"] == ""
    assert set(parsed.keys()) == {
        "PASS",
        "PASS_WITH_COMMENT",
        "TLS_PEM",
        "GCP_SA_JSON",
        "ESCAPED_END",
        "EMPTY_DQ",
        "EMPTY_SQ",
    }

    # Unicode line separators must NEVER split lines or inject new keys
    for sep in ("\u2028", "\u2029", "\x85", "\x0b", "\x0c"):
        injected_val = _parse(f"SAFE=ok{sep}EVIL_INJECTED=pwned\n")
        assert "EVIL_INJECTED" not in injected_val
        assert injected_val == {"SAFE": f"ok{sep}EVIL_INJECTED=pwned"}

        injected_comment = _parse(f"# comment{sep}EVIL_INJECTED=pwned\nREAL=1\n")
        assert "EVIL_INJECTED" not in injected_comment
        assert injected_comment == {"REAL": "1"}

    # Unclosed quotes and malformed trailing non-comment chars rejected with redacted E006
    bad_inputs = [
        'KEY="unclosed_secret_123',
        "KEY='unclosed_single_123",
        'KEY="escaped_quote_at_end_123\\"',
        'KEY="secret_val"trailing_garbage',
        'KEY="secret_val" extra_token',
        'KEY="secret_val"#no_space_before_hash"',
        "KEY='secret_val'trailing",
        'KEY="',
        "KEY='",
    ]
    for bad in bad_inputs:
        (tmp_path / ".env").write_bytes(bad.encode("utf-8"))
        with pytest.raises(YamtypeError) as exc_bad:
            load_dotenv_map(tmp_path, True)
        assert exc_bad.value.diagnostics[0].code == "E006", f"Expected E006 for {bad!r}"
        _assert_no_secret_in_exception(exc_bad.value, "secret_val", "unclosed_secret_123")


# ---------------------------------------------------------------------------
# MEDIUM-1: Stub permissions (0o644) & --out symlink replacement safety
# ---------------------------------------------------------------------------


def test_medium1_stub_permissions_0o644_and_out_symlink_replacement(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    _write_cfg(proj / "config.yaml", "model:\n  lr: !float 0.01\n")

    # 1. Even under restrictive umask 0o077, generated stub is chmod 0o644
    out_stub = tmp_path / "stub_perm.pyi"
    if os.name != "nt":
        old_umask = os.umask(0o077)
        try:
            res = sync_stubs(out=out_stub, root_env=str(proj))
        finally:
            os.umask(old_umask)
        assert res.up_to_date
        mode = stat.S_IMODE(out_stub.stat().st_mode)
        assert mode == 0o644, f"Expected 0o644, got {oct(mode)}"

    # 2. --out pointing to a symlink atomically replaces the symlink without modifying target
    victim = tmp_path / "victim_target.txt"
    _write(victim, "ORIGINAL_VICTIM_CONTENT_DO_NOT_OVERWRITE")
    link_out = tmp_path / "stub_symlink.pyi"
    _symlink_or_skip(link_out, victim)

    res_link = sync_stubs(out=link_out, root_env=str(proj))
    assert res_link.up_to_date
    assert not link_out.is_symlink()
    assert link_out.is_file()
    assert "class _Model:" in link_out.read_text(encoding="utf-8")
    assert victim.read_text(encoding="utf-8") == "ORIGINAL_VICTIM_CONTENT_DO_NOT_OVERWRITE"

    # 3. --out pointing to a symlink-to-directory also atomically replaces the symlink
    victim_dir = tmp_path / "victim_dir"
    victim_dir.mkdir()
    _write(victim_dir / "keep.txt", "KEEP")
    dir_link_out = tmp_path / "stub_dir_symlink.pyi"
    _symlink_or_skip(dir_link_out, victim_dir, target_is_directory=True)

    res_dir_link = sync_stubs(out=dir_link_out, root_env=str(proj))
    assert res_dir_link.up_to_date
    assert not dir_link_out.is_symlink()
    assert dir_link_out.is_file()
    assert victim_dir.is_dir() and (victim_dir / "keep.txt").read_text(encoding="utf-8") == "KEEP"

    # 4. Symlink loop in --out parent fails cleanly with OSError (never uncaught RuntimeError)
    loop_dir = tmp_path / "loop_out_dir"
    _symlink_or_skip(loop_dir, "loop_out_dir")
    with pytest.raises(OSError):
        sync_stubs(out=loop_dir / "out.pyi", root_env=str(proj))

    # 5. Symlink loop in VIRTUAL_ENV raises VenvMismatchError cleanly
    old_venv = os.environ.get("VIRTUAL_ENV")
    try:
        os.environ["VIRTUAL_ENV"] = str(loop_dir)
        with pytest.raises(VenvMismatchError):
            check_venv_match()
    finally:
        if old_venv is None:
            os.environ.pop("VIRTUAL_ENV", None)
        else:
            os.environ["VIRTUAL_ENV"] = old_venv


# ---------------------------------------------------------------------------
# MEDIUM-2: Fork-safety (os.register_at_fork)
# ---------------------------------------------------------------------------


def test_medium2_posix_fork_safety_clears_cache_and_resets_lock(tmp_path: Path) -> None:
    if not hasattr(os, "fork"):
        pytest.skip("os.fork unavailable on this platform")

    _write_cfg(
        tmp_path / "config.yaml",
        "model:\n  lr: !float 0.05\nsecrets:\n  tok: !env(str) FORK_SECRET\n",
    )

    script = f"""
import os
import signal
import sys
import threading
import yamtype as yp
from yamtype._runtime import _CACHE, _env_lock

os.environ["YAMTYPE_ROOT"] = {str(tmp_path)!r}
os.environ.pop("YAMTYPE_ENV", None)
os.environ["FORK_SECRET"] = "parent_pre_fork_secret"

# Populate cache, save detached section reference, & resolve secret before fork
detached_sec = yp.secrets
assert yp.model.lr == 0.05
assert detached_sec.tok == "parent_pre_fork_secret"
assert len(_CACHE) == 1

# Also spin background threads exercising _env_lock & yp.model across fork()
stop_ev = threading.Event()
ready_ev = threading.Event()

def bg_worker():
    ready_ev.set()
    while not stop_ev.is_set():
        _ = yp.model.lr
        with _env_lock:
            pass

threads = [threading.Thread(target=bg_worker, daemon=True) for _ in range(4)]
for t in threads:
    t.start()
ready_ev.wait(timeout=2)

pid = os.fork()
if pid == 0:
    try:
        signal.alarm(5)
        # Child must have empty cache, unlocked locks, AND detached _EnvCell invalidated!
        assert len(_CACHE) == 0, f"Expected cleared _CACHE in child, got {{len(_CACHE)}}"
        os.environ["FORK_SECRET"] = "child_post_fork_secret"
        assert detached_sec.tok == "child_post_fork_secret", (
            f"Stale pre-fork secret on detached ref: {{detached_sec.tok!r}}"
        )
        assert yp.model.lr == 0.05
        assert yp.secrets.tok == "child_post_fork_secret"
        yp.check(strict_env=True)
        os._exit(0)
    except BaseException as exc:
        sys.stderr.write(f"child error: {{exc!r}}\\n")
        os._exit(1)
else:
    stop_ev.set()
    for t in threads:
        t.join(timeout=2)
    _, status = os.waitpid(pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, f"Child failed: status={{status}}"
    # Parent lock is released and parent continues working cleanly
    assert detached_sec.tok == "parent_pre_fork_secret"
    assert yp.secrets.tok == "parent_pre_fork_secret"
    yp.check(strict_env=True)
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------------------
# MEDIUM-4: Recursion depth DoS protection
# ---------------------------------------------------------------------------


def test_medium4_recursion_depth_dos_returns_structured_diagnostics(tmp_path: Path) -> None:
    # 1. Deeply nested tags -> TagParseError / E003 (never RecursionError)
    deep_list_tag = "!" + ("list(" * 100) + "int" + (")" * 100)
    deep_dict_tag = "!" + ("dict(str;" * 100) + "int" + (")" * 100)
    deep_parens_tag = "!str" + ("(" * 200) + "min=1" + (")" * 200)

    for bad_tag in (deep_list_tag, deep_dict_tag, deep_parens_tag):
        with pytest.raises(TagParseError):
            parse_tag(bad_tag)

    _write_cfg(tmp_path / "config.yaml", f"x: {deep_list_tag} []\n")
    res_tag = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_tag.diagnostics] == ["E003"]

    # 2. Deeply nested YAML mappings -> E006 (never RecursionError)
    deep_map = "".join(f"{'  ' * i}k{i}:\n" for i in range(150)) + f"{'  ' * 150}leaf: !int 1\n"
    _write_cfg(tmp_path / "config.yaml", deep_map)
    res_map = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_map.diagnostics] == ["E006"]

    # 3. Deeply nested YAML flow sequences -> E006 (never RecursionError)
    deep_seq = "x: !list(int) " + ("[" * 150) + ("]" * 150) + "\n"
    _write_cfg(tmp_path / "config.yaml", deep_seq)
    res_seq = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_seq.diagnostics] == ["E006"]

    # 4. Deeply nested overlay -> E006
    _write_cfg(tmp_path / "config.yaml", "a: !int 1\n")
    _write(tmp_path / "config.deep.yaml", deep_map)
    res_ov = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_ov.diagnostics] == ["E006"]


# ---------------------------------------------------------------------------
# MEDIUM-5: Unicode NFKC identifier hygiene
# ---------------------------------------------------------------------------


def test_medium5_unicode_nfkc_identifier_hygiene(tmp_path: Path) -> None:
    # Non-NFKC spoofing keys rejected with E004
    spoof_keys = [
        "\U0001d41c\U0001d421\U0001d41e\U0001d41c\U0001d424",  # mathematical bold 'check'
        "\U0001d424\U0001d41e\U0001d432\U0001d42c",  # mathematical bold 'keys'
        "\U0001d41c\U0001d425\U0001d41a\U0001d42c\U0001d42c",  # mathematical bold 'class'
        "\ufb01",  # fi ligature (collides with 'fi' under NFKC)
        "cafe\u0301",  # NFD combining acute
    ]
    for bad_key in spoof_keys:
        _write_cfg(tmp_path / "config.yaml", f"{bad_key}: !int 1\n")
        res = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res.diagnostics] == ["E004"], f"Expected E004 for {bad_key!r}"

    # Valid NFKC Unicode identifiers continue working cleanly
    _write_cfg(tmp_path / "config.yaml", "café:\n  größe: !float 1.5\n  \U00020000: !int 9\n")
    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    assert len(loaded.root.entries) == 1
    assert loaded.root.entries[0].name == "café"


# ---------------------------------------------------------------------------
# LOW-1, LOW-2, LOW-5, LOW-6
# ---------------------------------------------------------------------------


def test_low1_env_var_name_rejects_ascii_control_chars(tmp_path: Path) -> None:
    for bad_yaml in (
        'v: !env "ANSI\\x1b[31mINJECT"\n',
        'v: !env "CSI\\x9b31mINJECT"\n',
        'v: !env "BELL\\x07VAR"\n',
        'v: !env "DEL\\x7fVAR"\n',
        'v: !env "NULL\\x00VAR"\n',
        'v: !env "RLO\\u202eEVIL"\n',
        'v: !env "ZWSP\\u200bVAR"\n',
    ):
        _write_cfg(tmp_path / "config.yaml", bad_yaml)
        res = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res.diagnostics] == ["E002"], f"Failed on {bad_yaml!r}"


def test_low2_url_rejects_backslashes_and_zero_width_chars_and_path_oracle_unified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad_urls = [
        r'u: !url "https://evil.com\\@trusted.com"',
        r'u: !url "https://example.com\\path"',
        'u: !url "https://example.com/\u200bhidden"',
        'u: !url "https://example.com/\u200chidden"',
        'u: !url "https://example.com/\u200dhidden"',
        'u: !url "https://example.com/\u2060hidden"',
        'u: !url "https://example.com/\ufeffhidden"',
        'u: !url "https://example.com/\u202espoof"',
    ]
    for bad_url in bad_urls:
        _write_cfg(tmp_path / "config.yaml", bad_url + "\n")
        res = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res.diagnostics] == ["E002"], f"Failed on {bad_url!r}"

    # Unified PathSpec redacted error message (ENOENT vs PermissionError vs symlink loop)
    _write_cfg(tmp_path / "config.yaml", "p: !env(path(exists)) SECRET_PATH\n")
    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    from yamtype._loader import EnvBindingIR, LeafIR

    leaf = loaded.root.entries[0]
    assert isinstance(leaf, LeafIR) and isinstance(leaf.value, EnvBindingIR)

    # Nonexistent path message
    monkeypatch.setenv("SECRET_PATH", str(tmp_path / "missing_secret_file"))
    with pytest.raises(YamtypeError) as exc_missing:
        resolve_env_value(leaf.value.var_name, leaf.value.spec, tmp_path, True, ctx=leaf.value.ctx)
    missing_msg = exc_missing.value.diagnostics[0].message

    # Symlink loop message matches identically
    _symlink_or_skip(tmp_path / "loop_p", "loop_p")
    monkeypatch.setenv("SECRET_PATH", "loop_p")
    with pytest.raises(YamtypeError) as exc_loop:
        resolve_env_value(leaf.value.var_name, leaf.value.spec, tmp_path, True, ctx=leaf.value.ctx)
    assert exc_loop.value.diagnostics[0].message == missing_msg

    # PermissionError (EACCES) inside unreadable directory produces identical message (non-root)
    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() != 0:
        locked_dir = Path(tempfile.mkdtemp(dir=tmp_path))
        secret_inside = locked_dir / "hidden.pem"
        _write(secret_inside, "SECRET")
        os.chmod(locked_dir, 0o000)
        try:
            monkeypatch.setenv("SECRET_PATH", str(secret_inside))
            with pytest.raises(YamtypeError) as exc_perm:
                resolve_env_value(
                    leaf.value.var_name,
                    leaf.value.spec,
                    tmp_path,
                    True,
                    ctx=leaf.value.ctx,
                )
            assert exc_perm.value.diagnostics[0].code == "E002"
            assert exc_perm.value.diagnostics[0].message == missing_msg
        finally:
            os.chmod(locked_dir, 0o700)


def test_low5_and_low6_pure_yaml_and_hardened_workflows() -> None:
    assert not (_REPO_ROOT / "agenthelp.md").exists()
    yaml_src = (_SRC_PKG / "_yaml.py").read_text(encoding="utf-8")
    assert 'YAML(typ="base", pure=True)' in yaml_src
    for py_file in _SRC_PKG.glob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        for line in src.splitlines():
            if "YAML(" in line:
                assert 'YAML(typ="base", pure=True)' in line, (
                    f"Unsafe YAML() usage in {py_file.name}: {line}"
                )

    from ruamel.yaml import YAML

    yaml = YAML(typ="safe", pure=True)
    ci_data = yaml.load((_REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text("utf-8"))
    pub_data = yaml.load((_REPO_ROOT / ".github" / "workflows" / "publish.yml").read_text("utf-8"))

    assert ci_data["permissions"] == {"contents": "read"}
    assert pub_data["permissions"] == {"contents": "read"}

    lint_steps = "\n".join(str(s.get("run", "")) for s in ci_data["jobs"]["lint"]["steps"])
    assert "uv sync --frozen" in lint_steps
    assert "|| uv sync" not in lint_steps

    test_steps = "\n".join(str(s.get("run", "")) for s in ci_data["jobs"]["test"]["steps"])
    assert "uv sync --frozen" in test_steps

    build_steps = "\n".join(str(s.get("run", "")) for s in pub_data["jobs"]["build"]["steps"])
    assert "uv sync --frozen" in build_steps
    assert "pytest" in build_steps
    assert "__init__.pyi" in build_steps
    assert ".env" in build_steps

    import tomllib

    pyproject = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text("utf-8"))
    urls = pyproject["project"]["urls"]
    assert urls["Homepage"] == "https://github.com/mrdanieltimms/yamtype"
    assert urls["Repository"] == "https://github.com/mrdanieltimms/yamtype"
    assert urls["Issues"] == "https://github.com/mrdanieltimms/yamtype/issues"


@pytest.mark.parametrize(
    "line",
    [
        "API_KEY=   # paste your key here",
        "API_KEY=\t# paste your key here",
        "API_KEY = #ENV_LINE_CANARY",
        "API_KEY: ENV_LINE_CANARY",
        "API_KEY ENV_LINE_CANARY",
        "=ENV_LINE_CANARY",
        "   =ENV_LINE_CANARY",
        "export =ENV_LINE_CANARY",
        "export ENV_LINE_CANARY",
        "export",
        "set API_KEY=ENV_LINE_CANARY",
        "API KEY=ENV_LINE_CANARY",
        "API\tKEY=ENV_LINE_CANARY",
        "See https://example.com?a=ENV_LINE_CANARY",
        "export API KEY=ENV_LINE_CANARY",
        "export #ENV_LINE_CANARY=1",
        "API\x00KEY=ENV_LINE_CANARY",
        "API\x1b[31mKEY=ENV_LINE_CANARY",
        "API\x7fKEY=ENV_LINE_CANARY",
        "API\u200bKEY=ENV_LINE_CANARY",
        "API\u202eKEY=ENV_LINE_CANARY",
        "API\u00a0KEY=ENV_LINE_CANARY",
        "\u00a0API_KEY=ENV_LINE_CANARY",
        "\ufeffAPI_KEY=ENV_LINE_CANARY",
    ],
)
def test_ambiguous_or_malformed_dotenv_line_fails_with_line_number_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    monkeypatch.delenv("API_KEY", raising=False)
    monkeypatch.setenv("YAMTYPE_DOTENV", "1")
    _write_cfg(tmp_path / "config.yaml", "k: !env(str;default=dev-key) API_KEY\n")
    _write(tmp_path / ".env", f"# header\n{line}\n")
    res = check_project(root_env=str(tmp_path), env_name=None, strict_env=True)
    assert [d.code for d in res.diagnostics] == ["E006"]
    assert "line 2" in res.diagnostics[0].message
    assert "CANARY" not in str(res.diagnostics[0])
    assert "paste your key" not in str(res.diagnostics[0])
    assert "https://example.com" not in str(res.diagnostics[0])


def test_dotenv_multiline_line_number_tracking_and_valid_hash_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("API_KEY", raising=False)
    monkeypatch.setenv("YAMTYPE_DOTENV", "1")
    _write_cfg(tmp_path / "config.yaml", "k: !env(str) API_KEY\n")

    # Multiline quoted secret on lines 1-3 followed by malformed line 4 reports exact line 4
    _write(
        tmp_path / ".env",
        'PEM="PEM_SECRET_CANARY_L1\nPEM_SECRET_CANARY_L2\nPEM_SECRET_CANARY_L3"\n'
        "set API_KEY=LINE4_CANARY\n",
    )
    res = check_project(root_env=str(tmp_path), env_name=None, strict_env=True)
    assert [d.code for d in res.diagnostics] == ["E006"]
    assert "line 4" in res.diagnostics[0].message
    assert "CANARY" not in str(res.diagnostics[0])

    # Unquoted # immediately after =, quoted #, and Unicode variable names remain valid
    _write(
        tmp_path / ".env",
        "COLOR=#ff00aa\n"
        "COLOR_WITH_NOTE=#ff00aa  # pink\n"
        "QUOTED_HASH = '#s3cr3t!'\n"
        'DQUOTED_HASH = "#s3cr3t!"\n'
        "URL=https://example.com/a#frag\n"
        "CAFÉ_KEY=ok\n",
    )
    parsed = dict(load_dotenv_map(tmp_path, True))
    assert parsed == {
        "COLOR": "#ff00aa",
        "COLOR_WITH_NOTE": "#ff00aa",
        "QUOTED_HASH": "#s3cr3t!",
        "DQUOTED_HASH": "#s3cr3t!",
        "URL": "https://example.com/a#frag",
        "CAFÉ_KEY": "ok",
    }


def test_overlay_literal_over_env_key_is_redacted_in_repr_pickle_and_all_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import copy
    import pickle

    import yamtype as yp
    from yamtype._cli import main as cli_main

    canary = "OVERLAY_SECRET_CANARY_9876"
    _write_cfg(
        tmp_path / "config.yaml",
        "top_key: !env(str) TOP_OV_KEY\n"
        "s:\n"
        "  key: !env(str) OV_KEY\n"
        "  short: !env(str(max=3)) OV_SHORT\n"
        "  port: !env(int(1;65535)) OV_PORT\n"
        "  rate: !env(float(0.0;1.0)) OV_RATE\n"
        "  flag: !env(bool) OV_FLAG\n"
        "  mode: !env(enum(a;b)) OV_MODE\n"
        "  day: !env(date) OV_DAY\n"
        "  ts: !env(datetime) OV_TS\n"
        "  cert: !env(path(exists)) OV_CERT\n"
        "  url: !env(url) OV_URL\n",
    )
    _write(
        tmp_path / "config.prod.yaml",
        f"top_key: {canary}\ns:\n  key: {canary}\n",
    )
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.setenv("YAMTYPE_ENV", "prod")
    yp.reload()

    assert yp.top_key == canary  # type: ignore[attr-defined]
    assert yp.s.key == canary  # type: ignore[attr-defined]
    s_repr = repr(yp.s)  # type: ignore[attr-defined]
    assert canary not in s_repr
    assert "key=<$OV_KEY>" in s_repr
    assert "port=<$OV_PORT>" in s_repr
    assert canary not in str(yp.to_dict())
    assert yp.to_dict()["top_key"] == "<$TOP_OV_KEY>"
    assert yp.to_dict(yp.s)["key"] == "<$OV_KEY>"  # type: ignore[attr-defined]

    # Pickled/unpickled and deepcopied section preserves redaction in repr() and to_dict()
    for cloned in (pickle.loads(pickle.dumps(yp.s)), copy.deepcopy(yp.s)):  # type: ignore[attr-defined]
        assert canary not in repr(cloned)
        assert "key=<$OV_KEY>" in repr(cloned)
        assert yp.to_dict(cloned)["key"] == "<$OV_KEY>"

    # Non-scalar or explicitly tagged overlay overrides over !env never leak canary
    for non_scalar_yaml, expected_code in (
        (f"s:\n  key:\n    - {canary}\n", "E002"),
        (f"s:\n  key:\n    nested: {canary}\n", "E002"),
        (f"s:\n  key: !str {canary}\n", "E008"),
    ):
        _write(tmp_path / "config.bad.yaml", non_scalar_yaml)
        with pytest.raises(YamtypeError) as exc_ns:
            load_config_ir(root_env=str(tmp_path), env_name="bad")
        assert [d.code for d in exc_ns.value.diagnostics] == [expected_code]
        assert canary not in str(exc_ns.value)
        assert canary not in str(exc_ns.value.diagnostics)

    # Every scalar failure mode in an overlay over !env redacts the literal in errors & CLI
    bad_overrides = [
        ('s:\n  key: ""\n', "<$OV_KEY>"),
        (f"s:\n  short: {canary}\n", "<$OV_SHORT>"),
        (f"s:\n  port: {canary}\n", "<$OV_PORT>"),
        ('s:\n  port: "1234"\n', "<$OV_PORT>"),
        ("s:\n  port: 99999\n", "<$OV_PORT>"),
        (f"s:\n  rate: {canary}\n", "<$OV_RATE>"),
        (f"s:\n  flag: {canary}\n", "<$OV_FLAG>"),
        (f"s:\n  mode: {canary}\n", "<$OV_MODE>"),
        (f"s:\n  day: {canary}\n", "<$OV_DAY>"),
        (f"s:\n  ts: {canary}\n", "<$OV_TS>"),
        (f"s:\n  cert: /missing/{canary}.pem\n", "<$OV_CERT>"),
        (f"s:\n  url: https://user:{canary}@bad host/\n", "<$OV_URL>"),
    ]
    for ov_yaml, expected_token in bad_overrides:
        _write(tmp_path / "config.bad.yaml", ov_yaml)
        with pytest.raises(YamtypeError) as exc:
            load_config_ir(root_env=str(tmp_path), env_name="bad")
        assert canary not in str(exc.value)
        assert canary not in str(exc.value.diagnostics)
        assert expected_token in exc.value.diagnostics[0].message
        assert exc.value.diagnostics[0].value == expected_token

        # Also verify non-active overlay checked by check_project(check_all_overlays=True)
        res_all = check_project(root_env=str(tmp_path), env_name=None, check_all_overlays=True)
        assert [d.code for d in res_all.diagnostics] == ["E002"]
        assert canary not in str(res_all.diagnostics)
        assert expected_token in res_all.diagnostics[0].message

    # Verify CLI check --json never leaks bad overlay literal either
    _write(tmp_path / "config.bad.yaml", f"s:\n  port: {canary}\n")
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    import io

    buf = io.StringIO()
    old_stdout = sys.stdout
    try:
        sys.stdout = buf
        rc = cli_main(["check", "--json"])
    finally:
        sys.stdout = old_stdout
    assert rc == 1
    out_json = buf.getvalue()
    assert canary not in out_json
    assert "<$OV_PORT>" in out_json


def test_interrupt_mid_dotenv_read_parse_and_validate_scrubs_all_frame_locals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KeyboardInterrupt mid-.env read/parse/validate must leave zero secrets in frame locals."""
    import linecache
    import re
    from types import FrameType

    from yamtype._env import _RedactedEnvMap
    from yamtype._grammar import EnvSpec, IntSpec, PathSpec, StrSpec, UrlSpec
    from yamtype._runtime import _EnvCell

    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)
    monkeypatch.delenv("PLAIN", raising=False)
    monkeypatch.delenv("NUM_SECRET", raising=False)
    monkeypatch.delenv("PATH_SECRET", raising=False)

    canary = "INTERRUPT_MID_READ_CANARY_887766"
    num_canary = "88776655"
    dotenv_path = tmp_path / ".env"
    dotenv_path.write_text(
        f'export MULTI="{canary}_L1\n{canary}_L2"\n'
        f"PLAIN={canary}_PLAIN # note\n"
        f"NUM_SECRET={num_canary}\n"
        f"PATH_SECRET=/tmp/{canary}\n",
        encoding="utf-8",
    )
    src_root = str(_SRC_PKG.resolve())

    def _contains_secret(obj: object, needle: str = canary) -> bool:
        if needle in repr(obj):
            return True
        if isinstance(obj, re.Match) and needle in str(obj.string):
            return True
        if isinstance(obj, dict):
            return any(
                _contains_secret(k, needle) or _contains_secret(v, needle) for k, v in obj.items()
            )
        if (
            isinstance(obj, list)
            and all(isinstance(x, str) for x in obj)
            and needle in "".join(obj)
        ):
            return True
        if isinstance(obj, (list, tuple, set)):
            return any(_contains_secret(item, needle) for item in obj)
        return False

    def _assert_yamtype_frames_clean(
        exc: BaseException, expected_func: str, needle: str = canary
    ) -> None:
        tb = exc.__traceback__
        seen_yamtype_funcs: set[str] = set()
        while tb is not None:
            filename = str(Path(tb.tb_frame.f_code.co_filename).resolve())
            if filename.startswith(src_root):
                fname = tb.tb_frame.f_code.co_name
                seen_yamtype_funcs.add(fname)
                for local_name, local_val in tb.tb_frame.f_locals.items():
                    # Must never raise AttributeError on uninitialized repr() either
                    assert not _contains_secret(local_val, needle), (
                        f"Secret leaked in {fname}() local {local_name!r}: {local_val!r}"
                    )
            tb = tb.tb_next
        assert expected_func in seen_yamtype_funcs, (
            f"Expected {expected_func!r} in unwound yamtype frames: {seen_yamtype_funcs}"
        )

    def _run_with_interrupt(
        target_func: str,
        trigger_var: str | None,
        call: object,
        *,
        needle: str = canary,
    ) -> None:
        assert callable(call)
        fired = False

        def tracer(frame: FrameType, event: str, arg: object) -> object:
            nonlocal fired
            del arg
            if (
                not fired
                and event == "line"
                and frame.f_code.co_name == target_func
                and str(Path(frame.f_code.co_filename).resolve()).startswith(src_root)
                and linecache.getline(frame.f_code.co_filename, frame.f_lineno).strip() != "try:"
                and (
                    trigger_var is None
                    or (
                        trigger_var in frame.f_locals
                        and _contains_secret(frame.f_locals[trigger_var], needle)
                    )
                )
            ):
                fired = True
                raise KeyboardInterrupt("simulated mid-operation interrupt")
            return tracer

        sys.settrace(tracer)
        try:
            with pytest.raises(KeyboardInterrupt) as exc_info:
                call()
        finally:
            sys.settrace(None)
        assert fired, f"Tracer never observed {trigger_var!r} in {target_func}()"
        _assert_yamtype_frames_clean(exc_info.value, target_func, needle)

    env_str_spec = EnvSpec(inner=StrSpec(min_len=1))

    # Full resolve_env_value -> lookup_dotenv_raw_with_sig -> _read_and_parse_dotenv -> ...
    for func_name, var_name in (
        ("safe_read_file_bytes", "raw"),
        ("_read_and_parse_dotenv", "raw_bytes"),
        ("_read_and_parse_dotenv", "text"),
        ("_parse_dotenv_internal", "text"),
        ("_parse_dotenv_internal", "cleaned"),
        ("_parse_dotenv_internal", "export_match"),
        ("_parse_dotenv_internal", "buf"),
        ("_parse_dotenv_internal", "result"),
        ("_parse_dotenv_internal", "val"),
        ("_parse_dotenv_internal", "comment_match"),
        ("__contains__", None),
        ("__getitem__", None),
        ("validate_scalar_text", "raw"),
        ("_try_resolve_env_scalar", "raw_val"),
        ("resolve_env_with_fingerprint", "res"),
        ("resolve_env_value", "val"),
    ):
        _run_with_interrupt(
            func_name,
            var_name,
            lambda: resolve_env_value("PLAIN", env_str_spec, tmp_path, True),
        )

    # _RedactedEnvMap.__init__ interrupted before _data is set: repr() must not crash or leak
    raw_secret_dict = {"API_KEY": canary}
    _run_with_interrupt(
        "__init__",
        "data",
        lambda: _RedactedEnvMap(raw_secret_dict),
    )
    # Missing key lookup on _RedactedEnvMap must not expose raw dict in __getitem__ frame locals
    redacted_map = _RedactedEnvMap({"API_KEY": canary})
    with pytest.raises(KeyError) as key_exc:
        _ = redacted_map["MISSING_KEY"]
    _assert_yamtype_frames_clean(key_exc.value, "__getitem__")

    # Direct load_dotenv_map path
    _run_with_interrupt(
        "_parse_dotenv_internal",
        "result",
        lambda: load_dotenv_map(tmp_path, True),
    )

    # IntSpec numeric bounds check and PathSpec validation scrub numeric/path secrets
    _run_with_interrupt(
        "_check_numeric_bounds",
        "val",
        lambda: resolve_env_value(
            "NUM_SECRET",
            EnvSpec(inner=IntSpec(ge=1, le=999_999_999)),
            tmp_path,
            True,
        ),
        needle=num_canary,
    )
    _run_with_interrupt(
        "validate_scalar_text",
        "p",
        lambda: resolve_env_value("PATH_SECRET", EnvSpec(inner=PathSpec()), tmp_path, True),
    )

    # os.environ UrlSpec validation interrupted in has_control_or_format_char and urlsplit
    monkeypatch.setenv("URL_SECRET_VAR", f"https://user:{canary}@example.com/path")
    _run_with_interrupt(
        "has_control_or_format_char",
        "text",
        lambda: resolve_env_value("URL_SECRET_VAR", EnvSpec(inner=UrlSpec()), tmp_path, False),
    )
    _run_with_interrupt(
        "validate_scalar_text",
        "parsed",
        lambda: resolve_env_value("URL_SECRET_VAR", EnvSpec(inner=UrlSpec()), tmp_path, False),
    )

    # _EnvCell.resolve() uncached and cached hit scrub `val` and `hit`
    cell = _EnvCell("PLAIN", env_str_spec, str(tmp_path), True)
    _run_with_interrupt("resolve", "val", cell.resolve)
    assert cell.resolve() == f"{canary}_PLAIN"
    _run_with_interrupt("resolve", "hit", cell.resolve)

    # Overlay literal over !env interrupted inside validate_yaml_node scrubs raw_val/plain_val
    _write_cfg(tmp_path / "config.yaml", "s:\n  key: !env(str) OV_KEY\n")
    _write(tmp_path / "config.prod.yaml", f"s:\n  key: {canary}\n")
    fired_ov = False

    def _ov_tracer(frame: FrameType, event: str, arg: object) -> object:
        nonlocal fired_ov
        del arg
        if (
            not fired_ov
            and event == "line"
            and frame.f_code.co_name == "validate_yaml_node"
            and str(Path(frame.f_code.co_filename).resolve()).startswith(src_root)
            and frame.f_locals.get("raw_val") == canary
        ):
            fired_ov = True
            raise KeyboardInterrupt("simulated mid-overlay interrupt")
        return _ov_tracer

    sys.settrace(_ov_tracer)
    try:
        with pytest.raises(KeyboardInterrupt) as ov_exc:
            load_config_ir(root_env=str(tmp_path), env_name="prod")
    finally:
        sys.settrace(None)
    assert fired_ov
    tb = ov_exc.value.__traceback__
    checked_vyn = False
    while tb is not None:
        if tb.tb_frame.f_code.co_name == "validate_yaml_node":
            checked_vyn = True
            assert tb.tb_frame.f_locals.get("raw_val") in (None, "")
            assert tb.tb_frame.f_locals.get("plain_val") in (None, "")
        tb = tb.tb_next
    assert checked_vyn
