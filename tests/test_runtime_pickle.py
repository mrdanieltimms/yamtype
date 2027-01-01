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
from yamtype._runtime import _FrozenDict, _FrozenNode


def _mp_read_config_in_worker() -> tuple[float, str]:
    import yamtype as worker_yp

    return (float(worker_yp.model.lr), str(worker_yp.secrets.api_key))  # type: ignore[attr-defined]


def _mp_resolve_pickled_node(node: Any) -> str:
    return str(node.api_key)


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

    # Iteration and dict()
    assert list(yp.priors) == [("alpha", 0.1), ("beta", 0.9)]  # type: ignore[arg-type]
    assert dict(yp.priors) == {"alpha": 0.1, "beta": 0.9}  # type: ignore[arg-type]

    # Immutability on _FrozenNode and _FrozenDict
    assert isinstance(yp.model, _FrozenNode)  # type: ignore[attr-defined]
    assert isinstance(yp.weights, _FrozenDict)  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        yp.model.name = "other"  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        del yp.model.name  # type: ignore[attr-defined]
    with pytest.raises(TypeError):
        yp.model["name"] = "other"  # type: ignore[index]
    with pytest.raises(TypeError):
        yp.weights["a"] = 99  # type: ignore[index]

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
from yamtype._runtime import _FrozenDict

yp.check()
opens_after_first_check = opens
assert opens_after_first_check >= 1, f"Expected config.yaml open on yp.check(), got {{opens}}"

os.chdir({str(other)!r})
assert yp.model.lr == 0.01
assert isinstance(yp.weights, _FrozenDict)
assert yp.weights["a"] == 1
assert isinstance(yp.nested_list[0], _FrozenDict)
assert yp.nested_list[0]["a"] == 10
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

    # 2. yp.check() with active overlay caches merged node & _FrozenDict across chdir
    script_overlay = f"""
import os
import yamtype as yp
from yamtype._runtime import _FrozenDict

yp.check()
os.chdir({str(other)!r})
assert yp.model.lr == 0.005
assert isinstance(yp.weights, _FrozenDict)
assert yp.weights["a"] == 99
assert isinstance(yp.nested_list[0], _FrozenDict)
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


def test_nested_containers_recursive_frozen_dict_and_pickle(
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
""",
            encoding="utf-8",
        )
        monkeypatch.setenv("YAMTYPE_ROOT", str(proj))
        monkeypatch.delenv("YAMTYPE_ENV", raising=False)

        if via_check:
            yp.check()

        records = yp.records  # type: ignore[attr-defined]
        matrix = yp.matrix  # type: ignore[attr-defined]

        assert isinstance(records, tuple)
        assert len(records) == 2
        assert all(isinstance(item, _FrozenDict) for item in records)
        assert records[0]["a"] == 1
        assert records[1]["c"] == 3

        assert isinstance(matrix, _FrozenDict)
        assert isinstance(matrix["row1"], _FrozenDict)
        assert isinstance(matrix["row2"], _FrozenDict)
        assert matrix["row1"]["x"] == 10
        assert matrix["row2"]["z"] == 30

        # Recursive immutability
        with pytest.raises(TypeError):
            records[0]["a"] = 99
        with pytest.raises(TypeError):
            del records[0]["a"]
        with pytest.raises(TypeError):
            matrix["row1"]["x"] = 99
        with pytest.raises(TypeError):
            matrix["row3"] = _FrozenDict({})

        # Pickle across all protocols & deepcopy preserve recursive _FrozenDict
        for proto in range(pickle.HIGHEST_PROTOCOL + 1):
            rec_unp = pickle.loads(pickle.dumps(records, protocol=proto))
            assert isinstance(rec_unp, tuple)
            assert all(isinstance(item, _FrozenDict) for item in rec_unp)
            assert rec_unp == records

            mat_unp = pickle.loads(pickle.dumps(matrix, protocol=proto))
            assert isinstance(mat_unp, _FrozenDict)
            assert isinstance(mat_unp["row1"], _FrozenDict)
            assert mat_unp == matrix

        assert copy.deepcopy(records) == records
        assert copy.deepcopy(matrix) == matrix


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
from yamtype._runtime import _FrozenDict

barrier = threading.Barrier(16)
results = []
errors = []
lock = threading.Lock()

def worker(idx):
    try:
        barrier.wait()
        if idx % 2 == 0:
            yp.check()
        pair = (float(yp.model.lr), int(yp.model.workers), yp.matrix["row1"]["x"])
        assert isinstance(yp.matrix, _FrozenDict)
        assert isinstance(yp.matrix["row1"], _FrozenDict)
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


def test_frozen_dict_and_node_full_protocol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from yamtype._grammar import EnvSpec, StrSpec
    from yamtype._runtime import _EnvCell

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
    assert isinstance(w, _FrozenDict)
    assert len(w) == 2
    assert w["a"] == 1
    assert list(w) == ["a", "b"]
    assert dict(w) == {"a": 1, "b": 2}
    assert w == {"a": 1, "b": 2}
    assert repr(w) == "{'a': 1, 'b': 2}"
    with pytest.raises(AttributeError):
        w.extra = 1  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        del w.extra  # type: ignore[attr-defined]
    with pytest.raises(TypeError):
        del w["a"]  # type: ignore[attr-defined]

    # Pickle & deepcopy on _FrozenDict
    w_unp = pickle.loads(pickle.dumps(w))
    assert isinstance(w_unp, _FrozenDict)
    assert w_unp == w
    assert copy.deepcopy(w) == w

    # _FrozenDict holding _EnvCell redacts repr, pickles safely, and resolves lazily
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

    # Nullable _EnvCell caches (gen, None) cleanly in _cache (does not re-read once resolved)
    monkeypatch.delenv("NULLABLE_CELL_VAR", raising=False)
    null_cell = _EnvCell(
        "NULLABLE_CELL_VAR", EnvSpec(inner=StrSpec(), nullable=True), str(tmp_path), True
    )
    assert null_cell.resolve() is None
    monkeypatch.setenv("NULLABLE_CELL_VAR", "set-after-resolve")
    assert null_cell.resolve() is None

    fd_env: _FrozenDict[str, object] = _FrozenDict({"tok": cell})
    assert secret not in repr(fd_env)
    assert "<$DICT_SECRET_VAR>" in repr(fd_env)
    assert fd_env["tok"] == secret
    assert secret not in repr(fd_env)
    blob = pickle.dumps(fd_env)
    assert secret.encode("utf-8") not in blob
    assert pickle.loads(blob)["tok"] == secret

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
    assert exc_info.value.diagnostics[0].value == "<$UNSET_MP_ERR_KEY>"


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
