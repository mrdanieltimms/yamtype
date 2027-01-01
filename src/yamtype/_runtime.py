from __future__ import annotations

import datetime as dt
import os
import sys
import threading
import warnings
import weakref
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, NamedTuple, NoReturn, TypeVar, cast

from ._grammar import EnvSpec, YamtypeError, raise_yamtype_error

if TYPE_CHECKING:
    from ._loader import SectionIR
    from ._validator import NodeContext

K = TypeVar("K")
V = TypeVar("V")

_CACHE_MISS: object = object()


class _FileStatSig(NamedTuple):
    exists: bool
    dev: int = 0
    ino: int = 0
    size: int = 0
    mtime_ns: int = 0
    ctime_ns: int = 0
    mode: int = 0
    link_dev: int = 0
    link_ino: int = 0
    link_mtime_ns: int = 0
    link_ctime_ns: int = 0
    link_mode: int = 0


class _CacheEntry(NamedTuple):
    root_path: Path
    node: _FrozenNode
    watched_files: tuple[tuple[Path, _FileStatSig | None], ...] = ()


_lock: threading.Lock = threading.Lock()
_env_lock: threading.Lock = threading.Lock()
_ipython_hook_lock: threading.Lock = threading.Lock()
_cache_gen: int = 0
_CACHE: dict[tuple[str | None, str | None], _CacheEntry] = {}
_RESOLVED_ROOTS: dict[tuple[str | None, str | None], Path] = {}
_INVALIDATED_ROOTS: dict[tuple[str | None, str | None], Path] = {}
_ipython_hook_shells: weakref.WeakSet[object] = weakref.WeakSet()
_ipython_hook_unweakref_shells: list[object] = []

_PUBLIC_MODULE_NAMES: tuple[str, ...] = (
    "__version__",
    "check",
    "reload",
    "to_dict",
)


def _at_fork_prepare() -> None:
    _lock.acquire()
    try:
        _env_lock.acquire()
    except BaseException:
        _lock.release()
        raise
    try:
        _ipython_hook_lock.acquire()
    except BaseException:
        _env_lock.release()
        _lock.release()
        raise


def _at_fork_parent() -> None:
    _ipython_hook_lock.release()
    _env_lock.release()
    _lock.release()


def _at_fork_child() -> None:
    global _lock, _env_lock, _ipython_hook_lock, _cache_gen
    _lock = threading.Lock()
    _env_lock = threading.Lock()
    _ipython_hook_lock = threading.Lock()
    _CACHE.clear()
    _RESOLVED_ROOTS.clear()
    _INVALIDATED_ROOTS.clear()
    _cache_gen += 1


if sys.platform != "win32" and hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=_at_fork_prepare,
        after_in_parent=_at_fork_parent,
        after_in_child=_at_fork_child,
    )


def _try_env_cache_hit(cell: _EnvCell, gen: int) -> object:
    """Return cached !env value if generation and source fingerprint match, else _CACHE_MISS."""
    cached: tuple[int, tuple[object, ...], object] | None = None
    try:
        cached = object.__getattribute__(cell, "_cache")
        if cached is None or cached[0] != gen:
            return _CACHE_MISS
        from ._validator import current_env_fingerprint

        current_fp = current_env_fingerprint(
            object.__getattribute__(cell, "_var_name"),
            Path(object.__getattribute__(cell, "_config_root")),
            object.__getattribute__(cell, "_dotenv_setting"),
        )
        if current_fp is not None and cached[1] == current_fp:
            return cached[2]
        return _CACHE_MISS
    finally:
        cached = None


