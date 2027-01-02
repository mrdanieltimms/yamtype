from __future__ import annotations

import datetime as dt
import json
import os
import traceback
from pathlib import Path

import pytest

from yamtype._env import ProjectSettings, load_dotenv_map, load_project_settings
from yamtype._grammar import YamtypeError
from yamtype._loader import check_project, load_config_ir
from yamtype._validator import resolve_env_value


def _write_cfg(root: Path, text: str) -> Path:
    cfg = root / "config.yaml"
    body = text if text.lstrip().startswith("!yamtype") else f"!yamtype\n{text}"
    cfg.write_text(body, encoding="utf-8")
    return cfg


def test_str_preserves_raw_scalars_and_bounds(tmp_path: Path) -> None:
    _write_cfg(
        tmp_path,
        """
code: !str 007
country: !str NO
flag_text: !str true
empty_quoted: !str ""
bounded: !str(min=2;max=5) hello
""",
    )
    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    vals = {e.name: e.value for e in loaded.root.entries}
    assert vals == {
        "code": "007",
        "country": "NO",
        "flag_text": "true",
        "empty_quoted": "",
        "bounded": "hello",
    }

    _write_cfg(tmp_path, 'too_short: !str(min=2) "a"\ntoo_long: !str(max=3) "abcd"\n')
    res = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res.diagnostics] == ["E002", "E002"]

    # Char length (not UTF-8 byte length): 2 CJK/emoji chars fit min=2;max=2
    _write_cfg(tmp_path, 'emoji: !str(min=2;max=2) "🚀✨"\ncjk: !str(min=2;max=2) "日本"\n')
    loaded_uni = load_config_ir(root_env=str(tmp_path), env_name=None)
    assert {e.name: e.value for e in loaded_uni.root.entries} == {
        "emoji": "🚀✨",
        "cjk": "日本",
    }


def test_strict_nulls_and_blank_scalar_rejection(tmp_path: Path) -> None:
    _write_cfg(
        tmp_path,
        """
a: !str? null
b: !str? ~
c: !str? "null"
d: !str? "~"
e: !str "null"
f: !str "~"
g: !int? null
h: !list(int)? ~
i: !dict(str;int)? null
""",
    )
    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    vals = {e.name: e.value for e in loaded.root.entries}
    assert vals["a"] is None
    assert vals["b"] is None
    assert vals["c"] == "null"
    assert vals["d"] == "~"
    assert vals["e"] == "null"
    assert vals["f"] == "~"
    assert vals["g"] is None
    assert vals["h"] is None
    assert vals["i"] is None

    # Empty/blank scalar values rejected even with ?
    _write_cfg(tmp_path, "blank_nullable: !str?\nblank_non_null: !str\nnull_non_null: !str null\n")
    res = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res.diagnostics] == ["E002", "E002", "E002"]

    # Quoted "null" is NOT null for !int?
    _write_cfg(tmp_path, 'bad_int_null: !int? "null"\n')
    res2 = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res2.diagnostics] == ["E002"]


def test_int_float_bool_strict_coercion(tmp_path: Path) -> None:
    _write_cfg(
        tmp_path,
        """
i1: !int 42
i2: !int(-10;10) -10
i3: !int(gt=0;lt=5) 4
f1: !float 3
f2: !float(0.0;1.0) 0.5
f3: !float(gt=0;lt=1) 1e-4
b1: !bool true
b2: !bool false
""",
    )
    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    vals = {e.name: e.value for e in loaded.root.entries}
    assert vals["i1"] == 42 and type(vals["i1"]) is int
    assert vals["i2"] == -10
    assert vals["i3"] == 4
    assert vals["f1"] == 3.0 and type(vals["f1"]) is float
    assert vals["f2"] == 0.5
    assert vals["f3"] == 1e-4
    assert vals["b1"] is True
    assert vals["b2"] is False

    bad_cases = [
        "x: !int true",
        "x: !int false",
        "x: !int 3.0",
        "x: !int 1e3",
        "x: !int 0x10",
        "x: !int 1_000",
        'x: !int "42"',
        "x: !int(1;10) 0",
        "x: !int(1;10) 11",
        "x: !int(gt=5) 5",
        "x: !int(lt=5) 5",
        "x: !float true",
        "x: !float NaN",
        "x: !float .nan",
        "x: !float inf",
        "x: !float .inf",
        "x: !float -Inf",
        "x: !float -.inf",
        "x: !float 1e500",
        'x: !float "1.5"',
        "x: !float(0.0;1.0) -0.1",
        "x: !float(0.0;1.0) 1.1",
        "x: !float(gt=0.0) 0.0",
        "x: !float(lt=1.0) 1.0",
        "x: !bool True",
        "x: !bool FALSE",
        "x: !bool yes",
        "x: !bool 1",
        'x: !bool "true"',
    ]
    for case in bad_cases:
        _write_cfg(tmp_path, case + "\n")
        res = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res.diagnostics] == ["E002"], f"Failed on {case!r}"


