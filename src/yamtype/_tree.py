from __future__ import annotations

import codecs
import datetime as dt
import json
import re
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import NamedTuple, cast

from ._discovery import rel_posix_under_root
from ._grammar import Diagnostic, EnvSpec
from ._loader import EnvBindingIR, LeafIR, LoadedConfigIR, SectionIR
from ._runtime import export_key
from ._style import Styler

_MAX_TAG_LEN = 32
_MAX_STR_LEN = 28
_MAX_COLLECTION_LEN = 32
_MAX_COLLECTION_INLINE_ITEMS = 10
_SIMPLE_DICT_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_CONTROL_ESCAPES: dict[str, str] = {
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
    "\b": "\\b",
    "\f": "\\f",
}


class _TableBorders(NamedTuple):
    top_left: str
    top_mid: str
    top_right: str
    horiz: str
    head_left: str
    head_mid: str
    head_right: str
    head_horiz: str
    bot_left: str
    bot_mid: str
    bot_right: str
    outer_vert: str
    inner_vert: str


_UNICODE_BORDERS = _TableBorders(
    top_left="┌",
    top_mid="┬",
    top_right="┐",
    horiz="─",
    head_left="├",
    head_mid="┼",
    head_right="┤",
    head_horiz="─",
    bot_left="└",
    bot_mid="┴",
    bot_right="┘",
    outer_vert="│",
    inner_vert="│",
)

_ASCII_BORDERS = _TableBorders(
    top_left="+",
    top_mid="+",
    top_right="+",
    horiz="-",
    head_left="+",
    head_mid="+",
    head_right="+",
    head_horiz="-",
    bot_left="+",
    bot_mid="+",
    bot_right="+",
    outer_vert="|",
    inner_vert="|",
)


class TreeEntry(NamedTuple):
    """Resolved leaf entry emitted by `yamtype tree`."""

    key: str
    access: str
    tag: str
    value: object
    is_env: bool
    env_var: str | None
    env_default: str | None
    overridden: bool
    file: str
    line: int | None
    base_file: str
    base_line: int | None
    doc: str | None


def iter_tree_entries(section: SectionIR) -> Iterator[TreeEntry]:
    """Walk a validated SectionIR tree and yield a secret-safe TreeEntry for every leaf."""
    for entry in section.entries:
        if isinstance(entry, SectionIR):
            yield from iter_tree_entries(entry)
            continue

        leaf: LeafIR = entry
        key = ".".join(leaf.path)
        env_var: str | None = None
        env_default: str | None = None
        if isinstance(leaf.value, EnvBindingIR):
            is_env = True
            env_var = leaf.env_var or leaf.value.var_name
            if isinstance(leaf.spec, EnvSpec) and leaf.spec.has_default:
                env_default = leaf.spec.default
            safe_value: object = f"<${env_var}>"
        elif isinstance(leaf.spec, EnvSpec) and not leaf.overridden:
            is_env = True
            if leaf.env_var is not None:
                env_var = leaf.env_var
            else:
                raise ValueError(f"Env leaf {key!r} is missing env_var metadata")
            if leaf.spec.has_default:
                env_default = leaf.spec.default
            safe_value = f"<${env_var}>"
        else:
            is_env = False
            safe_value = leaf.value

        base_file = leaf.base_file or leaf.source_file or ""
        active_file = leaf.source_file or base_file
        yield TreeEntry(
            key=key,
            access=f"yp.{key}",
            tag=leaf.raw_tag,
            value=safe_value,
            is_env=is_env,
            env_var=env_var,
            env_default=env_default,
            overridden=leaf.overridden,
            file=active_file,
            line=leaf.source_line,
            base_file=base_file,
            base_line=leaf.base_line,
            doc=leaf.doc,
        )


def _format_path_posix(path: Path, root_path: Path) -> str:
    if path.is_relative_to(root_path):
        return path.relative_to(root_path).as_posix()
    resolved_root = root_path.resolve()
    if path.is_relative_to(resolved_root):
        return path.relative_to(resolved_root).as_posix()
    return path.as_posix()


