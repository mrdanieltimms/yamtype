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
    discover_overlays_by_base,
    discover_yamtype_files,
    find_config_root,
    load_config_ir,
)


def _all_overlays(
    config_root: Path,
    *,
    base_files: list[Path] | None = None,
    exclude: tuple[str, ...] = (),
) -> tuple[Path, ...]:
    bases = (
        tuple(base_files)
        if base_files is not None
        else discover_yamtype_files(config_root, exclude=exclude)
    )
    by_base, _ = discover_overlays_by_base(config_root, bases, exclude=exclude)
    return tuple(sorted((ov for ovs in by_base.values() for ov in ovs), key=lambda p: p.as_posix()))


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
    assert vals["tags"] == ["prod-only"]
    assert type(vals["tags"]) is list
    assert vals["limits"] == {"cpu": 16}
    assert type(vals["limits"]) is dict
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

    discovered = _all_overlays(k8s_root)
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
    assert _all_overlays(dot_proj) == ()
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
    linked_ovs = _all_overlays(link_proj, base_files=[link_proj / "config.yaml"])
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
    assert _all_overlays(tmp_path, base_files=[sub_base], exclude=("sub",)) == ()
    assert [p.name for p in _all_overlays(tmp_path, base_files=[sub_base])] == ["app.prod.yaml"]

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
    assert leaves["items"].value == [10, 20]
    assert type(leaves["items"].value) is list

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
        assert _all_overlays(ci_proj, exclude=("ARCHIVE", "APP.PROD.YAML")) == ()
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


def test_pruning_dot_dirs_venvs_site_packages_subprojects_tests_and_mlruns(
    tmp_path: Path,
) -> None:
    # Real project located inside a dot-folder itself must still work cleanly
    proj = tmp_path / ".hidden_project"
    _write(proj / "pyproject.toml", '[project]\nname = "main"\n')
    _write(proj / "config.yaml", "!yamtype(app)\nname: !str real\n")

    # 1. Dot-folders: JupyterLab checkpoints, .claude/worktrees, .github, etc.
    _write(proj / ".ipynb_checkpoints" / "config-checkpoint.yaml", "!yamtype(app)\nname: !str cp\n")
    _write(
        proj / ".claude" / "worktrees" / "feat" / "config.yaml", "!yamtype(app)\nname: !str wt\n"
    )
    _write(proj / ".custom_hidden" / "dup.yaml", "!yamtype(app)\nname: !str hidden\n")

    # 2. Venvs of arbitrary name: pyvenv.cfg, conda-meta, bin/activate, and standalone site-packages
    _write(proj / "env" / "pyvenv.cfg", "home = /usr/bin\n")
    _write(
        proj / "env" / "lib" / "python3.11" / "site-packages" / "pkg" / "config.yaml",
        "!yamtype(app)\nname: !str venv_dup\n",
    )
    _write(proj / "env" / "stray.yaml", "!yamtype(app)\nname: !str venv_root_dup\n")

    (proj / "conda_env" / "conda-meta").mkdir(parents=True)
    _write(proj / "conda_env" / "config.yaml", "!yamtype(app)\nname: !str conda_dup\n")

    _write(proj / "legacy_venv" / "bin" / "activate", "# activate\n")
    _write(proj / "legacy_venv" / "config.yaml", "!yamtype(app)\nname: !str legacy_dup\n")

    _write(proj / "win_venv" / "Scripts" / "activate.bat", "@echo off\n")
    _write(proj / "win_venv" / "config.yaml", "!yamtype(app)\nname: !str win_venv_dup\n")

    _write(
        proj / "vendor" / "site-packages" / "pkg" / "config.yaml",
        "!yamtype(app)\nname: !str sp_dup\n",
    )
    _write(
        proj / "vendor" / "dist-packages" / "pkg" / "config.yaml",
        "!yamtype(app)\nname: !str dp_dup\n",
    )

    # 3. Subfolders with their own pyproject.toml, .yamtype, or .git (worktree / nested repo)
    _write(proj / "services" / "billing" / "pyproject.toml", '[project]\nname = "billing"\n')
    _write(proj / "services" / "billing" / "config.yaml", "!yamtype(app)\nname: !str sub_py\n")

    _write(proj / "subapp" / ".yamtype", "")
    _write(proj / "subapp" / "config.yaml", "!yamtype(app)\nname: !str sub_rc\n")

    _write(proj / "worktrees" / "branch1" / ".git", "gitdir: ../../.git/worktrees/branch1\n")
    _write(proj / "worktrees" / "branch1" / "config.yaml", "!yamtype(app)\nname: !str wt2\n")

    # 4. Test fixtures under tests/ and nested */tests/
    _write(proj / "tests" / "fixtures" / "sample.yaml", "!yamtype(fixture_leak)\nx: !int 1\n")
    _write(proj / "src" / "pkg" / "tests" / "case.yaml", "!yamtype(nested_leak)\nx: !int 2\n")

    # 5. MLflow mlruns/ & mlartifacts/, and Weights & Biases wandb/
    _write(proj / "mlruns" / "0" / "run1" / "config.yaml", "!yamtype(ml_leak)\nx: !int 3\n")
    _write(
        proj / "mlartifacts" / "0" / "run1" / "config.yaml",
        "!yamtype(mlart_leak)\nx: !int 4\n",
    )
    _write(proj / "wandb" / "run-1" / "files" / "config.yaml", "!yamtype(wb_leak)\nx: !int 5\n")
    assert {"mlruns", "mlartifacts", "wandb"}.issubset(DEFAULT_PRUNED_DIRS)

    loaded = load_config_ir(root_env=str(proj), env_name=None)
    assert [p.relative_to(loaded.root_path).as_posix() for p in loaded.config_files] == [
        "config.yaml"
    ]
    assert [e.name for e in loaded.root.entries] == ["app"]
    # Sub-projects with own pyproject.toml/.yamtype are recorded (not .git worktrees or venvs)
    res_pruned = check_project(root_env=str(proj), env_name=None)
    assert res_pruned.diagnostics == ()
    assert res_pruned.skipped_subprojects == ("services/billing", "subapp")

    # A normal non-venv folder named `env/` (no pyvenv.cfg / conda-meta / activate) IS scanned
    proj_non_venv = tmp_path / "non_venv_env_dir"
    _write(proj_non_venv / "env" / "flags.yaml", "!yamtype(flags)\nenabled: !bool true\n")
    loaded_nv = load_config_ir(root_env=str(proj_non_venv), env_name=None)
    assert [p.relative_to(loaded_nv.root_path).as_posix() for p in loaded_nv.config_files] == [
        "env/flags.yaml"
    ]