class _EnvCell:
    """Lazy, reactive, secret-safe, picklable environment variable binding.

    __reduce__ serializes only (var_name, spec, config_root, dotenv_setting) —
    never the resolved plaintext secret — and re-resolves lazily on unpickle.
    """

    __slots__ = (
        "_cache",
        "_config_root",
        "_ctx",
        "_dotenv_setting",
        "_spec",
        "_var_name",
    )

    def __init__(
        self,
        var_name: str,
        spec: EnvSpec,
        config_root: str,
        dotenv_setting: bool | str,
        ctx: NodeContext | None = None,
    ) -> None:
        object.__setattr__(self, "_var_name", var_name)
        object.__setattr__(self, "_spec", spec)
        object.__setattr__(self, "_config_root", config_root)
        object.__setattr__(self, "_dotenv_setting", dotenv_setting)
        object.__setattr__(self, "_ctx", ctx)
        object.__setattr__(self, "_cache", None)

    def resolve(self) -> object:
        gen = _cache_gen
        hit = _try_env_cache_hit(self, gen)
        if hit is not _CACHE_MISS:
            return hit
        with _env_lock:
            gen = _cache_gen
            hit = _try_env_cache_hit(self, gen)
            if hit is not _CACHE_MISS:
                return hit
            object.__setattr__(self, "_cache", None)
            from ._validator import resolve_env_with_fingerprint

            val, fp = resolve_env_with_fingerprint(
                object.__getattribute__(self, "_var_name"),
                object.__getattribute__(self, "_spec"),
                Path(object.__getattribute__(self, "_config_root")),
                object.__getattribute__(self, "_dotenv_setting"),
                ctx=object.__getattribute__(self, "_ctx"),
            )
            if fp is not None:
                object.__setattr__(self, "_cache", (gen, fp, val))
            return val

    def identity_tuple(self) -> tuple[str, EnvSpec, str, bool | str]:
        return (
            object.__getattribute__(self, "_var_name"),
            object.__getattribute__(self, "_spec"),
            object.__getattribute__(self, "_config_root"),
            object.__getattribute__(self, "_dotenv_setting"),
        )

    def __setattr__(self, name: str, value: object) -> NoReturn:
        raise AttributeError("yamtype env bindings are immutable")

    def __delattr__(self, name: str) -> NoReturn:
        raise AttributeError("yamtype env bindings are immutable")

    def __repr__(self) -> str:
        var_name: str = object.__getattribute__(self, "_var_name")
        return f"<${var_name}>"

    def __reduce__(
        self,
    ) -> tuple[
        object,
        tuple[str, EnvSpec, str, bool | str],
    ]:
        return (_reconstruct_env_cell, self.identity_tuple())


def _reconstruct_env_cell(
    var_name: str,
    spec: EnvSpec,
    config_root: str,
    dotenv_setting: bool | str,
) -> _EnvCell:
    return _EnvCell(
        var_name=var_name,
        spec=spec,
        config_root=config_root,
        dotenv_setting=dotenv_setting,
        ctx=None,
    )


def _resolve_if_env(val: object) -> object:
    if isinstance(val, _EnvCell):
        return val.resolve()
    return val


class _FrozenDict(Mapping[K, V]):
    """Immutable, picklable mapping returned for !dict(K;V) leaves."""

    __slots__ = ("_data",)

    def __init__(self, items: Mapping[K, V] | Iterable[tuple[K, V]]) -> None:
        object.__setattr__(self, "_data", dict(items))

    def __setattr__(self, name: str, value: object) -> NoReturn:
        raise AttributeError("yamtype dicts are immutable")

    def __delattr__(self, name: str) -> NoReturn:
        raise AttributeError("yamtype dicts are immutable")

    def __getitem__(self, key: K) -> V:
        data: dict[K, V] = object.__getattribute__(self, "_data")
        return cast(V, _resolve_if_env(data[key]))

    def __iter__(self) -> Iterator[K]:
        data: dict[K, V] = object.__getattribute__(self, "_data")
        return iter(data)

    def __len__(self) -> int:
        data: dict[K, V] = object.__getattribute__(self, "_data")
        return len(data)

    def __repr__(self) -> str:
        data: dict[K, V] = object.__getattribute__(self, "_data")
        inner = ", ".join(f"{k!r}: {v!r}" for k, v in data.items())
        return f"{{{inner}}}"

    def __reduce__(
        self,
    ) -> tuple[object, tuple[tuple[tuple[K, V], ...]]]:
        data: dict[K, V] = object.__getattribute__(self, "_data")
        return (_reconstruct_frozen_dict, (tuple(data.items()),))