def _format_root_display(root_path: Path, cwd: Path | None = None) -> str:
    resolved_root = root_path.resolve()
    try:
        cur = (cwd if cwd is not None else Path.cwd()).resolve()
    except OSError:
        return resolved_root.as_posix()
    if resolved_root == cur:
        return "."
    if cur.is_relative_to(resolved_root):
        up_count = len(cur.relative_to(resolved_root).parts)
        return "/".join([".."] * up_count)
    if resolved_root.is_relative_to(cur):
        return resolved_root.relative_to(cur).as_posix()
    return resolved_root.as_posix()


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


def _can_encode(text: str, encoding: str) -> bool:
    if encoding == "ascii":
        return text.isascii()
    try:
        text.encode(encoding)
    except (UnicodeError, LookupError):
        return False
    return True


def _effective_ellipsis(ellipsis: str, norm_encoding: str | None) -> str:
    if norm_encoding is None or _can_encode(ellipsis, norm_encoding):
        return ellipsis
    return "..."


def _effective_borders(norm_encoding: str | None) -> _TableBorders:
    if norm_encoding is None or all(_can_encode(ch, norm_encoding) for ch in _UNICODE_BORDERS):
        return _UNICODE_BORDERS
    return _ASCII_BORDERS


def _display_width(text: str) -> int:
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _pad_cell(text: str, width: int) -> str:
    pad = width - _display_width(text)
    return f"{text}{' ' * pad}" if pad > 0 else text


def _char_escape_hex(ch: str) -> str:
    code = ord(ch)
    return f"\\U{code:08x}" if code > 0xFFFF else f"\\u{code:04x}"


def _escape_unencodable_char(ch: str, encoding: str | None) -> str:
    code = ord(ch)
    if code < 0x20 or code == 0x7F or unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zl", "Zp"):
        return _char_escape_hex(ch)
    if encoding is not None and not _can_encode(ch, encoding):
        return _char_escape_hex(ch)
    return ch


def _escape_plain_text(text: str, encoding: str | None) -> str:
    norm_encoding = _normalize_encoding(encoding)
    return "".join(_escape_unencodable_char(ch, norm_encoding) for ch in text)


def _take_tokens_within_budget(tokens: Sequence[str], budget: int) -> str:
    kept: list[str] = []
    used = 0
    for tok in tokens:
        if used + len(tok) > budget:
            break
        kept.append(tok)
        used += len(tok)
    return "".join(kept)


def _truncate_tag(
    tag: str,
    max_len: int = _MAX_TAG_LEN,
    *,
    ellipsis: str = "…",
    encoding: str | None = None,
) -> str:
    norm_encoding = _normalize_encoding(encoding)
    eff_ellipsis = _effective_ellipsis(ellipsis, norm_encoding)
    tokens = [_escape_unencodable_char(ch, norm_encoding) for ch in tag]
    if sum(len(tok) for tok in tokens) <= max_len:
        return "".join(tokens)
    if tag.endswith(")?"):
        suffix = f"{eff_ellipsis})?"
    elif tag.endswith(")"):
        suffix = f"{eff_ellipsis})"
    else:
        suffix = eff_ellipsis
    budget = max(0, max_len - len(suffix))
    return _take_tokens_within_budget(tokens, budget) + suffix


def _escape_human_char(
    ch: str,
    *,
    escape_quotes: bool,
    encoding: str | None = None,
) -> str:
    if ch == "\\":
        return "\\\\"
    if escape_quotes and ch == '"':
        return '\\"'
    mapped = _CONTROL_ESCAPES.get(ch)
    if mapped is not None:
        return mapped
    return _escape_unencodable_char(ch, encoding)