def test_include_setting_scoping_opt_in_dedup_and_security(tmp_path: Path) -> None:
    proj = tmp_path / "inc_proj"
    _write(proj / "root_ignored.yaml", "!yamtype(ignored)\nx: !int 1\n")
    _write(proj / "configs" / "app.yaml", "!yamtype(app)\nport: !int 8000\n")
    _write(proj / "configs" / "app.prod.yaml", "port: 9000\n")
    _write(proj / "configs" / "sub" / "extra.yaml", "!yamtype(extra)\nok: !bool true\n")
    _write(proj / "src" / "pricing" / "promos.yaml", "!yamtype(promos)\nbogof: !bool true\n")
    _write(proj / "tests" / "e2e_cfg" / "e2e.yaml", "!yamtype(e2e)\nflag: !bool true\n")
    _write(proj / "subpkg" / "pyproject.toml", '[project]\nname = "sub"\n')
    _write(proj / "subpkg" / "sub.yaml", "!yamtype(subpkg)\nn: !int 7\n")

    # include restricts scanning, opts into tests/e2e_cfg & subpkg, deduplicates overlap,
    # and respects exclude
    _write(
        proj / ".yamtype",
        'include = ["configs", "configs/sub", "src/pricing/promos.yaml", '
        '"tests/e2e_cfg", "subpkg"]\n'
        'exclude = ["configs/sub/extra.yaml"]\n',
    )
    loaded = load_config_ir(root_env=str(proj), env_name="prod")
    rels = [p.relative_to(loaded.root_path).as_posix() for p in loaded.config_files]
    assert rels == [
        "configs/app.yaml",
        "src/pricing/promos.yaml",
        "subpkg/sub.yaml",
        "tests/e2e_cfg/e2e.yaml",
    ]
    assert check_project(root_env=str(proj), env_name="prod").skipped_subprojects == ()
    top = {e.name: e for e in loaded.root.entries}
    assert set(top.keys()) == {"app", "promos", "subpkg", "e2e"}
    app_sec = top["app"]
    assert isinstance(app_sec, SectionIR)
    assert isinstance(app_sec.entries[0], LeafIR) and app_sec.entries[0].value == 9000

    # Missing include path -> E006
    _write(proj / ".yamtype", 'include = ["configs", "does_not_exist"]\n')
    with pytest.raises(YamtypeError) as exc_missing:
        load_config_ir(root_env=str(proj), env_name=None)
    assert [d.code for d in exc_missing.value.diagnostics] == ["E006"]

    # Escaping symlink in include -> E006
    outside = tmp_path / "outside_inc"
    _write(outside / "secret.yaml", "!yamtype(esc)\nx: !int 1\n")
    _symlink_or_skip(proj / "linked_out", outside, target_is_directory=True)
    _write(proj / ".yamtype", 'include = ["linked_out"]\n')
    with pytest.raises(YamtypeError) as exc_esc:
        load_config_ir(root_env=str(proj), env_name=None)
    assert [d.code for d in exc_esc.value.diagnostics] == ["E006"]

    # Symlink loop in include -> E006
    _symlink_or_skip(proj / "inc_loop", "inc_loop")
    _write(proj / ".yamtype", 'include = ["inc_loop"]\n')
    with pytest.raises(YamtypeError) as exc_loop:
        load_config_ir(root_env=str(proj), env_name=None)
    assert [d.code for d in exc_loop.value.diagnostics] == ["E006"]

    # FIFO in include -> E006
    if hasattr(os, "mkfifo"):
        os.mkfifo(proj / "inc_fifo")
        _write(proj / ".yamtype", 'include = ["inc_fifo"]\n')
        with pytest.raises(YamtypeError) as exc_fifo:
            load_config_ir(root_env=str(proj), env_name=None)
        assert [d.code for d in exc_fifo.value.diagnostics] == ["E006"]

    # Non-YAML regular file in include -> E006 (prevents silent typo like app.ymal)
    _write(proj / "configs" / "app.ymal", "!yamtype(typo)\nx: !int 1\n")
    _write(proj / ".yamtype", 'include = ["configs/app.yaml", "configs/app.ymal"]\n')
    with pytest.raises(YamtypeError) as exc_non_yaml:
        load_config_ir(root_env=str(proj), env_name=None)
    assert [d.code for d in exc_non_yaml.value.diagnostics] == ["E006"]
    assert ".yaml" in exc_non_yaml.value.diagnostics[0].message
    (proj / "configs" / "app.ymal").unlink()

    # Symlinked directory in include respects exclude for base files, subdirs, AND overlays
    sym_proj = tmp_path / "inc_sym_exclude"
    _write(sym_proj / "real_cfgs" / "keep.yaml", "!yamtype(keep)\nx: !int 1\n")
    _write(sym_proj / "real_cfgs" / "keep.prod.yaml", "x: 99\n")
    _write(sym_proj / "real_cfgs" / "skip.yaml", "!yamtype(skip)\ny: !int 2\n")
    _write(sym_proj / "real_cfgs" / "sub" / "nested.yaml", "!yamtype(nested)\nz: !int 3\n")
    _symlink_or_skip(sym_proj / "linked_cfgs", "real_cfgs", target_is_directory=True)
    _write(
        sym_proj / ".yamtype",
        'include = ["linked_cfgs"]\n'
        'exclude = ["linked_cfgs/skip.yaml", "linked_cfgs/sub", "linked_cfgs/keep.prod.yaml"]\n',
    )
    loaded_sym = load_config_ir(root_env=str(sym_proj), env_name=None)
    assert [e.name for e in loaded_sym.root.entries] == ["keep"]
    # Excluded overlay under linked_cfgs must also be excluded
    with pytest.raises(YamtypeError) as exc_ov_ex:
        load_config_ir(root_env=str(sym_proj), env_name="prod")
    assert [d.code for d in exc_ov_ex.value.diagnostics] == ["E012"]

    # File-level exclude on a leaf symlink must NOT exclude the real target file
    leaf_sym_proj = tmp_path / "leaf_sym_exclude"
    _write(leaf_sym_proj / "real.yaml", "!yamtype(real)\nx: !int 1\n")
    _symlink_or_skip(leaf_sym_proj / "alias.yaml", "real.yaml")
    _write(leaf_sym_proj / ".yamtype", 'exclude = ["alias.yaml"]\n')
    loaded_leaf_sym = load_config_ir(root_env=str(leaf_sym_proj), env_name=None)
    assert [p.name for p in loaded_leaf_sym.config_files] == ["real.yaml"]

    # Case-insensitive duplicate include spellings deduplicate cleanly on macOS/Windows
    probe = tmp_path / "inc_ci_probe"
    _write(probe / "a.txt", "1")
    if (probe / "A.TXT").is_file() and os.path.samefile(probe / "a.txt", probe / "A.TXT"):
        _write(proj / ".yamtype", 'include = ["Configs", "configs"]\n')
        loaded_ci = load_config_ir(root_env=str(proj), env_name=None)
        assert [p.relative_to(loaded_ci.root_path).as_posix() for p in loaded_ci.config_files] == [
            "configs/app.yaml",
            "configs/sub/extra.yaml",
        ]