def _reconstruct_frozen_dict(items: tuple[tuple[K, V], ...]) -> _FrozenDict[K, V]:
    return _FrozenDict(items)


def _make_frozen_dict(raw: dict[object, object]) -> _FrozenDict[object, object]:
    return _FrozenDict(raw)


class _FrozenNode:
    """Immutable, iterable, picklable section node with dunder-only mapping helpers."""

    __slots__ = ("_data", "_env_vars", "_path")

    def __init__(
        self,
        data: Mapping[str, object],
        path: str = "",
        env_vars: Mapping[str, str] | None = None,
    ) -> None:
        object.__setattr__(self, "_data", dict(data))
        object.__setattr__(self, "_path", path)
        object.__setattr__(self, "_env_vars", dict(env_vars) if env_vars else {})

    def __getattr__(self, name: str) -> object:
        data: dict[str, object] = object.__getattribute__(self, "_data")
        if name in data:
            return _resolve_if_env(data[name])
        path: str = object.__getattribute__(self, "_path")
        section_label = f"section '{path}'" if path else "root config"
        raise AttributeError(f"yamtype {section_label} has no attribute {name!r}")

    def __setattr__(self, name: str, value: object) -> NoReturn:
        raise AttributeError("yamtype config nodes are immutable")

    def __delattr__(self, name: str) -> NoReturn:
        raise AttributeError("yamtype config nodes are immutable")

    def __iter__(self) -> Iterator[tuple[str, object]]:
        data: dict[str, object] = object.__getattribute__(self, "_data")
        for k, v in data.items():
            yield k, _resolve_if_env(v)

    def __len__(self) -> int:
        data: dict[str, object] = object.__getattribute__(self, "_data")
        return len(data)

    def __getitem__(self, key: str) -> object:
        data: dict[str, object] = object.__getattribute__(self, "_data")
        return _resolve_if_env(data[key])

    def __contains__(self, key: object) -> bool:
        data: dict[str, object] = object.__getattribute__(self, "_data")
        return key in data

    def __dir__(self) -> list[str]:
        data: dict[str, object] = object.__getattribute__(self, "_data")
        return list(data.keys())

    def __repr__(self) -> str:
        data: dict[str, object] = object.__getattribute__(self, "_data")
        inner = ", ".join(f"{k}={v!r}" for k, v in data.items())
        return f"_FrozenNode({inner})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, _FrozenNode):
            return NotImplemented
        left: dict[str, object] = object.__getattribute__(self, "_data")
        right: dict[str, object] = object.__getattribute__(other, "_data")
        if left.keys() != right.keys():
            return False
        for k, lv in left.items():
            rv = right[k]
            if isinstance(lv, _EnvCell) and isinstance(rv, _EnvCell):
                if lv.identity_tuple() == rv.identity_tuple():
                    continue
                if lv.resolve() != rv.resolve():
                    return False
            elif _resolve_if_env(lv) != _resolve_if_env(rv):
                return False
        return True

    def __reduce__(
        self,
    ) -> tuple[
        object,
        tuple[str, tuple[tuple[str, object], ...], tuple[tuple[str, str], ...]],
    ]:
        data: dict[str, object] = object.__getattribute__(self, "_data")
        path: str = object.__getattribute__(self, "_path")
        env_vars: dict[str, str] = object.__getattribute__(self, "_env_vars")
        return (_reconstruct_frozen_node, (path, tuple(data.items()), tuple(env_vars.items())))


