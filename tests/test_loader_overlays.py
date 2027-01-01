from __future__ import annotations

import io
import os
from pathlib import Path

import pytest

from yamtype._grammar import YamtypeError
from yamtype._loader import (
    DEFAULT_PRUNED_DIRS,
    LeafIR,
    SectionIR,
    _stream_has_yamtype_header,
    check_project,
    discover_overlays,
    discover_yamtype_files,
    find_config_root,
    load_config_ir,
)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _write_yt(path: Path, text: str, header: str = "!yamtype") -> Path:
    return _write(path, f"{header}\n{text}")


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
    _write(proj / "pyproject.toml", '[project]\nname = "demo"\n')
    _write_yt(proj / "config.yaml", "x: !int 1\n")

    # YAMTYPE_ROOT takes precedence
    monkeypatch.setenv("YAMTYPE_ROOT", str(proj))
    assert find_config_root() == proj.resolve()

    # Nonexistent path or regular file in YAMTYPE_ROOT raises FileNotFoundError
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path / "does_not_exist"))
    with pytest.raises(FileNotFoundError):
        find_config_root()

    monkeypatch.setenv("YAMTYPE_ROOT", str(proj / "config.yaml"))
    with pytest.raises(FileNotFoundError):
        find_config_root()

    # Empty directory in YAMTYPE_ROOT is a valid root dir, but loading fails with FileNotFoundError
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    monkeypatch.setenv("YAMTYPE_ROOT", str(empty_dir))
    assert find_config_root() == empty_dir.resolve()
    with pytest.raises(FileNotFoundError, match="!yamtype"):
        load_config_ir()

    # Upward walk from nested subdir finds proj via pyproject.toml
    monkeypatch.delenv("YAMTYPE_ROOT", raising=False)
    monkeypatch.chdir(nested)
    assert find_config_root() == proj.resolve()

    # Upward walk also works with .yamtype marker (even without pyproject.toml)
    proj_rc = tmp_path / "proj_rc"
    nested_rc = proj_rc / "deep" / "sub"
    nested_rc.mkdir(parents=True)
    _write(proj_rc / ".yamtype", "")
    monkeypatch.chdir(nested_rc)
    assert find_config_root() == proj_rc.resolve()

    # Does not scan subdirectories when walking upward
    monkeypatch.chdir(tmp_path)
    with pytest.raises(FileNotFoundError):
        find_config_root()

    # Null byte in YAMTYPE_ROOT fails cleanly with FileNotFoundError
    with pytest.raises(FileNotFoundError):
        find_config_root("bad\x00path")

    # Filesystem root '/' is refused even when passed explicitly via YAMTYPE_ROOT
    fs_root = Path(os.path.abspath(os.sep))
    with pytest.raises(FileNotFoundError, match="filesystem root"):
        find_config_root(str(fs_root))


def test_strict_yaml_rules_e001_e004_e006_e009_e011(tmp_path: Path) -> None:
    # E001: untagged leaf
    _write_yt(tmp_path / "config.yaml", "a: 42\n")
    res = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res.diagnostics] == ["E001"]

    # E006: non-mapping root, empty body after !yamtype, malformed YAML, multi-doc
    for bad in (
        "!yamtype\n- !int 1\n",
        "!yamtype\n",
        "!yamtype\n# only comment\n",
        "!yamtype\na: [unclosed\n",
        "!yamtype\na: !int 1\n---\nb: !int 2\n",
    ):
        _write(tmp_path / "config.yaml", bad)
        res = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res.diagnostics] == ["E006"], f"Failed on {bad!r}"

    # E004: invalid identifier, keyword, leading _, keys, top-level check
    _write_yt(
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
    _write_yt(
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
    _write_yt(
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
    _write_yt(tmp_path / "config.yaml", "{a: !str?, b: !int 1}\n")
    res_flow_comma = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_flow_comma.diagnostics] == ["E002"]

    _write_yt(tmp_path / "config.yaml", "{a: !str?}\n")
    res_flow_brace = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_flow_brace.diagnostics] == ["E002"]

    _write_yt(tmp_path / "config.yaml", "{a: !str? null, b: !int 1}\n")
    res_flow_ok = check_project(root_env=str(tmp_path), env_name=None)
    assert res_flow_ok.diagnostics == ()

    # Invalid UTF-8 in config.yaml (after !yamtype header) and overlay produces structured E006
    (tmp_path / "config.yaml").write_bytes(b"!yamtype\na: !str \xff\xfe\n")
    res_utf8 = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_utf8.diagnostics] == ["E006"]

    _write_yt(tmp_path / "config.yaml", "a: !str ok\n")
    (tmp_path / "config.bad.yaml").write_bytes(b"a: \xff\xfe\n")
    res_ov_utf8 = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_ov_utf8.diagnostics] == ["E006"]
    (tmp_path / "config.bad.yaml").unlink()

    # Unsupported YAML tag forms (!!str, !<...>, %TAG, bare !, tagged mapping key) -> E003
    for bad_tag_yaml in (
        "!yamtype\na: !!str hello\n",
        "!yamtype\na: !<tag:yaml.org,2002:str> hello\n",
        "!yamtype\na: !<!str> hello\n",
        "!yamtype\na: !<!int(1;10)> 5\n",
        "!yamtype\na: !<!> hello\n",
        "%TAG ! tag:example.com,2000:\n---\n!yamtype\na: !str hello\n",
        "%TAG !x! tag:example.com,2000:\n---\n!yamtype\na: !x!foo bar\n",
        "!yamtype\na: ! hello\n",
        "!yamtype\n!str a: !int 1\n",
    ):
        _write(tmp_path / "config.yaml", bad_tag_yaml)
        res_t = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res_t.diagnostics] == ["E003"], f"Failed on {bad_tag_yaml!r}"

    # Missing whitespace between tag and flow sequence -> E006
    _write_yt(tmp_path / "config.yaml", "xs: !list(str)[a, b]\n")
    res_nospace = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_nospace.diagnostics] == ["E006"]

    # YAML 1.2 [40] ns-tag-char forbids '!' inside shorthand tag suffixes
    for bad_bang_tag in (
        "a: !!str!foo bar\n",
        "%TAG !str! tag:example.com,2000:\n---\n!yamtype\na: !!str!foo bar\n",
        "%TAG !x! tag:example.com,2000:\n---\n!yamtype\na: !x!foo!bar baz\n",
        "a: !!!foo bar\n",
        "a: !! bar\n",
        "a: !env(str;default=hello!) MY_MSG\n",
    ):
        if bad_bang_tag.startswith("%TAG"):
            _write(tmp_path / "config.yaml", bad_bang_tag)
        else:
            _write_yt(tmp_path / "config.yaml", bad_bang_tag)
        res_bang = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res_bang.diagnostics] == ["E006"], (
            f"Expected E006 for {bad_bang_tag!r}, got {res_bang.diagnostics}"
        )


