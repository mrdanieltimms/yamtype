from __future__ import annotations

import datetime as dt
import difflib
import os
import sys
import threading
import warnings
import weakref
from collections.abc import Callable, Iterator, KeysView, Mapping, Sequence
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, NamedTuple, NoReturn, cast

from ._grammar import EnvSpec, YamtypeError, raise_yamtype_error

if TYPE_CHECKING:
    from ._loader import SectionIR
    from ._validator import NodeContext

_CACHE_MISS: object = object()
_MAX_NESTED_HINTS = 3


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
    watched_dirs: tuple[tuple[Path, tuple[tuple[str, str], ...] | None], ...] = ()


_lock: threading.Lock = threading.Lock()
_env_lock: threading.Lock = threading.Lock()
_ipython_hook_lock: threading.Lock = threading.Lock()
_cache_gen: int = 0
_CACHE: dict[tuple[str | None, str | None], _CacheEntry] = {}
_RESOLVED_ROOTS: dict[str | None, Path] = {}
_ipython_hook_shells: weakref.WeakSet[object] = weakref.WeakSet()
_ipython_hook_unweakref_shells: list[object] = []

_PUBLIC_MODULE_NAMES: tuple[str, ...] = (
    "YamtypeError",
    "__version__",
    "check",
    "reload",
    "to_dict",
    "to_kwargs",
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
        hit: object = _CACHE_MISS
        val: object = None
        try:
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
        finally:
            hit = val = None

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


def _clone_value(val: object) -> object:
    """Recursively snapshot mutable containers without resolving _EnvCell."""
    if isinstance(val, list):
        return [_clone_value(item) for item in cast(list[object], val)]
    if isinstance(val, dict):
        return {k: _clone_value(v) for k, v in cast(dict[object, object], val).items()}
    if isinstance(val, Mapping):
        return {k: _clone_value(v) for k, v in cast(Mapping[object, object], val).items()}
    return val


def _materialize_value(val: object) -> object:
    """Resolve _EnvCell and defensively clone mutable containers on every public read."""
    if isinstance(val, _EnvCell):
        return val.resolve()
    if isinstance(val, list):
        return [_materialize_value(item) for item in cast(list[object], val)]
    if isinstance(val, dict):
        return {k: _materialize_value(v) for k, v in cast(dict[object, object], val).items()}
    return val


def _values_equal(lv: object, rv: object) -> bool:
    """Compare stored _FrozenNode field values without allocating container clones."""
    if isinstance(lv, _EnvCell) and isinstance(rv, _EnvCell):
        if lv.identity_tuple() == rv.identity_tuple():
            return True
        return bool(lv.resolve() == rv.resolve())
    if isinstance(lv, _EnvCell) or isinstance(rv, _EnvCell):
        return bool(
            (lv.resolve() if isinstance(lv, _EnvCell) else lv)
            == (rv.resolve() if isinstance(rv, _EnvCell) else rv)
        )
    if isinstance(lv, list) and isinstance(rv, list):
        l_list = cast(list[object], lv)
        r_list = cast(list[object], rv)
        return len(l_list) == len(r_list) and all(
            _values_equal(a, b) for a, b in zip(l_list, r_list, strict=True)
        )
    if isinstance(lv, dict) and isinstance(rv, dict):
        l_dict = cast(dict[object, object], lv)
        r_dict = cast(dict[object, object], rv)
        return l_dict.keys() == r_dict.keys() and all(
            _values_equal(l_dict[k], r_dict[k]) for k in l_dict
        )
    return bool(lv == rv)


def _collect_nested_paths(
    node: _FrozenNode,
    prefix: str,
) -> list[tuple[str, str]]:
    """Collect (key_name, full_access_path) for descendants strictly below node in BFS order."""
    results: list[tuple[str, str]] = []
    queue: list[tuple[_FrozenNode, str]] = []
    top_data: dict[str, object] = object.__getattribute__(node, "_data")
    for k, v in top_data.items():
        if isinstance(v, _FrozenNode):
            queue.append((v, f"{prefix}.{k}"))

    idx = 0
    while idx < len(queue):
        cur, cur_prefix = queue[idx]
        idx += 1
        cur_data: dict[str, object] = object.__getattribute__(cur, "_data")
        for k, v in cur_data.items():
            full = f"{cur_prefix}.{k}"
            results.append((k, full))
            if isinstance(v, _FrozenNode):
                queue.append((v, full))
    return results


def _format_hint_choices(paths: Sequence[str]) -> str:
    if len(paths) == 1:
        return f" (did you mean {paths[0]!r}?)"
    if len(paths) == 2:
        return f" (did you mean {paths[0]!r} or {paths[1]!r}?)"
    if len(paths) == _MAX_NESTED_HINTS:
        return f" (did you mean {paths[0]!r}, {paths[1]!r}, or {paths[2]!r}?)"
    shown = ", ".join(repr(p) for p in paths[:_MAX_NESTED_HINTS])
    return f" (did you mean {shown}, ...?)"


def _missing_attr_hint(node: _FrozenNode, name: str, *, prefix: str) -> str:
    """Build a '(did you mean ...?)' hint for a missing attribute on root or a section."""
    nested = _collect_nested_paths(node, prefix)
    exact_nested = [full for key, full in nested if key == name]
    if exact_nested:
        return _format_hint_choices(exact_nested)

    data: dict[str, object] = object.__getattribute__(node, "_data")
    local_matches = difflib.get_close_matches(name, list(data.keys()), n=1, cutoff=0.6)
    if local_matches:
        return f" (did you mean {local_matches[0]!r}?)"

    if nested:
        unique_nested_keys = list(dict.fromkeys(key for key, _ in nested))
        nested_matches = difflib.get_close_matches(name, unique_nested_keys, n=1, cutoff=0.8)
        if nested_matches:
            matched_key = nested_matches[0]
            matched_paths = [full for key, full in nested if key == matched_key]
            return _format_hint_choices(matched_paths)

    return ""


class _FrozenNode:
    """Immutable, iterable, hashable, picklable section node supporting dict() and ** unpacking."""

    __slots__ = ("_data", "_env_vars", "_path")

    def __init__(
        self,
        data: Mapping[str, object],
        path: str = "",
        env_vars: Mapping[str, str] | None = None,
    ) -> None:
        object.__setattr__(self, "_data", {k: _clone_value(v) for k, v in data.items()})
        object.__setattr__(self, "_path", path)
        object.__setattr__(self, "_env_vars", dict(env_vars) if env_vars else {})

    def keys(self) -> KeysView[str]:
        data: dict[str, object] = object.__getattribute__(self, "_data")
        return data.keys()

    def __getattr__(self, name: str) -> object:
        data: dict[str, object] = object.__getattribute__(self, "_data")
        if name in data:
            return _materialize_value(data[name])
        path: str = object.__getattribute__(self, "_path")
        section_label = f"section '{path}'" if path else "root config"
        prefix = f"yp.{path}" if path else "yp"
        hint = _missing_attr_hint(self, name, prefix=prefix)
        raise AttributeError(f"yamtype {section_label} has no attribute {name!r}{hint}")

    def __setattr__(self, name: str, value: object) -> NoReturn:
        raise AttributeError("yamtype config nodes are immutable")

    def __delattr__(self, name: str) -> NoReturn:
        raise AttributeError("yamtype config nodes are immutable")

    def __iter__(self) -> Iterator[str]:
        data: dict[str, object] = object.__getattribute__(self, "_data")
        return iter(data)

    def __len__(self) -> int:
        data: dict[str, object] = object.__getattribute__(self, "_data")
        return len(data)

    def __getitem__(self, key: str) -> object:
        data: dict[str, object] = object.__getattribute__(self, "_data")
        return _materialize_value(data[key])

    def __contains__(self, key: object) -> bool:
        data: dict[str, object] = object.__getattribute__(self, "_data")
        return key in data

    def __dir__(self) -> list[str]:
        data: dict[str, object] = object.__getattribute__(self, "_data")
        return list(data.keys())

    def __repr__(self) -> str:
        data: dict[str, object] = object.__getattribute__(self, "_data")
        env_vars: dict[str, str] = object.__getattribute__(self, "_env_vars")
        inner = ", ".join(
            f"{k}=<${env_vars[k]}>" if k in env_vars else f"{k}={v!r}" for k, v in data.items()
        )
        path: str = object.__getattribute__(self, "_path")
        return f"{path.rpartition('.')[2] or 'config'}({inner})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, _FrozenNode):
            return NotImplemented
        left: dict[str, object] = object.__getattribute__(self, "_data")
        right: dict[str, object] = object.__getattribute__(other, "_data")
        if left.keys() != right.keys():
            return False
        return all(_values_equal(lv, right[k]) for k, lv in left.items())

    def __hash__(self) -> int:
        # Hash only the structural key set so `a == b => hash(a) == hash(b)` holds
        # even when one node stores an _EnvCell and another stores a matching literal
        # (e.g. via overlay) without resolving _EnvCell or leaking env values.
        data: dict[str, object] = object.__getattribute__(self, "_data")
        return hash(frozenset(data.keys()))

    def __reduce__(
        self,
    ) -> tuple[
        object,
        tuple[str, tuple[tuple[str, object], ...], tuple[tuple[str, str], ...]],
    ]:
        data: dict[str, object] = object.__getattribute__(self, "_data")
        path: str = object.__getattribute__(self, "_path")
        env_vars: dict[str, str] = object.__getattribute__(self, "_env_vars")
        cloned_items = tuple((k, _clone_value(v)) for k, v in data.items())
        return (_reconstruct_frozen_node, (path, cloned_items, tuple(env_vars.items())))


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


def _snapshot_dir_entries(directory: Path) -> tuple[tuple[str, str], ...] | None:
    """Return sorted (entry_key, stat_sig) pairs for YAML files and non-pruned subdirs."""
    from ._discovery import DEFAULT_PRUNED_DIRS

    entries: list[tuple[str, str]] = []
    try:
        with os.scandir(directory) as it:
            for item in it:
                name = item.name
                if name.endswith((".yaml", ".yml")):
                    try:
                        st = item.stat(follow_symlinks=False)
                        sig = f"{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"
                    except OSError:
                        sig = ""
                    entries.append((f"f:{name}", sig))
                elif not name.startswith(".") and name not in DEFAULT_PRUNED_DIRS:
                    try:
                        if item.is_dir(follow_symlinks=False):
                            entries.append((f"d:{name}", ""))
                    except OSError:
                        continue
    except OSError:
        return None
    entries.sort()
    return tuple(entries)


def _collect_watched_dirs(
    root_path: Path,
) -> tuple[tuple[Path, tuple[tuple[str, str], ...] | None], ...]:
    """Snapshot scanned directories under root_path so Jupyter detects newly created YAML files."""
    from ._discovery import list_scanned_dirs
    from ._env import ProjectSettings, load_project_settings

    resolved_root = root_path.resolve()
    try:
        settings = load_project_settings(resolved_root)
    except YamtypeError:
        settings = ProjectSettings()

    scanned = list_scanned_dirs(
        resolved_root,
        exclude=settings.exclude,
        include=settings.include,
    )
    return tuple((d, _snapshot_dir_entries(d)) for d in scanned)


def _dir_entries_changed(
    directory: Path,
    prev_entries: tuple[tuple[str, str], ...] | None,
    resolved_root: Path,
) -> bool:
    cur_entries = _snapshot_dir_entries(directory)
    if cur_entries == prev_entries:
        return False
    if cur_entries is None or prev_entries is None:
        return True
    prev_map = dict(prev_entries)
    cur_map = dict(cur_entries)
    if prev_map.keys() != cur_map.keys():
        return True
    # Only stat signatures changed on existing YAML files (already-loaded files are checked via
    # watched_files); reload only if a plain YAML file gained a !yamtype header so editing an
    # inactive overlay or unrelated plain YAML remains a no-op.
    from ._discovery import file_has_yamtype_header

    for key, cur_sig in cur_map.items():
        if (
            prev_map[key] != cur_sig
            and key.startswith("f:")
            and file_has_yamtype_header(directory / key[2:], resolved_root)
        ):
            return True
    return False


def _entry_files_changed(entry: _CacheEntry) -> bool:
    if any(_stat_watched_file(path) != prev_sig for path, prev_sig in entry.watched_files):
        return True
    if not entry.watched_dirs:
        return False
    resolved_root = entry.root_path.resolve()
    return any(
        _dir_entries_changed(d, prev_entries, resolved_root)
        for d, prev_entries in entry.watched_dirs
    )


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


def _root_env_for(root_env: str | None) -> str | None:
    """Return the root already in use for YAMTYPE_ROOT, so os.chdir() never switches project."""
    known_root = _RESOLVED_ROOTS.get(root_env)
    return str(known_root) if known_root is not None else root_env


def _store_locked(
    cache_key: tuple[str | None, str | None],
    section: SectionIR,
    *,
    root_path: Path,
    config_files: tuple[Path, ...],
    active_overlays: tuple[Path, ...],
    dotenv_setting: bool | str,
    active_env: str | None,
    track_files: bool,
) -> _FrozenNode:
    """Materialize and cache a loaded config. Caller must hold _lock."""
    node = _materialize_section(section, root_path, dotenv_setting)
    watched = (
        _collect_watched_files(
            root_path,
            config_files,
            active_overlays,
            dotenv_setting,
            active_env=active_env,
        )
        if track_files
        else ()
    )
    watched_dirs = _collect_watched_dirs(root_path) if track_files else ()
    _CACHE[cache_key] = _CacheEntry(
        root_path=root_path,
        node=node,
        watched_files=watched,
        watched_dirs=watched_dirs,
    )
    _RESOLVED_ROOTS[cache_key[0]] = root_path
    return node


def _load_locked(cache_key: tuple[str | None, str | None], *, track_files: bool) -> _FrozenNode:
    """Load config from disk and cache it. Caller must hold _lock."""
    from ._loader import load_config_ir

    loaded = load_config_ir(
        root_env=_root_env_for(cache_key[0]),
        env_name=cache_key[1],
    )
    return _store_locked(
        cache_key,
        loaded.root,
        root_path=loaded.root_path,
        config_files=loaded.config_files,
        active_overlays=loaded.active_overlays,
        dotenv_setting=loaded.dotenv_setting,
        active_env=loaded.active_env,
        track_files=track_files,
    )


def _load_and_cache(cache_key: tuple[str | None, str | None]) -> _FrozenNode:
    track_files = _get_active_ipython_shell() is not None
    with _lock:
        entry = _CACHE.get(cache_key)
        node = entry.node if entry is not None else _load_locked(cache_key, track_files=track_files)
    if track_files:
        _ensure_ipython_hook_registered()
    return node


def _get_root_node() -> _FrozenNode:
    cache_key = (os.environ.get("YAMTYPE_ROOT"), os.environ.get("YAMTYPE_ENV"))
    entry = _CACHE.get(cache_key)
    return entry.node if entry is not None else _load_and_cache(cache_key)


def private_module_attr_error(name: str) -> AttributeError:
    """Return an AttributeError for private module lookups, hinting on stub-only section types."""
    if (
        name.startswith("_")
        and len(name) >= 2
        and "_" not in name[1:]
        and name[1].isupper()
        and name.isidentifier()
    ):
        return AttributeError(
            f"module 'yamtype' has no attribute {name!r} at runtime; "
            "section classes exist only in .pyi stubs for static type checking — "
            f'quote the annotation (e.g. `cfg: "yp.{name}"`) or add '
            "`from __future__ import annotations`"
        )
    return AttributeError(f"module 'yamtype' has no attribute {name!r}")


def get_top_level(name: str) -> object:
    """Resolve a top-level attribute from discovered !yamtype files via PEP 562 __getattr__."""
    if name.startswith("_"):
        raise private_module_attr_error(name)
    root = _get_root_node()
    data: dict[str, object] = object.__getattribute__(root, "_data")
    if name in data:
        return _materialize_value(data[name])
    hint = _missing_attr_hint(root, name, prefix="yp")
    raise AttributeError(f"module 'yamtype' has no attribute {name!r}{hint}")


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
        with _env_lock:
            _CACHE.clear()
            _cache_gen += 1
        _load_locked(cache_key, track_files=track_files)
    if track_files:
        _ensure_ipython_hook_registered()


def export_key(key: object) -> str:
    if isinstance(key, str):
        return key
    if isinstance(key, bool):
        return "true" if key else "false"
    if isinstance(key, (int, float)):
        return str(key)
    if isinstance(key, (dt.datetime, dt.date)):
        return key.isoformat()
    return str(key)


def _export_mapping(mapping: Mapping[object, object]) -> dict[str, object]:
    return {export_key(k): _export_value(v) for k, v in mapping.items()}


def _export_value(val: object) -> object:
    if isinstance(val, _EnvCell):
        var_name: str = object.__getattribute__(val, "_var_name")
        return f"<${var_name}>"
    if isinstance(val, _FrozenNode):
        return _export_node(val)
    if val is None or isinstance(val, (bool, int, float, str)):
        return val
    if isinstance(val, (dt.datetime, dt.date)):
        return val.isoformat()
    if isinstance(val, Path):
        return str(val)
    if isinstance(val, (list, tuple)):
        seq = cast(Sequence[object], val)
        return [_export_value(item) for item in seq]
    if isinstance(val, Mapping):
        return _export_mapping(cast(Mapping[object, object], val))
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
    if isinstance(section, Mapping):
        return _export_mapping(cast(Mapping[object, object], section))
    raise TypeError(
        f"to_dict() expects a yamtype config section, config dict, or None, "
        f"got {type(section).__name__}"
    )


def to_kwargs(section: object) -> dict[str, object]:
    """Shallowly convert a yamtype section into a dict for typed **kwargs unpacking."""
    if isinstance(section, _FrozenNode):
        data: dict[str, object] = object.__getattribute__(section, "_data")
        out: dict[str, object] = {}
        val: object = None
        try:
            for k, v in data.items():
                val = _materialize_value(v)
                out[k] = val
            val = None
            return out
        except BaseException:
            out.clear()
            val = None
            raise
    raise TypeError(f"to_kwargs() expects a yamtype config section, got {type(section).__name__}")


def check(*, strict_env: bool = True, _stacklevel: int = 2) -> None:
    """Eagerly validate discovered !yamtype files, active overlays, and !env values."""
    from ._loader import check_project

    cache_key = (os.environ.get("YAMTYPE_ROOT"), os.environ.get("YAMTYPE_ENV"))
    track_files = _get_active_ipython_shell() is not None
    start_gen = _cache_gen
    cached = _CACHE.get(cache_key)
    result = check_project(
        root_env=_root_env_for(cache_key[0]),
        env_name=cache_key[1],
        strict_env=strict_env,
        check_all_overlays=False,
    )
    if result.diagnostics:
        raise_yamtype_error(result.diagnostics)
    for warn in result.warnings:
        warnings.warn(warn.format_human(), UserWarning, stacklevel=_stacklevel)
    cached_now = False
    if cached is None and result.active_root is not None:
        with _lock:
            if cache_key not in _CACHE and _cache_gen == start_gen:
                _store_locked(
                    cache_key,
                    result.active_root,
                    root_path=result.root_path,
                    config_files=result.config_files,
                    active_overlays=result.overlay_files,
                    dotenv_setting=result.dotenv_setting,
                    active_env=result.active_env,
                    track_files=track_files,
                )
                cached_now = True
    if cached_now and track_files:
        _ensure_ipython_hook_registered()