def test_near_miss_header_warnings_and_chunk_boundaries(tmp_path: Path) -> None:
    from yamtype._discovery import _inspect_header_stream

    proj = tmp_path / "near_miss"
    _write(proj / "config.yaml", "!yamtype\nok: !bool true\n")

    # Realistic near-miss typos emit W001 warnings with exact line, col, and tag
    _write(proj / "typo1.yaml", "!yamltype(promos)\nbogof: !bool true\n")
    _write(proj / "typo2.yaml", "# comment\n---\n!YAMTYPE\nx: !int 1\n")
    _write(proj / "typo3.yaml", "--- !yam_type(billing)\nx: !int 1\n")
    _write(proj / "typo4.yaml", "!!yamtype\nx: !int 1\n")
    _write(proj / "typo5.yaml", "!yamtpye(ml)\nx: !int 1\n")
    _write(proj / "typo6.yaml", "!ymltype\nx: !int 1\n")

    # Unrelated YAML root tags must NOT emit false-positive warnings
    _write(proj / "plain1.yaml", "!config\na: 1\n")
    _write(proj / "plain2.yaml", "!include other.yaml\n")
    _write(proj / "plain3.yaml", "!Ref MyBucket\n")
    _write(proj / "plain4.yaml", "!mytype\na: 1\n")
    _write(proj / "plain5.yaml", "!!map\na: 1\n")
    _write(proj / "plain6.yaml", "!<tag:yaml.org,2002:map>\na: 1\n")

    # Near-miss inside pruned dirs (tests/, .ipynb_checkpoints/) must NOT warn
    _write(proj / "tests" / "typo_in_tests.yaml", "!yamltype(ignored)\nx: !int 1\n")
    _write(proj / ".ipynb_checkpoints" / "typo_cp.yaml", "!yamltype(ignored)\nx: !int 1\n")

    res = check_project(root_env=str(proj), env_name=None, check_all_overlays=True)
    assert res.diagnostics == ()
    by_name = {Path(w.file or "").name: w for w in res.warnings}
    assert set(by_name.keys()) == {
        "typo1.yaml",
        "typo2.yaml",
        "typo3.yaml",
        "typo4.yaml",
        "typo5.yaml",
        "typo6.yaml",
    }
    assert all(w.code == "W001" for w in res.warnings)
    assert (by_name["typo1.yaml"].line, by_name["typo1.yaml"].col, by_name["typo1.yaml"].tag) == (
        1,
        1,
        "!yamltype(promos)",
    )
    assert (by_name["typo2.yaml"].line, by_name["typo2.yaml"].col, by_name["typo2.yaml"].tag) == (
        3,
        1,
        "!YAMTYPE",
    )
    assert (by_name["typo3.yaml"].line, by_name["typo3.yaml"].col, by_name["typo3.yaml"].tag) == (
        1,
        5,
        "!yam_type(billing)",
    )

    # Overlay file carrying a near-miss tag gets E008 (NOT duplicate W001)
    ov_proj = tmp_path / "ov_near_miss"
    _write(ov_proj / "config.yaml", "!yamtype\na: !int 1\n")
    _write(ov_proj / "config.prod.yaml", "!yamltype\na: 2\n")
    res_ov = check_project(root_env=str(ov_proj), env_name=None, check_all_overlays=True)
    assert [d.code for d in res_ov.diagnostics] == ["E008"]
    assert res_ov.warnings == ()

    # Zero valid !yamtype files + near-miss file mentions typo in FileNotFoundError
    only_typo = tmp_path / "only_typo"
    _write(only_typo / "promos.yaml", "!yamltype(promos)\nbogof: !bool true\n")
    with pytest.raises(FileNotFoundError, match=r"promos\.yaml:1.*!yamltype\(promos\)"):
        load_config_ir(root_env=str(only_typo), env_name=None)

    # Streaming chunk boundary splits right across 4096 bytes preserve exact line, col, and tag
    for pad_len in (4088, 4092, 4094, 4095, 4096, 4098):
        for sep in (b"\n", b"\r\n", b"\r"):
            data = b"#" + b"x" * pad_len + sep + b"  !yamltype(promos)\na: !int 1\n"
            insp = _inspect_header_stream(io.BytesIO(data))
            assert insp.kind == "near_miss"
            assert insp.tag == "!yamltype(promos)"
            assert insp.line == 2
            assert insp.col == 3

    # Long whitespace after `---` across chunk boundaries preserves exact 1-based column
    long_doc_start = b"---" + b" " * 5000 + b"!yamltype(promos)\na: !int 1\n"
    insp_long = _inspect_header_stream(io.BytesIO(long_doc_start))
    assert insp_long == ("near_miss", "!yamltype(promos)", 1, 5004)

    # Adversarial binary / invalid UTF-8 / no-trailing-newline streams never crash
    assert _inspect_header_stream(io.BytesIO(b"!\xff\xfe\x80\n")).kind == "plain"
    insp_utf8 = _inspect_header_stream(io.BytesIO(b"!yamltype(caf\xc3\xa9)"))
    assert insp_utf8 == ("near_miss", "!yamltype(café)", 1, 1)
    insp_bad_utf8 = _inspect_header_stream(io.BytesIO(b"!yamltype(\xff)"))
    assert insp_bad_utf8.kind == "near_miss"
    assert insp_bad_utf8.line == 1 and insp_bad_utf8.col == 1

    # Near-miss inside single-file `include` still reports hint in FileNotFoundError and W001
    inc_nm = tmp_path / "inc_near_miss"
    _write(inc_nm / "good.yaml", "!yamtype\nx: !int 1\n")
    _write(inc_nm / "typo.yaml", "!yamltype(promos)\nbogof: !bool true\n")
    _write(inc_nm / ".yamtype", 'include = ["good.yaml", "typo.yaml"]\n')
    res_inc_nm = check_project(root_env=str(inc_nm), env_name=None, check_all_overlays=True)
    assert res_inc_nm.diagnostics == ()
    assert [w.code for w in res_inc_nm.warnings] == ["W001"]
    assert res_inc_nm.warnings[0].tag == "!yamltype(promos)"


