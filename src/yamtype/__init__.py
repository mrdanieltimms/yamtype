import typing as _typing

from ._runtime import check as _check
from ._runtime import get_top_level as _get_top_level

__version__: str = "0.1.0"


def check(*, strict_env: bool = True) -> None:
    """Eagerly validate config.yaml, active overlay, and (optionally) all !env values."""
    _check(strict_env=strict_env)


if not _typing.TYPE_CHECKING:

    def __getattr__(name: str) -> object:
        if name.startswith("_"):
            raise AttributeError(f"module 'yamtype' has no attribute {name!r}")
        return _get_top_level(name)