def test_date_datetime_enum_path_url(tmp_path: Path) -> None:
    existing_file = tmp_path / "data.csv"
    existing_file.write_text("a,b\n1,2\n", encoding="utf-8")
    abs_target = tmp_path.resolve().parent / "yamtype_abs_example"
    assert abs_target.is_absolute()

    _write_cfg(
        tmp_path,
        f"""
d: !date 2026-12-30
dt_utc: !datetime 2026-12-30T14:30:00Z
dt_space: !datetime "2026-12-30 14:30:00"
dt_offset: !datetime 2026-12-30T14:30:00.25+02:00
model: !enum(gemini-2.5-pro;gpt-4.1_mini) gemini-2.5-pro
rel_path: !path data.csv
exist_path: !path(exists) data.csv
abs_path: !path {json.dumps(str(abs_target))}
null_path: !path(exists)? null
endpoint: !url https://api.example.com:8443/v1?x=1
ipv6_url: !url http://[::1]:8000/health
""",
    )
    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    vals = {e.name: e.value for e in loaded.root.entries}
    assert vals["d"] == dt.date(2026, 12, 30)
    assert vals["dt_utc"] == dt.datetime(2026, 12, 30, 14, 30, 0, tzinfo=dt.UTC)
    assert vals["dt_space"] == dt.datetime(2026, 12, 30, 14, 30, 0)
    assert vals["dt_offset"] == dt.datetime(
        2026, 12, 30, 14, 30, 0, 250000, tzinfo=dt.timezone(dt.timedelta(hours=2))
    )
    assert vals["model"] == "gemini-2.5-pro"
    assert vals["rel_path"] == existing_file.resolve()
    assert vals["exist_path"] == existing_file.resolve()
    assert vals["abs_path"] == abs_target
    assert vals["null_path"] is None
    assert vals["endpoint"] == "https://api.example.com:8443/v1?x=1"
    assert vals["ipv6_url"] == "http://[::1]:8000/health"

    bad_cases = [
        "x: !date 20260105",
        "x: !date 2026-W02-1",
        "x: !date 2026-02-30",
        "x: !date 2025-02-29",
        "x: !date \u0662\u0660\u0662\u0666-\u0660\u0661-\u0660\u0661",
        "x: !date 2026-1-5",
        "x: !datetime 2026-12-30",
        "x: !datetime 20260105T120000",
        "x: !datetime 2026-W02-1T12:00:00",
        "x: !datetime 2026-02-30T12:00:00Z",
        "x: !datetime 2026-12-30T24:00:00Z",
        "x: !enum(a;b) c",
        "x: !path(exists) missing.txt",
        'x: !path ""',
        'x: !path "bad\\x00path"',
        "x: !url ftp://example.com",
        "x: !url https://",
        "x: !url http:///only-path",
        "x: !url https://:8080",
        'x: !url "https://example.com/has space"',
        'x: !url "https://[::1"',
        "x: !url https://example.com:notaport/foo",
        "x: !url https://example.com:99999/foo",
        'x: !url "https://example.com/a\\x00b"',
        "x: !int [1, 2]",
        "x: !str {a: 1}",
        "x: !list(int) 42",
        "x: !list(int;max=2) [1, 2, 3]",
        "x: !dict(str;int) [1, 2]",
        "x: !dict(str;int;min=2) {a: 1}",
    ]
    for case in bad_cases:
        _write_cfg(tmp_path, case + "\n")
        res = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res.diagnostics] == ["E002"], f"Failed on {case!r}"