def test_allowed_environments_setting_catches_typos_e014(tmp_path: Path) -> None:
    proj = tmp_path / "envs_proj"
    _write(proj / "pyproject.toml", '[tool.yamtype]\nenvironments = ["dev", "staging", "prod"]\n')
    _write(proj / "config.yaml", "!yamtype\nmodel:\n  lr: !float 0.1\n")
    _write(proj / "config.prod.yaml", "model:\n  lr: 0.01\n")

    # Valid environment passes check and load
    assert (
        check_project(root_env=str(proj), env_name="prod", check_all_overlays=True).diagnostics
        == ()
    )
    loaded = load_config_ir(root_env=str(proj), env_name="prod")
    model_sec = loaded.root.entries[0]
    assert isinstance(model_sec, SectionIR)
    assert isinstance(model_sec.entries[0], LeafIR) and model_sec.entries[0].value == 0.01

    # Typo overlay filename `config.prdo.yaml` fails check_project with E014 and suggestion
    _write(proj / "config.prdo.yaml", "model:\n  lr: 0.02\n")
    res_typo = check_project(root_env=str(proj), env_name=None, check_all_overlays=True)
    assert [d.code for d in res_typo.diagnostics] == ["E014"]
    assert "prdo" in res_typo.diagnostics[0].message
    assert "did you mean 'prod'?" in res_typo.diagnostics[0].message

    # Selecting unlisted env `YAMTYPE_ENV=prdo` fails with E014 even when file exists on disk
    with pytest.raises(YamtypeError) as exc_env:
        load_config_ir(root_env=str(proj), env_name="prdo")
    assert [d.code for d in exc_env.value.diagnostics] == ["E014"]
    assert "did you mean 'prod'?" in exc_env.value.diagnostics[0].message

    # Wrong-case active env `YAMTYPE_ENV=PROD` is also caught as E014 (even on case-insensitive FS)
    with pytest.raises(YamtypeError) as exc_case:
        load_config_ir(root_env=str(proj), env_name="PROD")
    assert [d.code for d in exc_case.value.diagnostics] == ["E014"]
    assert "did you mean 'prod'?" in exc_case.value.diagnostics[0].message
    (proj / "config.prdo.yaml").unlink()

    # Empty `environments = []` forbids all overlays
    _write(proj / ".yamtype", "environments = []\n")
    res_empty = check_project(root_env=str(proj), env_name=None, check_all_overlays=True)
    assert [d.code for d in res_empty.diagnostics] == ["E014"]
    with pytest.raises(YamtypeError) as exc_empty:
        load_config_ir(root_env=str(proj), env_name="prod")
    assert [d.code for d in exc_empty.value.diagnostics] == ["E014"]


