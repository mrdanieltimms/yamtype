from __future__ import annotations

import contextlib
import errno
import os
import re
import stat
import tomllib
import unicodedata
from collections.abc import Iterator, Mapping
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import BinaryIO, NamedTuple, NoReturn, cast

from ._grammar import Diagnostic, YamtypeError, raise_yamtype_error

MAX_CONFIG_FILE_BYTES: int = 10 * 1024 * 1024  # 10 MiB

_EXPORT_PREFIX_RE = re.compile(r"export[ \t]+")
_INLINE_COMMENT_RE = re.compile(r"[ \t]#")
_WHITESPACE_RE = re.compile(r"\s")
_UNESCAPES: dict[str, str] = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}
_DOTENV_FALSE_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off"})
_DOTENV_TRUE_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_EMPTY_DICT: dict[str, str] = {}
_EMPTY_PATH: Path = Path()


class _RedactedEnvMap(Mapping[str, str]):
    """Immutable mapping for parsed .env values whose repr never exposes keys or values."""

    __slots__ = ("_data",)

    def __init__(self, data: Mapping[str, str]) -> None:
        try:
            object.__setattr__(self, "_data", dict(data))
        finally:
            data = _EMPTY_DICT

    def __getitem__(self, key: str) -> str:
        return cast(dict[str, str], object.__getattribute__(self, "_data"))[key]

    def __iter__(self) -> Iterator[str]:
        return iter(cast(dict[str, str], object.__getattribute__(self, "_data")))

    def __len__(self) -> int:
        return len(cast(dict[str, str], object.__getattribute__(self, "_data")))

    def __contains__(self, key: object) -> bool:
        return key in cast(dict[str, str], object.__getattribute__(self, "_data"))

    def __repr__(self) -> str:
        try:
            count = len(cast(dict[str, str], object.__getattribute__(self, "_data")))
        except AttributeError:
            return "<_RedactedEnvMap(uninitialized)>"
        return f"<_RedactedEnvMap({count} keys)>"

    def __str__(self) -> str:
        return self.__repr__()

    def __setattr__(self, name: str, value: object) -> NoReturn:
        raise AttributeError("_RedactedEnvMap is immutable")

    def __delattr__(self, name: str) -> NoReturn:
        raise AttributeError("_RedactedEnvMap is immutable")


EMPTY_ENV_MAP: _RedactedEnvMap = _RedactedEnvMap({})


def _raise_e006(
    message: str,
    *,
    file: str | None = None,
    line: int | None = None,
) -> NoReturn:
    raise_yamtype_error(Diagnostic(code="E006", message=message, file=file, line=line))


def has_control_or_format_char(text: str) -> bool:
    """Return True if text contains ASCII control chars, DEL, or Unicode Cc/Cf chars."""
    try:
        for ch in text:
            if ord(ch) < 0x20 or ord(ch) == 0x7F or unicodedata.category(ch) in ("Cc", "Cf"):
                return True
        return False
    finally:
        text = ch = ""


def is_valid_env_var_name(name: str) -> bool:
    """Return True if name is a valid environment variable identifier."""
    return bool(
        name
        and "=" not in name
        and not _WHITESPACE_RE.search(name)
        and not has_control_or_format_char(name)
    )


def is_existing_non_dir(path: Path) -> bool:
    """Return True if path exists (without following symlinks) and is not a real directory."""
    return os.path.lexists(path) and (path.is_symlink() or not path.is_dir())


def check_not_symlink_loop(path: Path) -> None:
    """Raise OSError(ELOOP) if path traverses a symlink loop (consistent across Python 3.11+)."""
    try:
        os.stat(path)
    except OSError as exc:
        if exc.errno == errno.ELOOP or getattr(exc, "winerror", None) == 1921:
            raise
    finally:
        path = _EMPTY_PATH


class SafeOpenResult(NamedTuple):
    """Result of verifying containment and opening a regular file read-only."""

    fh: BinaryIO | None
    error: str | None
    is_contained_regular: bool = False