def _reconstruct_frozen_node(
    path: str,
    items: tuple[tuple[str, object], ...],
    env_vars: tuple[tuple[str, str], ...] = (),
) -> _FrozenNode:
    return _FrozenNode(dict(items), path=path, env_vars=dict(env_vars))


def _materialize_section(
    section: SectionIR,
    config_root: Path,
    dotenv_setting: bool | str,
) -> _FrozenNode:
    from ._loader import EnvBindingIR
    from ._loader import SectionIR as _SectionIR

    root_str = str(config_root)
    fields: dict[str, object] = {}
    env_vars: dict[str, str] = {}
    for entry in section.entries:
        if isinstance(entry, _SectionIR):
            fields[entry.name] = _materialize_section(entry, config_root, dotenv_setting)
        elif isinstance(entry.value, EnvBindingIR):
            binding = entry.value
            env_vars[entry.name] = binding.var_name
            fields[entry.name] = _EnvCell(
                var_name=binding.var_name,
                spec=binding.spec,
                config_root=root_str,
                dotenv_setting=dotenv_setting,
                ctx=binding.ctx,
            )
        else:
            if entry.env_var is not None:
                env_vars[entry.name] = entry.env_var
            fields[entry.name] = entry.value
    return _FrozenNode(fields, path=".".join(section.path), env_vars=env_vars)


def _stat_watched_file(path: Path) -> _FileStatSig | None:
    """Return a stat signature for path, or None if stat fails (e.g. broken symlink)."""
    try:
        if not os.path.lexists(path):
            return _FileStatSig(exists=False)
        lst = os.lstat(path)
        st = os.stat(path)
    except OSError:
        return None
    return _FileStatSig(
        exists=True,
        dev=st.st_dev,
        ino=st.st_ino,
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        ctime_ns=st.st_ctime_ns,
        mode=st.st_mode,
        link_dev=lst.st_dev,
        link_ino=lst.st_ino,
        link_mtime_ns=lst.st_mtime_ns,
        link_ctime_ns=lst.st_ctime_ns,
        link_mode=lst.st_mode,
    )


def _collect_watched_files(
    root_path: Path,
    config_files: tuple[Path, ...],
    active_overlays: tuple[Path, ...],
    dotenv_setting: bool | str,
    *,
    active_env: str | None = None,
) -> tuple[tuple[Path, _FileStatSig | None], ...]:
    """Snapshot stat signatures for loaded YAML, active overlays, settings, and enabled .env."""
    candidates: list[Path] = [
        *config_files,
        *active_overlays,
        root_path / ".yamtype",
        root_path / "pyproject.toml",
    ]
    from ._env import is_valid_env_name, resolve_dotenv_path

    if active_env is not None and is_valid_env_name(active_env):
        for base_path in config_files:
            candidates.append(base_path.with_name(f"{base_path.stem}.{active_env}.yaml"))
            candidates.append(base_path.with_name(f"{base_path.stem}.{active_env}.yml"))

    try:
        dotenv_path = resolve_dotenv_path(root_path, dotenv_setting)
    except YamtypeError:
        dotenv_path = None
    if dotenv_path is not None:
        candidates.append(dotenv_path)

    seen: set[Path] = set()
    watched: list[tuple[Path, _FileStatSig | None]] = []
    for path in candidates:
        if path in seen:
            continue
        seen.add(path)
        watched.append((path, _stat_watched_file(path)))
    return tuple(watched)


def _entry_files_changed(entry: _CacheEntry) -> bool:
    return any(_stat_watched_file(path) != prev_sig for path, prev_sig in entry.watched_files)