def test_reserved_top_level_names_reload_and_to_dict(tmp_path: Path) -> None:
    _write(
        tmp_path / "config.yaml",
        """!yamtype
reload: !bool true
to_dict: !bool false
app:
  reload: !bool true
  to_dict: !str custom
""",
    )
    res = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res.diagnostics] == ["E004", "E004"]

    for reserved in ("reload", "to_dict"):
        _write(tmp_path / "config.yaml", f"!yamtype({reserved})\nx: !int 1\n")
        res_mount = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res_mount.diagnostics] == ["E004"]


def test_unlisted_overlay_blocks_loading_and_check_with_environments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "proj"
    _write(proj / ".yamtype", 'environments = ["dev", "prod"]\n')
    _write(proj / "config.yaml", "!yamtype\na: !int 1\n")
    _write(proj / "config.prdo.yaml", "a: 2\n")
    _write(proj / "promos.yaml", "!yamtype(promos)\nb: !int 1\n")
    _write(proj / "promos.prod.yaml", "b: 2\n")

    # Active env loading rejects unlisted sibling overlay even when another file matches prod
    with pytest.raises(YamtypeError) as exc:
        load_config_ir(root_env=str(proj), env_name="prod")
    assert [d.code for d in exc.value.diagnostics] == ["E014"]
    assert "config.prdo.yaml" in exc.value.diagnostics[0].message

    # check_project catches E014 without duplicates for both CLI (check_all=True) and yp.check()
    for check_all in (True, False):
        res_prod = check_project(root_env=str(proj), env_name="prod", check_all_overlays=check_all)
        assert [d.code for d in res_prod.diagnostics] == ["E014"]
        res_base = check_project(root_env=str(proj), env_name=None, check_all_overlays=check_all)
        assert [d.code for d in res_base.diagnostics] == ["E014"]

    # Runtime yp.check() catches E014 both with YAMTYPE_ENV=prod and with YAMTYPE_ENV unset
    import yamtype as yp

    monkeypatch.setenv("YAMTYPE_ROOT", str(proj))
    for env_val in ("prod", None):
        if env_val is None:
            monkeypatch.delenv("YAMTYPE_ENV", raising=False)
        else:
            monkeypatch.setenv("YAMTYPE_ENV", env_val)
        with pytest.raises(YamtypeError) as exc_yp:
            yp.check()
        assert [d.code for d in exc_yp.value.diagnostics] == ["E014"]

    # Base-only load_config_ir (used by yamtype sync / no active overlay) does not scan overlays
    assert load_config_ir(root_env=str(proj), env_name=None).active_overlays == ()