def test_list_and_dict_validation_and_bounds(tmp_path: Path) -> None:
    _write_cfg(
        tmp_path,
        """
weights: !list(float(0.0;1.0);min=1;max=3)
  - 0.2
  - 0.8
nested: !list(list(int))
  - [1, 2]
  - [3]
records: !list(dict(str;int))
  - a: 1
matrix: !dict(str;dict(str;int))
  row1:
    x: 2
headers: !dict(str;str;min=1;max=2)
  Content-Type: application/json
  X-Custom-Header: ok
scores: !dict(enum(us-east-1;eu-west-1);int(ge=0))
  us-east-1: 10
""",
    )
    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    vals = {e.name: e.value for e in loaded.root.entries}
    assert vals["weights"] == [0.2, 0.8]
    assert type(vals["weights"]) is list
    assert vals["nested"] == [[1, 2], [3]]
    assert type(vals["nested"]) is list
    assert all(type(item) is list for item in vals["nested"])
    assert vals["records"] == [{"a": 1}]
    assert type(vals["records"]) is list
    assert type(vals["records"][0]) is dict
    assert vals["matrix"] == {"row1": {"x": 2}}
    assert type(vals["matrix"]) is dict
    assert type(vals["matrix"]["row1"]) is dict
    assert vals["headers"] == {"Content-Type": "application/json", "X-Custom-Header": "ok"}
    assert type(vals["headers"]) is dict
    assert vals["scores"] == {"us-east-1": 10}
    assert type(vals["scores"]) is dict

    # Bounds failures
    _write_cfg(tmp_path, "xs: !list(int;min=2) [1]\nd: !dict(str;int;max=1)\n  a: 1\n  b: 2\n")
    res = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res.diagnostics] == ["E002", "E002"]

    # Explicit tag inside typed container -> E003
    _write_cfg(tmp_path, "xs: !list(int)\n  - !int 1\n")
    res_tag = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_tag.diagnostics] == ["E003"]

    # Duplicate key inside !dict -> E009 (both raw and coerced duplicates)
    _write_cfg(tmp_path, "d: !dict(str;int)\n  a: 1\n  a: 2\n")
    res_dup = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_dup.diagnostics] == ["E009"]

    _write_cfg(tmp_path, "d: !dict(int;str)\n  1: one\n  +1: also_one\n")
    res_coerced_dup = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_coerced_dup.diagnostics] == ["E009"]

    # Alias keys, blank keys, and tagged keys in !dict must not emit spurious E009/E002
    _write_cfg(
        tmp_path,
        "k: &k !str foo\nd: !dict(str;int;min=1)\n  ? *k\n  : 1\n  ? *k\n  : 2\n",
    )
    res_alias_keys = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_alias_keys.diagnostics] == ["E011", "E011", "E011"]

    _write_cfg(tmp_path, 'd: !dict(str;int)\n  : 1\n  "": 2\n')
    res_blank_key = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_blank_key.diagnostics] == ["E002"]

    _write_cfg(tmp_path, "d: !dict(str;int)\n  !str a: 1\n  a: 2\n")
    res_tagged_key = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_tagged_key.diagnostics] == ["E003"]

    # Merge key << inside !dict -> E011, while quoted "<<" is literal string key
    _write_cfg(tmp_path, "d: !dict(str;int)\n  <<: {a: 1}\n")
    res_dict_merge = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_dict_merge.diagnostics] == ["E011"]

    _write_cfg(tmp_path, 'd: !dict(str;str)\n  "<<": literal\n')
    loaded_qmerge = load_config_ir(root_env=str(tmp_path), env_name=None)
    assert loaded_qmerge.root.entries[0].value == {"<<": "literal"}


