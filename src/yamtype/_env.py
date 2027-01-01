from __future__ import annotations

import contextlib
import os
import re
import stat
import tomllib
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import NoReturn, cast

from ._grammar import Diagnostic, YamtypeError

MAX_CONFIG_FILE_BYTES: int = 10 * 1024 * 1024  # 10 MiB

_EXPORT_PREFIX_RE = re.compile(r"export[ \t]+")
_INLINE_COMMENT_RE = re.compile(r"[ \t]#")
_UNESCAPES: dict[str, str] = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}
_DOTENV_FALSE_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off"})
_DOTENV_TRUE_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})


class _RedactedEnvMap(Mapping[str, str]):
    """Immutable mapping for parsed .env values whose repr never exposes keys or values."""

    __slots__ = ("_data",)

    def __init__(self, data: Mapping[str, str]) -> None:
        object.__setattr__(self, "_data", dict(data))

    def __getitem__(self, key: str) -> str:
        data: dict[str, str] = object.__getattribute__(self, "_data")
        return data[key]

    def __iter__(self) -> Iterator[str]:
        data: dict[str, str] = object.__getattribute__(self, "_data")
        return iter(data)

    def __len__(self) -> int:
        data: dict[str, str] = object.__getattribute__(self, "_data")
        return len(data)

    def __contains__(self, key: object) -> bool:
        data: dict[str, str] = object.__getattribute__(self, "_data")
        return key in data

    def __repr__(self) -> str:
        data: dict[str, str] = object.__getattribute__(self, "_data")
        return f"<_RedactedEnvMap({len(data)} keys)>"

    def __str__(self) -> str:
        return self.__repr__()

    def __setattr__(self, name: str, value: object) -> NoReturn:
        raise AttributeError("_RedactedEnvMap is immutable")

    def __delattr__(self, name: str) -> NoReturn:
        raise AttributeError("_RedactedEnvMap is immutable")


EMPTY_ENV_MAP: _RedactedEnvMap = _RedactedEnvMap({})


def _raise_e006(message: str, *, file: str | None = None) -> NoReturn:
    err = YamtypeError(Diagnostic(code="E006", message=message, file=file))
    err.__context__ = None
    raise err from None


def safe_read_file_bytes(
    path: Path,
    config_root: Path,
    *,
    label: str,
    max_bytes: int = MAX_CONFIG_FILE_BYTES,
) -> tuple[bytes | None, str | None]:
    """Safely verify containment, regular-file type, and size limit before reading bytes."""
    path_str = str(path)
    if "\x00" in path_str:
        return None, f"Invalid {label} path: contains null byte"

    try:
        resolved_root = config_root.resolve()
        resolved_path = path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None, f"Failed to resolve {label}: broken symlink, symlink loop, or missing file"

    if not resolved_path.is_relative_to(resolved_root):
        return None, f"Refusing to read {label}: path resolves outside config root"

    try:
        st = os.stat(resolved_path)
    except OSError:
        return None, f"Failed to stat {label}"

    if not stat.S_ISREG(st.st_mode):
        return None, f"Refusing to read {label}: not a regular file"
    if st.st_size > max_bytes:
        return None, f"Refusing to read {label}: file exceeds maximum size of {max_bytes} bytes"

    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd: int | None = None
    try:
        fd = os.open(resolved_path, open_flags)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            os.close(fd)
            fd = None
            return None, f"Refusing to read {label}: not a regular file"
        if fst.st_size > max_bytes:
            os.close(fd)
            fd = None
            return (
                None,
                f"Refusing to read {label}: file exceeds maximum size of {max_bytes} bytes",
            )
        with os.fdopen(fd, "rb") as fh:
            fd = None
            raw = fh.read(max_bytes + 1)
    except OSError:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        return None, f"Failed to read {label}"

    if len(raw) > max_bytes:
        return None, f"Refusing to read {label}: file exceeds maximum size of {max_bytes} bytes"
    return raw, None