def _escape_and_truncate(
    raw: str,
    max_len: int = _MAX_STR_LEN,
    *,
    ellipsis: str = "…",
    quote: bool,
    encoding: str | None = None,
) -> str:
    """Escape control/unencodable chars and truncate without splitting escape sequences."""
    norm_encoding = _normalize_encoding(encoding)
    eff_ellipsis = _effective_ellipsis(ellipsis, norm_encoding)
    tokens = [_escape_human_char(ch, escape_quotes=quote, encoding=norm_encoding) for ch in raw]
    if sum(len(tok) for tok in tokens) <= max_len:
        body = "".join(tokens)
        return f'"{body}"' if quote else body

    budget = max(0, max_len - len(eff_ellipsis))
    body = _take_tokens_within_budget(tokens, budget) + eff_ellipsis
    return f'"{body}"' if quote else body


def _format_dict_key_human(
    key: object,
    root_path: Path,
    *,
    ellipsis: str,
    encoding: str | None = None,
) -> str:
    if isinstance(key, str) and len(key) <= 16 and _SIMPLE_DICT_KEY_RE.fullmatch(key):
        return key
    return _format_human_value(key, root_path, depth=1, ellipsis=ellipsis, encoding=encoding)


def _format_collection_human(
    rendered_items: Sequence[str],
    count: int,
    *,
    open_ch: str,
    close_ch: str,
    singular: str,
    plural: str,
    nested_limit: int,
    depth: int,
    ellipsis: str,
) -> str:
    if count == 0:
        return f"{open_ch}{close_ch}"
    unit = singular if count == 1 else plural
    if (depth > 0 and count > nested_limit) or count > _MAX_COLLECTION_INLINE_ITEMS:
        return f"{open_ch}{count} {unit}{close_ch}"
    if count <= 3:
        full = f"{open_ch}{', '.join(rendered_items)}{close_ch}"
        if len(full) <= _MAX_COLLECTION_LEN:
            return full
    for keep in (2, 1):
        if count > keep:
            short = f"{open_ch}{', '.join(rendered_items[:keep])}, {ellipsis}{close_ch}"
            if len(short) <= _MAX_COLLECTION_LEN:
                return short
    return f"{open_ch}{count} {unit}{close_ch}"


def _format_human_value(
    val: object,
    root_path: Path,
    *,
    depth: int = 0,
    ellipsis: str = "…",
    encoding: str | None = None,
) -> str:
    norm_encoding = _normalize_encoding(encoding)
    eff_ellipsis = _effective_ellipsis(ellipsis, norm_encoding)
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, (dt.datetime, dt.date)):
        return val.isoformat()
    if isinstance(val, Path):
        return _escape_and_truncate(
            _format_path_posix(val, root_path),
            ellipsis=eff_ellipsis,
            quote=False,
            encoding=norm_encoding,
        )
    if isinstance(val, str):
        return _escape_and_truncate(val, ellipsis=eff_ellipsis, quote=True, encoding=norm_encoding)
    if isinstance(val, (list, tuple)):
        items = cast(Sequence[object], val)
        preview = [
            _format_human_value(
                item,
                root_path,
                depth=depth + 1,
                ellipsis=eff_ellipsis,
                encoding=norm_encoding,
            )
            for item in items[:3]
        ]
        return _format_collection_human(
            preview,
            len(items),
            open_ch="[",
            close_ch="]",
            singular="item",
            plural="items",
            nested_limit=3,
            depth=depth,
            ellipsis=eff_ellipsis,
        )
    if isinstance(val, Mapping):
        mapping = cast(Mapping[object, object], val)
        pairs: list[str] = []
        for idx, (k, v) in enumerate(mapping.items()):
            if idx >= 3:
                break
            k_str = _format_dict_key_human(
                k, root_path, ellipsis=eff_ellipsis, encoding=norm_encoding
            )
            v_str = _format_human_value(
                v,
                root_path,
                depth=depth + 1,
                ellipsis=eff_ellipsis,
                encoding=norm_encoding,
            )
            pairs.append(f"{k_str}: {v_str}")
        return _format_collection_human(
            pairs,
            len(mapping),
            open_ch="{",
            close_ch="}",
            singular="entry",
            plural="entries",
            nested_limit=2,
            depth=depth,
            ellipsis=eff_ellipsis,
        )
    return _escape_plain_text(str(val), norm_encoding)