def test_dotenv_parser_and_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)
    (tmp_path / ".env").write_text(
        """
# comment line
PLAIN=hello world  # trailing comment
export EXPORTED=42
DOUBLE="line1\\nline2\\t\\"q\\"\\\\end" # comment after quote
SINGLE='literal\\n#notcomment' # comment after single quote
COLOR=#ff00aa
URL=https://example.com/a#frag
EMPTY=
SPACED_EMPTY=""   # comment after quoted empty
SPACED_HASH = '#s3cr3t!'
export\tTAB_EXPORTED=7
export=literal_export_var
DUPLICATE=first
DUPLICATE=second
""",
        encoding="utf-8",
    )
    parsed = dict(load_dotenv_map(tmp_path, True))
    assert parsed == {
        "PLAIN": "hello world",
        "EXPORTED": "42",
        "DOUBLE": 'line1\nline2\t"q"\\end',
        "SINGLE": r"literal\n#notcomment",
        "COLOR": "#ff00aa",
        "URL": "https://example.com/a#frag",
        "EMPTY": "",
        "SPACED_EMPTY": "",
        "SPACED_HASH": "#s3cr3t!",
        "TAB_EXPORTED": "7",
        "export": "literal_export_var",
        "DUPLICATE": "second",
    }
    # Unclosed quotes are rejected with redacted E006
    (tmp_path / ".env").write_text('UNCLOSED="hello world\n', encoding="utf-8")
    with pytest.raises(YamtypeError) as unclosed_exc:
        load_dotenv_map(tmp_path, True)
    assert unclosed_exc.value.diagnostics[0].code == "E006"
    assert unclosed_exc.value.__context__ is None
    assert "hello world" not in str(unclosed_exc.value)
    (tmp_path / ".env").unlink()
    # Never mutates os.environ
    assert "PLAIN" not in os.environ
    assert "EXPORTED" not in os.environ

    # Default setting when neither .yamtype nor pyproject.toml exists is False (opt-in)
    assert load_project_settings(tmp_path).dotenv is False

    # pyproject.toml without [tool], without [tool.yamtype], and without dotenv default to False
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    assert load_project_settings(tmp_path).dotenv is False
    (tmp_path / "pyproject.toml").write_text("[tool.other]\nx = 1\n", encoding="utf-8")
    assert load_project_settings(tmp_path).dotenv is False
    (tmp_path / "pyproject.toml").write_text("[tool.yamtype]\n", encoding="utf-8")
    assert load_project_settings(tmp_path).dotenv is False

    # pyproject.toml [tool.yamtype] custom relative & absolute paths, plus invalid type -> E006
    (tmp_path / "pyproject.toml").write_text(
        '[tool.yamtype]\ndotenv = ".env.custom"\n', encoding="utf-8"
    )
    assert load_project_settings(tmp_path).dotenv == ".env.custom"

    from yamtype._env import resolve_dotenv_path

    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)
    assert resolve_dotenv_path(tmp_path, False) is None
    assert resolve_dotenv_path(tmp_path, ".env.custom") == tmp_path / ".env.custom"
    abs_env = (tmp_path / "abs.env").resolve()
    assert resolve_dotenv_path(tmp_path, str(abs_env)) == abs_env

    (tmp_path / ".yamtype").write_text("dotenv = 123\n", encoding="utf-8")
    with pytest.raises(YamtypeError) as bad_setting_exc:
        load_project_settings(tmp_path)
    assert bad_setting_exc.value.diagnostics[0].code == "E006"

    (tmp_path / ".yamtype").write_text('dotenv = "   "\n', encoding="utf-8")
    with pytest.raises(YamtypeError) as blank_setting_exc:
        load_project_settings(tmp_path)
    assert blank_setting_exc.value.diagnostics[0].code == "E006"

    # .yamtype takes precedence over pyproject.toml
    (tmp_path / ".yamtype").write_text("dotenv = false\n", encoding="utf-8")
    assert load_project_settings(tmp_path).dotenv is False

    # YAMTYPE_DOTENV=0 disables .env lookup
    (tmp_path / ".yamtype").write_text("dotenv = true\n", encoding="utf-8")
    (tmp_path / ".env").write_text("MY_TOKEN=from_dotenv\n", encoding="utf-8")
    _write_cfg(tmp_path, "tok: !env(str;default=fallback%20val) MY_TOKEN\n")
    monkeypatch.delenv("MY_TOKEN", raising=False)
    monkeypatch.setenv("YAMTYPE_DOTENV", "0")
    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    leaf = loaded.root.entries[0]
    from yamtype._loader import EnvBindingIR, LeafIR

    assert isinstance(leaf, LeafIR) and isinstance(leaf.value, EnvBindingIR)
    assert (
        resolve_env_value(leaf.value.var_name, leaf.value.spec, tmp_path, loaded.dotenv_setting)
        == "fallback val"
    )

    # UTF-8 BOM in .env and .yamtype handled cleanly
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)
    (tmp_path / ".env").write_bytes(b"\xef\xbb\xbfBOM_KEY=from_bom\n")
    assert dict(load_dotenv_map(tmp_path, True)) == {"BOM_KEY": "from_bom"}
    (tmp_path / ".yamtype").write_bytes(b"\xef\xbb\xbfdotenv = false\n")
    assert load_project_settings(tmp_path).dotenv is False

    # Invalid UTF-8 in .yamtype and .env produce structured E006 without crashing
    (tmp_path / ".yamtype").write_bytes(b"dotenv = \xff\xfe\n")
    with pytest.raises(YamtypeError) as toml_exc:
        load_project_settings(tmp_path)
    assert toml_exc.value.diagnostics[0].code == "E006"

    (tmp_path / ".yamtype").unlink()
    (tmp_path / "pyproject.toml").unlink()
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)
    monkeypatch.delenv("MY_TOKEN", raising=False)
    (tmp_path / ".env").write_bytes(b"MY_TOKEN=\xff\xfe\n")
    _write_cfg(tmp_path, "tok: !env(str) MY_TOKEN\n")
    # By default (dotenv = false), stray .env is ignored -> missing env var E005
    res_ignored_env = check_project(root_env=str(tmp_path), env_name=None, strict_env=True)
    assert [d.code for d in res_ignored_env.diagnostics] == ["E005"]
    # When opted in via dotenv = true, invalid UTF-8 .env emits structured E006
    (tmp_path / ".yamtype").write_text("dotenv = true\n", encoding="utf-8")
    res_bad_env = check_project(root_env=str(tmp_path), env_name=None, strict_env=True)
    assert [d.code for d in res_bad_env.diagnostics] == ["E006"]


def test_env_redaction_and_from_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "TOP_SECRET_DO_NOT_LEAK_987654"
    monkeypatch.setenv("WORKERS_SECRET", secret)
    _write_cfg(tmp_path, "workers: !env(int(1;64)) WORKERS_SECRET\n")

    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    leaf = loaded.root.entries[0]
    from yamtype._loader import EnvBindingIR, LeafIR

    assert isinstance(leaf, LeafIR) and isinstance(leaf.value, EnvBindingIR)

    with pytest.raises(YamtypeError) as exc_info:
        resolve_env_value(
            leaf.value.var_name,
            leaf.value.spec,
            tmp_path,
            True,
            ctx=leaf.value.ctx,
        )

    err = exc_info.value
    assert err.__cause__ is None
    assert err.__suppress_context__ is True
    assert err.diagnostics[0].code == "E002"
    assert err.diagnostics[0].value == "<$WORKERS_SECRET>"
    tb_text = "".join(traceback.format_exception(type(err), err, err.__traceback__))
    assert "<$WORKERS_SECRET>" in tb_text
    assert secret not in tb_text
    assert secret not in str(err)