def _ipython_pre_run_cell(
    info: object = None,
    *_args: object,
    **_kwargs: object,
) -> None:
    """IPython pre_run_cell hook: invalidate cached config when watched files change."""
    del info
    global _cache_gen
    with _lock:
        if not _CACHE:
            return
        snapshot = list(_CACHE.items())

    stale = [(key, entry) for key, entry in snapshot if _entry_files_changed(entry)]
    if not stale:
        return

    with _lock:
        invalidated = False
        for key, old_entry in stale:
            if _CACHE.get(key) is old_entry:
                del _CACHE[key]
                _INVALIDATED_ROOTS[key] = old_entry.root_path
                invalidated = True
        if invalidated:
            with _env_lock:
                _cache_gen += 1


def _get_active_ipython_shell() -> object | None:
    ipython_mod: ModuleType | None = sys.modules.get("IPython")
    if ipython_mod is None:
        return None
    get_ipython_obj: object = getattr(ipython_mod, "get_ipython", None)
    if not callable(get_ipython_obj):
        return None
    get_ipython = cast(Callable[[], object], get_ipython_obj)
    try:
        return get_ipython()
    except Exception:
        return None


def _ensure_ipython_hook_registered() -> bool:
    """Lazily register pre_run_cell once per active IPython shell; return True if active."""
    shell = _get_active_ipython_shell()
    if shell is None:
        return False
    events: object = getattr(shell, "events", None)
    register_obj: object = getattr(events, "register", None)
    if not callable(register_obj):
        return False
    register = cast(Callable[[str, Callable[[object], None]], object], register_obj)

    with _ipython_hook_lock:
        try:
            if shell in _ipython_hook_shells:
                return True
        except TypeError:
            pass
        if any(s is shell for s in _ipython_hook_unweakref_shells):
            return True

        try:
            register("pre_run_cell", _ipython_pre_run_cell)
        except Exception:
            return False

        try:
            _ipython_hook_shells.add(shell)
        except TypeError:
            _ipython_hook_unweakref_shells.append(shell)
        return True


def _load_and_cache(cache_key: tuple[str | None, str | None]) -> _FrozenNode:
    track_files = _get_active_ipython_shell() is not None
    with _lock:
        entry = _CACHE.get(cache_key)
        if entry is not None:
            node = entry.node
        else:
            prev_root = _INVALIDATED_ROOTS.get(cache_key)
            from ._loader import load_config_ir

            try:
                loaded = load_config_ir(
                    root_env=cache_key[0],
                    env_name=cache_key[1],
                    mapping_factory=_make_frozen_dict,
                )
            except FileNotFoundError:
                if prev_root is None or (
                    cache_key[0] is not None
                    and (cache_key[0] == "" or Path(cache_key[0]).is_absolute())
                ):
                    raise
                loaded = load_config_ir(
                    root_env=str(prev_root),
                    env_name=cache_key[1],
                    mapping_factory=_make_frozen_dict,
                )
            node = _materialize_section(loaded.root, loaded.root_path, loaded.dotenv_setting)
            watched = (
                _collect_watched_files(
                    loaded.root_path,
                    loaded.config_files,
                    loaded.active_overlays,
                    loaded.dotenv_setting,
                    active_env=loaded.active_env,
                )
                if track_files
                else ()
            )
            _CACHE[cache_key] = _CacheEntry(
                root_path=loaded.root_path,
                node=node,
                watched_files=watched,
            )
            _RESOLVED_ROOTS[cache_key] = loaded.root_path
            _INVALIDATED_ROOTS.pop(cache_key, None)
    if track_files:
        _ensure_ipython_hook_registered()
    return node


def _get_root_node() -> _FrozenNode:
    cache_key = (os.environ.get("YAMTYPE_ROOT"), os.environ.get("YAMTYPE_ENV"))
    entry = _CACHE.get(cache_key)
    return entry.node if entry is not None else _load_and_cache(cache_key)