def _format_location(entry: TreeEntry, *, encoding: str | None = None) -> str:
    file_label = _escape_plain_text(entry.file, encoding)
    loc = f"{file_label}:{entry.line}" if entry.line is not None else file_label
    return f"{loc} *" if entry.overridden else loc


def format_tree_human(
    loaded: LoadedConfigIR,
    *,
    cwd: Path | None = None,
    ellipsis: str = "…",
    encoding: str | None = None,
    color: bool = False,
) -> str:
    """Render a clean, aligned, secret-safe human/agent-readable tree table."""
    norm_encoding = _normalize_encoding(encoding)
    effective_ellipsis = _effective_ellipsis(ellipsis, norm_encoding)
    styler = Styler(color=color, encoding=norm_encoding)
    resolved_root = loaded.root_path.resolve()

    root_label = _escape_plain_text(
        _format_root_display(resolved_root, cwd=cwd),
        norm_encoding,
    )
    file_count = len(loaded.config_files)
    file_word = "file" if file_count == 1 else "files"
    if loaded.active_env is not None:
        env_label = _escape_plain_text(loaded.active_env, norm_encoding)
        ov_count = len(loaded.active_overlays)
        ov_word = "overlay" if ov_count == 1 else "overlays"
        files_label = f"{file_count} base + {ov_count} {ov_word}"
    else:
        env_label = "base"
        files_label = f"{file_count} {file_word}"

    entries = list(iter_tree_entries(loaded.root))
    key_word = "key" if len(entries) == 1 else "keys"
    header_parts: list[str] = []
    if root_label != ".":
        header_parts.append(f"{styler.dim('root:')} {styler.bold(root_label)}")
    env_styled = (
        styler.bold_yellow(env_label) if loaded.active_env is not None else styler.bold(env_label)
    )
    header_parts.append(f"{styler.dim('env:')} {env_styled}")
    header_parts.append(styler.dim(files_label))
    header_parts.append(styler.dim(f"{len(entries)} {key_word}"))
    header = styler.dim(styler.dot_sep).join(header_parts)

    if not entries:
        return header

    rows: list[tuple[str, str, str, str]] = []
    for entry in entries:
        val_col = (
            _escape_plain_text(str(entry.value), norm_encoding)
            if entry.is_env
            else _format_human_value(
                entry.value,
                resolved_root,
                ellipsis=effective_ellipsis,
                encoding=norm_encoding,
            )
        )
        rows.append(
            (
                _escape_plain_text(entry.access, norm_encoding),
                _truncate_tag(entry.tag, ellipsis=effective_ellipsis, encoding=norm_encoding),
                val_col,
                _format_location(entry, encoding=norm_encoding),
            )
        )

    headers = ("key", "tag", "value", "source")
    widths = tuple(
        max(_display_width(headers[i]), *(_display_width(r[i]) for r in rows)) for i in range(4)
    )
    b = _effective_borders(norm_encoding)
    outer_v = styler.dim(b.outer_vert)
    inner_v = styler.dim(b.inner_vert)

    def _rule(left: str, mid: str, right: str, fill: str) -> str:
        return styler.dim(left + mid.join(fill * (w + 2) for w in widths) + right)

    def _header_row() -> str:
        cells = [styler.bold(_pad_cell(headers[i], widths[i])) for i in range(4)]
        return f"{outer_v} {f' {inner_v} '.join(cells)} {outer_v}"

    def _data_row(entry: TreeEntry, row: tuple[str, str, str, str]) -> str:
        c0 = _pad_cell(row[0], widths[0])
        c1 = styler.cyan(_pad_cell(row[1], widths[1]))
        val_padded = _pad_cell(row[2], widths[2])
        if entry.is_env:
            c2 = styler.magenta(val_padded)
        elif entry.value is None:
            c2 = styler.dim(val_padded)
        else:
            c2 = val_padded
        src_padded = _pad_cell(row[3], widths[3])
        c3 = styler.yellow(src_padded) if entry.overridden else styler.dim(src_padded)
        return f"{outer_v} {f' {inner_v} '.join((c0, c1, c2, c3))} {outer_v}"

    lines = [
        header,
        "",
        _rule(b.top_left, b.top_mid, b.top_right, b.horiz),
        _header_row(),
        _rule(b.head_left, b.head_mid, b.head_right, b.head_horiz),
        *(_data_row(entry, row) for entry, row in zip(entries, rows, strict=True)),
        _rule(b.bot_left, b.bot_mid, b.bot_right, b.horiz),
    ]
    if loaded.active_env is not None and any(e.overridden for e in entries):
        lines.append(f"{styler.yellow('*')} {styler.dim(f'overridden by {env_label} overlay')}")
    return "\n".join(lines)