def open_safe_regular_file(
    path: Path,
    config_root: Path,
    *,
    label: str,
    max_bytes: int | None = None,
    root_resolved: bool = False,
) -> SafeOpenResult:
    """Verify root containment, regular-file type, and optional size limit, then open read-only."""
    if "\x00" in str(path):
        return SafeOpenResult(None, f"Invalid {label} path: contains null byte")

    try:
        resolved_root = config_root if root_resolved else config_root.resolve()
        resolved_path = path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return SafeOpenResult(
            None, f"Failed to resolve {label}: broken symlink, symlink loop, or missing file"
        )

    if not resolved_path.is_relative_to(resolved_root):
        return SafeOpenResult(None, f"Refusing to read {label}: path resolves outside config root")

    try:
        st = os.stat(resolved_path)
    except OSError:
        return SafeOpenResult(None, f"Failed to stat {label}")

    if not stat.S_ISREG(st.st_mode):
        return SafeOpenResult(None, f"Refusing to read {label}: not a regular file")
    if max_bytes is not None and st.st_size > max_bytes:
        return SafeOpenResult(
            None,
            f"Refusing to read {label}: file exceeds maximum size of {max_bytes} bytes",
            is_contained_regular=True,
        )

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
            return SafeOpenResult(None, f"Refusing to read {label}: not a regular file")
        if max_bytes is not None and fst.st_size > max_bytes:
            return SafeOpenResult(
                None,
                f"Refusing to read {label}: file exceeds maximum size of {max_bytes} bytes",
                is_contained_regular=True,
            )
        fh_fd = fd
        fd = None
        try:
            fh = os.fdopen(fh_fd, "rb")
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fh_fd)
            raise
        return SafeOpenResult(fh, None, is_contained_regular=True)
    except OSError:
        return SafeOpenResult(None, f"Failed to read {label}", is_contained_regular=True)
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)


def safe_read_file_bytes(
    path: Path,
    config_root: Path,
    *,
    label: str,
    max_bytes: int = MAX_CONFIG_FILE_BYTES,
    root_resolved: bool = False,
) -> tuple[bytes | None, str | None]:
    """Safely verify containment, regular-file type, and size limit before reading bytes."""
    opened = open_safe_regular_file(
        path,
        config_root,
        label=label,
        max_bytes=max_bytes,
        root_resolved=root_resolved,
    )
    if opened.error is not None or opened.fh is None:
        return None, opened.error or f"Failed to read {label}"
    raw: bytes | None = None
    try:
        with opened.fh:
            raw = opened.fh.read(max_bytes + 1)

        if len(raw) > max_bytes:
            return (
                None,
                f"Refusing to read {label}: file exceeds maximum size of {max_bytes} bytes",
            )
        return raw, None
    except OSError:
        return None, f"Failed to read {label}"
    finally:
        raw = None


