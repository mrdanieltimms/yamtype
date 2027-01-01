import typing as _typing

from ._runtime import check as _check
from ._runtime import get_module_dir as _get_module_dir
from ._runtime import get_top_level as _get_top_level
from ._runtime import reload as _reload
from ._runtime import to_dict as _to_dict

__version__: str = "0.1.0"


def check(*, strict_env: bool = True) -> None:
    """Eagerly validate discovered !yamtype files, active overlays, and !env values."""
    _check(strict_env=strict_env, _stacklevel=3)


def reload() -> None:
    """Reload discovered !yamtype files from disk and invalidate cached !env values."""
    _reload()


def to_dict(section: object = None) -> dict[str, object]:
    """Export config (or a section) as a JSON-serializable dict with !env values masked."""
    return _to_dict(section)


if not _typing.TYPE_CHECKING:

    def __getattr__(name: str) -> object:
        if name.startswith("_"):
            raise AttributeError(f"module 'yamtype' has no attribute {name!r}")
        return _get_top_level(name)

    def __dir__() -> list[str]:
        return _get_module_dir()