def _parse_dotenv_internal(text: str) -> tuple[dict[str, str] | None, str | None]:
    """Parse .env text without raising; returns (mapping, None) or (None, redacted_error)."""
    result: dict[str, str] = {}
    cleaned = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    n = len(cleaned)
    i = 0
    line_no = 1

    while i < n:
        while i < n and cleaned[i] in (" ", "\t"):
            i += 1
        if i >= n:
            break
        if cleaned[i] == "\n":
            i += 1
            line_no += 1
            continue
        if cleaned[i] == "#":
            eol = cleaned.find("\n", i)
            if eol == -1:
                break
            i = eol + 1
            line_no += 1
            continue

        entry_line = line_no
        eol = cleaned.find("\n", i)
        if eol == -1:
            eol = n

        export_match = _EXPORT_PREFIX_RE.match(cleaned, i, eol)
        if export_match is not None:
            i = export_match.end()
            while i < eol and cleaned[i] in (" ", "\t"):
                i += 1

        eq = cleaned.find("=", i, eol)
        if eq == -1:
            i = eol + 1 if eol < n else n
            line_no += 1
            continue

        key = cleaned[i:eq].strip(" \t")
        if not key:
            i = eol + 1 if eol < n else n
            line_no += 1
            continue

        val_start = eq + 1
        while val_start < eol and cleaned[val_start] in (" ", "\t"):
            val_start += 1

        if val_start == eol:
            result[key] = ""
            i = eol + 1 if eol < n else n
            line_no += 1
            continue

        first_ch = cleaned[val_start]
        if first_ch in ('"', "'"):
            quote = first_ch
            j = val_start + 1
            closed = False
            if quote == '"':
                buf: list[str] = []
                while j < n:
                    ch = cleaned[j]
                    if ch == "\\" and j + 1 < n and cleaned[j + 1] in _UNESCAPES:
                        buf.append(_UNESCAPES[cleaned[j + 1]])
                        j += 2
                        continue
                    if ch == '"':
                        closed = True
                        break
                    if ch == "\n":
                        line_no += 1
                    buf.append(ch)
                    j += 1
                parsed_val = "".join(buf)
            else:
                while j < n:
                    ch = cleaned[j]
                    if ch == "'":
                        closed = True
                        break
                    if ch == "\n":
                        line_no += 1
                    j += 1
                parsed_val = cleaned[val_start + 1 : j]

            if not closed:
                return (
                    None,
                    f"Malformed .env syntax: unclosed {quote} quote starting on line {entry_line}",
                )

            close_eol = cleaned.find("\n", j + 1)
            if close_eol == -1:
                close_eol = n
            trailing = cleaned[j + 1 : close_eol]
            if trailing:
                stripped_tail = trailing.lstrip(" \t")
                if stripped_tail and not (
                    trailing[0] in (" ", "\t") and stripped_tail.startswith("#")
                ):
                    return (
                        None,
                        f"Malformed .env syntax on line {line_no}: "
                        "unexpected characters after closing quote",
                    )

            result[key] = parsed_val
            i = close_eol + 1 if close_eol < n else n
            if close_eol < n:
                line_no += 1
            continue

        val = cleaned[val_start:eol]
        comment_match = _INLINE_COMMENT_RE.search(val)
        unquoted = val[: comment_match.start()] if comment_match is not None else val
        result[key] = unquoted.rstrip(" \t")
        i = eol + 1 if eol < n else n
        line_no += 1

    return result, None


def parse_dotenv(text: str) -> dict[str, str]:
    """Parse a .env file into a plain dict without mutating os.environ."""
    try:
        parsed, err_msg = _parse_dotenv_internal(text)
    finally:
        text = ""
    if err_msg is not None or parsed is None:
        _raise_e006(err_msg or "Malformed .env syntax")
    return parsed


def parse_dotenv_env_flag() -> bool | None:
    """Strictly parse YAMTYPE_DOTENV; return None if unset, bool if valid, else E006."""
    if "YAMTYPE_DOTENV" not in os.environ:
        return None
    raw = os.environ["YAMTYPE_DOTENV"]
    lowered = raw.lower()
    if lowered in _DOTENV_FALSE_VALUES:
        return False
    if lowered in _DOTENV_TRUE_VALUES:
        return True
    _raise_e006(
        f"Invalid YAMTYPE_DOTENV={raw!r}: "
        "expected one of '0'/'false'/'no'/'off' or '1'/'true'/'yes'/'on'"
    )


def _validate_dotenv_target(
    config_root: Path,
    candidate: Path,
    *,
    error_file: str | None = None,
) -> None:
    file_str = error_file if error_file is not None else str(candidate)
    if "\x00" in str(candidate):
        _raise_e006("Invalid .env path: contains null byte", file=file_str)
    try:
        resolved_root = config_root.resolve()
        resolved_candidate = candidate.resolve()
    except (OSError, RuntimeError, ValueError):
        _raise_e006("Failed to resolve .env path: invalid path or symlink loop", file=file_str)
    if not resolved_candidate.is_relative_to(resolved_root):
        _raise_e006("Refusing to read .env file outside config root", file=file_str)


def _read_and_parse_toml(
    path: Path,
    config_root: Path,
) -> tuple[dict[str, object] | None, str | None]:
    raw_bytes, read_err = safe_read_file_bytes(
        path,
        config_root,
        label=f"TOML settings file '{path.name}'",
    )
    if read_err is not None or raw_bytes is None:
        return None, read_err or f"Failed to read {path.name}"
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None, f"Failed to read TOML settings file '{path.name}' as UTF-8"
    try:
        data: dict[str, object] = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return None, f"Failed to parse TOML settings file: {exc}"
    return data, None


