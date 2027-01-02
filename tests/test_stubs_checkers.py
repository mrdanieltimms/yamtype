from __future__ import annotations

import ast
import itertools
import os
import shutil
import subprocess
import sys
import venv
import zipfile
from pathlib import Path

import pytest

from yamtype._loader import load_config_ir
from yamtype._stubs import (
    VenvMismatchError,
    _escape_docstring,
    check_venv_match,
    generate_stub,
    sync_stubs,
)

_SRC_PKG = Path(__file__).resolve().parent.parent / "src" / "yamtype"
_VENV_BIN = Path(sys.executable).parent


def _tool(name: str) -> str:
    found = shutil.which(name, path=str(_VENV_BIN)) or shutil.which(name)
    assert found is not None, f"Required tool {name!r} not found"
    return found


def _create_isolated_venv(base_dir: Path) -> tuple[Path, Path, Path]:
    """Create a real PEP 561 venv with yamtype copied into its site-packages."""
    venv_dir = base_dir / "venv"
    venv.create(venv_dir, symlinks=(os.name != "nt"), with_pip=False)
    py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    site_packages = venv_dir / "lib" / py_ver / "site-packages"
    if not site_packages.is_dir():
        site_packages = venv_dir / "Lib" / "site-packages"
    pkg_dir = site_packages / "yamtype"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    for item in _SRC_PKG.iterdir():
        if item.is_file() and item.name != "__init__.pyi":
            shutil.copy2(item, pkg_dir / item.name)
    vpy = venv_dir / "bin" / "python"
    if not vpy.is_file():
        vpy = venv_dir / "Scripts" / "python.exe"
    return venv_dir, vpy, pkg_dir


