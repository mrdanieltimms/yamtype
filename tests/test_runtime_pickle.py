from __future__ import annotations

import base64
import copy
import multiprocessing
import os
import pickle
import subprocess
import sys
import threading
import traceback
from pathlib import Path
from typing import Any

import pytest

import yamtype as yp
from yamtype._grammar import YamtypeError
from yamtype._runtime import _FrozenNode


def _mp_read_config_in_worker() -> tuple[float, str]:
    import yamtype as worker_yp

    return (float(worker_yp.model.lr), str(worker_yp.secrets.api_key))  # type: ignore[attr-defined]


def _mp_resolve_pickled_node(node: Any) -> str:
    return str(node.api_key)


def _mp_verify_containers_and_isolation(
    node: Any,
) -> tuple[bool, bool, bool, list[dict[str, int]], dict[str, list[int]]]:
    import yamtype as worker_yp

    recs = worker_yp.sec.records  # type: ignore[attr-defined]
    mat = node.grouped
    is_exact = (
        type(recs) is list
        and type(recs[0]) is dict
        and type(mat) is dict
        and type(mat["g1"]) is list
    )
    recs.append({"injected": 999})
    recs[0]["a"] = 999
    mat["g1"].append(999)
    mat["g2"] = [888]
    isolated_worker = worker_yp.sec.records == [{"a": 1, "b": 2}]  # type: ignore[attr-defined]
    isolated_pickled = node.grouped == {"g1": [10, 20]}
    return (is_exact, isolated_worker, isolated_pickled, worker_yp.sec.records, node.grouped)  # type: ignore[attr-defined]


def test_zero_filesystem_io_on_import(tmp_path: Path) -> None:
    script = """
import sys

opened = []
def hook(event, args):
    if event == "open":
        path = str(args[0])
        if any(name in path for name in (".yaml", ".yml", ".env", ".yamtype", "pyproject.toml")):
            opened.append(path)

sys.addaudithook(hook)
import yamtype as yp
assert yp.__version__ == "0.1.0"
assert "ruamel" not in sys.modules, "ruamel.yaml should not be imported on import yamtype"
assert opened == [], f"Unexpected config I/O on import: {opened}"
"""
    env = dict(os.environ)
    env.pop("YAMTYPE_ROOT", None)
    env.pop("YAMTYPE_ENV", None)
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_lazy_env_immutability_iteration_and_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.yaml").write_text(
        """!yamtype
model:
  name: !str resnet
  threshold: !float(0.0;1.0) 0.75
priors:
  alpha: !float 0.1
  beta: !float 0.9
weights: !dict(str;int)
  a: 1
  b: 2
secrets:
  api_key: !env(str) WORKER_ONLY_SECRET
  optional_tok: !env(str)? OPTIONAL_TOK
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.delenv("WORKER_ONLY_SECRET", raising=False)
    monkeypatch.delenv("OPTIONAL_TOK", raising=False)

    # Accessing non-secret keys works even when WORKER_ONLY_SECRET is absent
    assert yp.model.name == "resnet"  # type: ignore[attr-defined]
    assert yp.model.threshold == 0.75  # type: ignore[attr-defined]
    assert yp.model["threshold"] == 0.75  # type: ignore[index]
    assert "threshold" in yp.model  # type: ignore[operator]
    assert len(yp.model) == 2  # type: ignore[arg-type]

    # Iteration (keys, matching Mapping) and dict()
    assert list(yp.priors) == ["alpha", "beta"]  # type: ignore[arg-type]
    assert all(k in yp.priors for k in yp.priors)  # type: ignore[attr-defined]
    assert dict(yp.priors) == {"alpha": 0.1, "beta": 0.9}  # type: ignore[arg-type]

    # Immutability on _FrozenNode and exact dict type with copy-on-read isolation
    assert isinstance(yp.model, _FrozenNode)  # type: ignore[attr-defined]
    weights = yp.weights  # type: ignore[attr-defined]
    assert type(weights) is dict
    assert weights == {"a": 1, "b": 2}
    with pytest.raises(AttributeError):
        yp.model.name = "other"  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        del yp.model.name  # type: ignore[attr-defined]
    with pytest.raises(TypeError):
        yp.model["name"] = "other"  # type: ignore[index]
    weights["a"] = 99
    weights["new"] = 123
    assert yp.weights == {"a": 1, "b": 2}  # type: ignore[attr-defined]
    assert yp.weights is not weights  # type: ignore[attr-defined]

    # Missing attribute / key
    with pytest.raises(AttributeError):
        _ = yp.does_not_exist  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        _ = yp.model.does_not_exist  # type: ignore[attr-defined]
    with pytest.raises(KeyError):
        _ = yp.model["does_not_exist"]  # type: ignore[index]

    # Nullable !env resolves to None when unset
    assert yp.secrets.optional_tok is None  # type: ignore[attr-defined]

    # strict_env=False passes while strict_env=True fails with E005
    yp.check(strict_env=False)
    with pytest.raises(YamtypeError) as exc_info:
        yp.check(strict_env=True)
    assert exc_info.value.diagnostics[0].code == "E005"

    # Accessing unset required !env fails with E005, and retries cleanly once set
    with pytest.raises(YamtypeError) as exc_info2:
        _ = yp.secrets.api_key  # type: ignore[attr-defined]
    assert exc_info2.value.diagnostics[0].code == "E005"

    monkeypatch.setenv("WORKER_ONLY_SECRET", "live-secret-val")
    assert yp.secrets.api_key == "live-secret-val"  # type: ignore[attr-defined]
    yp.check(strict_env=True)


def test_chdir_safe_caching(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    other = tmp_path / "other"
    proj.mkdir()
    other.mkdir()
    (proj / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    (proj / "config.yaml").write_text("!yamtype\nmodel:\n  lr: !float 0.01\n", encoding="utf-8")

    script = f"""
import os
import yamtype as yp

assert yp.model.lr == 0.01
os.chdir({str(other)!r})
assert yp.model.lr == 0.01
yp.check()
"""
    for root_val in (None, "."):
        env = dict(os.environ)
        if root_val is None:
            env.pop("YAMTYPE_ROOT", None)
        else:
            env["YAMTYPE_ROOT"] = root_val
        env.pop("YAMTYPE_ENV", None)
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=proj,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"root={root_val!r}: {proc.stderr}"


def test_check_before_first_access_chdir_safe_and_no_double_parse(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    other = tmp_path / "other"
    proj.mkdir()
    other.mkdir()
    (proj / "config.yaml").write_text(
        """!yamtype
model:
  lr: !float(0.0;1.0) 0.01
weights: !dict(str;int)
  a: 1
nested_list: !list(dict(str;int))
  - a: 10
secrets:
  api_key: !env(str) STARTUP_API_KEY
""",
        encoding="utf-8",
    )
    (proj / "config.prod.yaml").write_text(
        """
model:
  lr: 0.005
weights:
  a: 99
nested_list:
  - b: 20
""",
        encoding="utf-8",
    )
    (proj / ".yamtype").write_text("dotenv = true\n", encoding="utf-8")
    (proj / ".env").write_text("STARTUP_API_KEY=from-dotenv-secret\n", encoding="utf-8")

    # 1. README pattern: yp.check() -> os.chdir(other) -> yp.model.lr with single config.yaml open
    script_readme = f"""
import os
import sys
from pathlib import Path

cfg_path = str((Path({str(proj)!r}) / "config.yaml").resolve())
opens = 0
def hook(event, args):
    global opens
    if event == "open" and str(args[0]) == cfg_path:
        opens += 1

sys.addaudithook(hook)
import yamtype as yp

yp.check()
opens_after_first_check = opens
assert opens_after_first_check >= 1, f"Expected config.yaml open on yp.check(), got {{opens}}"

os.chdir({str(other)!r})
assert yp.model.lr == 0.01
w = yp.weights
assert type(w) is dict
assert w["a"] == 1
w["a"] = 999
assert yp.weights["a"] == 1
nl = yp.nested_list
assert type(nl) is list
assert type(nl[0]) is dict
assert nl[0]["a"] == 10
nl[0]["a"] = 999
nl.append({{"extra": 1}})
assert yp.nested_list == [{{"a": 10}}]
assert "<$STARTUP_API_KEY>" in repr(yp.secrets)
assert "from-dotenv-secret" not in repr(yp.secrets)
assert yp.secrets.api_key == "from-dotenv-secret"
assert opens == opens_after_first_check, (
    f"Expected no re-parse after yp.check(), got {{opens}} vs {{opens_after_first_check}}"
)

# Repeated yp.check() still re-validates disk & env
yp.check()
assert opens > opens_after_first_check, (
    f"Expected repeated yp.check() to re-read config.yaml, got {{opens}}"
)
"""
    for root_val in (None, "."):
        env = dict(os.environ)
        if root_val is None:
            env.pop("YAMTYPE_ROOT", None)
        else:
            env["YAMTYPE_ROOT"] = root_val
        env.pop("YAMTYPE_ENV", None)
        env.pop("STARTUP_API_KEY", None)
        proc = subprocess.run(
            [sys.executable, "-c", script_readme],
            cwd=proj,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"root={root_val!r}: {proc.stderr}"

    # 2. yp.check() with active overlay caches merged node & exact dict/list types across chdir
    script_overlay = f"""
import os
import yamtype as yp

yp.check()
os.chdir({str(other)!r})
assert yp.model.lr == 0.005
assert type(yp.weights) is dict
assert yp.weights["a"] == 99
w = yp.weights
w["a"] = -1
assert yp.weights["a"] == 99
assert type(yp.nested_list) is list
assert type(yp.nested_list[0]) is dict
assert yp.nested_list[0]["b"] == 20
nl = yp.nested_list
nl[0]["b"] = -1
assert yp.nested_list[0]["b"] == 20
assert yp.secrets.api_key == "from-dotenv-secret"
"""
    env_ov = dict(os.environ)
    env_ov.pop("YAMTYPE_ROOT", None)
    env_ov["YAMTYPE_ENV"] = "prod"
    env_ov.pop("STARTUP_API_KEY", None)
    proc_ov = subprocess.run(
        [sys.executable, "-c", script_overlay],
        cwd=proj,
        env=env_ov,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ov.returncode == 0, proc_ov.stderr

    # 3. Failed yp.check() does not cache; strict_env=False preserves lazy _EnvCell;
    #    and repeated yp.check() detects later env deletion or invalid config on disk.
    proj2 = tmp_path / "proj2"
    proj2.mkdir()
    (proj2 / ".yamtype").write_text("", encoding="utf-8")
    cfg2 = proj2 / "config.yaml"
    cfg2.write_text(
        "!yamtype\nmodel:\n  lr: !float 0.1\nsecrets:\n  tok: !env(str) REQ_TOK\n",
        encoding="utf-8",
    )
    script_revalidate = f"""
import os
from pathlib import Path
import yamtype as yp
from yamtype._grammar import YamtypeError
from yamtype._runtime import _CACHE

# Failing strict check must NOT populate _CACHE
try:
    yp.check(strict_env=True)
    raise AssertionError("Expected YamtypeError E005")
except YamtypeError as exc:
    assert exc.diagnostics[0].code == "E005"
assert len(_CACHE) == 0

# strict_env=False caches lazy _EnvCell so chdir + non-secret access works
yp.check(strict_env=False)
os.chdir({str(other)!r})
assert yp.model.lr == 0.1
try:
    _ = yp.secrets.tok
    raise AssertionError("Expected lazy E005 on unset REQ_TOK")
except YamtypeError as exc:
    assert exc.diagnostics[0].code == "E005"

os.environ["REQ_TOK"] = "live-tok"
yp.check(strict_env=True)
assert yp.secrets.tok == "live-tok"

# Repeated yp.check() detects missing env var even after _EnvCell already resolved
del os.environ["REQ_TOK"]
try:
    yp.check(strict_env=True)
    raise AssertionError("Expected repeated yp.check() to catch deleted env var")
except YamtypeError as exc:
    assert exc.diagnostics[0].code == "E005"

# Repeated yp.check() detects corrupted config.yaml on disk
Path({str(cfg2)!r}).write_text("!yamtype\\nmodel:\\n  lr: !float not_a_float\\n", encoding="utf-8")
try:
    yp.check(strict_env=False)
    raise AssertionError("Expected repeated yp.check() to catch disk error")
except YamtypeError as exc:
    assert exc.diagnostics[0].code == "E002"
"""
    env2 = dict(os.environ)
    env2.pop("YAMTYPE_ROOT", None)
    env2.pop("YAMTYPE_ENV", None)
    env2.pop("REQ_TOK", None)
    proc2 = subprocess.run(
        [sys.executable, "-c", script_revalidate],
        cwd=proj2,
        env=env2,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc2.returncode == 0, proc2.stderr


def test_nested_containers_exact_types_isolation_and_pickle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for via_check in (False, True):
        proj = tmp_path / f"nested_{via_check}"
        proj.mkdir()
        (proj / "config.yaml").write_text(
            """!yamtype