def load_dotenv_setting(config_root: Path) -> bool | str:
    """Read optional dotenv setting from <root>/.yamtype or <root>/pyproject.toml.

    Defaults to False (opt-in) so production environments never load stray .env files
    accidentally. Opt in locally via `dotenv = true` / `".env.local"` or `YAMTYPE_DOTENV=1`.
    """
    yamtype_rc = config_root / ".yamtype"
    if os.path.lexists(yamtype_rc) and not (not yamtype_rc.is_symlink() and yamtype_rc.is_dir()):
        return _parse_dotenv_from_toml(yamtype_rc, config_root, nested=False)
    pyproject = config_root / "pyproject.toml"
    if os.path.lexists(pyproject) and not (not pyproject.is_symlink() and pyproject.is_dir()):
        return _parse_dotenv_from_toml(pyproject, config_root, nested=True)
    return False


def _parse_dotenv_from_toml(path: Path, config_root: Path, *, nested: bool) -> bool | str:
    raw_data, err_msg = _read_and_parse_toml(path, config_root)
    if err_msg is not None or raw_data is None:
        _raise_e006(err_msg or f"Failed to parse {path.name}", file=str(path))

    section: Mapping[str, object] = raw_data
    if nested:
        tool = raw_data.get("tool")
        if not isinstance(tool, Mapping):
            return False
        tool_map = cast(Mapping[str, object], tool)
        yamtype_tbl = tool_map.get("yamtype")
        if not isinstance(yamtype_tbl, Mapping):
            return False
        section = cast(Mapping[str, object], yamtype_tbl)

    if "dotenv" not in section:
        return False

    raw = section["dotenv"]
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str) and raw.strip():
        if "\x00" in raw:
            _raise_e006(
                f"Invalid 'dotenv' setting in {path.name}: path contains null byte",
                file=str(path),
            )
        p = Path(raw)
        candidate = p if p.is_absolute() else (config_root / p)
        _validate_dotenv_target(config_root, candidate, error_file=str(path))
        return raw
    _raise_e006(
        f"Invalid 'dotenv' setting in {path.name}: expected bool or non-empty path",
        file=str(path),
    )


def resolve_dotenv_path(config_root: Path, dotenv_setting: bool | str) -> Path | None:
    """Return the .env file path to consult, or None if disabled."""
    env_flag = parse_dotenv_env_flag()
    if env_flag is False:
        return None
    if env_flag is True:
        if isinstance(dotenv_setting, str):
            if "\x00" in dotenv_setting:
                _raise_e006("Invalid .env path: contains null byte")
            p = Path(dotenv_setting)
            candidate = p if p.is_absolute() else (config_root / p)
        else:
            candidate = config_root / ".env"
    elif dotenv_setting is False:
        return None
    elif dotenv_setting is True:
        candidate = config_root / ".env"
    else:
        if "\x00" in dotenv_setting:
            _raise_e006("Invalid .env path: contains null byte")
        p = Path(dotenv_setting)
        candidate = p if p.is_absolute() else (config_root / p)
    _validate_dotenv_target(config_root, candidate)
    return candidate


def _read_and_parse_dotenv(
    dotenv_path: Path,
    config_root: Path,
) -> tuple[_RedactedEnvMap | None, str | None]:
    raw_bytes, read_err = safe_read_file_bytes(
        dotenv_path,
        config_root,
        label=".env file",
    )
    if read_err is not None or raw_bytes is None:
        return None, read_err or "Failed to read .env file"
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None, "Failed to read .env file as UTF-8"
    parsed, parse_err = _parse_dotenv_internal(text)
    if parse_err is not None or parsed is None:
        return None, parse_err or "Malformed .env syntax"
    return _RedactedEnvMap(parsed), None


def load_dotenv_map(config_root: Path, dotenv_setting: bool | str) -> Mapping[str, str]:
    """Load the configured .env file if present; missing files are silently ignored."""
    dotenv_path = resolve_dotenv_path(config_root, dotenv_setting)
    if dotenv_path is None or not os.path.lexists(dotenv_path):
        return EMPTY_ENV_MAP
    env_map, err_msg = _read_and_parse_dotenv(dotenv_path, config_root)
    if err_msg is not None or env_map is None:
        _raise_e006(err_msg or "Failed to read .env file", file=str(dotenv_path))
    return env_map


def lookup_env_raw(
    var_name: str,
    config_root: Path,
    dotenv_setting: bool | str,
    dotenv_map: Mapping[str, str] | None = None,
) -> tuple[bool, str | None]:
    """Resolve raw env value with precedence: os.environ -> .env fallback."""
    env_file_map: Mapping[str, str] | None = None
    try:
        if var_name in os.environ:
            return True, os.environ[var_name]
        env_file_map = (
            dotenv_map if dotenv_map is not None else load_dotenv_map(config_root, dotenv_setting)
        )
        if var_name in env_file_map:
            return True, env_file_map[var_name]
        return False, None
    finally:
        dotenv_map = None
        env_file_map = None
