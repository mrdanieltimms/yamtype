from __future__ import annotations

import codecs
import os
import unicodedata
from pathlib import Path
from typing import TextIO

from ._env import MAX_CONFIG_FILE_BYTES
from ._grammar import Diagnostic

_SNIPPET_ALLOWED_SUFFIXES = frozenset({".yaml", ".yml"})
_SNIPPET_ALLOWED_NAMES = frozenset({".yamtype", "pyproject.toml"})

_DIAGNOSTIC_HINTS: dict[str, str] = {
    "E001": "add a !tag such as !str, !int, !float, !bool, or !enum(...)",
    "E008": "remove !tags from overlay files; overlays inherit types from their base file",
    "E011": "replace YAML anchors, aliases, and merge keys with explicit values",
    "W001": "use !yamtype or !yamtype(name) as the root tag to opt in",
    "W002": "keep settings in either .yamtype or [tool.yamtype] in pyproject.toml, not both",
}


def should_use_color(stream: TextIO | None) -> bool:
    """Follow standard CLI color conventions (NO_COLOR, FORCE_COLOR, CLICOLOR_FORCE, TTY)."""
    if os.environ.get("NO_COLOR", "") != "":
        return False
    force = os.environ.get("FORCE_COLOR")
    if force is not None and force != "" and force != "0":
        return True
    clicolor_force = os.environ.get("CLICOLOR_FORCE")
    if clicolor_force is not None and clicolor_force != "" and clicolor_force != "0":
        return True
    if os.environ.get("TERM", "").lower() == "dumb":
        return False
    if stream is None:
        return False
    isatty = getattr(stream, "isatty", None)
    if not callable(isatty):
        return False
    try:
        return bool(isatty())
    except (OSError, ValueError):
        return False


def _normalize_encoding(encoding: str | None) -> str | None:
    if not encoding:
        return None
    if encoding in ("ascii", "utf-8"):
        return encoding
    try:
        codec = codecs.lookup(encoding)
        "...\\u00fc".encode(codec.name)
    except (LookupError, UnicodeError):
        return "ascii"
    return codec.name


def can_encode_text(text: str, encoding: str | None) -> bool:
    norm = _normalize_encoding(encoding)
    if norm is None:
        return True
    if norm == "ascii":
        return text.isascii()
    try:
        text.encode(norm)
    except (UnicodeError, LookupError):
        return False
    return True


class Styler:
    """Minimal zero-dependency ANSI styler inspired by uv and ruff."""

    def __init__(self, *, color: bool = False, encoding: str | None = None) -> None:
        self.color = color
        self.encoding = _normalize_encoding(encoding)

    def _wrap(self, code: str, text: str) -> str:
        if not self.color or not text:
            return text
        return f"\x1b[{code}m{text}\x1b[0m"

    def bold(self, text: str) -> str:
        return self._wrap("1", text)

    def dim(self, text: str) -> str:
        return self._wrap("2", text)

    def red(self, text: str) -> str:
        return self._wrap("31", text)

    def bold_red(self, text: str) -> str:
        return self._wrap("1;31", text)

    def green(self, text: str) -> str:
        return self._wrap("32", text)

    def bold_green(self, text: str) -> str:
        return self._wrap("1;32", text)

    def yellow(self, text: str) -> str:
        return self._wrap("33", text)

    def bold_yellow(self, text: str) -> str:
        return self._wrap("1;33", text)

    def cyan(self, text: str) -> str:
        return self._wrap("36", text)

    def bold_cyan(self, text: str) -> str:
        return self._wrap("1;36", text)

    def magenta(self, text: str) -> str:
        return self._wrap("35", text)

    @property
    def check_glyph(self) -> str:
        return "✓" if can_encode_text("✓", self.encoding) else "OK"

    @property
    def dot_sep(self) -> str:
        return " · " if can_encode_text("·", self.encoding) else " | "

    @property
    def arrow_glyph(self) -> str:
        return "→" if can_encode_text("→", self.encoding) else "->"


def format_duration(seconds: float) -> str:
    """Format elapsed duration concisely like uv (e.g. '<1ms', '6ms', '1.24s')."""
    if seconds < 0.001:
        return "<1ms"
    if seconds < 1.0:
        return f"{seconds * 1000:.0f}ms"
    return f"{seconds:.2f}s"