def get_top_level(name: str) -> object:
    """Resolve a top-level attribute from discovered !yamtype files via PEP 562 __getattr__."""
    if name.startswith("_"):
        raise AttributeError(f"module 'yamtype' has no attribute {name!r}")
    root = _get_root_node()
    data: dict[str, object] = object.__getattribute__(root, "_data")
    if name in data:
        return _resolve_if_env(data[name])
    raise AttributeError(f"module 'yamtype' has no attribute {name!r}")


def get_module_dir() -> list[str]:
    """Return sorted public module attributes plus discovered top-level config keys."""
    names: set[str] = set(_PUBLIC_MODULE_NAMES)
    try:
        root = _get_root_node()
    except (OSError, YamtypeError):
        return sorted(names)
    data: dict[str, object] = object.__getattribute__(root, "_data")
    names.update(data.keys())
    return sorted(names)


def reload() -> None:
    """Reload discovered !yamtype files from disk and invalidate cached !env values."""
    global _cache_gen
    cache_key = (os.environ.get("YAMTYPE_ROOT"), os.environ.get("YAMTYPE_ENV"))
    track_files = _get_active_ipython_shell() is not None
    with _lock:
        cached = _CACHE.get(cache_key)
        prev_root = (
            cached.root_path
            if cached is not None
            else (_INVALIDATED_ROOTS.get(cache_key) or _RESOLVED_ROOTS.get(cache_key))
        )
        evicted_roots = {k: e.root_path for k, e in _CACHE.items()}
        with _env_lock:
            _CACHE.clear()
            _INVALIDATED_ROOTS.update(evicted_roots)
            if prev_root is not None:
                _INVALIDATED_ROOTS[cache_key] = prev_root
            _cache_gen += 1
        from ._loader import load_config_ir

        if cached is not None:
            loaded = load_config_ir(
                root_env=str(cached.root_path),
                env_name=cache_key[1],
                mapping_factory=_make_frozen_dict,
            )
        else:
            try:
                loaded = load_config_ir(
                    root_env=cache_key[0],
                    env_name=cache_key[1],
                    mapping_factory=_make_frozen_dict,
                )
            except FileNotFoundError:
                if prev_root is None or (
                    cache_key[0] is not None
                    and (cache_key[0] == "" or Path(cache_key[0]).is_absolute())
                ):
                    raise
                loaded = load_config_ir(
                    root_env=str(prev_root),
                    env_name=cache_key[1],
                    mapping_factory=_make_frozen_dict,
                )
        node = _materialize_section(loaded.root, loaded.root_path, loaded.dotenv_setting)
        watched = (
            _collect_watched_files(
                loaded.root_path,
                loaded.config_files,
                loaded.active_overlays,
                loaded.dotenv_setting,
                active_env=loaded.active_env,
            )
            if track_files
            else ()
        )
        _CACHE[cache_key] = _CacheEntry(
            root_path=loaded.root_path,
            node=node,
            watched_files=watched,
        )
        _RESOLVED_ROOTS[cache_key] = loaded.root_path
        _INVALIDATED_ROOTS.pop(cache_key, None)
    if track_files:
        _ensure_ipython_hook_registered()


def _export_key(key: object) -> str:
    if isinstance(key, str):
        return key
    if isinstance(key, bool):
        return "true" if key else "false"
    if isinstance(key, (int, float)):
        return str(key)
    if isinstance(key, (dt.datetime, dt.date)):
        return key.isoformat()
    if isinstance(key, Path):
        return str(key)
    return str(key)


def _export_frozen_dict(mapping: _FrozenDict[object, object]) -> dict[str, object]:
    raw_data: dict[object, object] = object.__getattribute__(cast(object, mapping), "_data")
    return {_export_key(k): _export_value(v) for k, v in raw_data.items()}