def test_env_percent_escape_in_yaml_gives_e003(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_cfg(
        tmp_path,
        """
ok_space: !env(str;default=hello%20world) VAR_SPACE
ok_pct: !env(str;default=100%25) VAR_PCT
ok_semi: !env(str;default=a%3Bb) VAR_SEMI
ok_paren: !env(str;default=a%29b) VAR_PAREN
ok_bang: !env(str;default=hello%21) MY_MSG
""",
    )
    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    from yamtype._loader import EnvBindingIR, LeafIR

    bindings = {
        e.name: e.value
        for e in loaded.root.entries
        if isinstance(e, LeafIR) and isinstance(e.value, EnvBindingIR)
    }
    defaults = {name: binding.spec.default for name, binding in bindings.items()}
    assert defaults == {
        "ok_space": "hello world",
        "ok_pct": "100%",
        "ok_semi": "a;b",
        "ok_paren": "a)b",
        "ok_bang": "hello!",
    }

    monkeypatch.delenv("MY_MSG", raising=False)
    bang_binding = bindings["ok_bang"]
    assert resolve_env_value(bang_binding.var_name, bang_binding.spec, tmp_path, True) == "hello!"

    for bad in ("!env(str;default=%ZZ)", "!env(str;default=%2)", "!env(str;default=bad%)"):
        _write_cfg(tmp_path, f"v: {bad} MY_VAR\n")
        res = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res.diagnostics] == ["E003"], f"Expected E003 for {bad}"


@pytest.mark.parametrize(
    "tag",
    [
        "!env(str(min=100))",
        "!env(str(max=3))",
        "!env(int(1;10))",
        "!env(float(0.0;1.0))",
        "!env(bool)",
        "!env(enum(a;b))",
        "!env(date)",
        "!env(datetime)",
        "!env(path(exists))",
        "!env(url)",
    ],
)
def test_env_redaction_across_all_scalar_types(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tag: str
) -> None:
    secret = "SECRET_LEAK_CANARY_42"
    monkeypatch.setenv("CANARY_VAR", secret)
    _write_cfg(tmp_path, f"v: {tag} CANARY_VAR\n")
    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    from yamtype._loader import EnvBindingIR, LeafIR

    leaf = loaded.root.entries[0]
    assert isinstance(leaf, LeafIR) and isinstance(leaf.value, EnvBindingIR)
    with pytest.raises(YamtypeError) as exc_info:
        resolve_env_value(
            leaf.value.var_name,
            leaf.value.spec,
            tmp_path,
            True,
            ctx=leaf.value.ctx,
        )
    err = exc_info.value
    assert err.__cause__ is None
    assert err.__suppress_context__ is True
    assert err.diagnostics[0].code == "E002"
    assert err.diagnostics[0].value == "<$CANARY_VAR>"
    assert secret not in str(err)


def test_env_path_exists_default_only_checked_when_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_cert = tmp_path / "prod.pem"
    real_cert.write_text("CERT", encoding="utf-8")
    _write_cfg(tmp_path, "cert: !env(path(exists);default=missing_dev.pem) CERT_PATH\n")

    # Loads cleanly even when default file does not exist
    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    from yamtype._loader import EnvBindingIR, LeafIR

    leaf = loaded.root.entries[0]
    assert isinstance(leaf, LeafIR) and isinstance(leaf.value, EnvBindingIR)

    # Succeeds when env var overrides with an existing path
    monkeypatch.setenv("CERT_PATH", str(real_cert))
    assert resolve_env_value(leaf.value.var_name, leaf.value.spec, tmp_path, True) == real_cert

    # Fails with E002 if env var is unset and fallback default does not exist
    monkeypatch.delenv("CERT_PATH", raising=False)
    with pytest.raises(YamtypeError) as exc_info:
        resolve_env_value(leaf.value.var_name, leaf.value.spec, tmp_path, True)
    assert exc_info.value.diagnostics[0].code == "E002"


def test_env_invalid_var_names_and_bad_defaults_rejected(tmp_path: Path) -> None:
    bad_env_cases = [
        "v: !env [NOT_A_SCALAR]",
        "v: !env",
        "v: !env null",
        "v: !env ~",
        'v: !env ""',
        'v: !env "HAS SPACE"',
        'v: !env "BAD=NAME"',
        "v: !env(int(1;10);default=notanint) MY_VAR",
        "v: !env(int(1;10);default=999) MY_VAR",
        "v: !env(url;default=ftp://bad) MY_URL",
        "v: !env(str;default=) MY_EMPTY_DEF",
        "v: !env(default=) MY_BARE_EMPTY_DEF",
    ]
    for case in bad_env_cases:
        _write_cfg(tmp_path, case + "\n")
        res = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res.diagnostics] == ["E002"], f"Failed on {case!r}"