def test_e006_and_e003_tag_syntax_hints_without_false_positives(tmp_path: Path) -> None:
    hinted_e006_cases = [
        ("!yamtype\nmodel:\n  lr: !float(0.0, 1.0) 0.5\n", "';' instead of ','"),
        ("!yamtype\nmodel:\n  name: !enum(a, b) a\n", "';' instead of ','"),
        ("!yamtype\nlimits: !dict(str, int)\n  cpu: 4\n", "';' instead of ','"),
        ("!yamtype\nmodel:\n  note: !str ? null\n", "write '?' directly after the tag"),
        ("!yamtype\r\nmodel:\r\n  lr: !float(0.0;1.0) ? null\r\n", "write '?' directly"),
        ("!yamtype\nflow: {a: !str ? null}\n", "write '?' directly after the tag"),
        ('!yamtype\nflow: {"a":!str ? null}\n', "write '?' directly after the tag"),
        ("!yamtype\nxs: [!str ? null]\n", "write '?' directly after the tag"),
        (
            "!yamtype\nu: !env(url;default=https://example.com/a?x=1) ? null\n",
            "write '?' directly after the tag",
        ),
        ("!yamtype\nu: !env(str;default=it's) ? null\n", "write '?' directly after the tag"),
        ('!yamtype\ns: !str "a\u2028b"\nnote: !str ? null\n', "write '?' directly after the tag"),
        ('!yamtype\ns: !str "a\x85b"\nnote: !str ? null\n', "write '?' directly after the tag"),
        ("!yamtype\nxs: !list(str)[a, b]\n", "space between a !tag and flow collections"),
        ("!yamtype\na: !env(str;default=a]b) VAR\n", "cannot contain '[', ']', '{', or '}'"),
        ("!yamtype\na: !env(str;default=a}b) VAR\n", "cannot contain '[', ']', '{', or '}'"),
        ("!yamtype\na: !env(str;default=hello!) MY_VAR\n", "encode '!' as '%21'"),
        ("!yamtype\nlimits: !dict(str; int)\n  cpu: 4\n", "cannot contain spaces"),
        ("!yamtype\nlimits: !dict(str; int)?\n  cpu: 4\n", "cannot contain spaces"),
        ("!yamtype\nlimits: !dict(enum(a;b); int)\n  a: 1\n", "cannot contain spaces"),
        ("!yamtype\nlimits: !dict(str; list(int; min=1))\n  a: [1]\n", "cannot contain spaces"),
        ('!yamtype\n"limits": !dict(str; int)\n  cpu: 4\n', "cannot contain spaces"),
        ("!yamtype\nitems:\n  - limits: !dict(str; int)\n      cpu: 4\n", "cannot contain spaces"),
        ("!yamtype\nlimits: !dict(str; int)\n  # comment\n  cpu: 4\n", "cannot contain spaces"),
    ]
    for yaml_text, expected_hint in hinted_e006_cases:
        (tmp_path / "config.yaml").write_bytes(yaml_text.encode("utf-8"))
        res = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res.diagnostics] == ["E006"], f"Failed on {yaml_text!r}"
        assert "(hint:" in res.diagnostics[0].message, res.diagnostics[0].message
        assert expected_hint in res.diagnostics[0].message, res.diagnostics[0].message

    # Space or flow-comma inside inline parens emits E003 with ';' and spaces hint
    _write(tmp_path / "config.yaml", "!yamtype\nlr: !float(0.0; 1.0) 0.5\n")
    res_e003 = check_project(root_env=str(tmp_path), env_name=None)
    assert [d.code for d in res_e003.diagnostics] == ["E003"]
    assert "cannot contain spaces" in res_e003.diagnostics[0].message

    _write(tmp_path / "config.yaml", "!yamtype\nm: {lr: !float(0.0,1.0) 0.5}\n")
    res_flow_comma = check_project(root_env=str(tmp_path), env_name=None)
    assert res_flow_comma.diagnostics[0].code == "E003"
    assert "';' instead of ','" in res_flow_comma.diagnostics[0].message

    # Unrelated YAML syntax errors must NOT emit misleading tag hints
    unrelated_e006_cases = [
        "!yamtype\na: [unclosed\n",
        "!yamtype\na: !list(int) [1, 2\n",
        "!yamtype\na: ? b\n",
        '!yamtype\na: !str "ok"\nb: ? c\n',
        '!yamtype\nnote: "hello !str" ? null\n',
        "!yamtype\nnote: 'hello !str' ? null\n",
        "!yamtype\nnote: !str? ? null\n",
        '!yamtype\na: "hello!"\n  bad: 1\n',
        '!yamtype\nnote: !str "use !dict(str; int)"\n  bad: 1\n',
        '!yamtype\nnote: !str "ok"  # !dict(str; int)\n  bad: 1\n',
        "!yamtype\ndoc: |\n  foo: !dict(str; int)\nbad: : 1\n",
        "!yamtype\nitems:\n  - |\n    foo: !dict(str; int)\nbad: : 1\n",
        "!yamtype\n# comment with !tag\na: [unclosed\n",
    ]
    for yaml_text in unrelated_e006_cases:
        _write(tmp_path / "config.yaml", yaml_text)
        res = check_project(root_env=str(tmp_path), env_name=None)
        assert [d.code for d in res.diagnostics] == ["E006"], f"Failed on {yaml_text!r}"
        assert "(hint:" not in res.diagnostics[0].message, (
            f"Unexpected hint on {yaml_text!r}: {res.diagnostics[0].message}"
        )