def _run_checkers(
    work_dir: Path,
    venv_dir: Path,
    vpy: Path,
    target_file: str,
    *,
    strict: bool = False,
) -> dict[str, tuple[int, str]]:
    env = dict(os.environ)
    env["VIRTUAL_ENV"] = str(venv_dir)
    env.pop("PYTHONPATH", None)
    env.pop("MYPYPATH", None)
    if strict:
        (work_dir / "pyrightconfig.json").write_text(
            '{"typeCheckingMode": "strict"}\n', encoding="utf-8"
        )
    mypy_cmd = [
        _tool("mypy"),
        *(["--strict"] if strict else []),
        "--python-executable",
        str(vpy),
        "--no-incremental",
        f"--cache-dir={os.devnull}",
        target_file,
    ]
    commands = {
        "pyright-strict" if strict else "pyright": [
            _tool("pyright"),
            "--pythonpath",
            str(vpy),
            target_file,
        ],
        "mypy-strict" if strict else "mypy": mypy_cmd,
        "ty": [_tool("ty"), "check", "--python", str(vpy), target_file],
    }
    results: dict[str, tuple[int, str]] = {}
    for name, cmd in commands.items():
        proc = subprocess.run(
            cmd,
            cwd=work_dir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        results[name] = (proc.returncode, (proc.stdout + "\n" + proc.stderr).strip())
    return results


@pytest.mark.parametrize(
    "raw",
    [
        r"C:\users\name",
        r"trailing backslash\\",
        'contains """ triple quotes',
        'ends with single "',
        'ends with two ""',
        'ends with three """',
        'ends with four """"',
        'backslash then quote \\"',
        "line1\nline2\nC:\\tmp\\path",
    ],
)
def test_docstring_escaping_roundtrips_via_ast(raw: str) -> None:
    lit = _escape_docstring(raw)
    parsed = ast.literal_eval(lit)
    assert parsed == raw


def test_docstring_escaping_exhaustive_combinations() -> None:
    for length in range(1, 6):
        for combo in itertools.product(['"', "\\", "a", "\n"], repeat=length):
            raw = "".join(combo)
            lit = _escape_docstring(raw)
            assert ast.literal_eval(lit) == raw


def test_in_process_venv_match_and_sync_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Unset VIRTUAL_ENV is permitted
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    check_venv_match()

    # Matching VIRTUAL_ENV (exact path and, where supported, via symlink) is permitted
    monkeypatch.setenv("VIRTUAL_ENV", sys.prefix)
    check_venv_match()
    link_venv = tmp_path / "venv_link"
    try:
        link_venv.symlink_to(Path(sys.prefix), target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
    else:
        monkeypatch.setenv("VIRTUAL_ENV", str(link_venv))
        check_venv_match()

    # Mismatched VIRTUAL_ENV raises VenvMismatchError
    other = tmp_path / "other_venv"
    other.mkdir()
    monkeypatch.setenv("VIRTUAL_ENV", str(other))
    with pytest.raises(VenvMismatchError):
        check_venv_match()

    # Top-level !env leaf, nullable union deduplication, and check_only flows
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "config.yaml").write_text(
        """!yamtype
top_env: !env(int)? TOP_INT
top_str: !str hello
sec:
  a: !str? null
  b: !int? null
""",
        encoding="utf-8",
    )
    out_stub = tmp_path / "stub.pyi"
    res_missing = sync_stubs(out=out_stub, check_only=True, root_env=str(proj))
    assert not res_missing.up_to_date
    assert res_missing.diagnostic is not None and res_missing.diagnostic.code == "E007"

    res_written = sync_stubs(out=out_stub, check_only=False, root_env=str(proj))
    assert res_written.up_to_date
    stub_txt = out_stub.read_text(encoding="utf-8")
    assert "top_env: _final[_int | None]" in stub_txt
    assert "top_str: _final[_str]" in stub_txt
    # Deduplicated None in union: _str | None | _int (not _str | None | _int | None)
    assert "_str | None | _int" in stub_txt
    assert stub_txt.count("| None | _int | None") == 0

    res_ok = sync_stubs(out=out_stub, check_only=True, root_env=str(proj))
    assert res_ok.up_to_date

    # Corrupt stub -> stale E007
    out_stub.write_bytes(b"\xff\xfe")
    res_corrupt = sync_stubs(out=out_stub, check_only=True, root_env=str(proj))
    assert not res_corrupt.up_to_date
    assert res_corrupt.diagnostic is not None and res_corrupt.diagnostic.code == "E007"


def test_stub_bottom_up_order_and_collision_disambiguation(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        """!yamtype
train:
  model:
    lr: !float 0.01
a_b:
  c:
    x: !int 1
a:
  b_c:
    y: !str hi
empty_sec: {}
""",
        encoding="utf-8",
    )
    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    stub = generate_stub(loaded.root)

    # No from __future__ import annotations
    assert "from __future__ import annotations" not in stub

    # Valid Python AST
    ast.parse(stub)

    # Post-order: _TrainModel emitted before _Train
    assert stub.index("class _TrainModel(") < stub.index("class _Train(")
    # Deterministic numeric suffix disambiguation for a_b.c vs a.b_c
    assert "class _ABC(" in stub
    assert "class _ABC2(" in stub
    assert "class _EmptySec(" in stub


def test_unsynced_venv_fails_loudly_in_all_three_checkers(tmp_path: Path) -> None:
    venv_dir, vpy, _pkg_dir = _create_isolated_venv(tmp_path)
    work = tmp_path / "work"
    work.mkdir()

    # Unsynced: no __init__.pyi exists in site-packages/yamtype/
    (work / "bad_unsynced.py").write_text(
        "import yamtype as yp\nx = yp.anything\n",
        encoding="utf-8",
    )
    (work / "ok_public_api.py").write_text(
        "import yamtype as yp\nv: str = yp.__version__\nyp.check()\nyp.check(strict_env=False)\n",
        encoding="utf-8",
    )

    bad_results = _run_checkers(work, venv_dir, vpy, "bad_unsynced.py")
    for checker, (rc, out) in bad_results.items():
        assert rc != 0, f"{checker} should fail on unsynced yp.anything, got:\n{out}"

    ok_results = _run_checkers(work, venv_dir, vpy, "ok_public_api.py")
    for checker, (rc, out) in ok_results.items():
        assert rc == 0, f"{checker} should pass on yp.check() / __version__, got:\n{out}"


def test_synced_venv_passes_valid_and_rejects_invalid_in_all_three_checkers(
    tmp_path: Path,
) -> None:
    venv_dir, vpy, pkg_dir = _create_isolated_venv(tmp_path)
    proj = tmp_path / "proj"
    work = tmp_path / "work"
    proj.mkdir()
    work.mkdir()

    (proj / "config.yaml").write_text(
        """!yamtype
# Model hyperparameters
model:
  # Model family name
  name: !enum(gemini-2.5-pro;resnet50) resnet50
  # Decision threshold
  threshold: !float(0.0;1.0) 0.5
  layers: !int(1;1000) 50
  tags: !list(str;min=1) [prod]
  meta: !dict(str;int(ge=0))
    version: 1
  note: !str? null
  workers: !env(int(1;64);default=4) MAX_WORKERS
priors:
  alpha: !float 0.1
  beta: !float 0.9
""",
        encoding="utf-8",
    )

    # Test real default site-packages write by running `python -m yamtype._cli sync` inside venv
    import ruamel.yaml as ruamel_mod

    ruamel_parent = Path(ruamel_mod.__file__).resolve().parent.parent.parent
    sync_env = dict(os.environ)
    sync_env["VIRTUAL_ENV"] = str(venv_dir)
    sync_env["YAMTYPE_ROOT"] = str(proj)
    sync_env["PYTHONPATH"] = str(ruamel_parent)
    sync_env.pop("YAMTYPE_ENV", None)
    sync_proc = subprocess.run(
        [str(vpy), "-m", "yamtype._cli", "sync"],
        cwd=proj,
        env=sync_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert sync_proc.returncode == 0, sync_proc.stderr
    assert (pkg_dir / "__init__.pyi").is_file()

    # Freshness check passes inside the same venv
    check_proc = subprocess.run(
        [str(vpy), "-m", "yamtype._cli", "sync", "--check"],
        cwd=proj,
        env=sync_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert check_proc.returncode == 0, check_proc.stderr

    (work / "valid_usage.py").write_text(
        """
import yamtype as yp

yp.check()
v: str = yp.__version__

def fit(cfg: "yp._Model") -> float:
    return cfg.threshold + cfg.layers

score: float = fit(yp.model)
name: str = yp.model.name
thresh: float = yp.model["threshold"]
layers: int = yp.model["layers"]
tags: list[str] = yp.model.tags
meta: dict[str, int] = yp.model.meta
tags_idx: list[str] = yp.model["tags"]
meta_idx: dict[str, int] = yp.model["meta"]
tags.append("extra")
meta["extra"] = 1
tags_idx.append("other")
meta_idx["other"] = 2
note: str | None = yp.model.note
workers: int = yp.model.workers

total: float = 0.0
for k in yp.priors:
    _key: str = k
    total += yp.priors[k]

priors_dict: dict[str, object] = dict(yp.to_kwargs(yp.priors))
alpha_val: float = yp.priors["alpha"]
count: int = len(yp.priors)
present: bool = "alpha" in yp.priors
""",
        encoding="utf-8",
    )

    valid_results = _run_checkers(work, venv_dir, vpy, "valid_usage.py")
    for checker, (rc, out) in valid_results.items():
        assert rc == 0, f"{checker} failed on valid_usage.py:\n{out}"

    valid_strict = _run_checkers(work, venv_dir, vpy, "valid_usage.py", strict=True)
    for checker, (rc, out) in valid_strict.items():
        assert rc == 0, f"{checker} failed on valid_usage.py (strict):\n{out}"

    stub_text = (pkg_dir / "__init__.pyi").read_text(encoding="utf-8")
    assert "list as _list" in stub_text
    assert "Mapping as _mapping" not in stub_text
    assert "tags: _final[_list[_str]]" in stub_text
    assert "meta: _final[_dict[_str, _int]]" in stub_text

    # Wrong container types must fail in all 3 checkers (including tuple where list is expected)
    for filename, code in (
        ("bad_tuple_list.py", "import yamtype as yp\nbad: tuple[str, ...] = yp.model.tags\n"),
        ("bad_list_elem.py", "import yamtype as yp\nbad: list[int] = yp.model.tags\n"),
        ("bad_dict_val.py", "import yamtype as yp\nbad: dict[str, str] = yp.model.meta\n"),
    ):
        (work / filename).write_text(code, encoding="utf-8")
        for checker, (rc, out) in _run_checkers(work, venv_dir, vpy, filename, strict=True).items():
            assert rc != 0, f"{checker} should fail on {filename}, got:\n{out}"

    # Wrong type assignment must fail in all 3 checkers
    (work / "bad_type.py").write_text(
        "import yamtype as yp\nbad: str = yp.model.threshold\n",
        encoding="utf-8",
    )
    for checker, (rc, out) in _run_checkers(work, venv_dir, vpy, "bad_type.py").items():
        assert rc != 0, f"{checker} should fail on bad_type.py, got:\n{out}"

    # Unknown attribute must fail in all 3 checkers
    (work / "bad_attr.py").write_text(
        "import yamtype as yp\nx = yp.model.nonexistent_field\n",
        encoding="utf-8",
    )
    for checker, (rc, out) in _run_checkers(work, venv_dir, vpy, "bad_attr.py").items():
        assert rc != 0, f"{checker} should fail on bad_attr.py, got:\n{out}"

    # Wrong type via __getitem__ overload must fail in all 3 checkers
    (work / "bad_getitem.py").write_text(
        'import yamtype as yp\nbad: str = yp.model["threshold"]\n',
        encoding="utf-8",
    )
    for checker, (rc, out) in _run_checkers(work, venv_dir, vpy, "bad_getitem.py").items():
        assert rc != 0, f"{checker} should fail on bad_getitem.py, got:\n{out}"

    # Mutating a Final config field must fail in all 3 checkers
    (work / "bad_mutate.py").write_text(
        "import yamtype as yp\nyp.model.threshold = 0.9\n",
        encoding="utf-8",
    )
    for checker, (rc, out) in _run_checkers(work, venv_dir, vpy, "bad_mutate.py").items():
        assert rc != 0, f"{checker} should fail on bad_mutate.py, got:\n{out}"


def test_collision_torture_test_in_all_three_checkers(tmp_path: Path) -> None:
    venv_dir, vpy, pkg_dir = _create_isolated_venv(tmp_path)
    proj = tmp_path / "proj"
    work = tmp_path / "work"
    proj.mkdir()
    work.mkdir()

    # Top-level keys: datetime, annotations, path, config
    # Nested key: float
    # Comment with C:\users\name and """
    (proj / "config.yaml").write_text(
        r'''!yamtype
# Comment with C:\users\name and """ triple quotes
datetime:
  created: !datetime 2026-12-30T10:00:00Z
  day: !date 2026-12-30
annotations:
  label: !str v1
  float: !float 0.5  # Windows path C:\users\name and """ here
  rate: !float 0.25
path:
  data_dir: !path data
config:
  url: !url https://example.com
  check: !bool true
''',
        encoding="utf-8",
    )

    sync_res = sync_stubs(out=pkg_dir / "__init__.pyi", root_env=str(proj))
    assert sync_res.up_to_date

    (work / "torture.py").write_text(
        """
import datetime as dt
from pathlib import Path
import yamtype as yp

c: dt.datetime = yp.datetime.created
d: dt.date = yp.datetime.day
lbl: str = yp.annotations.label
flt: float = yp.annotations.float
rate: float = yp.annotations.rate
p: Path = yp.path.data_dir
u: str = yp.config.url
chk: bool = yp.config.check
""",
        encoding="utf-8",
    )

    results = _run_checkers(work, venv_dir, vpy, "torture.py")
    for checker, (rc, out) in results.items():
        assert rc == 0, f"{checker} failed on collision torture test:\n{out}"


def test_strict_checkers_with_quoted_section_unicode_and_tricky_keys(tmp_path: Path) -> None:
    venv_dir, vpy, pkg_dir = _create_isolated_venv(tmp_path)
    proj = tmp_path / "proj"
    work = tmp_path / "work"
    proj.mkdir()
    work.mkdir()

    (proj / "config.yaml").write_text(
        """!yamtype
café:
  größe: !float 1.5
  \U00020000: !int 9
tricky:
  self: !str me
  key: !int 7
  str: !str hello
  float: !float 2.5
  Final: !str fin
  Literal: !str lit
  overload: !str ov
  model_name: !enum(gemini-2.5-pro;it's-ok;v1_0) it's-ok
  nested: !dict(str;list(int?)?)
    a: [1, null, 2]
    b: null
empty_sec: {}
""",
        encoding="utf-8",
    )

    sync_res = sync_stubs(out=pkg_dir / "__init__.pyi", root_env=str(proj))
    assert sync_res.up_to_date
    stub_text = (pkg_dir / "__init__.pyi").read_text(encoding="utf-8")
    assert "__all__" in stub_text
    assert '"_Tricky"' in stub_text
    assert '"_str"' not in stub_text
    assert "\\ud840" not in stub_text

    (work / "strict_user.py").write_text(
        """
import yamtype as yp

g: float = yp.café.größe
non_bmp_item: int = yp.café["\U00020000"]
s: str = yp.tricky.self
k: int = yp.tricky.key
n: dict[str, list[int | None] | None] = yp.tricky.nested
empty_dict: dict[str, object] = dict(yp.to_kwargs(yp.empty_sec))

def use_section(cfg: "yp._Tricky") -> str:
    return cfg.self

out: str = use_section(yp.tricky)
""",
        encoding="utf-8",
    )

    results = _run_checkers(work, venv_dir, vpy, "strict_user.py", strict=True)
    for checker, (rc, out) in results.items():
        assert rc == 0, f"{checker} failed on strict_user.py:\n{out}"


def test_strict_checkers_soft_keywords_builtins_nested_containers_and_disambiguation(
    tmp_path: Path,
) -> None:
    venv_dir, vpy, pkg_dir = _create_isolated_venv(tmp_path)
    proj = tmp_path / "proj"
    work = tmp_path / "work"
    proj.mkdir()
    work.mkdir()

    (proj / "config.yaml").write_text(
        """!yamtype
type:
  match: !str exact
  case: !int 1
match:
  case: !bool true
case:
  type: !float 2.5
str:
  val: !str hello
int:
  val: !int 42
bool:
  val: !bool false
float:
  val: !float 3.14
object:
  val: !str obj
list:
  val: !list(int) [1, 2]
  list: !list(str) [a, b]
  after_list: !list(int) [3, 4]
tuple:
  val: !list(int) [1, 2]
dict:
  val: !dict(str;int)
    a: 1
train:
  model:
    lr: !float(0.0;1.0) 0.01
    records: !list(dict(str;int))
      - a: 1
    matrix: !dict(str;dict(str;int))
      row1:
        x: 2
a_b:
  c:
    x: !int 10
a:
  b_c:
    y: !str hi
""",
        encoding="utf-8",
    )

    sync_res = sync_stubs(out=pkg_dir / "__init__.pyi", root_env=str(proj))
    assert sync_res.up_to_date

    (work / "valid_edge.py").write_text(
        """
import yamtype as yp

t_match: str = yp.type.match
t_case: int = yp.type.case
m_case: bool = yp.match.case
c_type: float = yp.case.type

s_val: str = yp.str.val
i_val: int = yp.int.val
b_val: bool = yp.bool.val
f_val: float = yp.float.val
o_val: str = yp.object.val
list_val: list[int] = yp.list.val
list_field: list[str] = yp.list.list
list_after: list[int] = yp.list.after_list
tup_val: list[int] = yp.tuple.val
d_val: dict[str, int] = yp.dict.val

def use_list_section(sec: "yp._List") -> list[int]:
    return sec.val

def use_train_model(m: "yp._TrainModel") -> tuple[float, int, int]:
    recs: list[dict[str, int]] = m.records
    mat: dict[str, dict[str, int]] = m.matrix
    return (m.lr, recs[0]["a"], mat["row1"]["x"])

def use_disambiguated(first: "yp._ABC", second: "yp._ABC2") -> tuple[int, str]:
    return (first.x, second.y)

r0: list[int] = use_list_section(yp.list)
r1: tuple[float, int, int] = use_train_model(yp.train.model)
r2: tuple[int, str] = use_disambiguated(yp.a_b.c, yp.a.b_c)
""",
        encoding="utf-8",
    )

    for checker, (rc, out) in _run_checkers(
        work, venv_dir, vpy, "valid_edge.py", strict=True
    ).items():
        assert rc == 0, f"{checker} failed on valid_edge.py:\n{out}"

    # Verify strict checkers reject wrong nested container types, Final reassignment,
    # tuple mismatch, and swapped disambiguated sections
    (work / "bad_nested_type.py").write_text(
        'import yamtype as yp\nbad: str = yp.train.model.matrix["row1"]["x"]\n',
        encoding="utf-8",
    )
    for checker, (rc, out) in _run_checkers(
        work, venv_dir, vpy, "bad_nested_type.py", strict=True
    ).items():
        assert rc != 0, f"{checker} should fail on bad_nested_type.py:\n{out}"

    (work / "bad_nested_reassign.py").write_text(
        "import yamtype as yp\nyp.train.model.records = []\n",
        encoding="utf-8",
    )
    for checker, (rc, out) in _run_checkers(
        work, venv_dir, vpy, "bad_nested_reassign.py", strict=True
    ).items():
        assert rc != 0, f"{checker} should fail on bad_nested_reassign.py:\n{out}"

    (work / "bad_nested_tuple.py").write_text(
        "import yamtype as yp\nbad: tuple[dict[str, int], ...] = yp.train.model.records\n",
        encoding="utf-8",
    )
    for checker, (rc, out) in _run_checkers(
        work, venv_dir, vpy, "bad_nested_tuple.py", strict=True
    ).items():
        assert rc != 0, f"{checker} should fail on bad_nested_tuple.py:\n{out}"

    (work / "bad_nested_val_type.py").write_text(
        'import yamtype as yp\nyp.train.model.records[0]["a"] = "not_an_int"\n',
        encoding="utf-8",
    )
    for checker, (rc, out) in _run_checkers(
        work, venv_dir, vpy, "bad_nested_val_type.py", strict=True
    ).items():
        assert rc != 0, f"{checker} should fail on bad_nested_val_type.py:\n{out}"

    (work / "bad_disambiguated.py").write_text(
        'import yamtype as yp\ndef f(x: "yp._ABC") -> int:\n    return x.x\nf(yp.a.b_c)\n',
        encoding="utf-8",
    )
    for checker, (rc, out) in _run_checkers(
        work, venv_dir, vpy, "bad_disambiguated.py", strict=True
    ).items():
        assert rc != 0, f"{checker} should fail on bad_disambiguated.py:\n{out}"


def test_clean_room_wheel_build_install_and_end_to_end(tmp_path: Path) -> None:
    """Build a real wheel offline with Hatchling, unpack into a fresh venv, and test E2E."""
    repo_root = Path(__file__).resolve().parent.parent
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()

    build_proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from hatchling.build import build_wheel; print(build_wheel(sys.argv[1]))",
            str(dist_dir),
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert build_proc.returncode == 0, build_proc.stderr
    wheels = list(dist_dir.glob("yamtype-*.whl"))
    assert len(wheels) == 1
    wheel_path = wheels[0]

    with zipfile.ZipFile(wheel_path) as zf:
        names = set(zf.namelist())
        assert "yamtype/__init__.py" in names
        assert "yamtype/_discovery.py" in names
        assert "yamtype/_loader.py" in names
        assert "yamtype/_tree.py" in names
        assert "yamtype/_yaml.py" in names
        assert "yamtype/py.typed" in names
        assert "yamtype/__init__.pyi" not in names

    # Create a clean-room venv and unpack the built wheel into its site-packages
    venv_dir = tmp_path / "clean_venv"
    venv.create(venv_dir, symlinks=(os.name != "nt"), with_pip=False)
    py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    site_packages = venv_dir / "lib" / py_ver / "site-packages"
    if not site_packages.is_dir():
        site_packages = venv_dir / "Lib" / "site-packages"
    with zipfile.ZipFile(wheel_path) as zf:
        zf.extractall(site_packages)

    vpy = venv_dir / "bin" / "python"
    if not vpy.is_file():
        vpy = venv_dir / "Scripts" / "python.exe"

    import ruamel.yaml as ruamel_mod

    ruamel_parent = Path(ruamel_mod.__file__).resolve().parent.parent.parent

    proj = tmp_path / "proj"
    other = tmp_path / "other"
    proj.mkdir()
    other.mkdir()
    (proj / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    (proj / "config.yaml").write_text(
        "!yamtype\nmodel:\n  lr: !float(0.0;1.0) 0.05\n"
        "  secret: !env(str;default=dev%20tok) E2E_TOK\n",
        encoding="utf-8",
    )
    (proj / "config.prod.yaml").write_text("model:\n  lr: 0.01\n", encoding="utf-8")

    run_env = dict(os.environ)
    run_env["VIRTUAL_ENV"] = str(venv_dir)
    run_env["PYTHONPATH"] = str(ruamel_parent)
    run_env.pop("YAMTYPE_ROOT", None)
    run_env.pop("YAMTYPE_ENV", None)
    run_env.pop("E2E_TOK", None)

    # Check, tree, sync, sync --check, and runtime read (including chdir after yp.check())
    for args in (
        ["-m", "yamtype._cli", "--version"],
        ["-m", "yamtype._cli", "check", "--strict-env"],
        ["-m", "yamtype._cli", "tree"],
        ["-m", "yamtype._cli", "tree", "--env", "prod", "--json"],
        ["-m", "yamtype._cli", "sync"],
        ["-m", "yamtype._cli", "sync", "--check"],
    ):
        proc = subprocess.run(
            [str(vpy), *args], cwd=proj, env=run_env, capture_output=True, text=True, check=False
        )
        assert proc.returncode == 0, f"{args}: {proc.stdout}\n{proc.stderr}"

    runtime_proc = subprocess.run(
        [
            str(vpy),
            "-c",
            f"import os, yamtype as yp; yp.check(); os.chdir({str(other)!r}); "
            "assert yp.model.lr == 0.05; assert yp.model.secret == 'dev tok'",
        ],
        cwd=proj,
        env=run_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert runtime_proc.returncode == 0, runtime_proc.stderr

    # Verify pyright strict, mypy strict, and ty pass against the synced wheel
    work = tmp_path / "work"
    work.mkdir()
    (work / "app.py").write_text(
        'import yamtype as yp\ndef f(m: "yp._Model") -> float:\n    return m.lr\n'
        "x: float = f(yp.model)\ns: str = yp.model.secret\n",
        encoding="utf-8",
    )
    for name, (rc, out) in _run_checkers(work, venv_dir, vpy, "app.py", strict=True).items():
        assert rc == 0, f"{name} failed:\n{out}"


def test_multifile_stubs_source_locations_and_all_three_checkers(tmp_path: Path) -> None:
    venv_dir, vpy, pkg_dir = _create_isolated_venv(tmp_path)
    proj = tmp_path / "proj"
    work = tmp_path / "work"
    (proj / "src" / "pricing").mkdir(parents=True)
    (proj / "deploy").mkdir(parents=True)
    work.mkdir()

    (proj / "config.yaml").write_text(
        "!yamtype\n# Top-level flag\nbogof: !bool true\nmodel:\n  lr: !float(0.0;1.0) 0.01\n",
        encoding="utf-8",
    )
    (proj / "src" / "pricing" / "promos.yaml").write_text(
        "# Promotions settings\n"
        "!yamtype(promos)\n"
        "\n"
        "# Max discount fraction\n"
        "max_discount: !float(0.0;0.75) 0.40\n"
        "tiers: !list(str;min=1) [gold, silver]\n",
        encoding="utf-8",
    )
    (proj / "deploy" / "service.yml").write_text(
        "!yamtype(io)\nendpoint: !url https://api.example.com\n",
        encoding="utf-8",
    )
    (proj / "docker-compose.yml").write_text("services:\n  web:\n    image: nginx\n", "utf-8")

    sync_res = sync_stubs(out=pkg_dir / "__init__.pyi", root_env=str(proj))
    assert sync_res.up_to_date
    stub_text = (pkg_dir / "__init__.pyi").read_text(encoding="utf-8")
    ast.parse(stub_text)

    # Exact relative POSIX source locations on every field and section in __init__.pyi
    assert "config.yaml:3" in stub_text
    assert "Top-level flag" in stub_text
    assert "config.yaml:4" in stub_text
    assert "config.yaml:5" in stub_text
    assert "src/pricing/promos.yaml:2" in stub_text
    assert "Promotions settings" in stub_text
    assert "src/pricing/promos.yaml:5" in stub_text
    assert "Max discount fraction" in stub_text
    assert "src/pricing/promos.yaml:6" in stub_text
    assert "deploy/service.yml:1" in stub_text
    assert "deploy/service.yml:2" in stub_text

    (work / "valid_multi.py").write_text(
        """
import yamtype as yp

b: bool = yp.bogof
lr: float = yp.model.lr
disc: float = yp.promos.max_discount
tiers: list[str] = yp.promos.tiers
ep: str = yp.io.endpoint

def use_promos(p: "yp._Promos") -> float:
    return p.max_discount

out: float = use_promos(yp.promos)
""",
        encoding="utf-8",
    )
    for checker, (rc, out) in _run_checkers(
        work, venv_dir, vpy, "valid_multi.py", strict=True
    ).items():
        assert rc == 0, f"{checker} failed on valid_multi.py:\n{out}"

    (work / "bad_multi.py").write_text(
        "import yamtype as yp\nbad: int = yp.promos.max_discount\n",
        encoding="utf-8",
    )
    for checker, (rc, out) in _run_checkers(
        work, venv_dir, vpy, "bad_multi.py", strict=True
    ).items():
        assert rc != 0, f"{checker} should fail on bad_multi.py:\n{out}"


def test_default_stub_path_uv_symlink_mode_does_not_pollute_shared_cache(tmp_path: Path) -> None:
    """Simulate `uv --link-mode=symlink`: syncing one venv must never write into shared cache."""
    cache_pkg = tmp_path / "uv_shared_cache" / "yamtype"
    cache_pkg.mkdir(parents=True)
    for item in _SRC_PKG.iterdir():
        if item.is_file() and item.name != "__init__.pyi":
            shutil.copy2(item, cache_pkg / item.name)

    def _make_symlink_venv(name: str) -> tuple[Path, Path, Path]:
        venv_dir = tmp_path / name
        venv.create(venv_dir, symlinks=(os.name != "nt"), with_pip=False)
        py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
        site_packages = venv_dir / "lib" / py_ver / "site-packages"
        if not site_packages.is_dir():
            site_packages = venv_dir / "Lib" / "site-packages"
        pkg_dir = site_packages / "yamtype"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        for item in cache_pkg.iterdir():
            try:
                (pkg_dir / item.name).symlink_to(item)
            except OSError:
                if os.name == "nt":
                    pytest.skip("Symlink creation requires elevated privileges on Windows")
                raise
        vpy = venv_dir / "bin" / "python"
        if not vpy.is_file():
            vpy = venv_dir / "Scripts" / "python.exe"
        return venv_dir, vpy, pkg_dir

    venv_a, vpy_a, pkg_a = _make_symlink_venv("venv_a")
    venv_b, vpy_b, pkg_b = _make_symlink_venv("venv_b")

    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()
    (proj_a / "config.yaml").write_text("!yamtype\nalpha: !int 1\n", encoding="utf-8")
    (proj_b / "config.yaml").write_text("!yamtype\nbeta: !str hi\n", encoding="utf-8")

    import ruamel.yaml as ruamel_mod

    ruamel_parent = Path(ruamel_mod.__file__).resolve().parent.parent.parent

    for venv_dir, vpy, proj in ((venv_a, vpy_a, proj_a), (venv_b, vpy_b, proj_b)):
        env = dict(os.environ)
        env["VIRTUAL_ENV"] = str(venv_dir)
        env["YAMTYPE_ROOT"] = str(proj)
        env["PYTHONPATH"] = str(ruamel_parent)
        env.pop("YAMTYPE_ENV", None)
        proc = subprocess.run(
            [str(vpy), "-m", "yamtype._cli", "sync"],
            cwd=proj,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr

    # Also verify pre-existing symlinked __init__.pyi into cache is replaced atomically without
    # modifying the shared cache file, and `sync --check` passes afterwards
    sentinel_cache_stub = cache_pkg / "__init__.pyi"
    sentinel_cache_stub.write_text("# DO NOT OVERWRITE CACHE\n", encoding="utf-8")
    (pkg_a / "__init__.pyi").unlink()
    (pkg_a / "__init__.pyi").symlink_to(sentinel_cache_stub)

    env_a = dict(os.environ)
    env_a["VIRTUAL_ENV"] = str(venv_a)
    env_a["YAMTYPE_ROOT"] = str(proj_a)
    env_a["PYTHONPATH"] = str(ruamel_parent)
    env_a.pop("YAMTYPE_ENV", None)
    for cli_args in (["-m", "yamtype._cli", "sync"], ["-m", "yamtype._cli", "sync", "--check"]):
        proc_a = subprocess.run(
            [str(vpy_a), *cli_args],
            cwd=proj_a,
            env=env_a,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_a.returncode == 0, f"{cli_args}: {proc_a.stdout}\n{proc_a.stderr}"
    assert not (pkg_a / "__init__.pyi").is_symlink()
    assert sentinel_cache_stub.read_text(encoding="utf-8") == "# DO NOT OVERWRITE CACHE\n"
    sentinel_cache_stub.unlink()

    # Shared uv cache MUST NOT contain __init__.pyi
    assert not (cache_pkg / "__init__.pyi").exists()

    # Each venv gets ONLY its own project's stub
    stub_a = (pkg_a / "__init__.pyi").read_text(encoding="utf-8")
    stub_b = (pkg_b / "__init__.pyi").read_text(encoding="utf-8")
    assert not (pkg_a / "__init__.pyi").is_symlink()
    assert not (pkg_b / "__init__.pyi").is_symlink()
    assert "alpha: _final[_int]" in stub_a and "beta" not in stub_a
    assert "beta: _final[_str]" in stub_b and "alpha" not in stub_b

    # Strict checkers confirm complete isolation between the two symlink-installed venvs
    work_a = tmp_path / "work_a"
    work_b = tmp_path / "work_b"
    work_a.mkdir()
    work_b.mkdir()
    (work_a / "use_a.py").write_text(
        "import yamtype as yp\n"
        "x: int = yp.alpha\n"
        "yp.reload()\n"
        "d: dict[str, object] = yp.to_dict()\n",
        encoding="utf-8",
    )
    (work_b / "use_b.py").write_text(
        "import yamtype as yp\n"
        "s: str = yp.beta\n"
        "yp.reload()\n"
        "d: dict[str, object] = yp.to_dict()\n",
        encoding="utf-8",
    )
    (work_b / "wrong_from_a.py").write_text(
        "import yamtype as yp\nx = yp.alpha\n",
        encoding="utf-8",
    )
    for checker, (rc, out) in _run_checkers(work_a, venv_a, vpy_a, "use_a.py", strict=True).items():
        assert rc == 0, f"{checker} failed on use_a.py:\n{out}"
    for checker, (rc, out) in _run_checkers(work_b, venv_b, vpy_b, "use_b.py", strict=True).items():
        assert rc == 0, f"{checker} failed on use_b.py:\n{out}"
    for checker, (rc, out) in _run_checkers(
        work_b, venv_b, vpy_b, "wrong_from_a.py", strict=True
    ).items():
        assert rc != 0, f"{checker} should fail on wrong_from_a.py:\n{out}"


def test_reload_and_to_dict_strict_type_checking(tmp_path: Path) -> None:
    venv_dir, vpy, pkg_dir = _create_isolated_venv(tmp_path)
    proj = tmp_path / "proj"
    work = tmp_path / "work"
    proj.mkdir()
    work.mkdir()

    (proj / "config.yaml").write_text(
        "!yamtype\n"
        "model:\n"
        "  lr: !float 0.01\n"
        "lgbm:\n"
        "  boosting_type: !str gbdt\n"
        "  n_estimators: !int 200\n"
        "  learning_rate: !float 0.05\n"
        "empty_sec: {}\n"
        "tricky:\n"
        "  self: !str ok\n"
        "dict:\n"
        "  k: !str v\n",
        encoding="utf-8",
    )
    assert sync_stubs(out=pkg_dir / "__init__.pyi", root_env=str(proj)).up_to_date

    # Generated __init__.pyi itself must pass pyright-strict, mypy-strict, and ty cleanly
    for checker, (rc, out) in _run_checkers(
        work, venv_dir, vpy, str(pkg_dir / "__init__.pyi"), strict=True
    ).items():
        assert rc == 0, f"{checker} failed on generated __init__.pyi:\n{out}"

    (work / "api_usage.py").write_text(
        """
import functools
import json
from collections.abc import Hashable, KeysView
import yamtype as yp

yp.reload()
full: dict[str, object] = yp.to_dict()
sec: dict[str, object] = yp.to_dict(yp.model)
d_val: str = yp.dict.k
self_val: str = yp.tricky.self
tricky_kw = yp.to_kwargs(yp.tricky)
payload: str = json.dumps(full)

@functools.lru_cache(maxsize=4)
def cached_rate(cfg: "yp._Lgbm") -> float:
    return cfg.learning_rate

h_sec: Hashable = yp.lgbm
h_val: int = hash(h_sec)
rate_val: float = cached_rate(yp.lgbm)
for lgbm_key in yp.lgbm:
    _ = yp.lgbm[lgbm_key]

def train_lgbm(
    *,
    boosting_type: str,
    n_estimators: int,
    learning_rate: float,
    seed: int = 42,
) -> float:
    return n_estimators * learning_rate + seed + len(boosting_type)

def take_objs(**kwargs: object) -> int:
    return len(kwargs)

ks: KeysView[str] = yp.model.keys()
lgbm_ks: KeysView[str] = yp.lgbm.keys()
for k_from_keys in yp.lgbm.keys():
    _ = yp.lgbm[k_from_keys]
trained: float = train_lgbm(**yp.to_kwargs(yp.lgbm))
count: int = take_objs(**yp.to_kwargs(yp.model))
count_lgbm: int = take_objs(**yp.to_kwargs(yp.lgbm))
count_empty: int = take_objs(**yp.to_kwargs(yp.empty_sec))
unpacked = {**yp.to_kwargs(yp.model)}
unpacked_lgbm = {**yp.to_kwargs(yp.lgbm)}
unpacked_empty: dict[str, object] = {**yp.to_kwargs(yp.empty_sec)}
as_dict = dict(yp.to_kwargs(yp.model))
as_lgbm_dict = dict(yp.to_kwargs(yp.lgbm))
updated: dict[str, object] = {}
updated.update(yp.to_kwargs(yp.model))
""",
        encoding="utf-8",
    )
    for checker, (rc, out) in _run_checkers(
        work, venv_dir, vpy, "api_usage.py", strict=True
    ).items():
        assert rc == 0, f"{checker} failed on api_usage.py:\n{out}"

    # Wrong value type in {**yp.to_kwargs(yp.model)} must fail in all 3 strict checkers
    (work / "bad_dict_unpack.py").write_text(
        "import yamtype as yp\nbad: dict[str, str] = {**yp.to_kwargs(yp.model)}\n",
        encoding="utf-8",
    )
    for checker, (rc, out) in _run_checkers(
        work, venv_dir, vpy, "bad_dict_unpack.py", strict=True
    ).items():
        assert rc != 0, f"{checker} should fail on bad_dict_unpack.py:\n{out}"

    # Wrong param name/type in fn(**yp.to_kwargs(yp.lgbm)) must fail in all 3 strict checkers
    (work / "bad_kw_unpack.py").write_text(
        "import yamtype as yp\n"
        "def wrong(*, nonexistent: bytes) -> None: ...\n"
        "wrong(**yp.to_kwargs(yp.lgbm))\n",
        encoding="utf-8",
    )
    for checker, (rc, out) in _run_checkers(
        work, venv_dir, vpy, "bad_kw_unpack.py", strict=True
    ).items():
        assert rc != 0, f"{checker} should fail on bad_kw_unpack.py:\n{out}"

    # String-key typo yp.lgbm["lerning_rate"] must fail in ALL 3 strict checkers
    (work / "bad_str_key.py").write_text(
        'import yamtype as yp\nx = yp.lgbm["lerning_rate"]\n',
        encoding="utf-8",
    )
    for checker, (rc, out) in _run_checkers(
        work, venv_dir, vpy, "bad_str_key.py", strict=True
    ).items():
        assert rc != 0, f"{checker} should fail on bad_str_key.py:\n{out}"

    # Direct dict(yp.section) and unannotated {**yp.section} pass ALL 3 strict checkers
    # (including heterogeneous and empty sections) via SupportsKeysAndGetItem[Literal[...], ...]
    (work / "direct_dict_all_checkers.py").write_text(
        "import yamtype as yp\n"
        "d_model = dict(yp.model)\n"
        "d_lgbm = dict(yp.lgbm)\n"
        "d_empty = dict(yp.empty_sec)\n"
        "u_model = {**yp.model}\n"
        "u_lgbm = {**yp.lgbm}\n"
        "u_empty = {**yp.empty_sec}\n",
        encoding="utf-8",
    )
    for checker, (rc, out) in _run_checkers(
        work, venv_dir, vpy, "direct_dict_all_checkers.py", strict=True
    ).items():
        assert rc == 0, f"{checker} failed on direct_dict_all_checkers.py:\n{out}"

    # Annotated dict[str, T] = {**yp.section} passes pyright-strict and ty
    # (mypy requires yp.to_kwargs(yp.section) for dict[str, ...] invariance)
    (work / "direct_dict_usage.py").write_text(
        "import yamtype as yp\n"
        "u_model: dict[str, float] = {**yp.model}\n"
        "u_lgbm: dict[str, str | int | float] = {**yp.lgbm}\n"
        "u_lgbm_obj: dict[str, object] = {**yp.lgbm}\n"
        "u_empty: dict[str, object] = {**yp.empty_sec}\n",
        encoding="utf-8",
    )
    direct_dict_results = _run_checkers(work, venv_dir, vpy, "direct_dict_usage.py", strict=True)
    for checker in ("pyright-strict", "ty"):
        rc, out = direct_dict_results[checker]
        assert rc == 0, f"{checker} failed on direct_dict_usage.py:\n{out}"

    # Wrong value type in direct {**yp.lgbm} must fail in pyright-strict and mypy-strict
    (work / "bad_direct_dict_unpack.py").write_text(
        "import yamtype as yp\nbad: dict[str, str] = {**yp.lgbm}\n",
        encoding="utf-8",
    )
    bad_direct_dict = _run_checkers(work, venv_dir, vpy, "bad_direct_dict_unpack.py", strict=True)
    for checker in ("pyright-strict", "mypy-strict"):
        rc, out = bad_direct_dict[checker]
        assert rc != 0, f"{checker} should fail on bad_direct_dict_unpack.py:\n{out}"

    # Wrong target via direct **yp.lgbm must fail in mypy --strict (no silent bypass)
    (work / "bad_direct_starstar.py").write_text(
        "import yamtype as yp\ndef wrong(*, nonexistent: bytes) -> None: ...\nwrong(**yp.lgbm)\n",
        encoding="utf-8",
    )
    direct_results = _run_checkers(work, venv_dir, vpy, "bad_direct_starstar.py", strict=True)
    rc_mypy, out_mypy = direct_results["mypy-strict"]
    assert rc_mypy != 0, f"mypy-strict should fail on bad_direct_starstar.py:\n{out_mypy}"

    # Wrong param type via direct **yp.lgbm fails pyright-strict and mypy-strict
    (work / "bad_direct_starstar_type.py").write_text(
        "import yamtype as yp\ndef wrong(*, learning_rate: bytes) -> None: ...\nwrong(**yp.lgbm)\n",
        encoding="utf-8",
    )
    for checker in ("pyright-strict", "mypy-strict"):
        rc, out = _run_checkers(work, venv_dir, vpy, "bad_direct_starstar_type.py", strict=True)[
            checker
        ]
        assert rc != 0, f"{checker} should fail on bad_direct_starstar_type.py:\n{out}"

    # Empty section direct **yp.empty_sec must fail in pyright-strict and mypy-strict
    (work / "bad_empty_starstar.py").write_text(
        "import yamtype as yp\n"
        "def wrong(*, nonexistent: bytes) -> None: ...\n"
        "wrong(**yp.empty_sec)\n",
        encoding="utf-8",
    )
    empty_star = _run_checkers(work, venv_dir, vpy, "bad_empty_starstar.py", strict=True)
    for checker in ("pyright-strict", "mypy-strict"):
        rc, out = empty_star[checker]
        assert rc != 0, f"{checker} should fail on bad_empty_starstar.py:\n{out}"

    # Public YamtypeError and typed .diagnostics pass all 3 strict checkers
    (work / "err_usage.py").write_text(
        """
import yamtype as yp
from yamtype import YamtypeError

def run_check() -> tuple[str, int | None, str]:
    try:
        yp.check(strict_env=False)
    except YamtypeError as exc:
        val_err: ValueError = exc
        _ = val_err
        d = exc.diagnostics[0]
        return (d.code, d.line, d.format_human())
    return ("OK", None, "")

def run_check_attr() -> str:
    try:
        yp.check(strict_env=False)
    except yp.YamtypeError as exc2:
        return exc2.diagnostics[0].code
    return "OK"
""",
        encoding="utf-8",
    )
    for checker, (rc, out) in _run_checkers(
        work, venv_dir, vpy, "err_usage.py", strict=True
    ).items():
        assert rc == 0, f"{checker} failed on err_usage.py:\n{out}"