def test_comment_scraping_zero_based(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_bytes(
        (
            "\ufeff!yamtype\n"
            "# File header on line 1\n"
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
    assert model.source == "config.yaml:6"
    leaves = {e.name: e for e in model.entries if isinstance(e, LeafIR)}
    assert leaves["lr"].doc == "Learning rate\ntuned on v2"
    assert leaves["lr"].source == "config.yaml:8"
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

    # UTF-8 BOM right before line-0 comment on a namespaced header
    (tmp_path / "config.yaml").write_bytes(
        b"\xef\xbb\xbf# top bom comment\n!yamtype(promos)\n# leaf comment\na: !int 1\n"
    )
    loaded_bom = load_config_ir(root_env=str(tmp_path), env_name=None)
    sec = loaded_bom.root.entries[0]
    assert isinstance(sec, SectionIR)
    assert sec.name == "promos"
    assert sec.doc == "top bom comment"
    assert sec.source == "config.yaml:2"
    assert sec.entries[0].doc == "leaf comment"
    assert sec.entries[0].source == "config.yaml:4"


def test_overlays_merge_replace_and_env_override(tmp_path: Path) -> None:
    _write_yt(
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
    _write_yt(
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
    _write_yt(proj2 / "config.yaml", "bad: !nope 1\n")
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
    _write_yt(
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

    _write_yt(snapshot_dir / "config.yaml", "model:\n  lr: !float(0.0;1.0) 0.1\n")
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
    _write_yt(snapshot_dir_v2 / "config.yaml", "model:\n  lr: !float(0.0;1.0) 0.1\n")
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


def test_multifile_discovery_flat_namespaced_no_filename_magic_and_ignore_normal_yaml(
    tmp_path: Path,
) -> None:
    # Normal non-yamtype YAML files are ignored automatically
    _write(tmp_path / ".github" / "workflows" / "ci.yml", "name: CI\non: [push]\n")
    _write(tmp_path / "docker-compose.yml", "services:\n  web:\n    image: nginx\n")
    _write(tmp_path / "helm" / "values.yaml", "replicaCount: 2\n")
    _write(tmp_path / "models" / "schema.yml", "version: 2\nmodels: []\n")
    _write(tmp_path / "empty.yaml", "")
    _write(tmp_path / "comments_only.yaml", "# just a comment\n---\n# nothing else\n")

    # Multiple !yamtype files across nested dirs: bare !yamtype (flat) & !yamtype(<name>)
    _write(
        tmp_path / "base.yaml",
        """!yamtype
bogof: !bool true
model:
  lr: !float(0.0;1.0) 0.05
""",
    )
    # Second bare !yamtype file merging disjoint flat keys
    _write(
        tmp_path / "flags" / "extra-flags.yml",
        """!yamtype
feature_x: !bool false
""",
    )
    # Namespaced mount with hyphens in filename (proves zero filename magic!)
    _write(
        tmp_path / "src" / "pricing" / "my-promos-v2.yaml",
        """# Promotions configuration
!yamtype(promos)

max_discount: !float(0.0;0.75) 0.40
data_dir: !path data/promos
""",
    )
    # Namespaced mount with .yml and 'check' leaf allowed inside a namespace
    _write(
        tmp_path / "deploy" / "service.yml",
        """!yamtype(health)
check: !bool true
timeout_s: !int(1;300) 30
""",
    )
    # !yamtype(root) has no special-casing: mounts literally under yp.root.*
    _write(
        tmp_path / "misc" / "root_mount.yaml",
        """!yamtype(root)
flag: !str explicit-root-namespace
""",
    )

    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    rel_files = [p.relative_to(loaded.root_path).as_posix() for p in loaded.config_files]
    assert rel_files == [
        "base.yaml",
        "deploy/service.yml",
        "flags/extra-flags.yml",
        "misc/root_mount.yaml",
        "src/pricing/my-promos-v2.yaml",
    ]

    top = {e.name: e for e in loaded.root.entries}
    assert set(top.keys()) == {"bogof", "model", "feature_x", "promos", "health", "root"}

    assert isinstance(top["bogof"], LeafIR) and top["bogof"].value is True
    assert isinstance(top["feature_x"], LeafIR) and top["feature_x"].value is False

    promos = top["promos"]
    assert isinstance(promos, SectionIR)
    assert promos.path == ("promos",)
    assert promos.doc == "Promotions configuration"
    assert promos.source == "src/pricing/my-promos-v2.yaml:2"
    promos_leaves = {e.name: e for e in promos.entries if isinstance(e, LeafIR)}
    assert promos_leaves["max_discount"].value == 0.40
    assert promos_leaves["max_discount"].source == "src/pricing/my-promos-v2.yaml:4"
    # Relative !path inside nested subdir resolves against project <root>, not src/pricing/
    assert promos_leaves["data_dir"].value == (tmp_path / "data" / "promos").resolve()

    health = top["health"]
    assert isinstance(health, SectionIR)
    health_leaves = {e.name: e for e in health.entries if isinstance(e, LeafIR)}
    assert health_leaves["check"].value is True

    root_ns = top["root"]
    assert isinstance(root_ns, SectionIR)
    assert isinstance(root_ns.entries[0], LeafIR)
    assert root_ns.entries[0].value == "explicit-root-namespace"


def test_multifile_leading_comments_bom_and_doc_start_markers(tmp_path: Path) -> None:
    _write(
        tmp_path / "a.yaml",
        "# Leading comment 1\n# Leading comment 2\n\n---\n!yamtype(alpha)\nx: !int 1\n",
    )
    _write(
        tmp_path / "b.yaml",
        "# Comment before doc start\n--- !yamtype(beta) # inline header note\ny: !str ok\n",
    )
    (tmp_path / "c.yml").write_bytes(
        b"\xef\xbb\xbf%YAML 1.2\n--- # start\n# Gamma doc\n!yamtype(gamma)\nz: !bool true\n"
    )
    # Double --- before !yamtype is not matched as a yamtype file
    _write(tmp_path / "ignored.yaml", "---\n---\n!yamtype(nope)\nw: !int 1\n")

    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    top = {e.name: e for e in loaded.root.entries}
    assert set(top.keys()) == {"alpha", "beta", "gamma"}
    assert isinstance(top["beta"], SectionIR)
    assert top["beta"].doc == "Comment before doc start\ninline header note"
    assert isinstance(top["gamma"], SectionIR)
    assert top["gamma"].doc == "Gamma doc"


def test_multifile_header_validation_e003_and_e004(tmp_path: Path) -> None:
    bad_e003_headers = [
        "!yamtype()",
        "!yamtype(a;b)",
        "!yamtype(name=promos)",
        "!yamtype?",
        "!yamtype(promos)?",
        "!yamtype_extra",
        "!yamtype((promos))",
        "!yamtype(a)(b)",
        "!yamtype(promos",
    ]
    for hdr in bad_e003_headers:
        _write(tmp_path / "cfg.yaml", f"{hdr}\na: !int 1\n")
        res = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res.diagnostics] == ["E003"], f"Expected E003 for {hdr!r}"

    bad_e004_headers = [
        "!yamtype(my-config)",
        "!yamtype(class)",
        "!yamtype(_hidden)",
        "!yamtype(keys)",
        "!yamtype(check)",
        "!yamtype(123bad)",
        "!yamtype(a.b)",
    ]
    for hdr in bad_e004_headers:
        _write(tmp_path / "cfg.yaml", f"{hdr}\na: !int 1\n")
        res = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res.diagnostics] == ["E004"], f"Expected E004 for {hdr!r}"


def test_multifile_cross_file_collisions_e013(tmp_path: Path) -> None:
    # 1. Two bare !yamtype files defining the same top-level key
    case1 = tmp_path / "flat_vs_flat"
    _write(case1 / "a.yaml", "!yamtype\nmodel:\n  lr: !float 0.1\n")
    _write(case1 / "sub" / "b.yaml", "!yamtype\nmodel:\n  lr: !float 0.2\n")
    with pytest.raises(YamtypeError) as exc1:
        load_config_ir(root_env=str(case1), env_name=None)
    assert [d.code for d in exc1.value.diagnostics] == ["E013"]
    assert "a.yaml" in exc1.value.diagnostics[0].message
    assert "sub/b.yaml" in exc1.value.diagnostics[0].message

    # 2. Two !yamtype(<name>) files mounting the same namespace
    case2 = tmp_path / "ns_vs_ns"
    _write(case2 / "pricing" / "one.yaml", "!yamtype(promos)\nbogof: !bool true\n")
    _write(case2 / "marketing" / "two.yml", "!yamtype(promos)\nbogof: !bool false\n")
    res2 = check_project(root_env=str(case2), env_name=None)
    assert [d.code for d in res2.diagnostics] == ["E013"]
    assert "marketing/two.yml" in res2.diagnostics[0].message
    assert "pricing/one.yaml" in res2.diagnostics[0].message

    # 3. Bare !yamtype top-level key colliding with !yamtype(<name>) mount
    case3 = tmp_path / "flat_vs_ns"
    _write(case3 / "config.yaml", "!yamtype\npromos:\n  bogof: !bool true\n")
    _write(case3 / "src" / "promos.yaml", "!yamtype(promos)\nmax_discount: !float 0.5\n")
    res3 = check_project(root_env=str(case3), env_name=None)
    assert [d.code for d in res3.diagnostics] == ["E013"]
    assert "config.yaml" in res3.diagnostics[0].message
    assert "src/promos.yaml" in res3.diagnostics[0].message


def test_multifile_exclude_and_default_pruned_dirs(tmp_path: Path) -> None:
    _write(tmp_path / "app.yaml", "!yamtype(app)\nname: !str prod\n")

    # Every default pruned dir containing an invalid !yamtype file must be skipped
    for pruned in DEFAULT_PRUNED_DIRS:
        _write(tmp_path / pruned / "bad.yaml", "!yamtype(bad-name)\nx: 1\n")
        _write(tmp_path / "nested" / pruned / "bad2.yaml", "!yamtype(bad-name)\nx: 1\n")

    # Excluded dirs and individual file configured via pyproject.toml [tool.yamtype]
    _write(
        tmp_path / "pyproject.toml",
        '[tool.yamtype]\nexclude = ["archive", "fixtures/sub", "legacy/old.yaml"]\n',
    )
    _write(tmp_path / "archive" / "old.yaml", "!yamtype(app)\nname: !str dup\n")
    _write(tmp_path / "fixtures" / "sub" / "sample.yaml", "!yamtype(app)\nname: !str dup\n")
    _write(tmp_path / "fixtures" / "keep.yaml", "!yamtype(keep)\nok: !bool true\n")
    _write(tmp_path / "legacy" / "old.yaml", "!yamtype(app)\nname: !str dup\n")

    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    rel_files = [p.relative_to(loaded.root_path).as_posix() for p in loaded.config_files]
    assert rel_files == ["app.yaml", "fixtures/keep.yaml"]

    # .yamtype takes precedence over pyproject.toml for exclude
    _write(tmp_path / ".yamtype", 'exclude = ["archive", "fixtures", "legacy"]\n')
    loaded_rc = load_config_ir(root_env=str(tmp_path), env_name=None)
    assert [p.relative_to(loaded_rc.root_path).as_posix() for p in loaded_rc.config_files] == [
        "app.yaml"
    ]

    # Zero !yamtype files when all are excluded or only normal YAML exists -> FileNotFoundError
    empty_proj = tmp_path / "only_normal_yaml"
    _write(empty_proj / "docker-compose.yml", "services: {}\n")
    assert discover_yamtype_files(empty_proj) == ()
    with pytest.raises(FileNotFoundError, match="!yamtype"):
        check_project(root_env=str(empty_proj), env_name=None)


def test_multifile_overlays_partial_yml_e012_tagged_sibling_and_ambiguity(tmp_path: Path) -> None:
    # app.yaml (!yamtype(app)) + sibling app.worker.yaml (!yamtype(worker))
    # + nested pricing/promos.yml (!yamtype(promos))
    _write(
        tmp_path / "src" / "app.yaml",
        "!yamtype(app)\nport: !int(1;65535) 8000\ndebug: !bool true\n",
    )
    _write(
        tmp_path / "src" / "app.worker.yaml",
        "!yamtype(worker)\nconcurrency: !int(1;128) 4\nqueue: !str default\n",
    )
    _write(
        tmp_path / "src" / "pricing" / "promos.yml",
        "!yamtype(promos)\nbogof: !bool true\nmax_discount: !float(0.0;0.75) 0.40\n",
    )

    # Untagged overlays:
    # - app.worker.prod.yaml belongs ONLY to app.worker.yaml (NOT app.yaml!)
    # - promos.prod.yaml (.yaml overlay for .yml base!)
    # - No app.prod.yaml (partial overlay across project!)
    _write(tmp_path / "src" / "app.worker.prod.yaml", "concurrency: 32\n")
    _write(tmp_path / "src" / "pricing" / "promos.prod.yaml", "bogof: false\nmax_discount: 0.25\n")

    # yamtype check validates all base files and overlays cleanly;
    # app.worker.yaml is NEVER mistaken for an overlay of app.yaml
    res_check = check_project(root_env=str(tmp_path), env_name=None, check_all_overlays=True)
    assert res_check.diagnostics == ()
    assert [p.relative_to(res_check.root_path).as_posix() for p in res_check.overlay_files] == [
        "src/app.worker.prod.yaml",
        "src/pricing/promos.prod.yaml",
    ]

    # YAMTYPE_ENV=prod applies both matching overlays while leaving src/app.yaml untouched
    loaded_prod = load_config_ir(root_env=str(tmp_path), env_name="prod")
    assert [
        p.relative_to(loaded_prod.root_path).as_posix() for p in loaded_prod.active_overlays
    ] == [
        "src/app.worker.prod.yaml",
        "src/pricing/promos.prod.yaml",
    ]
    top = {e.name: e for e in loaded_prod.root.entries}
    app_sec = top["app"]
    worker_sec = top["worker"]
    promos_sec = top["promos"]
    assert isinstance(app_sec, SectionIR)
    assert isinstance(worker_sec, SectionIR)
    assert isinstance(promos_sec, SectionIR)
    assert {e.name: e.value for e in app_sec.entries if isinstance(e, LeafIR)} == {
        "port": 8000,
        "debug": True,
    }
    assert {e.name: e.value for e in worker_sec.entries if isinstance(e, LeafIR)} == {
        "concurrency": 32,
        "queue": "default",
    }
    assert {e.name: e.value for e in promos_sec.entries if isinstance(e, LeafIR)} == {
        "bogof": False,
        "max_discount": 0.25,
    }

    # YAMTYPE_ENV=worker must NOT treat tagged app.worker.yaml as an overlay -> E012
    with pytest.raises(YamtypeError) as exc_worker:
        load_config_ir(root_env=str(tmp_path), env_name="worker")
    assert [d.code for d in exc_worker.value.diagnostics] == ["E012"]

    # YAMTYPE_ENV=nonexistent matches zero overlays across all files -> E012
    with pytest.raises(YamtypeError) as exc_typo:
        load_config_ir(root_env=str(tmp_path), env_name="nonexistent")
    assert [d.code for d in exc_typo.value.diagnostics] == ["E012"]

    # Ambiguous overlays (both .yaml and .yml for same base & env) -> E013
    _write(tmp_path / "src" / "app.staging.yaml", "debug: false\n")
    _write(tmp_path / "src" / "app.staging.yml", "debug: false\n")
    with pytest.raises(YamtypeError) as exc_ambig:
        load_config_ir(root_env=str(tmp_path), env_name="staging")
    assert [d.code for d in exc_ambig.value.diagnostics] == ["E013"]

    res_ambig = check_project(root_env=str(tmp_path), env_name="staging", check_all_overlays=True)
    assert [d.code for d in res_ambig.diagnostics] == ["E013"]


def test_multifile_overlay_edge_cases_case_insensitive_dots_symlinks_and_dual_exts(
    tmp_path: Path,
) -> None:
    # 1. Empty dot segments in overlay filenames and YAMTYPE_ENV are ignored / rejected as E012
    dot_proj = tmp_path / "dots"
    _write(dot_proj / "config.yaml", "!yamtype\na: !int 1\n")
    _write(dot_proj / "config..prod.yaml", "not: valid: [yaml\n")
    _write(dot_proj / "config.prod..yaml", "also: broken: [\n")
    _write(dot_proj / "config...yaml", "dots: broken: [\n")
    assert discover_overlays(dot_proj) == ()
    assert check_project(root_env=str(dot_proj), env_name=None).diagnostics == ()
    for bad_env in (".", ".prod", "prod."):
        with pytest.raises(YamtypeError) as exc_dot:
            load_config_ir(root_env=str(dot_proj), env_name=bad_env)
        assert [d.code for d in exc_dot.value.diagnostics] == ["E012"]

    # 2. discover_overlays works cleanly when config_root and base_files traverse a symlinked root
    real_proj = tmp_path / "real_proj"
    _write(real_proj / "config.yaml", "!yamtype\na: !int 1\n")
    _write(real_proj / "config.prod.yaml", "a: 2\n")
    link_proj = tmp_path / "link_proj"
    _symlink_or_skip(link_proj, real_proj, target_is_directory=True)
    linked_ovs = discover_overlays(link_proj, base_files=[link_proj / "config.yaml"])
    assert [p.name for p in linked_ovs] == ["config.prod.yaml"]

    # 3. Same-stem dual base files (app.yaml + app.yml) bind only to matching-extension overlays
    dual_proj = tmp_path / "dual"
    _write(dual_proj / "app.yaml", "!yamtype(app_yaml)\na: !int 1\n")
    _write(dual_proj / "app.yml", "!yamtype(app_yml)\nb: !int 2\n")
    _write(dual_proj / "app.prod.yaml", "a: 10\n")
    _write(dual_proj / "app.prod.yml", "b: 20\n")
    res_dual = check_project(root_env=str(dual_proj), env_name="prod", check_all_overlays=True)
    assert res_dual.diagnostics == ()
    loaded_dual = load_config_ir(root_env=str(dual_proj), env_name="prod")
    dual_top = {e.name: e for e in loaded_dual.root.entries}
    sec_a = dual_top["app_yaml"]
    sec_b = dual_top["app_yml"]
    assert isinstance(sec_a, SectionIR) and isinstance(sec_b, SectionIR)
    assert isinstance(sec_a.entries[0], LeafIR) and sec_a.entries[0].value == 10
    assert isinstance(sec_b.entries[0], LeafIR) and sec_b.entries[0].value == 20

    # 4. Relative !path in a nested overlay still resolves against project <root>
    nested_proj = tmp_path / "nested_path"
    _write(
        nested_proj / "src" / "pricing" / "promos.yaml",
        "!yamtype(promos)\ndata: !path data/base.csv\n",
    )
    _write(nested_proj / "src" / "pricing" / "promos.prod.yaml", "data: data/prod.csv\n")
    loaded_nested = load_config_ir(root_env=str(nested_proj), env_name="prod")
    promos_sec = loaded_nested.root.entries[0]
    assert isinstance(promos_sec, SectionIR)
    data_leaf = promos_sec.entries[0]
    assert isinstance(data_leaf, LeafIR)
    assert data_leaf.value == (nested_proj / "data" / "prod.csv").resolve()

    # 5. Case-insensitive FS guards (macOS APFS / Windows NTFS)
    probe_dir = tmp_path / "case_probe"
    probe_dir.mkdir()
    _write(probe_dir / "lower.txt", "x")
    is_case_insensitive = (probe_dir / "LOWER.TXT").is_file() and os.path.samefile(
        probe_dir / "lower.txt", probe_dir / "LOWER.TXT"
    )
    if is_case_insensitive:
        # 5a. Mixed-case YAMTYPE_ENV=PROD cannot bypass exclude = ["config.prod.yaml"]
        ex_proj = tmp_path / "ci_exclude"
        _write(ex_proj / ".yamtype", 'exclude = ["config.prod.yaml"]\n')
        _write(ex_proj / "config.yaml", "!yamtype\nx: !int 1\n")
        _write(ex_proj / "config.prod.yaml", "x: 999\n")
        with pytest.raises(YamtypeError) as exc_ex:
            load_config_ir(root_env=str(ex_proj), env_name="PROD")
        assert [d.code for d in exc_ex.value.diagnostics] == ["E012"]

        # 5b. Mixed-case YAMTYPE_ENV=PROD returns real on-disk path config.prod.yaml
        (ex_proj / ".yamtype").unlink()
        loaded_ci = load_config_ir(root_env=str(ex_proj), env_name="PROD")
        assert [p.name for p in loaded_ci.active_overlays] == ["config.prod.yaml"]

        # 5c. YAMTYPE_ENV=WORKER.PROD never misassigns app.worker.prod.yaml to app.yaml
        owner_proj = tmp_path / "ci_owner"
        _write(owner_proj / "app.yaml", "!yamtype(app)\nconcurrency: !int 1\n")
        _write(owner_proj / "app.worker.yaml", "!yamtype(worker)\nconcurrency: !int 4\n")
        _write(owner_proj / "app.worker.prod.yaml", "concurrency: 99\n")
        with pytest.raises(YamtypeError) as exc_owner:
            load_config_ir(root_env=str(owner_proj), env_name="WORKER.PROD")
        assert [d.code for d in exc_owner.value.diagnostics] == ["E012"]

        # 5d. Ambiguous mixed-case .yaml + .yml overlays reported by BOTH load and check_project
        amb_proj = tmp_path / "ci_ambig"
        _write(amb_proj / "config.yaml", "!yamtype\na: !int 1\n")
        _write(amb_proj / "config.prod.yaml", "a: 2\n")
        _write(amb_proj / "config.PROD.yml", "a: 3\n")
        with pytest.raises(YamtypeError) as exc_ci_amb:
            load_config_ir(root_env=str(amb_proj), env_name="prod")
        assert [d.code for d in exc_ci_amb.value.diagnostics] == ["E013"]

        res_ci_amb_env = check_project(
            root_env=str(amb_proj), env_name="prod", check_all_overlays=True
        )
        assert [d.code for d in res_ci_amb_env.diagnostics] == ["E013"]

        res_ci_amb_all = check_project(
            root_env=str(amb_proj), env_name=None, check_all_overlays=True
        )
        assert [d.code for d in res_ci_amb_all.diagnostics] == ["E013"]


def test_prefilter_streaming_chunk_boundaries_and_missing_newline_error(tmp_path: Path) -> None:
    # Chunk boundary splits across 4096 bytes with LF, CRLF, and CR-only line endings
    for body, expected in (
        (b"!yamtype\na: !int 1\n", True),
        (b"---\n!yamtype(ok)\na: !int 1\n", True),
        (b"--- !yamtype\na: !int 1\n", True),
        (b"%YAML 1.2\n---\n!yamtype\na: !int 1\n", True),
        (b"a: 1\n!yamtype\n", False),
        (b"  ---\n  !yamtype\n", False),
    ):
        for pad_len in (4088, 4094, 4095, 4096, 4098):
            for sep in (b"\n", b"\r\n", b"\r"):
                data = b"#" + b"x" * pad_len + sep + body
                assert _stream_has_yamtype_header(io.BytesIO(data)) is expected

    # Exact max_bytes boundary ending with !yamtype and no trailing newline
    exact = b"#" + b"x" * 90 + b"\n!yamtype"
    assert len(exact) == 100
    assert _stream_has_yamtype_header(io.BytesIO(exact), max_bytes=100) is True

    # Missing newline between !yamtype and first key produces clear E003 (without "None")
    _write(tmp_path / "bad_inline.yaml", "!yamtype a: !int 1\n")
    res = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res.diagnostics] == ["E003"]
    assert "None" not in res.diagnostics[0].message
    assert "newline" in res.diagnostics[0].message


def test_discover_overlays_respects_excluded_parent_dirs_and_preserves_leaf_metadata(
    tmp_path: Path,
) -> None:
    sub_base = _write(
        tmp_path / "sub" / "app.yaml",
        "!yamtype(app)\nitems: !list(int)\n  - 1\nsecret: !env(str) MY_SECRET\n",
    )
    _write(tmp_path / "sub" / "app.prod.yaml", "items:\n  - 10\n  - 20\nsecret: prod_literal\n")

    # Parent directory exclusion applies even when base_files is passed explicitly
    assert discover_overlays(tmp_path, base_files=[sub_base], exclude=("sub",)) == ()
    assert [p.name for p in discover_overlays(tmp_path, base_files=[sub_base])] == ["app.prod.yaml"]

    # Overlay preserves base_file/base_line, updates source_file/source_line to key line,
    # and retains env_var even when overriding an !env leaf with a literal value
    loaded = load_config_ir(root_env=str(tmp_path), env_name="prod")
    assert loaded.active_env == "prod"
    app_sec = loaded.root.entries[0]
    assert isinstance(app_sec, SectionIR)
    leaves = {e.name: e for e in app_sec.entries if isinstance(e, LeafIR)}
    assert leaves["items"].base_file == "sub/app.yaml"
    assert leaves["items"].base_line == 2
    assert leaves["items"].source_file == "sub/app.prod.yaml"
    assert leaves["items"].source_line == 1
    assert leaves["items"].overridden is True
    assert leaves["items"].value == (10, 20)

    assert leaves["secret"].base_file == "sub/app.yaml"
    assert leaves["secret"].base_line == 4
    assert leaves["secret"].source_file == "sub/app.prod.yaml"
    assert leaves["secret"].source_line == 4
    assert leaves["secret"].overridden is True
    assert leaves["secret"].env_var == "MY_SECRET"
    assert leaves["secret"].value == "prod_literal"


def test_unreadable_overlay_reports_e006_and_case_insensitive_exclude(tmp_path: Path) -> None:
    # 1. Unreadable regular overlay inside config_root surfaces E006 (not silent skip / E012)
    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() != 0:
        perm_proj = tmp_path / "perm_proj"
        _write_yt(perm_proj / "config.yaml", "x: !int 1\n")
        ov = _write(perm_proj / "config.prod.yaml", "x: 2\n")
        os.chmod(ov, 0o000)
        try:
            res_chk = check_project(root_env=str(perm_proj), env_name=None, check_all_overlays=True)
            assert [d.code for d in res_chk.diagnostics] == ["E006"]
            assert res_chk.diagnostics[0].file is not None
            assert res_chk.diagnostics[0].file.endswith("config.prod.yaml")

            with pytest.raises(YamtypeError) as exc_load:
                load_config_ir(root_env=str(perm_proj), env_name="prod")
            assert [d.code for d in exc_load.value.diagnostics] == ["E006"]
        finally:
            os.chmod(ov, 0o600)

    # 2. On case-insensitive filesystems, exclude matches on-disk dirs/files regardless of case
    probe = tmp_path / "ci_probe"
    probe.mkdir()
    _write(probe / "probe.txt", "ok")
    if (probe / "PROBE.TXT").is_file() and os.path.samefile(
        probe / "probe.txt", probe / "PROBE.TXT"
    ):
        ci_proj = tmp_path / "ci_exclude_case"
        _write(ci_proj / ".yamtype", 'exclude = ["ARCHIVE", "APP.PROD.YAML"]\n')
        _write(ci_proj / "app.yaml", "!yamtype(app)\nx: !int 1\n")
        _write(ci_proj / "archive" / "dup.yaml", "!yamtype(app)\nx: !int 2\n")
        _write(ci_proj / "app.prod.yaml", "x: 99\n")

        loaded = load_config_ir(root_env=str(ci_proj), env_name=None)
        assert [p.relative_to(loaded.root_path).as_posix() for p in loaded.config_files] == [
            "app.yaml"
        ]
        assert discover_overlays(ci_proj, exclude=("ARCHIVE", "APP.PROD.YAML")) == ()
        with pytest.raises(YamtypeError) as exc_ex:
            load_config_ir(root_env=str(ci_proj), env_name="prod")
        assert [d.code for d in exc_ex.value.diagnostics] == ["E012"]


def test_unresolved_symlinked_root_in_load_base_and_apply_overlay_and_leaf_source_property(
    tmp_path: Path,
) -> None:
    from yamtype._grammar import IntSpec
    from yamtype._loader import _apply_overlay_file, _load_base_file
    from yamtype._validator import NodeContext

    real_proj = tmp_path / "real_proj"
    _write(real_proj / "sub" / "app.yaml", "!yamtype(app)\nx: !int 1\n")
    _write(real_proj / "sub" / "app.prod.yaml", "x: 42\n")

    # Kubernetes ..data symlink inside the real project
    snap = real_proj / "..2027_01_01"
    _write(snap / "k8s.yaml", "!yamtype(k8s)\nport: !int 8080\n")
    _symlink_or_skip(real_proj / "..data", "..2027_01_01", target_is_directory=True)
    _symlink_or_skip(real_proj / "k8s.yaml", "..data/k8s.yaml")

    link_proj = tmp_path / "link_proj"
    _symlink_or_skip(link_proj, real_proj, target_is_directory=True)

    # _load_base_file and _apply_overlay_file handle unresolved symlinked roots cleanly
    parsed, base_diags = _load_base_file(link_proj / "sub" / "app.yaml", link_proj)
    assert base_diags == []
    assert parsed is not None
    assert parsed.rel_path == "sub/app.yaml"
    base_leaf = parsed.section.entries[0]
    assert isinstance(base_leaf, LeafIR)
    assert base_leaf.source == "sub/app.yaml:2"

    merged, ov_diags = _apply_overlay_file(
        parsed.section,
        link_proj / "sub" / "app.prod.yaml",
        link_proj,
        base_rel_path=parsed.rel_path,
    )
    assert ov_diags == []
    ov_leaf = merged.entries[0]
    assert isinstance(ov_leaf, LeafIR)
    assert ov_leaf.value == 42
    assert ov_leaf.source_file == "sub/app.prod.yaml"
    assert ov_leaf.source_line == 1
    assert ov_leaf.source == "sub/app.prod.yaml:1"
    assert ov_leaf.base_file == "sub/app.yaml"

    # K8s ..data symlink accessed through symlinked root retains logical filename
    parsed_k8s, k8s_diags = _load_base_file(link_proj / "k8s.yaml", link_proj)
    assert k8s_diags == []
    assert parsed_k8s is not None
    assert parsed_k8s.rel_path == "k8s.yaml"

    # rel_posix_under_root: unresolved root, .. segments, escaping symlink dir, trailing ..
    from yamtype._discovery import rel_posix_under_root

    assert rel_posix_under_root(real_proj / "sub" / "app.yaml", link_proj) == "sub/app.yaml"
    assert (
        rel_posix_under_root(real_proj / "sub" / ".." / "sub" / "app.yaml", link_proj)
        == "sub/app.yaml"
    )
    assert rel_posix_under_root(real_proj / "sub" / "..", real_proj) == ".."
    outside_dir = tmp_path / "outside_dir"
    _write(outside_dir / "evil.yaml", "!yamtype\nx: !int 1\n")
    _symlink_or_skip(real_proj / "esc_dir", outside_dir, target_is_directory=True)
    assert rel_posix_under_root(real_proj / "esc_dir" / "evil.yaml", real_proj) == "evil.yaml"
    assert (
        rel_posix_under_root(real_proj / "esc_dir" / "missing" / "evil.yaml", real_proj)
        == "evil.yaml"
    )

    # LeafIR.source derived property edge cases (no line, no file)
    dummy_ctx = NodeContext(None, None, None, "a", "!int")
    leaf_no_line = LeafIR("a", ("a",), IntSpec(), "!int", 1, None, dummy_ctx, source_file="f.yaml")
    assert leaf_no_line.source == "f.yaml"
    leaf_no_file = LeafIR("a", ("a",), IntSpec(), "!int", 1, None, dummy_ctx)
    assert leaf_no_file.source is None