def _serialize_json_key(key: object, root_path: Path) -> str:
    return _format_path_posix(key, root_path) if isinstance(key, Path) else export_key(key)


def _serialize_json_value(val: object, root_path: Path) -> object:
    if val is None or isinstance(val, (bool, int, float, str)):
        return val
    if isinstance(val, (dt.datetime, dt.date)):
        return val.isoformat()
    if isinstance(val, Path):
        return _format_path_posix(val, root_path)
    if isinstance(val, (tuple, list)):
        seq = cast(Sequence[object], val)
        return [_serialize_json_value(item, root_path) for item in seq]
    if isinstance(val, Mapping):
        mapping = cast(Mapping[object, object], val)
        return {
            _serialize_json_key(k, root_path): _serialize_json_value(v, root_path)
            for k, v in mapping.items()
        }
    return str(val)


def build_tree_payload(loaded: LoadedConfigIR) -> dict[str, object]:
    """Build the structured JSON-serializable payload for `yamtype tree --json`."""
    resolved_root = loaded.root_path.resolve()
    entries = list(iter_tree_entries(loaded.root))
    return {
        "ok": True,
        "root": str(loaded.root_path),
        "env": loaded.active_env,
        "base_files": [
            rel_posix_under_root(p, resolved_root, root_resolved=True) for p in loaded.config_files
        ],
        "overlay_files": [
            rel_posix_under_root(p, resolved_root, root_resolved=True)
            for p in loaded.active_overlays
        ],
        "entries": [
            {
                "key": entry.key,
                "access": entry.access,
                "tag": entry.tag,
                "value": (
                    entry.value
                    if entry.is_env
                    else _serialize_json_value(entry.value, resolved_root)
                ),
                "is_env": entry.is_env,
                "env_var": entry.env_var,
                "env_default": entry.env_default,
                "overridden": entry.overridden,
                "file": entry.file,
                "line": entry.line,
                "base_file": entry.base_file,
                "base_line": entry.base_line,
                "doc": entry.doc,
            }
            for entry in entries
        ],
        "diagnostics": [],
    }


def build_tree_error_payload(
    diagnostics: Sequence[Diagnostic],
    *,
    env_name: str | None = None,
    root: str | None = None,
) -> dict[str, object]:
    """Build the stable error JSON payload for `yamtype tree --json` on exit 1 or 2."""
    return {
        "ok": False,
        "root": root,
        "env": env_name,
        "base_files": [],
        "overlay_files": [],
        "entries": [],
        "diagnostics": [d.to_dict() for d in diagnostics],
    }


def format_tree_json(loaded: LoadedConfigIR) -> str:
    """Serialize the resolved configuration tree as indented JSON."""
    return json.dumps(build_tree_payload(loaded), indent=2, allow_nan=False)