records: !list(dict(str;int))
  - a: 1
    b: 2
  - c: 3
matrix: !dict(str;dict(str;int))
  row1:
    x: 10
    y: 20
  row2:
    z: 30
grouped: !dict(str;list(int?))
  g1: [1, null, 2]
sec:
  records: !list(dict(str;int))
    - a: 1
      b: 2
  matrix: !dict(str;dict(str;int))
    row1:
      x: 10
""",
            encoding="utf-8",
        )
        monkeypatch.setenv("YAMTYPE_ROOT", str(proj))
        monkeypatch.delenv("YAMTYPE_ENV", raising=False)

        if via_check:
            yp.check()

        records = yp.records  # type: ignore[attr-defined]
        matrix = yp.matrix  # type: ignore[attr-defined]
        grouped = yp.grouped  # type: ignore[attr-defined]

        assert type(records) is list
        assert len(records) == 2
        assert all(type(item) is dict for item in records)
        assert records[0]["a"] == 1
        assert records[1]["c"] == 3

        assert type(matrix) is dict
        assert type(matrix["row1"]) is dict
        assert type(matrix["row2"]) is dict
        assert matrix["row1"]["x"] == 10
        assert matrix["row2"]["z"] == 30

        assert type(grouped) is dict
        assert type(grouped["g1"]) is list
        assert grouped["g1"] == [1, None, 2]

        # Deep mutations on returned containers never affect cached config
        records[0]["a"] = 999
        del records[0]["b"]
        records.append({"d": 4})
        matrix["row1"]["x"] = 999
        matrix["row3"] = {"w": 40}
        grouped["g1"].append(999)
        grouped["g2"] = [0]

        assert yp.records == [{"a": 1, "b": 2}, {"c": 3}]  # type: ignore[attr-defined]
        assert yp.matrix == {"row1": {"x": 10, "y": 20}, "row2": {"z": 30}}  # type: ignore[attr-defined]
        assert yp.grouped == {"g1": [1, None, 2]}  # type: ignore[attr-defined]

        # Pickle across all protocols & deepcopy preserve exact list/dict types and isolation
        fresh_records = yp.records  # type: ignore[attr-defined]
        fresh_matrix = yp.matrix  # type: ignore[attr-defined]
        sec_node = yp.sec  # type: ignore[attr-defined]
        for proto in range(pickle.HIGHEST_PROTOCOL + 1):
            rec_unp = pickle.loads(pickle.dumps(fresh_records, protocol=proto))
            assert type(rec_unp) is list
            assert all(type(item) is dict for item in rec_unp)
            assert rec_unp == fresh_records

            mat_unp = pickle.loads(pickle.dumps(fresh_matrix, protocol=proto))
            assert type(mat_unp) is dict
            assert type(mat_unp["row1"]) is dict
            assert mat_unp == fresh_matrix

            sec_unp = pickle.loads(pickle.dumps(sec_node, protocol=proto))
            assert isinstance(sec_unp, _FrozenNode)
            assert sec_unp == sec_node
            unp_rec = sec_unp.records
            unp_mat = sec_unp.matrix
            assert type(unp_rec) is list and type(unp_rec[0]) is dict
            assert type(unp_mat) is dict and type(unp_mat["row1"]) is dict
            unp_rec[0]["a"] = 777
            unp_mat["row1"]["x"] = 777
            assert sec_unp.records == [{"a": 1, "b": 2}]
            assert sec_unp.matrix == {"row1": {"x": 10}}

        assert copy.deepcopy(fresh_records) == fresh_records
        assert copy.deepcopy(fresh_matrix) == fresh_matrix
        sec_deep = copy.deepcopy(sec_node)
        sec_shallow = copy.copy(sec_node)
        for cloned in (sec_deep, sec_shallow):
            assert cloned == sec_node
            r_copy = cloned.records
            m_copy = cloned.matrix
            r_copy[0]["a"] = 888
            m_copy["row1"]["x"] = 888
            assert cloned.records == [{"a": 1, "b": 2}]
            assert cloned.matrix == {"row1": {"x": 10}}
            assert yp.sec.records == [{"a": 1, "b": 2}]  # type: ignore[attr-defined]
            assert yp.sec.matrix == {"row1": {"x": 10}}  # type: ignore[attr-defined]


def test_secret_safety_repr_pickle_deepcopy_and_subprocess_unpickle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_val = "ULTRA_SECRET_TOKEN_XYZ_999"
    bad_port_secret = "NOT_AN_INT_SECRET_PASSWORD"

    proj = tmp_path / "proj"
    other_cwd = tmp_path / "unrelated_cwd"
    proj.mkdir()
    other_cwd.mkdir()

    (proj / "config.yaml").write_text(
        """!yamtype
secrets:
  api_key: !env(str) MY_API_KEY
  bad_port: !env(int(1;65535)) BAD_PORT_VAR
  label: !str public-label
""",
        encoding="utf-8",
    )
    (proj / ".yamtype").write_text("dotenv = true\n", encoding="utf-8")
    (proj / ".env").write_text(f"MY_API_KEY={secret_val}\n", encoding="utf-8")

    monkeypatch.setenv("YAMTYPE_ROOT", str(proj))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.delenv("MY_API_KEY", raising=False)
    monkeypatch.setenv("BAD_PORT_VAR", bad_port_secret)

    # Resolve api_key FIRST so the cell holds the cached plaintext in memory
    assert yp.secrets.api_key == secret_val  # type: ignore[attr-defined]

    # repr() MUST redact !env values even after resolution
    node_repr = repr(yp.secrets)  # type: ignore[attr-defined]
    assert "<$MY_API_KEY>" in node_repr
    assert "<$BAD_PORT_VAR>" in node_repr
    assert secret_val not in node_repr
    assert bad_port_secret not in node_repr

    # Bad !env(int) traceback redacts to <$BAD_PORT_VAR> and never leaks secret
    with pytest.raises(YamtypeError) as exc_info:
        _ = yp.secrets.bad_port  # type: ignore[attr-defined]
    tb_text = "".join(
        traceback.format_exception(
            type(exc_info.value), exc_info.value, exc_info.value.__traceback__
        )
    )
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True
    assert "<$BAD_PORT_VAR>" in tb_text
    assert bad_port_secret not in tb_text

    # pickle.dumps() bytes contain var name & config_root, NEVER plaintext secret (all protocols)
    payload = b""
    for proto in range(pickle.HIGHEST_PROTOCOL + 1):
        payload = pickle.dumps(yp.secrets, protocol=proto)  # type: ignore[attr-defined]
        assert b"MY_API_KEY" in payload
        assert str(proj.resolve()).encode("utf-8") in payload
        assert secret_val.encode("utf-8") not in payload
        assert bad_port_secret.encode("utf-8") not in payload

    # copy.copy() and copy.deepcopy() work and keep secret-safety
    shallow = copy.copy(yp.secrets)  # type: ignore[attr-defined]
    assert secret_val not in repr(shallow)
    assert shallow.api_key == secret_val

    copied = copy.deepcopy(yp.secrets)  # type: ignore[attr-defined]
    assert secret_val not in repr(copied)
    assert copied.api_key == secret_val
    assert copied == yp.secrets  # type: ignore[attr-defined]

    # Unpickling in a separate subprocess with unrelated cwd and no YAMTYPE_ROOT re-resolves .env
    b64 = base64.b64encode(payload).decode("ascii")
    sub_script = f"""
import base64, pickle
node = pickle.loads(base64.b64decode({b64!r}))
assert "<$MY_API_KEY>" in repr(node)
assert {secret_val!r} not in repr(node)
assert node.label == "public-label"
assert node.api_key == {secret_val!r}
"""
    sub_env = dict(os.environ)
    sub_env.pop("YAMTYPE_ROOT", None)
    sub_env.pop("YAMTYPE_ENV", None)
    sub_env.pop("MY_API_KEY", None)
    proc = subprocess.run(
        [sys.executable, "-c", sub_script],
        cwd=other_cwd,
        env=sub_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("start_method", ["spawn", "forkserver"])
def test_multiprocessing_workers_inherit_root_and_unpickle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    start_method: str,
) -> None:
    if start_method not in multiprocessing.get_all_start_methods():
        pytest.skip(f"Start method {start_method!r} unavailable on this platform")

    (tmp_path / "config.yaml").write_text(
        """!yamtype
model:
  lr: !float 0.0025
secrets:
  api_key: !env(str) MP_SECRET_KEY
""",
        encoding="utf-8",
    )
    (tmp_path / ".yamtype").write_text("dotenv = true\n", encoding="utf-8")
    (tmp_path / ".env").write_text("MP_SECRET_KEY=mp-secret-from-dotenv\n", encoding="utf-8")

    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.delenv("MP_SECRET_KEY", raising=False)

    ctx = multiprocessing.get_context(start_method)
    with ctx.Pool(processes=1) as pool:
        lr, key = pool.apply(_mp_read_config_in_worker)
        assert lr == 0.0025
        assert key == "mp-secret-from-dotenv"

        # Passing _FrozenNode across process boundary re-resolves via carried config_root
        resolved = pool.apply(_mp_resolve_pickled_node, (yp.secrets,))  # type: ignore[attr-defined]
        assert resolved == "mp-secret-from-dotenv"


def test_runtime_collision_keys_and_top_level_leaves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.yaml").write_text(
        """!yamtype
annotations:
  float: !float 1.25
  items: !int 10
  values: !int 20
  get: !str getter
datetime:
  day: !date 2026-12-30
path:
  root_dir: !path data
config:
  check: !bool true
version_tag: !str v1
top_secret: !env(str;default=safe%20default) TOP_LEVEL_SECRET
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.delenv("TOP_LEVEL_SECRET", raising=False)

    assert yp.annotations.float == 1.25  # type: ignore[attr-defined]
    assert yp.annotations.items == 10  # type: ignore[attr-defined]
    assert yp.annotations.values == 20  # type: ignore[attr-defined]
    assert yp.annotations.get == "getter"  # type: ignore[attr-defined]
    assert dict(yp.annotations) == {  # type: ignore[arg-type]
        "float": 1.25,
        "items": 10,
        "values": 20,
        "get": "getter",
    }
    assert yp.datetime.day.isoformat() == "2026-12-30"  # type: ignore[attr-defined]
    assert yp.path.root_dir == (tmp_path / "data").resolve()  # type: ignore[attr-defined]
    assert yp.config.check is True  # type: ignore[attr-defined]
    assert yp.version_tag == "v1"  # type: ignore[attr-defined]
    assert yp.top_secret == "safe default"  # type: ignore[attr-defined]


def test_concurrent_first_load_and_env_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.yaml").write_text(
        "!yamtype\nmodel:\n  lr: !float 0.05\n  workers: !env(int(1;64)) CONC_WORKERS\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.setenv("CONC_WORKERS", "8")

    barrier = threading.Barrier(16)
    results: list[tuple[float, int]] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker() -> None:
        try:
            barrier.wait()
            pair = (float(yp.model.lr), int(yp.model.workers))  # type: ignore[attr-defined]
            with lock:
                results.append(pair)
        except BaseException as exc:  # pragma: no cover
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert len(results) == 16
    assert set(results) == {(0.05, 8)}


