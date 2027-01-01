from __future__ import annotations

import os
from pathlib import Path

import pytest

from yamtype._grammar import YamtypeError
from yamtype._loader import (
    LeafIR,
    SectionIR,
    check_project,
    discover_overlays,
    find_config_root,
    load_config_ir,
)


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _symlink_or_skip(link: Path, target: Path | str, *, target_is_directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except OSError:
        if os.name == "nt":
            pytest.skip("Symlink creation requires elevated privileges on Windows")
        raise


def test_root_resolution_env_and_upward_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "proj"
    nested = proj / "a" / "b" / "c"
    nested.mkdir(parents=True)
    _write(proj / "config.yaml", "x: !int 1\n")

    # YAMTYPE_ROOT takes precedence
    monkeypatch.setenv("YAMTYPE_ROOT", str(proj))
    assert find_config_root() == proj.resolve()

    # Missing config.yaml in YAMTYPE_ROOT raises FileNotFoundError
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    monkeypatch.setenv("YAMTYPE_ROOT", str(empty_dir))
    with pytest.raises(FileNotFoundError):
        find_config_root()

    # Upward walk from nested subdir finds proj
    monkeypatch.delenv("YAMTYPE_ROOT", raising=False)
    monkeypatch.chdir(nested)
    assert find_config_root() == proj.resolve()

    # Does not scan subdirectories
    monkeypatch.chdir(tmp_path)
    with pytest.raises(FileNotFoundError):
        find_config_root()

    # Null byte in YAMTYPE_ROOT fails cleanly with FileNotFoundError
    with pytest.raises(FileNotFoundError):
        find_config_root("bad\x00path")


def test_strict_yaml_rules_e001_e004_e006_e009_e011(tmp_path: Path) -> None:
    # E001: untagged leaf
    _write(tmp_path / "config.yaml", "a: 42\n")
    res = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res.diagnostics] == ["E001"]

    # E006: non-mapping root, empty doc, malformed YAML
    for bad in ("- !int 1\n", "", "# only comment\n", "a: [unclosed\n", "!dict(str;int)\na: 1\n"):
        _write(tmp_path / "config.yaml", bad)
        res = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res.diagnostics] == ["E006"], f"Failed on {bad!r}"

    # E004: invalid identifier, keyword, leading _, keys, top-level check
    _write(
        tmp_path / "config.yaml",
        """
bad-name: !str x
class: !str y
_hidden: !str z
keys: !list(str) [a]
check: !bool true
health:
  check: !bool true
""",
    )
    res = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res.diagnostics] == ["E004", "E004", "E004", "E004", "E004"]

    # E009: duplicate keys (top-level and nested)
    _write(
        tmp_path / "config.yaml",
        """
a: !int 1
a: !int 2
sec:
  x: !str hello
  x: !str world
""",
    )
    res = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res.diagnostics] == ["E009", "E009"]

    # E011: aliases and merge keys
    _write(
        tmp_path / "config.yaml",
        """
base: &base
  x: !int 1
copied: *base
merged:
  <<: *base
  y: !int 2
""",
    )
    res = check_project(root_env=str(tmp_path), env_name=None)
    assert res.diagnostics
    assert all(d.code == "E011" for d in res.diagnostics)

    # Flow-style mappings with tags and no trailing whitespace before , or }
    _write(tmp_path / "config.yaml", "{a: !str?, b: !int 1}\n")
    res_flow_comma = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_flow_comma.diagnostics] == ["E002"]

    _write(tmp_path / "config.yaml", "{a: !str?}\n")
    res_flow_brace = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_flow_brace.diagnostics] == ["E002"]

    _write(tmp_path / "config.yaml", "{a: !str? null, b: !int 1}\n")
    res_flow_ok = check_project(root_env=str(tmp_path), env_name=None)
    assert res_flow_ok.diagnostics == ()

    # Invalid UTF-8 in config.yaml and overlay produces structured E006
    (tmp_path / "config.yaml").write_bytes(b"a: !str \xff\xfe\n")
    res_utf8 = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_utf8.diagnostics] == ["E006"]

    _write(tmp_path / "config.yaml", "a: !str ok\n")
    (tmp_path / "config.bad.yaml").write_bytes(b"a: \xff\xfe\n")
    res_ov_utf8 = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_ov_utf8.diagnostics] == ["E006"]
    (tmp_path / "config.bad.yaml").unlink()

    # Unsupported YAML tag forms (!!str, !<...>, %TAG, bare !, tagged mapping key) -> E003
    for bad_tag_yaml in (
        "a: !!str hello\n",
        "a: !<tag:yaml.org,2002:str> hello\n",
        "a: !<!str> hello\n",
        "a: !<!int(1;10)> 5\n",
        "a: !<!> hello\n",
        "%TAG ! tag:example.com,2000:\n---\na: !str hello\n",
        "%TAG !x! tag:example.com,2000:\n---\na: !x!foo bar\n",
        "a: ! hello\n",
        "!str a: !int 1\n",
    ):
        _write(tmp_path / "config.yaml", bad_tag_yaml)
        res_t = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res_t.diagnostics] == ["E003"], f"Failed on {bad_tag_yaml!r}"

    # Missing whitespace between tag and flow sequence -> E006
    _write(tmp_path / "config.yaml", "xs: !list(str)[a, b]\n")
    res_nospace = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_nospace.diagnostics] == ["E006"]

    # YAML 1.2 [40] ns-tag-char forbids '!' inside shorthand tag suffixes
    for bad_bang_tag in (
        "a: !!str!foo bar\n",
        "%TAG !str! tag:example.com,2000:\n---\na: !!str!foo bar\n",
        "%TAG !x! tag:example.com,2000:\n---\na: !x!foo!bar baz\n",
        "a: !!!foo bar\n",
        "a: !! bar\n",
        "a: !env(str;default=hello!) MY_MSG\n",
    ):
        _write(tmp_path / "config.yaml", bad_bang_tag)
        res_bang = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res_bang.diagnostics] == ["E006"], (
            f"Expected E006 for {bad_bang_tag!r}, got {res_bang.diagnostics}"
        )


