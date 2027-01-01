from __future__ import annotations

import os
import sys
import threading
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, NoReturn, TypeVar, cast

from ._grammar import EnvSpec, YamtypeError

if TYPE_CHECKING:
    from ._loader import SectionIR
    from ._validator import NodeContext

K = TypeVar("K")
V = TypeVar("V")


class _CacheEntry(NamedTuple):
    root_path: Path
    node: _FrozenNode


_UNSET = object()
_lock: threading.Lock = threading.Lock()
_env_lock: threading.Lock = threading.Lock()
_fork_gen: int = 0
_CACHE: dict[tuple[str | None, str | None], _CacheEntry] = {}


def _at_fork_prepare() -> None:
    _lock.acquire()
    try:
        _env_lock.acquire()
    except BaseException:
        _lock.release()
        raise


def _at_fork_parent() -> None:
    _env_lock.release()
    _lock.release()


def _at_fork_child() -> None:
    global _lock, _env_lock, _fork_gen
    _lock = threading.Lock()
    _env_lock = threading.Lock()
    _CACHE.clear()
    _fork_gen += 1


if sys.platform != "win32" and hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=_at_fork_prepare,
        after_in_parent=_at_fork_parent,
        after_in_child=_at_fork_child,
    )


class _EnvCell:
    """Lazy, secret-safe, picklable environment variable binding.

    __reduce__ serializes only (var_name, spec, config_root, dotenv_setting) —
    never the resolved plaintext secret — and re-resolves lazily on unpickle.
    """

    __slots__ = (
        "_config_root",
        "_ctx",
        "_dotenv_setting",
        "_resolved",
        "_resolved_gen",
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
        object.__setattr__(self, "_resolved", _UNSET)
        object.__setattr__(self, "_resolved_gen", -1)

    def resolve(self) -> object:
        gen = _fork_gen
        cached = object.__getattribute__(self, "_resolved")
        if cached is not _UNSET and object.__getattribute__(self, "_resolved_gen") == gen:
            return cached
        with _env_lock:
            gen = _fork_gen
            cached = object.__getattribute__(self, "_resolved")
            if cached is not _UNSET and object.__getattribute__(self, "_resolved_gen") == gen:
                return cached
            from ._validator import resolve_env_value

            val = resolve_env_value(
                object.__getattribute__(self, "_var_name"),
                object.__getattribute__(self, "_spec"),
                Path(object.__getattribute__(self, "_config_root")),
                object.__getattribute__(self, "_dotenv_setting"),
                ctx=object.__getattribute__(self, "_ctx"),
            )
            object.__setattr__(self, "_resolved", val)
            object.__setattr__(self, "_resolved_gen", gen)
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
        val = data[key]
        if isinstance(val, _EnvCell):
            return cast(V, val.resolve())
        return val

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

    __slots__ = ("_data", "_path")

    def __init__(self, data: Mapping[str, object], path: str = "") -> None:
        object.__setattr__(self, "_data", dict(data))
        object.__setattr__(self, "_path", path)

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
    ) -> tuple[object, tuple[str, tuple[tuple[str, object], ...]]]:
        data: dict[str, object] = object.__getattribute__(self, "_data")
        path: str = object.__getattribute__(self, "_path")
        return (_reconstruct_frozen_node, (path, tuple(data.items())))


def _reconstruct_frozen_node(
    path: str,
    items: tuple[tuple[str, object], ...],
) -> _FrozenNode:
    return _FrozenNode(dict(items), path=path)


def _materialize_section(
    section: SectionIR,
    config_root: Path,
    dotenv_setting: bool | str,
) -> _FrozenNode:
    from ._loader import EnvBindingIR
    from ._loader import SectionIR as _SectionIR

    root_str = str(config_root)
    fields: dict[str, object] = {}
    for entry in section.entries:
        if isinstance(entry, _SectionIR):
            fields[entry.name] = _materialize_section(entry, config_root, dotenv_setting)
        elif isinstance(entry.value, EnvBindingIR):
            binding = entry.value
            fields[entry.name] = _EnvCell(
                var_name=binding.var_name,
                spec=binding.spec,
                config_root=root_str,
                dotenv_setting=dotenv_setting,
                ctx=binding.ctx,
            )
        else:
            fields[entry.name] = entry.value
    return _FrozenNode(fields, path=".".join(section.path))


def _load_and_cache(cache_key: tuple[str | None, str | None]) -> _FrozenNode:
    with _lock:
        entry = _CACHE.get(cache_key)
        if entry is not None:
            return entry.node
        from ._loader import load_config_ir

        loaded = load_config_ir(
            root_env=cache_key[0],
            env_name=cache_key[1],
            mapping_factory=_make_frozen_dict,
        )
        node = _materialize_section(loaded.root, loaded.root_path, loaded.dotenv_setting)
        _CACHE[cache_key] = _CacheEntry(root_path=loaded.root_path, node=node)
        return node


def get_top_level(name: str) -> object:
    """Resolve a top-level attribute from config.yaml via PEP 562 __getattr__."""
    if name.startswith("_"):
        raise AttributeError(f"module 'yamtype' has no attribute {name!r}")
    cache_key = (os.environ.get("YAMTYPE_ROOT"), os.environ.get("YAMTYPE_ENV"))
    entry = _CACHE.get(cache_key)
    root = entry.node if entry is not None else _load_and_cache(cache_key)
    data: dict[str, object] = object.__getattribute__(root, "_data")
    if name in data:
        return _resolve_if_env(data[name])
    raise AttributeError(f"module 'yamtype' has no attribute {name!r}")


def check(*, strict_env: bool = True) -> None:
    """Eagerly validate config.yaml, active overlay, and (optionally) all !env values."""
    from ._loader import check_project

    cache_key = (os.environ.get("YAMTYPE_ROOT"), os.environ.get("YAMTYPE_ENV"))
    cached = _CACHE.get(cache_key)
    root_env = str(cached.root_path) if cached is not None else cache_key[0]
    result = check_project(
        root_env=root_env,
        env_name=cache_key[1],
        strict_env=strict_env,
        check_all_overlays=False,
        mapping_factory=_make_frozen_dict if cached is None else dict,
    )
    if result.diagnostics:
        err = YamtypeError(result.diagnostics)
        err.__context__ = None
        raise err from None
    if cached is None and result.active_root is not None:
        with _lock:
            if cache_key not in _CACHE:
                node = _materialize_section(
                    result.active_root,
                    result.root_path,
                    result.dotenv_setting,
                )
                _CACHE[cache_key] = _CacheEntry(root_path=result.root_path, node=node)