def test_concurrent_cold_check_and_attribute_access_with_chdir(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    other = tmp_path / "other"
    proj.mkdir()
    other.mkdir()
    (proj / "config.yaml").write_text(
        """!yamtype
model:
  lr: !float(0.0;1.0) 0.05
  workers: !env(int(1;64)) CONC_CHECK_WORKERS
matrix: !dict(str;dict(str;int))
  row1:
    x: 7
""",
        encoding="utf-8",
    )
    (proj / ".yamtype").write_text("dotenv = true\n", encoding="utf-8")
    (proj / ".env").write_text("CONC_CHECK_WORKERS=12\n", encoding="utf-8")

    script = f"""
import os
import threading
import yamtype as yp

barrier = threading.Barrier(16)
results = []
errors = []
lock = threading.Lock()

def worker(idx):
    try:
        barrier.wait()
        if idx % 2 == 0:
            yp.check()
        mat = yp.matrix
        assert type(mat) is dict
        assert type(mat["row1"]) is dict
        pair = (float(yp.model.lr), int(yp.model.workers), mat["row1"]["x"])
        mat["row1"]["x"] = -idx
        mat["extra"] = {{"k": idx}}
        assert yp.matrix["row1"]["x"] == 7
        with lock:
            results.append(pair)
    except BaseException as exc:
        with lock:
            errors.append(exc)

threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
for t in threads:
    t.start()
for t in threads:
    t.join()

assert errors == [], f"Errors: {{errors}}"
assert len(results) == 16
assert set(results) == {{(0.05, 12, 7)}}

os.chdir({str(other)!r})
assert yp.model.lr == 0.05
assert yp.model.workers == 12
yp.check()
"""
    env = dict(os.environ)
    env.pop("YAMTYPE_ROOT", None)
    env.pop("YAMTYPE_ENV", None)
    env.pop("CONC_CHECK_WORKERS", None)
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_container_types_env_cell_and_node_full_protocol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yamtype._runtime as rt
    from yamtype._grammar import EnvSpec, StrSpec
    from yamtype._runtime import _EnvCell

    assert not hasattr(rt, "_FrozenDict")
    assert not hasattr(rt, "_make_frozen_dict")
    assert not hasattr(rt, "_reconstruct_frozen_dict")
    assert not hasattr(rt, "_export_frozen_dict")

    (tmp_path / "config.yaml").write_text(
        """!yamtype
weights: !dict(str;int)
  a: 1
  b: 2
sec1:
  x: !int 10
sec2:
  x: !int 10
  y: !int 20
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)

    w = yp.weights  # type: ignore[attr-defined]
    assert type(w) is dict
    assert len(w) == 2
    assert w["a"] == 1
    assert list(w) == ["a", "b"]
    assert dict(w) == {"a": 1, "b": 2}
    assert w == {"a": 1, "b": 2}
    assert repr(w) == "{'a': 1, 'b': 2}"

    # Mutating returned dict never affects subsequent reads
    w["a"] = 999
    del w["b"]
    assert yp.weights == {"a": 1, "b": 2}  # type: ignore[attr-defined]

    # Pickle & deepcopy on returned dict
    w_fresh = yp.weights  # type: ignore[attr-defined]
    w_unp = pickle.loads(pickle.dumps(w_fresh))
    assert type(w_unp) is dict
    assert w_unp == w_fresh
    assert copy.deepcopy(w_fresh) == w_fresh

    # _EnvCell slot layout, immutability, and reactivity
    assert "_has_resolved" not in _EnvCell.__slots__
    assert "_resolved_gen" not in _EnvCell.__slots__
    assert "_cache" in _EnvCell.__slots__
    secret = "DICT_CELL_SECRET_12345"
    monkeypatch.setenv("DICT_SECRET_VAR", secret)
    cell = _EnvCell("DICT_SECRET_VAR", EnvSpec(inner=StrSpec()), str(tmp_path), True)
    with pytest.raises(AttributeError):
        cell.x = 1  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        del cell.x  # type: ignore[attr-defined]

    # Nullable _EnvCell caches None while env is unchanged and reactively updates on env changes
    monkeypatch.delenv("NULLABLE_CELL_VAR", raising=False)
    null_cell = _EnvCell(
        "NULLABLE_CELL_VAR", EnvSpec(inner=StrSpec(), nullable=True), str(tmp_path), True
    )
    assert null_cell.resolve() is None
    assert object.__getattribute__(null_cell, "_cache") is not None
    monkeypatch.setenv("NULLABLE_CELL_VAR", "set-after-resolve")
    assert null_cell.resolve() == "set-after-resolve"
    monkeypatch.delenv("NULLABLE_CELL_VAR", raising=False)
    assert null_cell.resolve() is None

    # _FrozenNode holding dict with _EnvCell redacts repr, pickles safely, and resolves lazily
    node_with_dict_cell = _FrozenNode({"env_map": {"tok": cell}})
    assert secret not in repr(node_with_dict_cell)
    assert "<$DICT_SECRET_VAR>" in repr(node_with_dict_cell)
    assert node_with_dict_cell.env_map == {"tok": secret}
    assert secret not in repr(node_with_dict_cell)
    blob = pickle.dumps(node_with_dict_cell)
    assert secret.encode("utf-8") not in blob
    unp_node = pickle.loads(blob)
    assert unp_node == node_with_dict_cell
    assert unp_node.env_map == {"tok": secret}

    # Defensive snapshot on _FrozenNode construction: external mutation cannot taint node
    ext_list: list[dict[str, int]] = [{"k": 1}]
    ext_dict: dict[str, list[int]] = {"row": [10, 20]}
    snap_node = _FrozenNode({"lst": ext_list, "dct": ext_dict})
    ext_list[0]["k"] = 999
    ext_list.append({"k": 2})
    ext_dict["row"].append(30)
    ext_dict["extra"] = [0]
    assert snap_node.lst == [{"k": 1}]
    assert snap_node.dct == {"row": [10, 20]}

    # _FrozenNode __dir__ and __eq__ edge cases
    assert dir(yp.sec1) == ["x"]  # type: ignore[attr-defined]
    assert (yp.sec1 == {"x": 10}) is False  # type: ignore[attr-defined]
    assert yp.sec1 != yp.sec2  # type: ignore[attr-defined]
    c1 = _EnvCell("DICT_SECRET_VAR", EnvSpec(inner=StrSpec()), str(tmp_path), True)
    monkeypatch.setenv("OTHER_SECRET_VAR", "different-value")
    c2 = _EnvCell("OTHER_SECRET_VAR", EnvSpec(inner=StrSpec()), str(tmp_path), True)
    n1 = _FrozenNode({"s": c1})
    n2 = _FrozenNode({"s": c2})
    assert n1 != n2
    assert _FrozenNode({"lst": [1, 2], "dct": {"a": [3]}}) == _FrozenNode(
        {"lst": [1, 2], "dct": {"a": [3]}}
    )
    assert _FrozenNode({"lst": [1, 2]}) != _FrozenNode({"lst": [1, 3]})

    # Private module dunder attribute on yamtype raises AttributeError without loading config
    with pytest.raises(AttributeError):
        _ = yp._nonexistent_private  # type: ignore[attr-defined]


def _mp_raise_missing_secret() -> str:
    import yamtype as worker_yp

    return str(worker_yp.secrets.api_key)  # type: ignore[attr-defined]


def test_yamtype_error_pickling_and_multiprocessing_worker_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from yamtype._grammar import Diagnostic

    err = YamtypeError(
        (
            Diagnostic(code="E005", message="missing <$A>", key="secrets.a", value="<$A>"),
            Diagnostic(code="E002", message="bad int", key="model.n", line=3, col=5),
        )
    )
    for proto in range(pickle.HIGHEST_PROTOCOL + 1):
        restored = pickle.loads(pickle.dumps(err, protocol=proto))
        assert isinstance(restored, YamtypeError)
        assert restored.diagnostics == err.diagnostics
        assert str(restored) == str(err)

    (tmp_path / "config.yaml").write_text(
        "!yamtype\nsecrets:\n  api_key: !env(str) UNSET_MP_ERR_KEY\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.delenv("UNSET_MP_ERR_KEY", raising=False)

    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(processes=1) as pool, pytest.raises(YamtypeError) as exc_info:
        pool.apply(_mp_raise_missing_secret)
    assert exc_info.value.diagnostics[0].code == "E005"
    assert exc_info.value.diagnostics[0].value == "UNSET_MP_ERR_KEY"


def test_multifile_runtime_flat_namespaced_overlay_and_pickle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "src" / "pricing").mkdir(parents=True)
    (tmp_path / "config.yaml").write_text(
        "!yamtype\nbogof: !bool true\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "pricing" / "my-promos.yaml").write_text(
        "!yamtype(promos)\nmax_discount: !float(0.0;0.75) 0.40\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "pricing" / "my-promos.prod.yaml").write_text(
        "max_discount: 0.20\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    yp.check()
    assert yp.bogof is True  # type: ignore[attr-defined]
    assert yp.promos.max_discount == 0.40  # type: ignore[attr-defined]
    assert pickle.loads(pickle.dumps(yp.promos)) == yp.promos  # type: ignore[attr-defined]

    monkeypatch.setenv("YAMTYPE_ENV", "prod")
    yp.check()
    assert yp.bogof is True  # type: ignore[attr-defined]
    assert yp.promos.max_discount == 0.20  # type: ignore[attr-defined]


def test_post_fork_multithreaded_detached_env_cell_atomic_invalidation(tmp_path: Path) -> None:
    if not hasattr(os, "fork"):
        pytest.skip("os.fork unavailable on this platform")

    (tmp_path / "config.yaml").write_text(
        "!yamtype\nsecrets:\n  tok: !env(str) ATOMIC_FORK_SECRET\n",
        encoding="utf-8",
    )
    script = f"""
import os
import signal
import sys
import threading
import yamtype as yp

os.environ["YAMTYPE_ROOT"] = {str(tmp_path)!r}
os.environ.pop("YAMTYPE_ENV", None)
os.environ["ATOMIC_FORK_SECRET"] = "parent-secret"

detached = yp.secrets
assert detached.tok == "parent-secret"

pid = os.fork()
if pid == 0:
    try:
        signal.alarm(5)
        os.environ["ATOMIC_FORK_SECRET"] = "child-secret"
        barrier = threading.Barrier(12)
        seen = []
        lock = threading.Lock()

        def reader():
            barrier.wait()
            val = detached.tok
            with lock:
                seen.append(val)

        threads = [threading.Thread(target=reader) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert seen == ["child-secret"] * 12, f"Observed stale secret: {{seen!r}}"
        os._exit(0)
    except BaseException as exc:
        sys.stderr.write(f"child failed: {{exc!r}}\\n")
        os._exit(1)
else:
    _, status = os.waitpid(pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
    assert detached.tok == "parent-secret"
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_reload_updates_yaml_invalidates_env_and_handles_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "!yamtype\nmodel:\n  lr: !float(0.0;1.0) 0.01\n"
        "secrets:\n  workers: !env(int(1;64);default=4) RELOAD_WORKERS\n"
        "  req_tok: !env(str) RELOAD_REQ_TOK\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.setenv("RELOAD_WORKERS", "8")
    monkeypatch.delenv("RELOAD_REQ_TOK", raising=False)

    detached_secrets = yp.secrets  # type: ignore[attr-defined]
    assert yp.model.lr == 0.01  # type: ignore[attr-defined]
    assert detached_secrets.workers == 8

    # Edit YAML and env var (even while req_tok stays unset) -> reload() refreshes everything
    cfg.write_text(
        "!yamtype\nmodel:\n  lr: !float(0.0;1.0) 0.25\n"
        "extra_flag: !bool true\n"
        "secrets:\n  workers: !env(int(1;64);default=4) RELOAD_WORKERS\n"
        "  req_tok: !env(str) RELOAD_REQ_TOK\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("RELOAD_WORKERS", "16")
    yp.reload()

    assert yp.model.lr == 0.25  # type: ignore[attr-defined]
    assert yp.extra_flag is True  # type: ignore[attr-defined]
    assert yp.secrets.workers == 16  # type: ignore[attr-defined]
    # Even previously detached section reference re-reads env var after reload()
    assert detached_secrets.workers == 16

    # Broken edit -> reload() raises YamtypeError and leaves cache cleared (no stale data)
    cfg.write_text("!yamtype\nmodel:\n  lr: !float(0.0;1.0) 99.0\n", encoding="utf-8")
    with pytest.raises(YamtypeError) as exc_bad:
        yp.reload()
    assert exc_bad.value.diagnostics[0].code == "E002"
    with pytest.raises(YamtypeError):
        _ = yp.model.lr  # type: ignore[attr-defined]

    # Fix edit -> reload() recovers cleanly
    cfg.write_text("!yamtype\nmodel:\n  lr: !float(0.0;1.0) 0.5\n", encoding="utf-8")
    yp.reload()
    assert yp.model.lr == 0.5  # type: ignore[attr-defined]


def test_module_dir_notebook_autocomplete_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "config.yaml").write_text(
        "!yamtype\nmodel:\n  lr: !float 0.1\npriors:\n  a: !int 1\n"
        "secrets:\n  api_key: !env(str) DIR_UNSET_SECRET\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("YAMTYPE_ROOT", str(proj))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.delenv("DIR_UNSET_SECRET", raising=False)

    # dir(yp) lists top-level config keys + public API without resolving unset secrets
    names = dir(yp)
    assert names == sorted(
        [
            "YamtypeError",
            "__version__",
            "check",
            "model",
            "priors",
            "reload",
            "secrets",
            "to_dict",
            "to_kwargs",
        ]
    )

    # Empty dir / invalid YAML -> dir(yp) falls back gracefully instead of crashing
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("YAMTYPE_ROOT", str(empty))
    assert dir(yp) == ["YamtypeError", "__version__", "check", "reload", "to_dict", "to_kwargs"]

    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "config.yaml").write_text("!yamtype\nbad: 123\n", encoding="utf-8")
    monkeypatch.setenv("YAMTYPE_ROOT", str(broken))
    assert dir(yp) == ["YamtypeError", "__version__", "check", "reload", "to_dict", "to_kwargs"]


def test_to_dict_nested_json_serializable_and_secret_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from yamtype._grammar import EnvSpec, StrSpec
    from yamtype._runtime import _EnvCell

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".yamtype").write_text("dotenv = true\n", encoding="utf-8")
    (proj / ".env").write_text("TD_SECRET=DOTENV_SECRET_DO_NOT_LEAK\n", encoding="utf-8")
    (proj / "config.yaml").write_text(
        "!yamtype\n"
        "model:\n"
        "  name: !str resnet\n"
        "  lr: !float(0.0;1.0) 0.05\n"
        "  tags: !list(str) [a, b]\n"
        "  note: !str? null\n"
        "  created: !date 2027-01-01\n"
        "  updated: !datetime 2027-01-01T10:30:00Z\n"
        "  out_dir: !path data/out\n"
        "  nested:\n"
        "    depth: !int 3\n"
        "  int_map: !dict(int;str)\n"
        "    1: one\n"
        "  bool_map: !dict(bool;int)\n"
        "    true: 1\n"
        "  date_map: !dict(date;path)\n"
        "    2027-01-01: data/jan.csv\n"
        "secrets:\n"
        "  api_key: !env(str) TD_SECRET\n"
        "  unset_key: !env(str) TD_UNSET_SECRET\n"
        "top_env: !env(str) TD_TOP_SECRET\n",
        encoding="utf-8",
    )
    (proj / "config.prod.yaml").write_text(
        "secrets:\n  api_key: OVERLAY_LITERAL_DO_NOT_LEAK\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("YAMTYPE_ROOT", str(proj))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.setenv("TD_TOP_SECRET", "LIVE_TOP_SECRET_999")
    monkeypatch.delenv("TD_SECRET", raising=False)
    monkeypatch.delenv("TD_UNSET_SECRET", raising=False)

    # Resolve TD_SECRET and TD_TOP_SECRET first so cells hold cached secrets in memory
    assert yp.secrets.api_key == "DOTENV_SECRET_DO_NOT_LEAK"  # type: ignore[attr-defined]
    assert yp.top_env == "LIVE_TOP_SECRET_999"  # type: ignore[attr-defined]

    exported = yp.to_dict()
    assert exported == yp.to_dict(yp)
    assert exported["top_env"] == "<$TD_TOP_SECRET>"
    assert exported["secrets"] == {
        "api_key": "<$TD_SECRET>",
        "unset_key": "<$TD_UNSET_SECRET>",
    }
    assert exported["model"] == {
        "name": "resnet",
        "lr": 0.05,
        "tags": ["a", "b"],
        "note": None,
        "created": "2027-01-01",
        "updated": "2027-01-01T10:30:00+00:00",
        "out_dir": str((proj / "data" / "out").resolve()),
        "nested": {"depth": 3},
        "int_map": {"1": "one"},
        "bool_map": {"true": 1},
        "date_map": {"2027-01-01": str((proj / "data" / "jan.csv").resolve())},
    }

    # Strictly JSON-serializable round-trip with zero secrets anywhere
    encoded = json.dumps(exported, allow_nan=False)
    assert json.loads(encoded) == exported
    assert "DOTENV_SECRET_DO_NOT_LEAK" not in encoded
    assert "LIVE_TOP_SECRET_999" not in encoded

    # Single-section export + mutating returned dict does not mutate frozen config
    model_dict = yp.to_dict(yp.model)  # type: ignore[attr-defined]
    assert model_dict == exported["model"]
    model_dict["name"] = "mutated"
    assert yp.model.name == "resnet"  # type: ignore[attr-defined]

    # Overlaid !env leaf reflects literal value in to_dict() while genuine !env stays masked
    monkeypatch.setenv("YAMTYPE_ENV", "prod")
    prod_exported = yp.to_dict()
    assert prod_exported["secrets"] == {
        "api_key": "OVERLAY_LITERAL_DO_NOT_LEAK",
        "unset_key": "<$TD_UNSET_SECRET>",
    }
    unpickled_sec = pickle.loads(pickle.dumps(yp.secrets))  # type: ignore[attr-defined]
    assert yp.to_dict(unpickled_sec) == {
        "api_key": "OVERLAY_LITERAL_DO_NOT_LEAK",
        "unset_key": "<$TD_UNSET_SECRET>",
    }

    # dict / Mapping passed directly to to_dict() exports cleanly without resolving _EnvCell
    from types import MappingProxyType

    assert type(yp.model.int_map) is dict  # type: ignore[attr-defined]
    assert type(yp.model.date_map) is dict  # type: ignore[attr-defined]
    assert yp.to_dict(yp.model.int_map) == {"1": "one"}  # type: ignore[attr-defined]
    assert yp.to_dict(yp.model.date_map) == {  # type: ignore[attr-defined]
        "2027-01-01": str((proj / "data" / "jan.csv").resolve())
    }
    cell = _EnvCell("DICT_NEVER_RESOLVE", EnvSpec(inner=StrSpec()), str(proj), True)
    env_plain_dict = {"k": cell}
    assert yp.to_dict(env_plain_dict) == {"k": "<$DICT_NEVER_RESOLVE>"}
    assert yp.to_dict(MappingProxyType(env_plain_dict)) == {"k": "<$DICT_NEVER_RESOLVE>"}
    manual_node = _FrozenNode({"d": env_plain_dict})
    assert yp.to_dict(manual_node) == {"d": {"k": "<$DICT_NEVER_RESOLVE>"}}

    # Invalid arguments raise TypeError
    for bad_arg in (123, [1, 2], "not_a_dict"):
        with pytest.raises(TypeError, match="config section"):
            yp.to_dict(bad_arg)

    # Audit hook confirms to_dict() NEVER opens .env even when dotenv = true
    audit_script = """
import json, sys
import yamtype as yp

env_opens = []
def hook(event, args):
    if event == "open" and ".env" in str(args[0]):
        env_opens.append(str(args[0]))

sys.addaudithook(hook)
data = yp.to_dict()
dumped = json.dumps(data, allow_nan=False)
assert "DOTENV_SECRET_DO_NOT_LEAK" not in dumped
assert "<$TD_SECRET>" in dumped
assert env_opens == [], f"Unexpected .env open: {env_opens}"
"""
    sub_env = dict(os.environ)
    sub_env["YAMTYPE_ROOT"] = str(proj)
    sub_env.pop("YAMTYPE_ENV", None)
    sub_env.pop("TD_SECRET", None)
    sub_env.pop("TD_UNSET_SECRET", None)
    sub_env.pop("TD_TOP_SECRET", None)
    proc = subprocess.run(
        [sys.executable, "-c", audit_script],
        cwd=proj,
        env=sub_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_check_emits_user_warning_on_near_miss_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.yaml").write_text("!yamtype\nx: !int 1\n", encoding="utf-8")
    (tmp_path / "promos.yaml").write_text("!yamltype(promos)\nbogof: !bool true\n", "utf-8")
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)

    with pytest.warns(UserWarning, match=r"W001.*!yamltype\(promos\)") as record:
        yp.check()
    # Warning stacklevel must point to this test call site, not yamtype/__init__.py
    assert Path(record[0].filename).name == Path(__file__).name


def test_reload_chdir_safe_and_typo_recovery_in_subprocess(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    other = tmp_path / "other"
    proj.mkdir()
    other.mkdir()
    (proj / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    # `other` is a valid project too, so a wrong root lookup after chdir would load it silently
    (other / "pyproject.toml").write_text('[project]\nname = "other"\n', encoding="utf-8")
    (other / "config.yaml").write_text("!yamtype\nmodel:\n  lr: !float 999\n", encoding="utf-8")
    cfg = proj / "config.yaml"

    script = f"""
import os
from pathlib import Path
import yamtype as yp
from yamtype._grammar import YamtypeError

cfg = Path({str(cfg)!r})
assert yp.model.lr == 0.01
os.chdir({str(other)!r})

# 1. Edit YAML while chdir'd in unrelated dir -> reload() still refreshes from cached root
cfg.write_text("!yamtype\\nmodel:\\n  lr: !float(0.0;1.0) 0.25\\n", encoding="utf-8")
yp.reload()
assert yp.model.lr == 0.25

# 2. Broken edit -> reload() fails cleanly, then fixed edit -> direct access & check() & reload()
#    all still recover after chdir without losing the cached project root
cfg.write_text("!yamtype\\nmodel:\\n  lr: !float(0.0;1.0) 99.0\\n", encoding="utf-8")
try:
    yp.reload()
    raise AssertionError("Expected YamtypeError")
except YamtypeError as exc:
    assert exc.diagnostics[0].code == "E002"

cfg.write_text("!yamtype\\nmodel:\\n  lr: !float(0.0;1.0) 0.5\\n", encoding="utf-8")
assert yp.model.lr == 0.5

cfg.write_text("!yamtype\\nmodel:\\n  lr: !float(0.0;1.0) 99.0\\n", encoding="utf-8")
try:
    yp.reload()
    raise AssertionError("Expected YamtypeError")
except YamtypeError as exc:
    assert exc.diagnostics[0].code == "E002"

cfg.write_text("!yamtype\\nmodel:\\n  lr: !float(0.0;1.0) 0.6\\n", encoding="utf-8")
yp.check()
assert yp.model.lr == 0.6

yp.reload()
assert yp.model.lr == 0.6
"""
    for root_val in (None, "."):
        cfg.write_text("!yamtype\nmodel:\n  lr: !float(0.0;1.0) 0.01\n", encoding="utf-8")
        env = dict(os.environ)
        if root_val is None:
            env.pop("YAMTYPE_ROOT", None)
        else:
            env["YAMTYPE_ROOT"] = root_val
        env.pop("YAMTYPE_ENV", None)
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=proj,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"root={root_val!r}: {proc.stderr}"


def test_reload_concurrency_and_dir_oserror_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "conc_reload"
    proj.mkdir()
    (proj / "config.yaml").write_text(
        "!yamtype\nmodel:\n  lr: !float 0.05\nsecrets:\n  tok: !env(str) CONC_RELOAD_TOK\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("YAMTYPE_ROOT", str(proj))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.setenv("CONC_RELOAD_TOK", "secret-val-1")

    assert yp.model.lr == 0.05  # type: ignore[attr-defined]
    assert yp.secrets.tok == "secret-val-1"  # type: ignore[attr-defined]

    barrier = threading.Barrier(12)
    errors: list[BaseException] = []
    err_lock = threading.Lock()

    def worker(idx: int) -> None:
        try:
            barrier.wait()
            for _ in range(15):
                if idx % 3 == 0:
                    yp.reload()
                elif idx % 3 == 1:
                    assert yp.model.lr == 0.05  # type: ignore[attr-defined]
                    assert yp.secrets.tok == "secret-val-1"  # type: ignore[attr-defined]
                else:
                    names = dir(yp)
                    assert "model" in names and "secrets" in names
                    exported = yp.to_dict()
                    assert exported["secrets"] == {"tok": "<$CONC_RELOAD_TOK>"}
        except BaseException as exc:  # pragma: no cover
            with err_lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []

    # Stale in-flight cold yp.check() must NOT repopulate _CACHE after a concurrent reload()
    import yamtype._loader as loader_mod
    import yamtype._runtime as rt

    cache_key = (str(proj), None)
    rt._CACHE.pop(cache_key, None)
    real_check_project = loader_mod.check_project

    def _check_project_with_concurrent_failed_reload(*args: Any, **kwargs: Any) -> Any:
        res = real_check_project(*args, **kwargs)
        (proj / "config.yaml").write_text("!yamtype\nmodel:\n  lr: !float bad\n", encoding="utf-8")
        with pytest.raises(YamtypeError):
            yp.reload()
        return res

    monkeypatch.setattr(loader_mod, "check_project", _check_project_with_concurrent_failed_reload)
    yp.check(strict_env=False)
    assert cache_key not in rt._CACHE

    # dir(yp) falls back gracefully on PermissionError / OSError (not just FileNotFoundError)
    def _raise_perm() -> Any:
        raise PermissionError("denied")

    monkeypatch.setattr(rt, "_get_root_node", _raise_perm)
    assert dir(yp) == ["YamtypeError", "__version__", "check", "reload", "to_dict", "to_kwargs"]


def test_reactive_env_updates_on_environ_dotenv_flag_and_dotenv_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "reactive_env"
    proj.mkdir()
    (proj / "config.yaml").write_text(
        """!yamtype
secrets:
  workers: !env(int(1;64);default=4) REACT_WORKERS
  req_key: !env(str(min=1)) REACT_REQ_KEY
  opt_tok: !env(str)? REACT_OPT_TOK
""",
        encoding="utf-8",
    )
    dotenv_path = proj / ".env"
    dotenv_path.write_text("REACT_WORKERS=12\nREACT_REQ_KEY=from-dotenv-v1\n", encoding="utf-8")

    monkeypatch.setenv("YAMTYPE_ROOT", str(proj))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)
    monkeypatch.delenv("REACT_WORKERS", raising=False)
    monkeypatch.delenv("REACT_REQ_KEY", raising=False)
    monkeypatch.delenv("REACT_OPT_TOK", raising=False)

    detached = yp.secrets  # type: ignore[attr-defined]

    # 1. Default & nullable values when unset and dotenv disabled
    assert yp.secrets.workers == 4  # type: ignore[attr-defined]
    assert detached.workers == 4
    assert yp.secrets.opt_tok is None  # type: ignore[attr-defined]

    # 2. Setting, mutating, invalidating, and deleting os.environ updates immediately
    monkeypatch.setenv("REACT_WORKERS", "16")
    assert yp.secrets.workers == 16  # type: ignore[attr-defined]
    assert detached.workers == 16

    monkeypatch.setenv("REACT_WORKERS", "32")
    assert yp.secrets.workers == 32  # type: ignore[attr-defined]

    monkeypatch.setenv("REACT_WORKERS", "999")
    with pytest.raises(YamtypeError) as exc_oob:
        _ = yp.secrets.workers  # type: ignore[attr-defined]
    assert exc_oob.value.diagnostics[0].code == "E002"

    monkeypatch.delenv("REACT_WORKERS", raising=False)
    assert yp.secrets.workers == 4  # type: ignore[attr-defined]

    # 3. Required !env: set -> empty (E002) -> deleted (E005) -> re-set
    monkeypatch.setenv("REACT_REQ_KEY", "live-1")
    assert yp.secrets.req_key == "live-1"  # type: ignore[attr-defined]
    monkeypatch.setenv("REACT_REQ_KEY", "")
    with pytest.raises(YamtypeError) as exc_empty:
        _ = yp.secrets.req_key  # type: ignore[attr-defined]
    assert exc_empty.value.diagnostics[0].code == "E002"
    monkeypatch.delenv("REACT_REQ_KEY", raising=False)
    with pytest.raises(YamtypeError) as exc_missing:
        _ = yp.secrets.req_key  # type: ignore[attr-defined]
    assert exc_missing.value.diagnostics[0].code == "E005"

    # 4. Nullable !env transitions None -> value -> None
    monkeypatch.setenv("REACT_OPT_TOK", "tok-1")
    assert yp.secrets.opt_tok == "tok-1"  # type: ignore[attr-defined]
    monkeypatch.delenv("REACT_OPT_TOK", raising=False)
    assert yp.secrets.opt_tok is None  # type: ignore[attr-defined]

    # 5. Toggling YAMTYPE_DOTENV reactively enables/disables .env fallback and catches bad values
    monkeypatch.setenv("YAMTYPE_DOTENV", "1")
    assert yp.secrets.workers == 12  # type: ignore[attr-defined]
    assert yp.secrets.req_key == "from-dotenv-v1"  # type: ignore[attr-defined]

    monkeypatch.setenv("YAMTYPE_DOTENV", "0")
    assert yp.secrets.workers == 4  # type: ignore[attr-defined]
    with pytest.raises(YamtypeError) as exc_disabled:
        _ = yp.secrets.req_key  # type: ignore[attr-defined]
    assert exc_disabled.value.diagnostics[0].code == "E005"

    monkeypatch.setenv("YAMTYPE_DOTENV", "invalid-flag")
    with pytest.raises(YamtypeError) as exc_bad_flag:
        _ = yp.secrets.workers  # type: ignore[attr-defined]
    assert exc_bad_flag.value.diagnostics[0].code == "E006"

    # 6. Editing, deleting, and recreating enabled .env file updates automatically
    monkeypatch.setenv("YAMTYPE_DOTENV", "1")
    assert yp.secrets.req_key == "from-dotenv-v1"  # type: ignore[attr-defined]
    dotenv_path.write_text("REACT_WORKERS=24\nREACT_REQ_KEY=from-dotenv-v2\n", encoding="utf-8")
    st = os.stat(dotenv_path)
    os.utime(dotenv_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert yp.secrets.workers == 24  # type: ignore[attr-defined]
    assert yp.secrets.req_key == "from-dotenv-v2"  # type: ignore[attr-defined]

    dotenv_path.unlink()
    assert yp.secrets.workers == 4  # type: ignore[attr-defined]
    with pytest.raises(YamtypeError) as exc_unlinked:
        _ = yp.secrets.req_key  # type: ignore[attr-defined]
    assert exc_unlinked.value.diagnostics[0].code == "E005"

    dotenv_path.write_text("REACT_WORKERS=48\nREACT_REQ_KEY=from-dotenv-v3\n", encoding="utf-8")
    assert yp.secrets.workers == 48  # type: ignore[attr-defined]
    assert yp.secrets.req_key == "from-dotenv-v3"  # type: ignore[attr-defined]

    # 7. Repeated reads with unchanged .env do NOT re-open .env (cache hit via stat signature)
    audit_script = f"""
import sys
from pathlib import Path
import yamtype as yp

dotenv_resolved = str((Path({str(proj)!r}) / ".env").resolve())
opens = 0
def hook(event, args):
    global opens
    if event == "open" and str(args[0]) == dotenv_resolved:
        opens += 1

sys.addaudithook(hook)
assert yp.secrets.workers == 48
assert opens == 1, f"Expected 1 .env open on first read, got {{opens}}"
for _ in range(10):
    assert yp.secrets.workers == 48
assert opens == 1, f"Expected cached hits without re-opening .env, got {{opens}}"
"""
    sub_env = dict(os.environ)
    sub_env["YAMTYPE_ROOT"] = str(proj)
    sub_env["YAMTYPE_DOTENV"] = "1"
    sub_env.pop("YAMTYPE_ENV", None)
    sub_env.pop("REACT_WORKERS", None)
    proc = subprocess.run(
        [sys.executable, "-c", audit_script],
        cwd=proj,
        env=sub_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_reactive_env_concurrent_mutations_and_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.yaml").write_text(
        "!yamtype\nsecrets:\n  workers: !env(int(1;64);default=4) CONC_MUT_WORKERS\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.setenv("CONC_MUT_WORKERS", "8")

    allowed = {4, 8, 16, 32}
    barrier = threading.Barrier(8)
    errors: list[BaseException] = []
    err_lock = threading.Lock()

    def worker(idx: int) -> None:
        try:
            barrier.wait()
            for step in range(40):
                if idx == 0:
                    val = ("8", "16", "32", None)[step % 4]
                    if val is None:
                        os.environ.pop("CONC_MUT_WORKERS", None)
                    else:
                        os.environ["CONC_MUT_WORKERS"] = val
                else:
                    seen = int(yp.secrets.workers)  # type: ignore[attr-defined]
                    assert seen in allowed, f"Unexpected value: {seen}"
        except BaseException as exc:  # pragma: no cover
            with err_lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []

    monkeypatch.setenv("CONC_MUT_WORKERS", "20")
    assert yp.secrets.workers == 20  # type: ignore[attr-defined]


def test_reactive_env_aba_race_safety_and_k8s_dotenv_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yamtype._env as env_mod

    proj = tmp_path / "aba_proj"
    proj.mkdir()
    (proj / "config.yaml").write_text(
        "!yamtype\nsecrets:\n  tok: !env(str;default=def_val) ABA_RACE_TOK\n",
        encoding="utf-8",
    )
    (proj / ".yamtype").write_text("dotenv = true\n", encoding="utf-8")
    (proj / ".env").write_text("ABA_RACE_TOK=from-dotenv\n", encoding="utf-8")

    monkeypatch.setenv("YAMTYPE_ROOT", str(proj))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.setenv("YAMTYPE_DOTENV", "1")
    monkeypatch.delenv("ABA_RACE_TOK", raising=False)

    # 1. Transient ABA mutations on os.environ[var_name] AND YAMTYPE_DOTENV during .env fallback
    #    must never poison _EnvCell._cache with stale env or disabled-dotenv default values
    real_read = env_mod._read_and_parse_dotenv
    injected = False

    def _racing_read(dotenv_path: Path, config_root: Path) -> Any:
        nonlocal injected
        if not injected:
            injected = True
            os.environ["ABA_RACE_TOK"] = "TRANSIENT_ENV_VAL"
            os.environ["YAMTYPE_DOTENV"] = "0"
            try:
                return real_read(dotenv_path, config_root)
            finally:
                os.environ.pop("ABA_RACE_TOK", None)
                os.environ["YAMTYPE_DOTENV"] = "1"
        return real_read(dotenv_path, config_root)

    monkeypatch.setattr(env_mod, "_read_and_parse_dotenv", _racing_read)
    assert yp.secrets.tok == "from-dotenv"  # type: ignore[attr-defined]
    assert yp.secrets.tok == "from-dotenv"  # type: ignore[attr-defined]
    assert injected is True

    # 2. Kubernetes ..data symlink rotation on mounted .env updates !env reactively
    k8s = tmp_path / "k8s_dotenv"
    k8s.mkdir()
    snap1 = k8s / "..2027_01_01"
    snap2 = k8s / "..2027_01_02"
    snap1.mkdir()
    snap2.mkdir()
    (snap1 / "config.yaml").write_text(
        "!yamtype\nsecrets:\n  tok: !env(str) K8S_ROT_TOK\n", encoding="utf-8"
    )
    (snap2 / "config.yaml").write_text(
        "!yamtype\nsecrets:\n  tok: !env(str) K8S_ROT_TOK\n", encoding="utf-8"
    )
    (snap1 / ".yamtype").write_text('dotenv = "..data/.env"\n', encoding="utf-8")
    (snap2 / ".yamtype").write_text('dotenv = "..data/.env"\n', encoding="utf-8")
    (snap1 / ".env").write_text("K8S_ROT_TOK=secret-v1\n", encoding="utf-8")
    (snap2 / ".env").write_text("K8S_ROT_TOK=secret-v2\n", encoding="utf-8")
    try:
        (k8s / "..data").symlink_to(snap1.name, target_is_directory=True)
        (k8s / "config.yaml").symlink_to("..data/config.yaml")
        (k8s / ".yamtype").symlink_to("..data/.yamtype")
        (k8s / ".env").symlink_to("..data/.env")
    except OSError:
        if os.name == "nt":
            return
        raise

    monkeypatch.setenv("YAMTYPE_ROOT", str(k8s))
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)
    monkeypatch.delenv("K8S_ROT_TOK", raising=False)
    assert yp.secrets.tok == "secret-v1"  # type: ignore[attr-defined]

    # Atomically swap ..data -> ..2027_01_02
    tmp_link = k8s / "..data_tmp"
    tmp_link.symlink_to(snap2.name, target_is_directory=True)
    os.replace(tmp_link, k8s / "..data")
    assert yp.secrets.tok == "secret-v2"  # type: ignore[attr-defined]


class _FakeIPythonEvents:
    def __init__(self) -> None:
        self.registrations: list[tuple[str, Any]] = []

    def register(self, event: str, callback: Any) -> None:
        self.registrations.append((event, callback))

    def trigger_pre_run_cell(
        self,
        info: object = None,
        *,
        with_arg: bool = True,
        as_kwarg: bool = False,
    ) -> None:
        for event, cb in list(self.registrations):
            if event == "pre_run_cell":
                if as_kwarg:
                    cb(info=info)
                elif with_arg:
                    cb(info)
                else:
                    cb()


class _FakeIPythonShell:
    def __init__(self) -> None:
        self.events = _FakeIPythonEvents()


def _make_fake_ipython_module(shell: object) -> Any:
    import types

    mod = types.ModuleType("IPython")
    mod.get_ipython = lambda: shell  # type: ignore[attr-defined]
    return mod


def test_ipython_hook_lazy_registration_and_zero_overhead_when_absent(tmp_path: Path) -> None:
    proj = tmp_path / "nb_lazy"
    proj.mkdir()
    cfg = proj / "config.yaml"
    cfg.write_text("!yamtype\nmodel:\n  lr: !float 0.01\n", encoding="utf-8")

    # 1. When IPython is absent: never imported, watched_files stays empty, zero hooks
    script_absent = f"""
import sys
import yamtype as yp
from yamtype._runtime import _CACHE

assert "IPython" not in sys.modules
assert yp.model.lr == 0.01
assert "IPython" not in sys.modules
entry = _CACHE[({str(proj)!r}, None)]
assert entry.watched_files == ()
"""
    env = dict(os.environ)
    env["YAMTYPE_ROOT"] = str(proj)
    env.pop("YAMTYPE_ENV", None)
    proc_absent = subprocess.run(
        [sys.executable, "-c", script_absent],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_absent.returncode == 0, proc_absent.stderr

    # 2. When IPython IS in sys.modules: NO registration on import; registered lazily ONCE on load,
    #    and firing pre_run_cell with unchanged files never re-opens config.yaml
    script_ipython = f"""
import sys, types
from pathlib import Path

cfg_resolved = str((Path({str(proj)!r}) / "config.yaml").resolve())
opens = 0
def hook(event, args):
    global opens
    if event == "open" and str(args[0]) == cfg_resolved:
        opens += 1

sys.addaudithook(hook)

registrations = []
class FakeEvents:
    def register(self, event, cb):
        registrations.append((event, cb))

class FakeShell:
    def __init__(self):
        self.events = FakeEvents()

shell = FakeShell()
ip_mod = types.ModuleType("IPython")
ip_mod.get_ipython = lambda: shell
sys.modules["IPython"] = ip_mod

import yamtype as yp

# Zero registration and zero config I/O at import time!
assert registrations == [], f"Hook registered eagerly on import: {{registrations}}"
assert opens == 0, f"Unexpected config open on import: {{opens}}"

# First config load registers pre_run_cell exactly once
assert yp.model.lr == 0.01
assert len(registrations) == 1
assert registrations[0][0] == "pre_run_cell"
opens_after_load = opens
assert opens_after_load >= 1

# Unchanged pre_run_cell hook is a no-op with zero YAML re-opens
registrations[0][1](object())
assert yp.model.lr == 0.01
assert opens == opens_after_load

# Subsequent reads & manual reload() do NOT register duplicate callbacks on the same shell
yp.reload()
yp.check()
assert len(registrations) == 1
"""
    proc_ip = subprocess.run(
        [sys.executable, "-c", script_ipython],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ip.returncode == 0, proc_ip.stderr

    # 3. Cold yp.check() before first attribute access ALSO registers hook lazily
    script_cold_check = """
import sys, types

registrations = []
class FakeEvents:
    def register(self, event, cb):
        registrations.append((event, cb))

class FakeShell:
    def __init__(self):
        self.events = FakeEvents()

shell = FakeShell()
ip_mod = types.ModuleType("IPython")
ip_mod.get_ipython = lambda: shell
sys.modules["IPython"] = ip_mod

import yamtype as yp

assert registrations == []
yp.check()
assert len(registrations) == 1
assert registrations[0][0] == "pre_run_cell"
"""
    proc_chk = subprocess.run(
        [sys.executable, "-c", script_cold_check],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_chk.returncode == 0, proc_chk.stderr

    # 4. When IPython is imported in a plain script (get_ipython() -> None): zero hooks & no watch
    script_no_shell = f"""
import sys, types

ip_mod = types.ModuleType("IPython")
ip_mod.get_ipython = lambda: None
sys.modules["IPython"] = ip_mod

import yamtype as yp
from yamtype._runtime import _CACHE

assert yp.model.lr == 0.01
entry = _CACHE[({str(proj)!r}, None)]
assert entry.watched_files == ()
"""
    proc_ns = subprocess.run(
        [sys.executable, "-c", script_no_shell],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ns.returncode == 0, proc_ns.stderr


def test_ipython_pre_run_cell_auto_refresh_noop_overlays_settings_and_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yamtype._runtime as rt

    proj = tmp_path / "nb_auto"
    proj.mkdir()
    cfg = proj / "config.yaml"
    promos = proj / "promos.yaml"
    overlay_prod = proj / "config.prod.yaml"
    overlay_staging = proj / "config.staging.yaml"
    yamtype_rc = proj / ".yamtype"
    dotenv_path = proj / ".env"

    cfg.write_text(
        "!yamtype\nmodel:\n  lr: !float(0.0;1.0) 0.01\n"
        "secrets:\n  workers: !env(int(1;64);default=4) NB_WORKERS\n",
        encoding="utf-8",
    )
    promos.write_text("!yamtype(promos)\nbogof: !bool true\n", encoding="utf-8")
    overlay_prod.write_text("model:\n  lr: 0.05\n", encoding="utf-8")
    overlay_staging.write_text("model:\n  lr: 0.02\n", encoding="utf-8")

    shell = _FakeIPythonShell()
    monkeypatch.setitem(sys.modules, "IPython", _make_fake_ipython_module(shell))
    monkeypatch.setenv("YAMTYPE_ROOT", str(proj))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)
    monkeypatch.delenv("NB_WORKERS", raising=False)

    # Initial load registers hook once
    assert yp.model.lr == 0.01  # type: ignore[attr-defined]
    assert yp.promos.bogof is True  # type: ignore[attr-defined]
    assert len(shell.events.registrations) == 1
    cache_key = (str(proj), None)
    entry_before = rt._CACHE[cache_key]

    # 1. No-op when unchanged (positional, keyword info=, and 0-arg IPython event invocations)
    shell.events.trigger_pre_run_cell(info=object(), with_arg=True)
    shell.events.trigger_pre_run_cell(info=object(), as_kwarg=True)
    shell.events.trigger_pre_run_cell(with_arg=False)
    assert rt._CACHE.get(cache_key) is entry_before

    # 2. Editing a disabled .env file is a no-op (not watched when dotenv = false)
    dotenv_path.write_text("NB_WORKERS=32\n", encoding="utf-8")
    shell.events.trigger_pre_run_cell(info=object())
    assert rt._CACHE.get(cache_key) is entry_before
    assert yp.secrets.workers == 4  # type: ignore[attr-defined]

    # 3. Editing base YAML with timestamp change (same byte size) invalidates cache
    cfg.write_text(
        "!yamtype\nmodel:\n  lr: !float(0.0;1.0) 0.09\n"
        "secrets:\n  workers: !env(int(1;64);default=4) NB_WORKERS\n",
        encoding="utf-8",
    )
    st = os.stat(cfg)
    os.utime(cfg, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    shell.events.trigger_pre_run_cell(info=object())
    assert cache_key not in rt._CACHE
    assert yp.model.lr == 0.09  # type: ignore[attr-defined]

    # 4. Editing base YAML with size change at IDENTICAL mtime still invalidates cache
    st_same = os.stat(cfg)
    cfg.write_text(
        "!yamtype\nmodel:\n  lr: !float(0.0;1.0) 0.12345\n"
        "secrets:\n  workers: !env(int(1;64);default=4) NB_WORKERS\n",
        encoding="utf-8",
    )
    os.utime(cfg, ns=(st_same.st_atime_ns, st_same.st_mtime_ns))
    shell.events.trigger_pre_run_cell(info=object())
    assert cache_key not in rt._CACHE
    assert yp.model.lr == 0.12345  # type: ignore[attr-defined]

    # 5. Editing secondary multi-file !yamtype(promos) invalidates cache
    promos.write_text("!yamtype(promos)\nbogof: !bool false\n", encoding="utf-8")
    st_p = os.stat(promos)
    os.utime(promos, ns=(st_p.st_atime_ns, st_p.st_mtime_ns + 1_000_000_000))
    shell.events.trigger_pre_run_cell(info=object())
    assert yp.promos.bogof is False  # type: ignore[attr-defined]

    # 6. Deleting secondary YAML file (disappeared) invalidates cache
    promos.unlink()
    shell.events.trigger_pre_run_cell(info=object())
    assert cache_key not in rt._CACHE
    with pytest.raises(AttributeError):
        _ = yp.promos  # type: ignore[attr-defined]
    assert yp.model.lr == 0.12345  # type: ignore[attr-defined]

    # 7. Creating settings file (.yamtype with dotenv = true) invalidates cache & enables .env
    yamtype_rc.write_text("dotenv = true\n", encoding="utf-8")
    shell.events.trigger_pre_run_cell(info=object())
    assert cache_key not in rt._CACHE
    assert yp.secrets.workers == 32  # type: ignore[attr-defined]

    # 8. Editing enabled .env file invalidates cache and bumps _cache_gen
    gen_before = rt._cache_gen
    dotenv_path.write_text("NB_WORKERS=64\n", encoding="utf-8")
    st_env = os.stat(dotenv_path)
    os.utime(dotenv_path, ns=(st_env.st_atime_ns, st_env.st_mtime_ns + 1_000_000_000))
    shell.events.trigger_pre_run_cell(info=object())
    assert cache_key not in rt._CACHE
    assert rt._cache_gen > gen_before
    assert yp.secrets.workers == 64  # type: ignore[attr-defined]

    # 9. Deleting enabled .env file invalidates cache
    dotenv_path.unlink()
    shell.events.trigger_pre_run_cell(info=object())
    assert cache_key not in rt._CACHE
    assert yp.secrets.workers == 4  # type: ignore[attr-defined]

    # 10. Deleting settings file (.yamtype) & editing pyproject.toml invalidate cache
    yamtype_rc.unlink()
    shell.events.trigger_pre_run_cell(info=object())
    assert cache_key not in rt._CACHE
    assert yp.model.lr == 0.12345  # type: ignore[attr-defined]

    pyproject = proj / "pyproject.toml"
    dotenv_path.write_text("NB_WORKERS=40\n", encoding="utf-8")
    pyproject.write_text("[tool.yamtype]\ndotenv = true\n", encoding="utf-8")
    shell.events.trigger_pre_run_cell(info=object())
    assert cache_key not in rt._CACHE
    assert yp.secrets.workers == 40  # type: ignore[attr-defined]

    pyproject.write_text("[tool.yamtype]\ndotenv = false\n", encoding="utf-8")
    st_py = os.stat(pyproject)
    os.utime(pyproject, ns=(st_py.st_atime_ns, st_py.st_mtime_ns + 1_000_000_000))
    shell.events.trigger_pre_run_cell(info=object())
    assert cache_key not in rt._CACHE
    assert yp.secrets.workers == 4  # type: ignore[attr-defined]
    dotenv_path.unlink()
    pyproject.unlink()
    shell.events.trigger_pre_run_cell(info=object())

    # 11. Active overlay edit, partial overlay creation, ambiguity, & disappearance invalidate;
    #     inactive overlay edit is a no-op
    promos.write_text("!yamtype(promos)\nbogof: !bool true\n", encoding="utf-8")
    monkeypatch.setenv("YAMTYPE_ENV", "prod")
    prod_key = (str(proj), "prod")
    assert yp.model.lr == 0.05  # type: ignore[attr-defined]
    assert yp.promos.bogof is True  # type: ignore[attr-defined]
    prod_entry = rt._CACHE[prod_key]

    overlay_staging.write_text("model:\n  lr: 0.77\n", encoding="utf-8")
    st_st = os.stat(overlay_staging)
    os.utime(overlay_staging, ns=(st_st.st_atime_ns, st_st.st_mtime_ns + 1_000_000_000))
    shell.events.trigger_pre_run_cell(info=object())
    assert rt._CACHE.get(prod_key) is prod_entry

    # Creating a new partial overlay for promos.yaml invalidates cache & picks up override
    promos_prod = proj / "promos.prod.yaml"
    promos_prod.write_text("bogof: false\n", encoding="utf-8")
    shell.events.trigger_pre_run_cell(info=object())
    assert prod_key not in rt._CACHE
    assert yp.promos.bogof is False  # type: ignore[attr-defined]
    promos_prod.unlink()
    promos.unlink()
    shell.events.trigger_pre_run_cell(info=object())
    assert yp.model.lr == 0.05  # type: ignore[attr-defined]

    # Creating a conflicting .yml next to active .yaml overlay invalidates & surfaces E013
    overlay_prod_yml = proj / "config.prod.yml"
    overlay_prod_yml.write_text("model:\n  lr: 0.44\n", encoding="utf-8")
    shell.events.trigger_pre_run_cell(info=object())
    assert prod_key not in rt._CACHE
    with pytest.raises(YamtypeError) as exc_e013:
        _ = yp.model.lr  # type: ignore[attr-defined]
    assert exc_e013.value.diagnostics[0].code == "E013"
    overlay_prod_yml.unlink()
    assert yp.model.lr == 0.05  # type: ignore[attr-defined]

    overlay_prod.write_text("model:\n  lr: 0.35\n", encoding="utf-8")
    st_ov = os.stat(overlay_prod)
    os.utime(overlay_prod, ns=(st_ov.st_atime_ns, st_ov.st_mtime_ns + 1_000_000_000))
    shell.events.trigger_pre_run_cell(info=object())
    assert prod_key not in rt._CACHE
    assert yp.model.lr == 0.35  # type: ignore[attr-defined]

    overlay_prod.unlink()
    shell.events.trigger_pre_run_cell(info=object())
    assert prod_key not in rt._CACHE
    with pytest.raises(YamtypeError) as exc_e012:
        _ = yp.model.lr  # type: ignore[attr-defined]
    assert exc_e012.value.diagnostics[0].code == "E012"

    # 12. Broken YAML edit does NOT crash pre_run_cell itself; recovers automatically once fixed
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    assert yp.model.lr == 0.12345  # type: ignore[attr-defined]
    cfg.write_text("!yamtype\nmodel:\n  lr: !float(0.0;1.0) 99.0\n", encoding="utf-8")
    st_bad = os.stat(cfg)
    os.utime(cfg, ns=(st_bad.st_atime_ns, st_bad.st_mtime_ns + 2_000_000_000))
    shell.events.trigger_pre_run_cell(info=object())  # must not raise
    with pytest.raises(YamtypeError) as exc_bad:
        _ = yp.model.lr  # type: ignore[attr-defined]
    assert exc_bad.value.diagnostics[0].code == "E002"

    cfg.write_text("!yamtype\nmodel:\n  lr: !float(0.0;1.0) 0.42\n", encoding="utf-8")
    shell.events.trigger_pre_run_cell(info=object())
    assert yp.model.lr == 0.42  # type: ignore[attr-defined]


def test_ipython_pre_run_cell_chdir_safety_slotted_shell_and_error_resilience(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "nb_chdir"
    other = tmp_path / "nb_other"
    proj.mkdir()
    other.mkdir()
    (proj / "pyproject.toml").write_text('[project]\nname = "nb"\n', encoding="utf-8")
    cfg = proj / "config.yaml"
    cfg.write_text("!yamtype\nmodel:\n  lr: !float(0.0;1.0) 0.1\n", encoding="utf-8")
    # `other` is a valid project too, so a wrong root lookup loads it silently
    (other / "pyproject.toml").write_text('[project]\nname = "other"\n', encoding="utf-8")
    (other / "config.yaml").write_text("!yamtype\nmodel:\n  lr: !float 999\n", encoding="utf-8")
    (proj / "config.prod.yaml").write_text("model:\n  lr: 0.9\n", encoding="utf-8")
    (other / "config.prod.yaml").write_text("model:\n  lr: 888\n", encoding="utf-8")

    # 1. chdir safety in subprocess with YAMTYPE_ROOT unset (both yp.model.lr and yp.check())
    script = f"""
import os, sys, types
from pathlib import Path

callbacks = []
class FakeEvents:
    def register(self, event, cb):
        if event == "pre_run_cell":
            callbacks.append(cb)

class FakeShell:
    def __init__(self):
        self.events = FakeEvents()

shell = FakeShell()
ip_mod = types.ModuleType("IPython")
ip_mod.get_ipython = lambda: shell
sys.modules["IPython"] = ip_mod

import yamtype as yp

cfg = Path({str(cfg)!r})
assert yp.model.lr == 0.1
assert len(callbacks) == 1

os.chdir({str(other)!r})
cfg.write_text("!yamtype\\nmodel:\\n  lr: !float(0.0;1.0) 0.25\\n", encoding="utf-8")
st = os.stat(cfg)
os.utime(cfg, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
callbacks[0](object())
assert yp.model.lr == 0.25

cfg.write_text("!yamtype\\nmodel:\\n  lr: !float(0.0;1.0) 0.75\\n", encoding="utf-8")
st2 = os.stat(cfg)
os.utime(cfg, ns=(st2.st_atime_ns, st2.st_mtime_ns + 2_000_000_000))
callbacks[0](object())
yp.check()
assert yp.model.lr == 0.75
yp.reload()
assert yp.model.lr == 0.75

os.environ["YAMTYPE_ENV"] = "prod"
assert yp.model.lr == 0.9
"""
    env = dict(os.environ)
    env.pop("YAMTYPE_ROOT", None)
    env.pop("YAMTYPE_ENV", None)
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    # 2. Slotted (non-weakrefable) and unhashable shells register once without TypeError
    class _SlottedShell:
        __slots__ = ("events",)

        def __init__(self) -> None:
            self.events = _FakeIPythonEvents()

    slotted = _SlottedShell()
    monkeypatch.setitem(sys.modules, "IPython", _make_fake_ipython_module(slotted))
    monkeypatch.setenv("YAMTYPE_ROOT", str(proj))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    assert yp.model.lr == 0.75  # type: ignore[attr-defined]
    yp.reload()
    assert len(slotted.events.registrations) == 1

    class _UnhashableShell:
        def __init__(self) -> None:
            self.events = _FakeIPythonEvents()

        def __eq__(self, other: object) -> bool:
            return self is other

        __hash__ = None  # type: ignore[assignment]

    unhashable = _UnhashableShell()
    monkeypatch.setitem(sys.modules, "IPython", _make_fake_ipython_module(unhashable))
    yp.reload()
    yp.reload()
    assert len(unhashable.events.registrations) == 1

    # 2b. Custom dotenv path (dotenv = ".env.local") is watched by pre_run_cell
    (proj / ".yamtype").write_text('dotenv = ".env.local"\n', encoding="utf-8")
    (proj / ".env.local").write_text("CUSTOM_NB_VAR=11\n", encoding="utf-8")
    cfg.write_text(
        "!yamtype\nmodel:\n  lr: !float(0.0;1.0) 0.75\n"
        "secrets:\n  v: !env(int;default=1) CUSTOM_NB_VAR\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("CUSTOM_NB_VAR", raising=False)
    monkeypatch.delenv("YAMTYPE_DOTENV", raising=False)
    shell_custom = _FakeIPythonShell()
    monkeypatch.setitem(sys.modules, "IPython", _make_fake_ipython_module(shell_custom))
    yp.reload()
    assert yp.secrets.v == 11  # type: ignore[attr-defined]
    custom_env = proj / ".env.local"
    custom_env.write_text("CUSTOM_NB_VAR=22\n", encoding="utf-8")
    st_c = os.stat(custom_env)
    os.utime(custom_env, ns=(st_c.st_atime_ns, st_c.st_mtime_ns + 1_000_000_000))
    import yamtype._runtime as rt

    shell_custom.events.trigger_pre_run_cell(info=object())
    assert (str(proj), None) not in rt._CACHE
    assert yp.secrets.v == 22  # type: ignore[attr-defined]

    # 3. Broken IPython get_ipython() / register() never breaks config loading
    import types

    bad_ip = types.ModuleType("IPython")

    def _boom() -> object:
        raise RuntimeError("broken get_ipython")

    bad_ip.get_ipython = _boom  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "IPython", bad_ip)
    yp.reload()
    assert yp.model.lr == 0.75  # type: ignore[attr-defined]

    class _BadEvents:
        def register(self, event: str, cb: Any) -> None:
            raise RuntimeError("broken register")

    class _BadShell:
        events = _BadEvents()

    monkeypatch.setitem(sys.modules, "IPython", _make_fake_ipython_module(_BadShell()))
    yp.reload()
    assert yp.model.lr == 0.75  # type: ignore[attr-defined]


def test_section_repr_shows_section_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "config.yaml").write_text(
        "!yamtype\nmodel:\n  lr: !float 0.1\n  opt:\n    name: !str adam\n"
        "  key: !env(str) REPR_KEY\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.setenv("REPR_KEY", "secret-canary")
    assert yp.model.key == "secret-canary"  # type: ignore[attr-defined]
    assert repr(yp.model) == "model(lr=0.1, opt=opt(name='adam'), key=<$REPR_KEY>)"  # type: ignore[attr-defined]
    assert repr(_FrozenNode({"a": 1})) == "config(a=1)"


def test_section_keys_and_double_star_unpacking_secret_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import KeysView

    (tmp_path / "config.yaml").write_text(
        """!yamtype
model:
  n_estimators: !int 200
  learning_rate: !float 0.05
  boosting_type: !str gbdt
priors:
  alpha: !float 0.1
  beta: !float 0.9
tricky:
  self: !str me
  items: !int 10
  values: !int 20
  get: !str getter
secrets:
  api_key: !env(str) UNPACK_SECRET_KEY
  opt_tok: !env(str)? UNPACK_OPT_TOK
empty_sec: {}
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    monkeypatch.delenv("UNPACK_SECRET_KEY", raising=False)
    monkeypatch.delenv("UNPACK_OPT_TOK", raising=False)

    def capture(**kwargs: object) -> dict[str, object]:
        return kwargs

    # **yp.section and {**yp.section} work alongside dict() and iteration
    assert capture(**yp.model) == {  # type: ignore[attr-defined]
        "n_estimators": 200,
        "learning_rate": 0.05,
        "boosting_type": "gbdt",
    }
    assert {**yp.priors, "gamma": 0.5} == {"alpha": 0.1, "beta": 0.9, "gamma": 0.5}  # type: ignore[attr-defined]
    assert dict(yp.priors) == {"alpha": 0.1, "beta": 0.9}  # type: ignore[attr-defined]
    assert list(yp.priors) == ["alpha", "beta"]  # type: ignore[attr-defined]
    assert all(k in yp.priors for k in yp.priors)  # type: ignore[attr-defined]
    merged: dict[str, float] = {}
    merged.update(yp.priors)  # type: ignore[attr-defined]
    assert merged == {"alpha": 0.1, "beta": 0.9}
    assert capture(**yp.empty_sec) == {}  # type: ignore[attr-defined]
    assert {**yp.empty_sec} == {}  # type: ignore[attr-defined]

    # keys() returns immutable KeysView[str], dir() stays field-only, and items/values/get/self work
    ks = yp.model.keys()  # type: ignore[attr-defined]
    assert isinstance(ks, KeysView)
    assert list(ks) == ["n_estimators", "learning_rate", "boosting_type"]
    assert dir(yp.model) == ["boosting_type", "learning_rate", "n_estimators"]  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        yp.model.keys = lambda: ()  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        del yp.model.keys  # type: ignore[attr-defined]

    assert capture(**yp.tricky) == {"self": "me", "items": 10, "values": 20, "get": "getter"}  # type: ignore[attr-defined]
    assert dict(yp.tricky) == {"self": "me", "items": 10, "values": 20, "get": "getter"}  # type: ignore[attr-defined]
    assert list(yp.tricky.keys()) == ["self", "items", "values", "get"]  # type: ignore[attr-defined]

    # secrets.keys() does NOT resolve _EnvCell or leak secrets; **yp.secrets resolves lazily
    sec_keys = yp.secrets.keys()  # type: ignore[attr-defined]
    assert list(sec_keys) == ["api_key", "opt_tok"]
    with pytest.raises(YamtypeError) as exc_unset:
        capture(**yp.secrets)  # type: ignore[attr-defined]
    assert exc_unset.value.diagnostics[0].code == "E005"

    monkeypatch.setenv("UNPACK_SECRET_KEY", "SUPER_SECRET_UNPACK_VAL")
    assert "SUPER_SECRET_UNPACK_VAL" not in repr(yp.secrets.keys())  # type: ignore[attr-defined]
    assert capture(**yp.secrets) == {"api_key": "SUPER_SECRET_UNPACK_VAL", "opt_tok": None}  # type: ignore[attr-defined]

    # deepcopy and pickle preserve .keys() and ** unpacking without serializing secrets
    raw_pickle = pickle.dumps(yp.secrets)  # type: ignore[attr-defined]
    assert b"SUPER_SECRET_UNPACK_VAL" not in raw_pickle
    for cloned in (copy.deepcopy(yp.secrets), pickle.loads(raw_pickle)):  # type: ignore[attr-defined]
        assert list(cloned.keys()) == ["api_key", "opt_tok"]
        assert {**cloned} == {"api_key": "SUPER_SECRET_UNPACK_VAL", "opt_tok": None}


def test_stub_only_section_class_attribute_error_hint_zero_io(tmp_path: Path) -> None:
    # Unquoted PascalCase stub section class names emit a clear quoting hint with zero config I/O
    script = """
import sys
opened = []
def hook(event, args):
    if event == "open" and any(n in str(args[0]) for n in (".yaml", ".yml", ".yamtype")):
        opened.append(str(args[0]))

sys.addaudithook(hook)
import yamtype as yp

for name in ("_Model", "_TrainModel", "_API", "_Café"):
    try:
        getattr(yp, name)
        raise AssertionError(f"Expected AttributeError for {name}")
    except AttributeError as exc:
        msg = str(exc)
        assert f'cfg: "yp.{name}"' in msg, msg
        assert "from __future__ import annotations" in msg, msg

for plain in ("_nonexistent_private", "_FOO_BAR", "_A_B", "_Bad Name", "__wrapped__", "_", "_123"):
    try:
        getattr(yp, plain)
        raise AssertionError(f"Expected AttributeError for {plain}")
    except AttributeError as exc:
        msg = str(exc)
        assert msg == f"module 'yamtype' has no attribute {plain!r}", msg

assert opened == [], f"Unexpected I/O on private attr lookup: {opened}"
"""
    env = dict(os.environ)
    env.pop("YAMTYPE_ROOT", None)
    env.pop("YAMTYPE_ENV", None)
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_mutation_isolation_across_all_access_paths_fork_and_mp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from yamtype._loader import load_config_ir
    from yamtype._runtime import _materialize_section

    (tmp_path / "config.yaml").write_text(
        """!yamtype
top_list: !list(int) [1, 2, 3]
top_dict: !dict(str;int)
  k1: 10
  k2: 20
list:
  val: !list(str) [alpha, beta]
sec:
  label: !str "a-long-non-interned-scalar-string-value-1234567890"
  out_dir: !path data/out
  tags: !list(str) [a, b]
  records: !list(dict(str;int))
    - a: 1
      b: 2
  matrix: !dict(str;dict(str;int))
    row1:
      x: 10
      y: 20
  grouped: !dict(str;list(int))
    g1: [10, 20]
  child:
    nested_flag: !bool true
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)

    # Section named `list` works cleanly at runtime
    list_val = yp.list.val  # type: ignore[attr-defined]
    assert type(list_val) is list
    assert list_val == ["alpha", "beta"]
    list_val.append("gamma")
    assert yp.list.val == ["alpha", "beta"]  # type: ignore[attr-defined]

    # Zero extra allocation for scalar leaves and child _FrozenNode sections
    assert yp.sec.label is yp.sec.label  # type: ignore[attr-defined]
    assert yp.sec.out_dir is yp.sec.out_dir  # type: ignore[attr-defined]
    assert yp.sec.child is yp.sec.child  # type: ignore[attr-defined]

    def _assert_unmodified() -> None:
        assert yp.top_list == [1, 2, 3]  # type: ignore[attr-defined]
        assert yp.top_dict == {"k1": 10, "k2": 20}  # type: ignore[attr-defined]
        assert yp.sec.tags == ["a", "b"]  # type: ignore[attr-defined]
        assert yp.sec.records == [{"a": 1, "b": 2}]  # type: ignore[attr-defined]
        assert yp.sec.matrix == {"row1": {"x": 10, "y": 20}}  # type: ignore[attr-defined]
        assert yp.sec.grouped == {"g1": [10, 20]}  # type: ignore[attr-defined]

    # 1. Top-level yp.<key>
    tl = yp.top_list  # type: ignore[attr-defined]
    td = yp.top_dict  # type: ignore[attr-defined]
    assert type(tl) is list and type(td) is dict
    tl.append(4)
    tl[0] = 999
    tl.pop()
    td["new"] = 99
    td.pop("k1")
    _assert_unmodified()

    # 2. Section dot-access (_FrozenNode.__getattr__)
    tags = yp.sec.tags  # type: ignore[attr-defined]
    recs = yp.sec.records  # type: ignore[attr-defined]
    mat = yp.sec.matrix  # type: ignore[attr-defined]
    grp = yp.sec.grouped  # type: ignore[attr-defined]
    tags.append("c")
    tags[0] = "z"
    recs[0]["a"] = 999
    recs.append({"c": 3})
    mat["row1"]["x"] = 999
    mat["row2"] = {"z": 0}
    grp["g1"].append(30)
    grp["g2"] = [40]
    _assert_unmodified()

    # 3. Section indexing (_FrozenNode.__getitem__)
    idx_recs = yp.sec["records"]  # type: ignore[index]
    idx_mat = yp.sec["matrix"]  # type: ignore[index]
    assert type(idx_recs) is list and type(idx_mat) is dict
    idx_recs[0]["b"] = 999
    idx_mat["row1"]["y"] = 999
    _assert_unmodified()

    # 4. Section iteration (_FrozenNode.__iter__ yields keys)
    for k in yp.sec:  # type: ignore[attr-defined]
        v = yp.sec[k]  # type: ignore[index]
        if k == "records":
            assert type(v) is list
            v[0]["a"] = 111
            v.append({"x": 1})
        elif k == "matrix":
            assert type(v) is dict
            v["row1"]["x"] = 111
        elif k == "grouped":
            assert type(v) is dict
            v["g1"].append(111)
    _assert_unmodified()

    # 5. dict(section)
    as_dict = dict(yp.sec)  # type: ignore[arg-type]
    as_dict["tags"].append("from_dict")
    as_dict["records"][0]["a"] = 222
    as_dict["matrix"]["row1"]["x"] = 222
    as_dict["grouped"]["g1"].append(222)
    _assert_unmodified()

    # 6. {**section}, fn(**section), and d.update(section)
    unpacked = {**yp.sec}  # type: ignore[attr-defined]
    unpacked["records"][0]["a"] = 333
    unpacked["matrix"]["row1"]["x"] = 333
    _assert_unmodified()

    def _mutate_kwargs(**kwargs: Any) -> None:
        kwargs["tags"].append("from_kwargs")
        kwargs["records"][0]["a"] = 444
        kwargs["matrix"]["row1"]["x"] = 444
        kwargs["grouped"]["g1"].append(444)

    _mutate_kwargs(**yp.sec)  # type: ignore[attr-defined]
    _assert_unmodified()

    merged: dict[str, Any] = {}
    merged.update(yp.sec)  # type: ignore[attr-defined]
    merged["records"][0]["a"] = 555
    _assert_unmodified()

    # 7. Defensive snapshot in _materialize_section: mutating IR cannot taint materialized node
    loaded = load_config_ir(root_env=str(tmp_path), env_name=None)
    mat_root = _materialize_section(loaded.root, loaded.root_path, loaded.dotenv_setting)
    for entry in loaded.root.entries:
        if entry.name == "top_list":
            assert isinstance(entry.value, list)
            entry.value.append(999)
        elif entry.name == "top_dict":
            assert isinstance(entry.value, dict)
            entry.value["tainted"] = 999
    assert mat_root.top_list == [1, 2, 3]
    assert mat_root.top_dict == {"k1": 10, "k2": 20}

    # 8. Multiprocessing worker (spawn) verifies exact types & isolation on fresh & pickled nodes
    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(processes=1) as pool:
        is_exact, iso_worker, iso_pickled, w_recs, w_grp = pool.apply(
            _mp_verify_containers_and_isolation,
            (yp.sec,),  # type: ignore[attr-defined]
        )
        assert is_exact is True
        assert iso_worker is True
        assert iso_pickled is True
        assert w_recs == [{"a": 1, "b": 2}]
        assert w_grp == {"g1": [10, 20]}
    _assert_unmodified()

    # 9. Post-fork isolation (POSIX)
    if hasattr(os, "fork"):
        fork_script = f"""
import os, sys
import yamtype as yp

os.environ["YAMTYPE_ROOT"] = {str(tmp_path)!r}
os.environ.pop("YAMTYPE_ENV", None)
detached = yp.sec
assert type(detached.records) is list and type(detached.records[0]) is dict

pid = os.fork()
if pid == 0:
    try:
        r = detached.records
        assert type(r) is list and type(r[0]) is dict
        r[0]["a"] = 777
        r.append({{"z": 1}})
        assert detached.records == [{{"a": 1, "b": 2}}]
        m = yp.sec.matrix
        assert type(m) is dict and type(m["row1"]) is dict
        m["row1"]["x"] = 777
        assert yp.sec.matrix == {{"row1": {{"x": 10, "y": 20}}}}
        os._exit(0)
    except BaseException as exc:
        sys.stderr.write(f"child failed: {{exc!r}}\\n")
        os._exit(1)
else:
    _, status = os.waitpid(pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
    assert detached.records == [{{"a": 1, "b": 2}}]
    assert yp.sec.matrix == {{"row1": {{"x": 10, "y": 20}}}}
"""
        proc = subprocess.run(
            [sys.executable, "-c", fork_script],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr

    # 10. Direct __reduce__() / __reduce_ex__() cannot leak live internal containers
    _, (_, reduced_items, _) = yp.sec.__reduce__()  # type: ignore[attr-defined]
    reduced_map = dict(reduced_items)
    assert type(reduced_map["records"]) is list
    reduced_map["records"][0]["a"] = 9999
    reduced_map["matrix"]["row1"]["x"] = 9999
    _assert_unmodified()


def test_frozen_node_mapping_snapshot_eq_env_safety_and_deep_nesting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import traceback
    from collections import UserDict
    from types import MappingProxyType

    from yamtype._grammar import EnvSpec, StrSpec
    from yamtype._runtime import _EnvCell

    # 1. Custom non-dict Mapping inputs are defensively snapshotted and normalized to dict
    inner_list = [1, 2, 3]
    proxy_node = _FrozenNode({"m": MappingProxyType({"inner": inner_list})})
    inner_list.append(999)
    got_proxy = proxy_node.m
    assert type(got_proxy) is dict
    assert got_proxy == {"inner": [1, 2, 3]}
    got_proxy["inner"].append(888)
    assert proxy_node.m == {"inner": [1, 2, 3]}

    user_dict = UserDict({"inner": [10, 20]})
    ud_node = _FrozenNode({"m": user_dict})
    user_dict["inner"].append(777)
    got_ud = ud_node.m
    assert type(got_ud) is dict
    assert got_ud == {"inner": [10, 20]}
    got_ud["inner"].append(666)
    assert ud_node.m == {"inner": [10, 20]}

    # 2. _FrozenNode.__eq__ with _EnvCell inside containers & zero secret leak on error
    spec = EnvSpec(inner=StrSpec(min_len=20), has_default=False, default=None, nullable=False)
    cell_a = _EnvCell("EQ_NESTED_A", spec, str(tmp_path), False)
    cell_a2 = _EnvCell("EQ_NESTED_A", spec, str(tmp_path), False)
    cell_b = _EnvCell("EQ_NESTED_B", spec, str(tmp_path), False)

    monkeypatch.delenv("EQ_NESTED_A", raising=False)
    monkeypatch.delenv("EQ_NESTED_B", raising=False)
    n_a = _FrozenNode({"items": [cell_a], "mp": {"k": cell_a}})
    n_a2 = _FrozenNode({"items": [cell_a2], "mp": {"k": cell_a2}})
    # Identity short-circuit: equal even when env var is unset
    assert n_a == n_a2

    secret_ok = "VALID_EQ_SECRET_CANARY_ALPHA_123456"
    secret_bad = "BAD_SHORT_SECRET"
    monkeypatch.setenv("EQ_NESTED_A", secret_ok)
    monkeypatch.setenv("EQ_NESTED_B", secret_bad)
    assert n_a == _FrozenNode({"items": [secret_ok], "mp": {"k": secret_ok}})

    n_b = _FrozenNode({"items": [cell_b], "mp": {"k": cell_b}})
    with pytest.raises(YamtypeError) as exc_info:
        _ = n_a == n_b
    inner_tb = exc_info.value.__traceback__.tb_next if exc_info.value.__traceback__ else None
    assert inner_tb is not None
    formatted = "".join(
        traceback.TracebackException(
            type(exc_info.value), exc_info.value, inner_tb, capture_locals=True
        ).format()
    )
    assert secret_ok not in formatted
    assert secret_bad not in formatted

    # 3. Deep nesting near MAX_YAML_DEPTH preserves exact types, isolation, pickle, and to_dict
    depth = 60
    spec_tag = "!list(" + "list(" * (depth - 2) + "dict(str;int)" + ")" * (depth - 1)
    val_yaml = "[" * (depth - 1) + "{a: 1}" + "]" * (depth - 1)
    (tmp_path / "config.yaml").write_text(
        f"!yamtype\ndeep: {spec_tag} {val_yaml}\n", encoding="utf-8"
    )
    monkeypatch.setenv("YAMTYPE_ROOT", str(tmp_path))
    monkeypatch.delenv("YAMTYPE_ENV", raising=False)
    yp.reload()

    v1: Any = yp.deep  # type: ignore[attr-defined]
    cur: Any = v1
    for _ in range(depth - 1):
        assert type(cur) is list
        cur = cur[0]
    assert type(cur) is dict and cur == {"a": 1}
    cur["a"] = 999
    cur["injected"] = 123

    v2: Any = yp.deep  # type: ignore[attr-defined]
    cur2: Any = v2
    for _ in range(depth - 1):
        assert type(cur2) is list
        cur2 = cur2[0]
    assert type(cur2) is dict and cur2 == {"a": 1}

    assert pickle.loads(pickle.dumps(v2)) == v2
    assert copy.deepcopy(v2) == v2
    exported = yp.to_dict()
    assert json.loads(json.dumps(exported)) == exported