def test_comment_scraping_zero_based(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_bytes(
        (
            "\ufeff# File header on line 0\n"
            "\n"
            "# Model section line 1\n"
            "# Model section line 2\n"
            "model:\n"
            "  # Learning rate\n"
            "  lr: !float 0.001  # tuned on v2\n"
            "  endpoint: !url https://example.com/a#frag  # api url\n"
            '  note: !str "hello # not a comment"  # actual comment\n'
            "  apostrophe: !str don't break  # apostrophe comment\n"
            '  plain_quote: !str say "hi  # plain quote comment\n'
            "  tagged_quote: !env(str;default=a'b) MY_VAR  # env tag comment\n"
            "  items: !list(int)  # list comment\n"
            "    - 1\n"
            "# Flow header\n"
            'flow: {x: !int 1, y: !str "a # b"}  # flow comment\n'
        ).encode("utf-8")
    )
    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    top = {e.name: e for e in loaded.root.entries}
    model = top["model"]
    assert isinstance(model, SectionIR)
    assert model.doc == "Model section line 1\nModel section line 2"
    leaves = {e.name: e for e in model.entries if isinstance(e, LeafIR)}
    assert leaves["lr"].doc == "Learning rate\ntuned on v2"
    assert leaves["endpoint"].doc == "api url"
    assert leaves["note"].doc == "actual comment"
    assert leaves["apostrophe"].doc == "apostrophe comment"
    assert leaves["plain_quote"].doc == "plain quote comment"
    assert leaves["tagged_quote"].doc == "env tag comment"
    assert leaves["items"].doc == "list comment"

    flow = top["flow"]
    assert isinstance(flow, SectionIR)
    assert flow.doc == "Flow header\nflow comment"
    flow_leaves = {e.name: e for e in flow.entries if isinstance(e, LeafIR)}
    assert flow_leaves["x"].doc is None
    assert flow_leaves["y"].doc is None

    # UTF-8 BOM right before line-0 comment on a top-level key
    (tmp_path / "config.yaml").write_bytes(b"\xef\xbb\xbf# top bom comment\na: !int 1\n")
    loaded_bom = load_config_ir(root_env=str(tmp_path), env_name=None)
    assert loaded_bom.root.entries[0].doc == "top bom comment"


def test_overlays_merge_replace_and_env_override(tmp_path: Path) -> None:
    _write(
        tmp_path / "config.yaml",
        """
app:
  name: !str base-app
  debug: !bool true
  tags: !list(str) [a, b, c]
  limits: !dict(str;int(ge=0))
    cpu: 2
    mem: 4
  workers: !env(int(1;64);default=4) MAX_WORKERS
  token: !env(str)? API_TOKEN
""",
    )
    _write(
        tmp_path / "config.prod.yaml",
        """
app:
  debug: false
  tags: [prod-only]
  limits:
    cpu: 16
  workers: 32
  token: null
""",
    )
    loaded = load_config_ir(root_env=str(tmp_path), env_name="prod")
    app = loaded.root.entries[0]
    assert isinstance(app, SectionIR)
    vals = {e.name: e.value for e in app.entries if isinstance(e, LeafIR)}
    assert vals["name"] == "base-app"
    assert vals["debug"] is False
    # Whole-leaf replacement for !list and !dict
    assert vals["tags"] == ("prod-only",)
    assert vals["limits"] == {"cpu": 16}
    # Literal override for !env (not an env var name)
    assert vals["workers"] == 32
    assert vals["token"] is None


def test_overlay_safety_errors_e008_e010_e012_and_inactive_check(tmp_path: Path) -> None:
    _write(
        tmp_path / "config.yaml",
        """
model:
  lr: !float(0.0;1.0) 0.1
  items: !list(int) [1, 2]
""",
    )

    # E008: !tag in overlay (both leaf and nested item)
    _write(
        tmp_path / "config.tagged.yaml",
        """
model:
  lr: !float 0.2
  items: [!int 3]
""",
    )

    # E010: unknown key in overlay
    _write(
        tmp_path / "config.unknown.yaml",
        """
model:
  nonexistent: 123
extra_section:
  a: 1
""",
    )

    # Inactive overlays are all validated by check_project(check_all_overlays=True)
    res = check_project(root_env=str(tmp_path), env_name=None, check_all_overlays=True)
    codes = sorted(d.code for d in res.diagnostics)
    assert codes == ["E008", "E008", "E010", "E010"]

    # E012: missing YAMTYPE_ENV overlay file
    with pytest.raises(YamtypeError) as exc_info:
        load_config_ir(root_env=str(tmp_path), env_name="doesnotexist")
    assert exc_info.value.diagnostics[0].code == "E012"

    # Path traversal in YAMTYPE_ENV rejected as E012
    with pytest.raises(YamtypeError) as exc_info2:
        load_config_ir(root_env=str(tmp_path), env_name="../config")
    assert exc_info2.value.diagnostics[0].code == "E012"

    # Base key with E003 invalid tag does not trigger spurious E010 in overlay
    proj2 = tmp_path / "base_err"
    proj2.mkdir()
    _write(proj2 / "config.yaml", "bad: !nope 1\n")
    _write(proj2 / "config.prod.yaml", "bad: 2\n")
    res_base_err = check_project(root_env=str(proj2), env_name=None)
    assert [d.code for d in res_base_err.diagnostics] == ["E003"]

    _write(proj2 / "config.prod.yaml", "bad: !int 2\n")
    res_base_err_tag = check_project(root_env=str(proj2), env_name=None)
    assert [d.code for d in res_base_err_tag.diagnostics] == ["E003", "E008"]

    # Comprehensive overlay failure modes: empty, non-mapping, tagged root/key,
    # non-scalar key, dup/merge key, alias, section-scalar mismatch, null byte, symlink escape
    proj3 = tmp_path / "ov_edge"
    proj3.mkdir()
    _write(
        proj3 / "config.yaml",
        """
model:
  lr: !float(0.0;1.0) 0.1
  token: !env(str) REQUIRED_ENV_TOKEN
""",
    )
    # Non-file directory matching config.*.yaml is ignored by discover_overlays
    (proj3 / "config.not_a_file.yaml").mkdir()

    # Valid prod overlay overrides !env token so strict_env=True passes when YAMTYPE_ENV=prod
    _write(proj3 / "config.prod.yaml", "model:\n  token: prod-literal\n")
    res_prod_strict = check_project(
        root_env=str(proj3), env_name="prod", strict_env=True, check_all_overlays=True
    )
    assert res_prod_strict.diagnostics == ()

    # On case-insensitive filesystems (macOS APFS / Windows NTFS), mixed-case YAMTYPE_ENV=PROD
    # must match discovered config.prod.yaml in check_project(check_all_overlays=True)
    if (proj3 / "config.PROD.yaml").is_file() and os.path.samefile(
        proj3 / "config.prod.yaml", proj3 / "config.PROD.yaml"
    ):
        res_mixed_case = check_project(
            root_env=str(proj3), env_name="PROD", strict_env=True, check_all_overlays=True
        )
        assert res_mixed_case.diagnostics == ()

    # Missing YAMTYPE_ENV reported as E012 in check_project too
    res_missing_env = check_project(root_env=str(proj3), env_name="ghost", check_all_overlays=True)
    assert [d.code for d in res_missing_env.diagnostics] == ["E012"]

    # Null byte in YAMTYPE_ENV rejected as E012
    with pytest.raises(YamtypeError) as null_env_exc:
        load_config_ir(root_env=str(proj3), env_name="prod\x00evil")
    assert null_env_exc.value.diagnostics[0].code == "E012"

    # Symlink escaping config_root rejected as E012
    outside_file = tmp_path / "outside.yaml"
    _write(outside_file, "model:\n  lr: 0.5\n")
    _symlink_or_skip(proj3 / "config.escape.yaml", outside_file)
    with pytest.raises(YamtypeError) as esc_exc:
        load_config_ir(root_env=str(proj3), env_name="escape")
    assert esc_exc.value.diagnostics[0].code == "E012"
    (proj3 / "config.escape.yaml").unlink()

    # Overlay structural error cases via load_config_ir
    overlay_error_cases = [
        ("", "E006"),
        ("- 1\n", "E006"),
        ("!dict(str;int)\na: 1\n", "E008"),
        ("!str model:\n  lr: 0.2\n", "E008"),
        ("model:\n  lr: !<!float> 0.2\n", "E008"),
        ("? [1, 2]\n: 3\n", "E010"),
        ("model:\n  lr: 0.2\n  lr: 0.3\n", "E009"),
        ("model:\n  <<: {lr: 0.2}\n", "E011"),
        ("model:\n  lr: &r 0.2\n  token: *r\n", "E011"),
        ("model: 42\n", "E002"),
        ("model:\n  lr:\n    nested: 1\n", "E002"),
    ]
    for ov_yaml, expected_code in overlay_error_cases:
        _write(proj3 / "config.bad.yaml", ov_yaml)
        with pytest.raises(YamtypeError) as ov_exc:
            load_config_ir(root_env=str(proj3), env_name="bad")
        assert expected_code in [d.code for d in ov_exc.value.diagnostics], (
            f"Expected {expected_code} on overlay {ov_yaml!r}, got {ov_exc.value.diagnostics}"
        )


def test_k8s_configmap_internal_symlinks_escaping_symlinks_and_empty_env_name(
    tmp_path: Path,
) -> None:
    k8s_root = tmp_path / "k8s_mount"
    k8s_root.mkdir()
    snapshot_dir = k8s_root / "..2026_01_01_12_00_00"
    snapshot_dir.mkdir()

    _write(snapshot_dir / "config.yaml", "model:\n  lr: !float(0.0;1.0) 0.1\n")
    _write(snapshot_dir / "config.prod.yaml", "model:\n  lr: 0.02\n")

    data_link = k8s_root / "..data"
    _symlink_or_skip(data_link, snapshot_dir.name, target_is_directory=True)
    _symlink_or_skip(k8s_root / "config.yaml", "..data/config.yaml")
    _symlink_or_skip(k8s_root / "config.prod.yaml", "..data/config.prod.yaml")

    # Empty env name (config..yaml) with invalid content must be ignored by discover_overlays
    _write(k8s_root / "config..yaml", "invalid: !str [broken\n")

    # Symlink escaping config_root (even pointing to invalid YAML) must be ignored by
    # discover_overlays and rejected with E012 when explicitly selected via YAMTYPE_ENV
    outside = tmp_path / "outside_secret.yaml"
    _write(outside, "unknown_outside_key: !str nope\n")
    _symlink_or_skip(k8s_root / "config.escape.yaml", outside)

    # Self-referential symlink loop must not crash discover_overlays or overlay resolution
    _symlink_or_skip(k8s_root / "config.loop.yaml", "config.loop.yaml")

    discovered = discover_overlays(k8s_root)
    assert [p.name for p in discovered] == ["config.prod.yaml"]

    loaded = load_config_ir(root_env=str(k8s_root), env_name="prod")
    model_sec = loaded.root.entries[0]
    assert isinstance(model_sec, SectionIR)
    lr_leaf = model_sec.entries[0]
    assert isinstance(lr_leaf, LeafIR)
    assert lr_leaf.value == 0.02

    res_ok = check_project(root_env=str(k8s_root), env_name="prod", check_all_overlays=True)
    assert res_ok.diagnostics == ()
    assert [p.name for p in res_ok.overlay_files] == ["config.prod.yaml"]

    # Atomic Kubernetes ConfigMap ..data rotation updates subsequent loads cleanly
    snapshot_dir_v2 = k8s_root / "..2026_01_01_12_05_00"
    snapshot_dir_v2.mkdir()
    _write(snapshot_dir_v2 / "config.yaml", "model:\n  lr: !float(0.0;1.0) 0.1\n")
    _write(snapshot_dir_v2 / "config.prod.yaml", "model:\n  lr: 0.05\n")
    tmp_data_link = k8s_root / "..data_tmp"
    _symlink_or_skip(tmp_data_link, snapshot_dir_v2.name, target_is_directory=True)
    os.replace(tmp_data_link, data_link)

    loaded_v2 = load_config_ir(root_env=str(k8s_root), env_name="prod")
    model_sec_v2 = loaded_v2.root.entries[0]
    assert isinstance(model_sec_v2, SectionIR)
    lr_leaf_v2 = model_sec_v2.entries[0]
    assert isinstance(lr_leaf_v2, LeafIR)
    assert lr_leaf_v2.value == 0.05

    # Explicitly selecting escaping symlink or symlink loop fails cleanly with E012
    for bad_env in ("escape", "loop"):
        with pytest.raises(YamtypeError) as exc_info:
            load_config_ir(root_env=str(k8s_root), env_name=bad_env)
        assert exc_info.value.diagnostics[0].code == "E012"

        res_bad = check_project(root_env=str(k8s_root), env_name=bad_env, check_all_overlays=True)
        assert [d.code for d in res_bad.diagnostics] == ["E012"]