def test_env_str_default_non_empty_escape_hatch_and_os_environ_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yamtype as yp

    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)
    (tmp_path / ".yamtype").write_text("dotenv = true\n", encoding="utf-8")

    # Plain YAML !str "" and !str(max=0) "" remain allowed
    _write_cfg(
        tmp_path,
        """
plain_empty: !str ""
plain_zero: !str(max=0) ""
bare_env: !env BARE_ENV
str_env: !env(str) STR_ENV
opt_env: !env(str)? OPT_ENV
max_env: !env(str(max=10)) MAX_ENV
with_def: !env(str;default=fallback) DEF_ENV
allow_empty: !env(str(min=0)) ALLOW_EMPTY
opt_allow_empty: !env(str(min=0))? OPT_ALLOW_EMPTY
empty_def: !env(str(min=0);default=) EMPTY_DEF
zero_only: !env(str(min=0;max=0)) ZERO_ONLY
""",
    )
    (tmp_path / ".env").write_text(
        "BARE_ENV=from-dotenv\n"
        "STR_ENV=from-dotenv\n"
        "OPT_ENV=\n"
        "MAX_ENV=\n"
        "DEF_ENV=from-dotenv\n"
        "ALLOW_EMPTY=from-dotenv\n"
        "ZERO_ONLY=\n",
        encoding="utf-8",
    )

    # Empty os.environ values strictly win over .env and fail closed with E002 for default !env(str)
    monkeypatch.setenv("BARE_ENV", "")
    monkeypatch.setenv("STR_ENV", "")
    monkeypatch.delenv("OPT_ENV", raising=False)
    monkeypatch.delenv("MAX_ENV", raising=False)
    monkeypatch.setenv("DEF_ENV", "")
    monkeypatch.setenv("ALLOW_EMPTY", "")
    monkeypatch.delenv("OPT_ALLOW_EMPTY", raising=False)
    monkeypatch.delenv("EMPTY_DEF", raising=False)
    monkeypatch.delenv("ZERO_ONLY", raising=False)

    yp.reload()
    assert yp.plain_empty == ""  # type: ignore[attr-defined]
    assert yp.plain_zero == ""  # type: ignore[attr-defined]
    assert yp.allow_empty == ""  # type: ignore[attr-defined]
    assert yp.opt_allow_empty is None  # type: ignore[attr-defined]
    assert yp.empty_def == ""  # type: ignore[attr-defined]
    assert yp.zero_only == ""  # type: ignore[attr-defined]

    # Empty string in os.environ or .env fails E002 on non-nullable !env, !env(str),
    # !env(str(max=10)), and !env(str;default=...); nullable !env(str)? treats "" as None
    assert yp.opt_env is None  # type: ignore[attr-defined]
    for attr, var in (
        ("bare_env", "BARE_ENV"),
        ("str_env", "STR_ENV"),
        ("max_env", "MAX_ENV"),
        ("with_def", "DEF_ENV"),
    ):
        with pytest.raises(YamtypeError) as exc_info:
            _ = getattr(yp, attr)
        assert exc_info.value.diagnostics[0].code == "E002", attr
        assert exc_info.value.diagnostics[0].value == f"<${var}>", attr

    # Empty .env entry fails E002 on !env(str;default=fallback) rather than falling back to default
    monkeypatch.delenv("DEF_ENV", raising=False)
    (tmp_path / ".env").write_text("DEF_ENV=\nZERO_ONLY=\n", encoding="utf-8")
    with pytest.raises(YamtypeError) as exc_def_dotenv_empty:
        _ = yp.with_def  # type: ignore[attr-defined]
    assert exc_def_dotenv_empty.value.diagnostics[0].code == "E002"
    assert exc_def_dotenv_empty.value.diagnostics[0].value == "<$DEF_ENV>"
    assert "overriding default='fallback'" in exc_def_dotenv_empty.value.diagnostics[0].message

    # !env(str)? returns None when unset OR empty ("")
    (tmp_path / ".env").write_text("ZERO_ONLY=\n", encoding="utf-8")
    assert yp.opt_env is None  # type: ignore[attr-defined]
    assert yp.with_def == "fallback"  # type: ignore[attr-defined]
    monkeypatch.setenv("OPT_ENV", "")
    assert yp.opt_env is None  # type: ignore[attr-defined]

    # !env(str(min=0))? distinguishes unset (None) from empty ("")
    monkeypatch.setenv("OPT_ALLOW_EMPTY", "")
    assert yp.opt_allow_empty == ""  # type: ignore[attr-defined]

    # Reactive _EnvCell transitions: valid -> "" (E002) -> valid2
    monkeypatch.setenv("STR_ENV", "first-secret")
    assert yp.str_env == "first-secret"  # type: ignore[attr-defined]
    monkeypatch.setenv("STR_ENV", "")
    with pytest.raises(YamtypeError) as exc_reactive:
        _ = yp.str_env  # type: ignore[attr-defined]
    assert exc_reactive.value.diagnostics[0].code == "E002"
    monkeypatch.setenv("STR_ENV", "second-secret")
    assert yp.str_env == "second-secret"  # type: ignore[attr-defined]

    # !env(str(max=0)) is rejected at parse time with E003
    _write_cfg(tmp_path, "bad_max: !env(str(max=0)) MY_VAR\n")
    res_max0 = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_max0.diagnostics] == ["E003"]

    # Overlay literal "" over !env(str) fails E002; over !env(str(min=0)) and !str succeeds
    _write_cfg(
        tmp_path,
        's: !str "hi"\ne_req: !env(str) E_REQ\ne_opt: !env(str(min=0)) E_OPT\n',
    )
    (tmp_path / "config.dev.yaml").write_text('s: ""\ne_opt: ""\n', encoding="utf-8")
    loaded_dev = load_config_ir(root_env=str(tmp_path), env_name="dev")
    assert {e.name: e.value for e in loaded_dev.root.entries if e.name in ("s", "e_opt")} == {
        "s": "",
        "e_opt": "",
    }
    (tmp_path / "config.bad.yaml").write_text('e_req: ""\n', encoding="utf-8")
    res_ov_empty = check_project(root_env=str(tmp_path), env_name="bad", check_all_overlays=False)
    assert [d.code for d in res_ov_empty.diagnostics] == ["E002"]
    assert res_ov_empty.diagnostics[0].value == ""