def format_display_path(path: Path, *, cwd: Path | None = None) -> str:
    """Format a path relative to cwd when nested under it, otherwise POSIX path."""
    try:
        base = (cwd if cwd is not None else Path.cwd()).resolve()
        resolved = path.resolve()
        if resolved.is_relative_to(base):
            return resolved.relative_to(base).as_posix()
    except OSError:
        pass
    try:
        base_raw = cwd if cwd is not None else Path.cwd()
        if path.is_relative_to(base_raw):
            return path.relative_to(base_raw).as_posix()
    except (OSError, ValueError):
        pass
    return path.as_posix()


def _sanitize_snippet_line(line: str) -> str:
    out: list[str] = []
    for ch in line:
        if ch == "\t":
            out.append("    ")
            continue
        code = ord(ch)
        if (
            code < 0x20
            or code == 0x7F
            or unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zl", "Zp")
        ):
            out.append(f"\\U{code:08x}" if code > 0xFFFF else f"\\u{code:04x}")
            continue
        out.append(ch)
    return "".join(out)


def _is_snippet_safe_file(file_str: str) -> bool:
    """Only allow YAML/TOML config files in error snippets — never .env files."""
    name = Path(file_str).name
    if name.startswith(".env"):
        return False
    if name in _SNIPPET_ALLOWED_NAMES:
        return True
    return Path(file_str).suffix.lower() in _SNIPPET_ALLOWED_SUFFIXES


def _read_source_line(
    file_str: str,
    line_no: int,
    *,
    root_path: Path | None = None,
) -> str | None:
    if line_no < 1 or not _is_snippet_safe_file(file_str):
        return None
    candidate = Path(file_str)
    if not candidate.is_absolute():
        candidate = root_path / candidate if root_path is not None else Path.cwd() / candidate
    try:
        resolved = candidate.resolve()
        if root_path is not None:
            resolved_root = root_path.resolve()
            if not resolved.is_relative_to(resolved_root):
                return None
        if not resolved.is_file():
            return None
        if resolved.stat().st_size > MAX_CONFIG_FILE_BYTES:
            return None
        text = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    lines = text.splitlines()
    if line_no > len(lines):
        return None
    return lines[line_no - 1]


def format_diagnostic_cli(
    diag: Diagnostic,
    *,
    styler: Styler,
    root_path: Path | None = None,
    is_warning: bool = False,
) -> str:
    """Render a ruff/cargo-style diagnostic block for terminal stderr output."""
    if is_warning:
        label = styler.bold_yellow(f"warning[{diag.code}]")
        caret_style = styler.bold_yellow
    else:
        label = styler.bold_red(f"error[{diag.code}]")
        caret_style = styler.bold_red

    header = f"{label}: {styler.bold(diag.message)}"
    out: list[str] = [header]

    loc_str: str | None = None
    if diag.file is not None:
        loc_str = format_display_path(Path(diag.file), cwd=root_path)
        if diag.line is not None:
            loc_str = f"{loc_str}:{diag.line}"
            if diag.col is not None:
                loc_str = f"{loc_str}:{diag.col}"

    if loc_str is not None or diag.key is not None:
        arrow = styler.cyan("-->")
        if loc_str is not None and diag.key is not None:
            out.append(f"  {arrow} {loc_str} {styler.dim(f'({diag.key})')}")
        elif loc_str is not None:
            out.append(f"  {arrow} {loc_str}")
        else:
            assert diag.key is not None
            out.append(f"  {arrow} {diag.key}")

    if diag.file is not None and diag.line is not None:
        raw_line = _read_source_line(diag.file, diag.line, root_path=root_path)
        if raw_line is not None:
            safe_line = _sanitize_snippet_line(raw_line)
            lineno_str = str(diag.line)
            gutter_pad = " " * len(lineno_str)
            bar = styler.cyan("|")
            out.append(f" {gutter_pad} {bar}")
            out.append(f" {styler.cyan(lineno_str)} {bar} {safe_line}")
            if diag.col is not None and diag.col >= 1:
                prefix_raw = raw_line[: diag.col - 1]
                col_offset = len(_sanitize_snippet_line(prefix_raw))
                out.append(f" {gutter_pad} {bar} {' ' * col_offset}{caret_style('^')}")
            else:
                out.append(f" {gutter_pad} {bar}")

    hint = _DIAGNOSTIC_HINTS.get(diag.code)
    if hint is not None and hint not in diag.message:
        out.append(f"  {styler.bold_cyan('hint')}: {hint}")

    return "\n".join(out)