def _parse_dotenv_internal(text: str) -> tuple[dict[str, str] | None, str | None, int | None]:
    """Parse .env text without raising; returns (mapping, None, None) or (None, error, line)."""
    try:
        result: dict[str, str] = {}
        cleaned: str | None = None
        export_match: re.Match[str] | None = None
        comment_match: re.Match[str] | None = None
        key: str | None = None
        buf: list[str] | None = None
        parsed_val: str | None = None
        trailing: str | None = None
        stripped_tail: str | None = None
        val: str | None = None
        unquoted: str | None = None
        first_ch = ""
        ch = ""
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
            key = cleaned[i:eq].strip(" \t") if eq != -1 else ""
            if not key:
                result.clear()
                return (
                    None,
                    f"Malformed .env syntax on line {entry_line}: expected KEY=VALUE",
                    entry_line,
                )
            if not is_valid_env_var_name(key) or key.startswith("#"):
                result.clear()
                return (
                    None,
                    f"Malformed .env syntax on line {entry_line}: invalid variable name before '='",
                    entry_line,
                )

            val_start = eq + 1
            while val_start < eol and cleaned[val_start] in (" ", "\t"):
                val_start += 1

            if val_start == eol:
                result[key] = ""
                i = eol + 1 if eol < n else n
                line_no += 1
                continue

            first_ch = cleaned[val_start]
            if first_ch == "#" and val_start > eq + 1:
                result.clear()
                return (
                    None,
                    f"Malformed .env syntax on line {entry_line}: "
                    "ambiguous '#' after '= '; quote the value, or remove the comment",
                    entry_line,
                )
            if first_ch in ('"', "'"):
                quote = first_ch
                j = val_start + 1
                closed = False
                if quote == '"':
                    buf = []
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
                    buf = None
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
                    result.clear()
                    return (
                        None,
                        f"Malformed .env syntax: unclosed {quote} quote starting on line "
                        f"{entry_line}",
                        entry_line,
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
                        result.clear()
                        return (
                            None,
                            f"Malformed .env syntax on line {line_no}: "
                            "unexpected characters after closing quote",
                            line_no,
                        )

                result[key] = parsed_val
                parsed_val = trailing = stripped_tail = None
                i = close_eol + 1 if close_eol < n else n
                if close_eol < n:
                    line_no += 1
                continue

            val = cleaned[val_start:eol]
            comment_match = _INLINE_COMMENT_RE.search(val)
            unquoted = val[: comment_match.start()] if comment_match is not None else val
            result[key] = unquoted.rstrip(" \t")
            val = unquoted = comment_match = None
            i = eol + 1 if eol < n else n
            line_no += 1

        return result, None, None
    except BaseException:
        partial = locals().get("result")
        if isinstance(partial, dict):
            partial.clear()
        raise
    finally:
        text = first_ch = ch = ""
        result = {}
        partial = None
        cleaned = export_match = comment_match = key = buf = parsed_val = trailing = (
            stripped_tail
        ) = val = unquoted = None


def _parse_dotenv_flag_str(raw: str | None) -> bool | None:
    """Strictly parse a raw YAMTYPE_DOTENV value; None if unset, bool if valid, else E006."""
    if raw is None:
        return None
    lowered = raw.lower()
    if lowered in _DOTENV_FALSE_VALUES:
        return False
    if lowered in _DOTENV_TRUE_VALUES:
        return True
    _raise_e006(
        f"Invalid YAMTYPE_DOTENV={raw!r}: "
        "expected one of '0'/'false'/'no'/'off' or '1'/'true'/'yes'/'on'"
    )


def parse_dotenv_env_flag() -> bool | None:
    """Strictly parse YAMTYPE_DOTENV; return None if unset, bool if valid, else E006."""
    return _parse_dotenv_flag_str(os.environ.get("YAMTYPE_DOTENV"))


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
        check_not_symlink_loop(candidate)
        resolved_root = config_root.resolve()
        resolved_candidate = candidate.resolve()
        if resolved_candidate != candidate:
            check_not_symlink_loop(resolved_candidate)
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


def is_valid_env_name(env_name: str) -> bool:
    """Return True if env_name is a syntactically valid overlay environment identifier."""
    if not env_name:
        return False
    return not (
        "\x00" in env_name
        or "/" in env_name
        or "\\" in env_name
        or ".." in env_name
        or env_name.startswith(".")
        or env_name.endswith(".")
    )


class ProjectSettings(NamedTuple):
    """Project-level settings loaded from <root>/.yamtype or [tool.yamtype] in pyproject.toml."""

    dotenv: bool | str = False
    exclude: tuple[str, ...] = ()
    include: tuple[str, ...] | None = None
    environments: tuple[str, ...] | None = None


def _parse_rel_path_list_setting(
    raw: object,
    path: Path,
    setting_name: str,
    *,
    allow_empty: bool,
) -> tuple[str, ...]:
    if not isinstance(raw, list):
        _raise_e006(
            f"Invalid '{setting_name}' setting in {path.name}: "
            "expected a list of relative path strings",
            file=str(path),
        )
    raw_list = cast(list[object], raw)
    if not allow_empty and not raw_list:
        _raise_e006(
            f"Invalid '{setting_name}' setting in {path.name}: "
            f"list must not be empty (omit '{setting_name}' to scan the project root)",
            file=str(path),
        )
    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw_list:
        if not isinstance(item, str) or not item.strip():
            _raise_e006(
                f"Invalid '{setting_name}' entry in {path.name}: "
                "expected non-empty relative path string",
                file=str(path),
            )
        if "\x00" in item:
            _raise_e006(
                f"Invalid '{setting_name}' entry in {path.name}: path contains null byte",
                file=str(path),
            )
        if (
            item.startswith(("/", "\\"))
            or Path(item).is_absolute()
            or PureWindowsPath(item).is_absolute()
            or bool(PureWindowsPath(item).drive)
        ):
            _raise_e006(
                f"Invalid '{setting_name}' entry {item!r} in {path.name}: "
                "must be a relative path inside project root",
                file=str(path),
            )
        posix_raw = item.replace("\\", "/")
        raw_parts = [p for p in posix_raw.split("/") if p not in ("", ".")]
        if any(p == ".." for p in raw_parts):
            _raise_e006(
                f"Invalid '{setting_name}' entry {item!r} in {path.name}: "
                "'..' path traversal is not allowed",
                file=str(path),
            )
        if not raw_parts:
            _raise_e006(
                f"Invalid '{setting_name}' entry {item!r} in {path.name}: "
                "must name a relative file or directory inside project root",
                file=str(path),
            )
        rel_posix = PurePosixPath(*raw_parts).as_posix()
        if rel_posix not in seen:
            seen.add(rel_posix)
            normalized.append(rel_posix)
    return tuple(normalized)


def _parse_environments_setting(raw: object, path: Path) -> tuple[str, ...]:
    if not isinstance(raw, list):
        _raise_e006(
            f"Invalid 'environments' setting in {path.name}: "
            "expected a list of environment name strings",
            file=str(path),
        )
    raw_list = cast(list[object], raw)
    envs: list[str] = []
    seen: set[str] = set()
    for item in raw_list:
        if (
            not isinstance(item, str)
            or not item.strip()
            or any(ch.isspace() for ch in item)
            or not is_valid_env_name(item)
        ):
            _raise_e006(
                f"Invalid 'environments' entry {item!r} in {path.name}: "
                "expected a non-empty environment name without path separators or whitespace",
                file=str(path),
            )
        if item not in seen:
            seen.add(item)
            envs.append(item)
    return tuple(envs)


def _resolve_dotenv_candidate(
    config_root: Path,
    raw_path: str,
    *,
    error_file: str | None = None,
) -> Path:
    if not raw_path.strip():
        _raise_e006("Invalid .env path: path must not be empty", file=error_file)
    if "\x00" in raw_path:
        _raise_e006("Invalid .env path: contains null byte", file=error_file)
    p = Path(raw_path)
    candidate = p if p.is_absolute() else (config_root / p)
    _validate_dotenv_target(config_root, candidate, error_file=error_file)
    return candidate


_KNOWN_SETTINGS_KEYS: frozenset[str] = frozenset({"dotenv", "exclude", "include", "environments"})


def _parse_settings_from_toml(path: Path, config_root: Path, *, nested: bool) -> ProjectSettings:
    raw_data, err_msg = _read_and_parse_toml(path, config_root)
    if err_msg is not None or raw_data is None:
        _raise_e006(err_msg or f"Failed to parse {path.name}", file=str(path))

    section: Mapping[str, object] = raw_data
    if nested:
        tool = raw_data.get("tool")
        if not isinstance(tool, Mapping):
            return ProjectSettings()
        tool_map = cast(Mapping[str, object], tool)
        yamtype_tbl = tool_map.get("yamtype")
        if not isinstance(yamtype_tbl, Mapping):
            return ProjectSettings()
        section = cast(Mapping[str, object], yamtype_tbl)

    unknown_keys = sorted(k for k in section if k not in _KNOWN_SETTINGS_KEYS)
    if unknown_keys:
        listed = ", ".join(repr(k) for k in unknown_keys)
        allowed = ", ".join(sorted(_KNOWN_SETTINGS_KEYS))
        _raise_e006(
            f"Unknown setting(s) {listed} in {path.name}; valid settings are: {allowed}",
            file=str(path),
        )

    dotenv_val: bool | str = False
    if "dotenv" in section:
        raw_dotenv = section["dotenv"]
        if isinstance(raw_dotenv, bool):
            dotenv_val = raw_dotenv
        elif isinstance(raw_dotenv, str) and raw_dotenv.strip():
            _resolve_dotenv_candidate(config_root, raw_dotenv, error_file=str(path))
            dotenv_val = raw_dotenv
        else:
            _raise_e006(
                f"Invalid 'dotenv' setting in {path.name}: expected bool or non-empty path",
                file=str(path),
            )

    exclude_val: tuple[str, ...] = ()
    if "exclude" in section:
        exclude_val = _parse_rel_path_list_setting(
            section["exclude"], path, "exclude", allow_empty=True
        )

    include_val: tuple[str, ...] | None = None
    if "include" in section:
        include_val = _parse_rel_path_list_setting(
            section["include"], path, "include", allow_empty=False
        )

    environments_val: tuple[str, ...] | None = None
    if "environments" in section:
        environments_val = _parse_environments_setting(section["environments"], path)

    return ProjectSettings(
        dotenv=dotenv_val,
        exclude=exclude_val,
        include=include_val,
        environments=environments_val,
    )


def detect_shadowed_pyproject_warning(config_root: Path) -> Diagnostic | None:
    """Warn (W002) if both .yamtype and [tool.yamtype] in pyproject.toml exist."""
    yamtype_rc = config_root / ".yamtype"
    pyproject = config_root / "pyproject.toml"
    if not (is_existing_non_dir(yamtype_rc) and is_existing_non_dir(pyproject)):
        return None
    raw_data, err_msg = _read_and_parse_toml(pyproject, config_root)
    if err_msg is not None or raw_data is None:
        return None
    tool = raw_data.get("tool")
    if isinstance(tool, Mapping) and "yamtype" in cast(Mapping[str, object], tool):
        return Diagnostic(
            code="W002",
            message=(
                "Both '.yamtype' and '[tool.yamtype]' in 'pyproject.toml' exist; "
                "'.yamtype' takes precedence and '[tool.yamtype]' is ignored"
            ),
            file=str(pyproject),
        )
    return None


def load_project_settings(config_root: Path) -> ProjectSettings:
    """Read optional settings from <root>/.yamtype (TOML) if present, else [tool.yamtype].

    Defaults to dotenv=False (opt-in) and exclude=() so production environments never
    load stray .env files accidentally.
    """
    yamtype_rc = config_root / ".yamtype"
    if is_existing_non_dir(yamtype_rc):
        return _parse_settings_from_toml(yamtype_rc, config_root, nested=False)
    pyproject = config_root / "pyproject.toml"
    if is_existing_non_dir(pyproject):
        return _parse_settings_from_toml(pyproject, config_root, nested=True)
    return ProjectSettings()


class _UnsetDotenvFlagType:
    """Sentinel type indicating dotenv_file_signature should read YAMTYPE_DOTENV itself."""


_UNSET_DOTENV_FLAG = _UnsetDotenvFlagType()


def _resolve_dotenv_path_with_flag(
    config_root: Path,
    dotenv_setting: bool | str,
    raw_flag: str | None,
) -> Path | None:
    env_flag = _parse_dotenv_flag_str(raw_flag)
    if env_flag is False or (env_flag is None and dotenv_setting is False):
        return None
    if isinstance(dotenv_setting, str):
        return _resolve_dotenv_candidate(config_root, dotenv_setting)
    candidate = config_root / ".env"
    _validate_dotenv_target(config_root, candidate)
    return candidate


def resolve_dotenv_path(config_root: Path, dotenv_setting: bool | str) -> Path | None:
    """Return the .env file path to consult, or None if disabled."""
    return _resolve_dotenv_path_with_flag(
        config_root, dotenv_setting, os.environ.get("YAMTYPE_DOTENV")
    )


def _read_and_parse_dotenv(
    dotenv_path: Path,
    config_root: Path,
) -> tuple[_RedactedEnvMap | None, str | None, int | None]:
    raw_bytes: bytes | None = None
    text: str | None = None
    parsed: dict[str, str] | None = None
    try:
        raw_bytes, read_err = safe_read_file_bytes(
            dotenv_path,
            config_root,
            label=".env file",
        )
        if read_err is not None or raw_bytes is None:
            return None, read_err or "Failed to read .env file", None
        text = raw_bytes.decode("utf-8-sig")
        raw_bytes = None
        parsed, parse_err, err_line = _parse_dotenv_internal(text)
        text = None
        if parse_err is not None or parsed is None:
            return None, parse_err or "Malformed .env syntax", err_line
        env_map = _RedactedEnvMap(parsed)
        parsed.clear()
        parsed = None
        return env_map, None, None
    except UnicodeDecodeError:
        return None, "Failed to read .env file as UTF-8", None
    finally:
        raw_bytes = text = None
        if parsed is not None:
            parsed.clear()
            parsed = None


def load_dotenv_map(config_root: Path, dotenv_setting: bool | str) -> Mapping[str, str]:
    """Load the configured .env file if present; missing files are silently ignored."""
    dotenv_path = resolve_dotenv_path(config_root, dotenv_setting)
    if dotenv_path is None or not os.path.lexists(dotenv_path):
        return EMPTY_ENV_MAP
    env_map, err_msg, err_line = _read_and_parse_dotenv(dotenv_path, config_root)
    if err_msg is not None or env_map is None:
        _raise_e006(
            err_msg or "Failed to read .env file",
            file=str(dotenv_path),
            line=err_line,
        )
    return env_map


def _stat_dotenv_path(dotenv_path: Path) -> tuple[object, ...] | None:
    try:
        if not os.path.lexists(dotenv_path):
            return ("missing", str(dotenv_path))
        lst = os.lstat(dotenv_path)
        st = os.stat(dotenv_path)
    except OSError:
        return None
    return (
        "file",
        str(dotenv_path),
        st.st_dev,
        st.st_ino,
        st.st_size,
        st.st_mtime_ns,
        st.st_ctime_ns,
        st.st_mode,
        lst.st_dev,
        lst.st_ino,
        lst.st_mtime_ns,
        lst.st_ctime_ns,
        lst.st_mode,
    )


def dotenv_file_signature(
    config_root: Path,
    dotenv_setting: bool | str,
    *,
    raw_flag: str | _UnsetDotenvFlagType | None = _UNSET_DOTENV_FLAG,
) -> tuple[object, ...] | None:
    """Return a stat signature for the active .env target, or None if uncacheable/erroring."""
    flag_val: str | None = (
        os.environ.get("YAMTYPE_DOTENV") if isinstance(raw_flag, _UnsetDotenvFlagType) else raw_flag
    )
    try:
        dotenv_path = _resolve_dotenv_path_with_flag(config_root, dotenv_setting, flag_val)
    except YamtypeError:
        return None
    if dotenv_path is None:
        return ("disabled",)
    return _stat_dotenv_path(dotenv_path)


def lookup_dotenv_raw_with_sig(
    var_name: str,
    config_root: Path,
    dotenv_setting: bool | str,
    dotenv_map: Mapping[str, str] | None = None,
) -> tuple[bool, str | None, tuple[object, ...] | None]:
    """Look up var_name from .env fallback only, returning (found, raw_val, secret-free fp).

    Reads YAMTYPE_DOTENV once and never re-consults os.environ[var_name] so concurrent
    environment mutations cannot cause ABA cache poisoning.
    """
    env_file_map: Mapping[str, str] | None = None
    raw_val: str | None = None
    try:
        if dotenv_map is not None:
            env_file_map = dotenv_map
            if var_name in env_file_map:
                raw_val = env_file_map[var_name]
                return True, raw_val, None
            return False, None, None

        raw_flag = os.environ.get("YAMTYPE_DOTENV")
        dotenv_path = _resolve_dotenv_path_with_flag(config_root, dotenv_setting, raw_flag)
        if dotenv_path is None:
            return False, None, ("fallback", raw_flag, ("disabled",))

        sig_before = _stat_dotenv_path(dotenv_path)
        if sig_before is not None and sig_before[0] == "missing":
            return False, None, ("fallback", raw_flag, sig_before)

        if not os.path.lexists(dotenv_path):
            return False, None, ("fallback", raw_flag, ("missing", str(dotenv_path)))

        env_file_map, err_msg, err_line = _read_and_parse_dotenv(dotenv_path, config_root)
        if err_msg is not None or env_file_map is None:
            _raise_e006(
                err_msg or "Failed to read .env file",
                file=str(dotenv_path),
                line=err_line,
            )

        sig_after = _stat_dotenv_path(dotenv_path)
        fp = (
            ("fallback", raw_flag, sig_before)
            if (sig_before is not None and sig_before == sig_after)
            else None
        )
        if var_name in env_file_map:
            raw_val = env_file_map[var_name]
            return True, raw_val, fp
        return False, None, fp
    finally:
        dotenv_map = env_file_map = raw_val = None