def test_project_settings_exclude_parsing_and_validation(tmp_path: Path) -> None:
    # Default settings
    assert load_project_settings(tmp_path) == ProjectSettings(dotenv=False, exclude=())

    # [tool.yamtype] in pyproject.toml
    (tmp_path / "pyproject.toml").write_text(
        "[tool.yamtype]\n"
        "dotenv = true\n"
        'exclude = ["archive/", "./fixtures", "a\\\\b", "archive"]\n',
        encoding="utf-8",
    )
    settings = load_project_settings(tmp_path)
    assert settings == ProjectSettings(dotenv=True, exclude=("archive", "fixtures", "a/b"))

    # .yamtype takes precedence over pyproject.toml
    (tmp_path / ".yamtype").write_text('exclude = ["legacy"]\n', encoding="utf-8")
    assert load_project_settings(tmp_path) == ProjectSettings(dotenv=False, exclude=("legacy",))

    # Invalid exclude settings rejected with E006
    bad_toml_cases = [
        'exclude = "archive"\n',
        "exclude = [123]\n",
        'exclude = [""]\n',
        'exclude = ["   "]\n',
        'exclude = ["."]\n',
        'exclude = ["./"]\n',
        'exclude = ["/etc/passwd"]\n',
        'exclude = ["../outside"]\n',
        'exclude = ["sub/../../outside"]\n',
        'exclude = ["C:\\\\archive"]\n',
        'exclude = ["C:archive"]\n',
        'exclude = ["bad\\u0000path"]\n',
    ]
    for bad_toml in bad_toml_cases:
        (tmp_path / ".yamtype").write_text(bad_toml, encoding="utf-8")
        with pytest.raises(YamtypeError) as exc_info:
            load_project_settings(tmp_path)
        assert exc_info.value.diagnostics[0].code == "E006", f"Failed on {bad_toml!r}"

    # Direct resolve_dotenv_path rejects blank string setting with E006
    from yamtype._env import resolve_dotenv_path

    with pytest.raises(YamtypeError) as exc_blank_dotenv:
        resolve_dotenv_path(tmp_path, "   ")
    assert exc_blank_dotenv.value.diagnostics[0].code == "E006"


def test_project_settings_include_and_environments_parsing_and_validation(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[tool.yamtype]\n"
        'include = ["configs/", "./src\\\\pricing", "configs"]\n'
        'environments = ["dev", "staging", "prod", "dev"]\n',
        encoding="utf-8",
    )
    settings = load_project_settings(tmp_path)
    assert settings == ProjectSettings(
        dotenv=False,
        exclude=(),
        include=("configs", "src/pricing"),
        environments=("dev", "staging", "prod"),
    )

    # Empty environments list is valid (forbids all overlays)
    (tmp_path / ".yamtype").write_text("environments = []\n", encoding="utf-8")
    assert load_project_settings(tmp_path) == ProjectSettings(
        dotenv=False,
        exclude=(),
        include=None,
        environments=(),
    )

    # Invalid include and environments values fail closed with E006
    bad_toml_cases = [
        "include = []\n",
        'include = "configs"\n',
        "include = [123]\n",
        'include = [""]\n',
        'include = ["."]\n',
        'include = ["/etc"]\n',
        'include = ["../outside"]\n',
        'environments = "prod"\n',
        "environments = [123]\n",
        'environments = [""]\n',
        'environments = ["   "]\n',
        'environments = ["prod "]\n',
        'environments = ["a/b"]\n',
        'environments = ["a\\\\b"]\n',
        'environments = [".."]\n',
        'environments = [".prod"]\n',
        'environments = ["prod."]\n',
        'environments = ["bad\\u0000env"]\n',
        'enviroments = ["dev", "prod"]\n',
        'includes = ["configs"]\n',
    ]
    for bad_toml in bad_toml_cases:
        (tmp_path / ".yamtype").write_text(bad_toml, encoding="utf-8")
        with pytest.raises(YamtypeError) as exc_info:
            load_project_settings(tmp_path)
        assert exc_info.value.diagnostics[0].code == "E006", f"Failed on {bad_toml!r}"

    # Unknown setting inside [tool.yamtype] in pyproject.toml also fails closed with E006
    (tmp_path / ".yamtype").unlink()
    (tmp_path / "pyproject.toml").write_text(
        '[tool.yamtype]\nenviroments = ["dev", "prod"]\n',
        encoding="utf-8",
    )
    with pytest.raises(YamtypeError) as exc_unknown_py:
        load_project_settings(tmp_path)
    assert exc_unknown_py.value.diagnostics[0].code == "E006"
    assert "enviroments" in exc_unknown_py.value.diagnostics[0].message