def _export_value(val: object) -> object:
    if isinstance(val, _EnvCell):
        var_name: str = object.__getattribute__(val, "_var_name")
        return f"<${var_name}>"
    if isinstance(val, _FrozenNode):
        return _export_node(val)
    if isinstance(val, _FrozenDict):
        return _export_frozen_dict(cast(_FrozenDict[object, object], val))
    if val is None or isinstance(val, (bool, int, float, str)):
        return val
    if isinstance(val, (dt.datetime, dt.date)):
        return val.isoformat()
    if isinstance(val, Path):
        return str(val)
    if isinstance(val, (tuple, list)):
        seq = cast(Sequence[object], val)
        return [_export_value(item) for item in seq]
    if isinstance(val, Mapping):
        mapping = cast(Mapping[object, object], val)
        return {_export_key(k): _export_value(v) for k, v in mapping.items()}
    return str(val)


def _export_node(node: _FrozenNode) -> dict[str, object]:
    data: dict[str, object] = object.__getattribute__(node, "_data")
    env_vars: dict[str, str] = object.__getattribute__(node, "_env_vars")
    out: dict[str, object] = {}
    for k, v in data.items():
        if k in env_vars:
            out[k] = f"<${env_vars[k]}>"
        else:
            out[k] = _export_value(v)
    return out


def to_dict(section: object = None) -> dict[str, object]:
    """Export config, a section, or a config dict as JSON-serializable data with !env masked."""
    if section is None or (isinstance(section, ModuleType) and section.__name__ == "yamtype"):
        return _export_node(_get_root_node())
    if isinstance(section, _FrozenNode):
        return _export_node(section)
    if isinstance(section, _FrozenDict):
        return _export_frozen_dict(cast(_FrozenDict[object, object], section))
    raise TypeError(
        f"to_dict() expects a yamtype config section, config dict, or None, "
        f"got {type(section).__name__}"
    )


def check(*, strict_env: bool = True, _stacklevel: int = 2) -> None:
    """Eagerly validate discovered !yamtype files, active overlays, and !env values."""
    from ._loader import check_project

    cache_key = (os.environ.get("YAMTYPE_ROOT"), os.environ.get("YAMTYPE_ENV"))
    track_files = _get_active_ipython_shell() is not None
    start_gen = _cache_gen
    cached = _CACHE.get(cache_key)
    root_env = str(cached.root_path) if cached is not None else cache_key[0]
    try:
        result = check_project(
            root_env=root_env,
            env_name=cache_key[1],
            strict_env=strict_env,
            check_all_overlays=False,
            mapping_factory=_make_frozen_dict if cached is None else dict,
        )
    except FileNotFoundError:
        prev_root = _INVALIDATED_ROOTS.get(cache_key)
        if (
            cached is not None
            or prev_root is None
            or (
                cache_key[0] is not None
                and (cache_key[0] == "" or Path(cache_key[0]).is_absolute())
            )
        ):
            raise
        result = check_project(
            root_env=str(prev_root),
            env_name=cache_key[1],
            strict_env=strict_env,
            check_all_overlays=False,
            mapping_factory=_make_frozen_dict,
        )
    if result.diagnostics:
        raise_yamtype_error(result.diagnostics)
    for warn in result.warnings:
        warnings.warn(warn.format_human(), UserWarning, stacklevel=_stacklevel)
    cached_now = False
    if cached is None and result.active_root is not None:
        with _lock:
            if cache_key not in _CACHE and _cache_gen == start_gen:
                node = _materialize_section(
                    result.active_root,
                    result.root_path,
                    result.dotenv_setting,
                )
                watched = (
                    _collect_watched_files(
                        result.root_path,
                        result.config_files,
                        result.overlay_files,
                        result.dotenv_setting,
                        active_env=result.active_env,
                    )
                    if track_files
                    else ()
                )
                _CACHE[cache_key] = _CacheEntry(
                    root_path=result.root_path,
                    node=node,
                    watched_files=watched,
                )
                _RESOLVED_ROOTS[cache_key] = result.root_path
                _INVALIDATED_ROOTS.pop(cache_key, None)
                cached_now = True
    if cached_now and track_files:
        _ensure_ipython_hook_registered()