def test_datetime_hour_and_offset_boundaries(tmp_path: Path) -> None:
    _write_cfg(
        tmp_path,
        """
max_valid: !datetime 2026-12-30T23:59:59.999999+23:59
min_valid: !datetime 2026-12-30T00:00:00-23:59
""",
    )
    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    assert len(loaded.root.entries) == 2

    for bad in (
        "x: !datetime 2026-12-30T24:00:00Z",
        "x: !datetime 2026-12-30T24:00:00",
        "x: !datetime 2026-12-30T23:60:00Z",
        "x: !datetime 2026-12-30T23:59:60Z",
        "x: !datetime 2026-12-30T12:00:00+24:00",
        "x: !datetime 2026-12-30T12:00:00-24:00",
        "x: !datetime 2026-12-30T12:00:00+01:60",
    ):
        _write_cfg(tmp_path, bad + "\n")
        res = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res.diagnostics] == ["E002"], f"Expected E002 for {bad!r}"


def test_env_url_default_preserves_percent_encoding_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yamtype as yp
    from yamtype._tree import build_tree_payload

    redirect_expected = "https://example.com/items/a%2Fb?next=https%3A%2F%2Fx.com%3Fa%3D1%26b%3D2#f"
    _write_cfg(
        tmp_path,
        f"""
api_url: !env(url;default=https://example.com/a%20b?x=1) MY_API_URL
redirect_url: !env(default={redirect_expected};url) MY_REDIRECT_URL
pct_url: !env(url;default=https://example.com/100%25/a%3Bb)? MY_PCT_URL
str_url: !env(str;default=https://example.com/a%20b) MY_STR_URL
""",
    )
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    for var in ("MY_API_URL", "MY_REDIRECT_URL", "MY_PCT_URL", "MY_STR_URL"):
        monkeypatch.delenv(var, raising=False)

    yp.reload()
    assert yp.api_url == "https://example.com/a%20b?x=1"  # type: ignore[attr-defined]
    assert yp.redirect_url == redirect_expected  # type: ignore[attr-defined]
    assert yp.pct_url == "https://example.com/100%25/a%3Bb"  # type: ignore[attr-defined]
    assert yp.str_url == "https://example.com/a b"  # type: ignore[attr-defined]

    # Env override takes precedence over URL default verbatim
    monkeypatch.setenv("MY_API_URL", "https://prod.example.com/c%20d?y=2")
    assert yp.api_url == "https://prod.example.com/c%20d?y=2"  # type: ignore[attr-defined]

    # yamtype tree JSON preserves raw percent-encoded env_default
    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    payload = build_tree_payload(loaded)
    by_key = {e["key"]: e for e in payload["entries"]}  # type: ignore[index]
    assert by_key["api_url"]["env_default"] == "https://example.com/a%20b?x=1"

    # Malformed % escapes in URL default still fail E003; invalid scheme/empty fail E002
    for bad_e003 in (
        "u: !env(url;default=https://example.com/%ZZ) MY_URL\n",
        "u: !env(url;default=https://example.com/%2) MY_URL\n",
        "u: !env(url;default=https://example.com/bad%) MY_URL\n",
    ):
        _write_cfg(tmp_path, bad_e003)
        res = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res.diagnostics] == ["E003"], bad_e003

    for bad_e002 in (
        "u: !env(url;default=ftp://example.com/a%20b) MY_URL\n",
        "u: !env(url;default=) MY_URL\n",
    ):
        _write_cfg(tmp_path, bad_e002)
        res = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res.diagnostics] == ["E002"], bad_e002


def test_numeric_underscore_hint_and_secret_side_channel_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_cfg(
        tmp_path,
        """
n_under: !int 1_000_000
f_under: !float 1_000.5
f_exp_under: !float 1_000e-3
f_exp2_under: !float 1e1_0
n_word: !int not_an_int
f_word: !float not_a_float
n_lead: !int _100
n_trail: !int 100_
n_double: !int 1__000
f_bad_dot: !float 1_.5
f_bad_lead: !float ._5
""",
    )
    res = check_project(root_env=str(tmp_path), env_name=None)
    assert len(res.diagnostics) == 11
    assert all(d.code == "E002" for d in res.diagnostics)
    by_key = {d.key: d.message for d in res.diagnostics}
    for k in ("n_under", "f_under", "f_exp_under", "f_exp2_under"):
        assert "'_' separators" in by_key[k], f"{k}: {by_key[k]}"
    for k in ("n_word", "f_word", "n_lead", "n_trail", "n_double", "f_bad_dot", "f_bad_lead"):
        assert "'_' separators" not in by_key[k], f"{k}: {by_key[k]}"

    # Redacted !env numeric errors must NEVER branch on whether the secret contains '_'
    _write_cfg(
        tmp_path,
        "sec_i: !env(int) SEC_INT_UNDERSCORE\nsec_f: !env(float) SEC_FLT_UNDERSCORE\n",
    )
    monkeypatch.setenv("SEC_INT_UNDERSCORE", "1_000_000")
    monkeypatch.setenv("SEC_FLT_UNDERSCORE", "1_000.5")
    res_sec = check_project(root_env=str(tmp_path), env_name=None, strict_env=True)
    assert [d.code for d in res_sec.diagnostics] == ["E002", "E002"]
    for diag in res_sec.diagnostics:
        assert "'_' separators" not in diag.message
        assert "1_000" not in diag.message
