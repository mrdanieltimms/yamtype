from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast

from ruamel.yaml import YAML
from ruamel.yaml.composer import Composer
from ruamel.yaml.error import MarkedYAMLError, YAMLError
from ruamel.yaml.events import AliasEvent
from ruamel.yaml.nodes import Node, ScalarNode
from ruamel.yaml.scanner import Scanner, ScannerError
from ruamel.yaml.tokens import TagToken

from ._env import safe_read_file_bytes
from ._grammar import Diagnostic

MAX_YAML_DEPTH: int = 64


class _MaxDepthExceeded(Exception):
    """Internal error raised when YAML nesting depth exceeds MAX_YAML_DEPTH."""


class AliasSentinelNode(ScalarNode):
    """Placeholder node returned when an unsupported YAML alias is encountered."""

    _yamtype_alias: bool = True


_TAG_END_CHARS = "\0 \t\r\n\x85\u2028\u2029"
_FLOW_TAG_END_CHARS = _TAG_END_CHARS + ",]}"
_SHORTHAND_TAG_PUNCT = frozenset("-;/?:@&=+$_.~*'()%")
_VERBATIM_URI_PUNCT = frozenset("-;/?:@&=+$,_.!~*'()[]%")
# Matches ruamel.yaml.reader.Reader.forward line counting (YAML 1.2: CR/LF only).
_YAML_LINE_SPLIT_RE = re.compile(r"\r\n|[\r\n]")
_TAG_BEFORE_CHARS = frozenset(" \t:,[{-")


class _RawTagScanner(Scanner):
    """Scanner subclass that preserves raw % escapes and YAML 1.2 flow tag boundaries.

    ruamel.yaml otherwise URI-decodes %XX in Scanner and then decodes a second time
    in Tag.uri_decoded_suffix (which breaks %25 and prematurely decodes %20/%29/%3B),
    and consumes flow indicators (, [ ]) inside shorthand tag suffixes.
    """

    def _scan_raw_uri(
        self,
        name: Any,
        start_mark: Any,
        *,
        allow_flow_chars: bool,
    ) -> str:
        self_any: Any = self
        reader: Any = self_any.reader
        version = cast(tuple[int, int], self_any.scanner_processing_version)
        punct = _VERBATIM_URI_PUNCT if allow_flow_chars else _SHORTHAND_TAG_PUNCT
        length = 0
        ch = cast(str, reader.peek(length))
        while ch and (
            "0" <= ch <= "9"
            or "A" <= ch <= "Z"
            or "a" <= ch <= "z"
            or ch in punct
            or (version > (1, 1) and ch == "#")
        ):
            length += 1
            ch = cast(str, reader.peek(length))
        if length == 0:
            raise ScannerError(
                f"while parsing an {name!s}",
                start_mark,
                f"expected URI, but found {ch!r}",
                reader.get_mark(),
            )
        raw = cast(str, reader.prefix(length))
        reader.forward(length)
        return raw.replace("%", "%25")

    def scan_tag_uri(self, name: Any, start_mark: Any) -> Any:
        return self._scan_raw_uri(name, start_mark, allow_flow_chars=True)

    def scan_tag(self) -> Any:
        self_any: Any = self
        reader: Any = self_any.reader
        srp = reader.peek
        start_mark = reader.get_mark()
        ch = cast(str, srp(1))
        in_flow = bool(self_any.flow_level > 0)

        if ch == "<":
            handle: str | None = None
            reader.forward(2)
            suffix = self._scan_raw_uri("tag", start_mark, allow_flow_chars=True)
            if cast(str, srp()) != ">":
                raise ScannerError(
                    "while parsing a tag",
                    start_mark,
                    f"expected '>' but found {srp()!r}",
                    reader.get_mark(),
                )
            reader.forward()
        elif not ch or ch in _TAG_END_CHARS or (in_flow and ch in ",]}"):
            handle = None
            suffix = "!"
            reader.forward()
        elif ch == "!":
            handle = "!!"
            reader.forward(2)
            suffix = self._scan_raw_uri("tag", start_mark, allow_flow_chars=False)
        else:
            length = 1
            use_handle = False
            stop_chars = _FLOW_TAG_END_CHARS if in_flow else _TAG_END_CHARS
            while ch and ch not in stop_chars:
                if ch == "!":
                    use_handle = True
                    break
                length += 1
                ch = cast(str, srp(length))
            if use_handle:
                handle = cast(str, self_any.scan_tag_handle("tag", start_mark))
            else:
                handle = "!"
                reader.forward()
            suffix = self._scan_raw_uri("tag", start_mark, allow_flow_chars=False)

        ch = cast(str, srp())
        allowed_after = _FLOW_TAG_END_CHARS if in_flow else _TAG_END_CHARS
        if ch and ch not in allowed_after:
            raise ScannerError(
                "while scanning a tag",
                start_mark,
                f"expected ' ', but found {ch!r}",
                reader.get_mark(),
            )
        end_mark = reader.get_mark()
        return TagToken((handle, suffix), start_mark, end_mark)


def _extract_raw_ctag(ctag: Any) -> str:
    handle: str | None = getattr(ctag, "handle", None)
    decoded: str | None = getattr(ctag, "uri_decoded_suffix", None)
    suffix = decoded if decoded is not None else ""
    if handle is None:
        if suffix == "!":
            return "!"
        return f"!<{suffix}>"
    if handle == "!":
        handles = getattr(ctag, "handles", None)
        if isinstance(handles, Mapping):
            mapped = cast(Mapping[str, str], handles).get("!")
            if mapped is not None and mapped != "!":
                return f"!<{mapped}{suffix}>"
    return f"{handle}{suffix}"


def _make_strict_composer(
    file_str: str,
    explicit_tags: dict[int, str],
    alias_diagnostics: list[Diagnostic],
) -> type[Composer]:
    class _StrictComposer(Composer):
        def compose_node(self, parent: Any, index: Any) -> Any:
            self_any: Any = self
            parser: Any = self_any.parser
            if parser.check_event(AliasEvent):
                event: Any = parser.get_event()
                mark = getattr(event, "start_mark", None)
                anchor = str(getattr(event, "anchor", ""))
                line_val = getattr(mark, "line", None)
                col_val = getattr(mark, "column", None)
                alias_diagnostics.append(
                    Diagnostic(
                        code="E011",
                        message=f"YAML alias '*{anchor}' is not supported",
                        file=file_str,
                        line=int(line_val) + 1 if isinstance(line_val, int) else None,
                        col=int(col_val) + 1 if isinstance(col_val, int) else None,
                        value=f"*{anchor}",
                    )
                )
                return AliasSentinelNode(
                    "tag:yaml.org,2002:null",
                    "",
                    mark,
                    getattr(event, "end_mark", None),
                )
            return cast(Any, super()).compose_node(parent, index)

        def _record_anchor_error(self, anchor: Any, event: Any) -> None:
            if anchor is None:
                return
            mark = getattr(event, "start_mark", None)
            line_val = getattr(mark, "line", None)
            col_val = getattr(mark, "column", None)
            alias_diagnostics.append(
                Diagnostic(
                    code="E011",
                    message=f"YAML anchor '&{anchor}' is not supported",
                    file=file_str,
                    line=int(line_val) + 1 if isinstance(line_val, int) else None,
                    col=int(col_val) + 1 if isinstance(col_val, int) else None,
                    value=f"&{anchor}",
                )
            )

        def compose_scalar_node(self, anchor: Any) -> Any:
            self_any: Any = self
            event: Any = self_any.parser.peek_event()
            self._record_anchor_error(anchor, event)
            ctag: object = getattr(event, "ctag", None)
            node = cast(Any, super()).compose_scalar_node(anchor)
            if ctag is not None:
                explicit_tags[id(node)] = _extract_raw_ctag(ctag)
            return node

        def _compose_container_node(self, anchor: Any, super_method: Callable[[Any], Any]) -> Any:
            self_any: Any = self
            depth = cast(int, getattr(self_any, "_yamtype_depth", 0)) + 1
            if depth > MAX_YAML_DEPTH:
                raise _MaxDepthExceeded(f"YAML nesting depth exceeds maximum of {MAX_YAML_DEPTH}")
            self_any._yamtype_depth = depth
            try:
                event: Any = self_any.parser.peek_event()
                self._record_anchor_error(anchor, event)
                ctag: object = getattr(event, "ctag", None)
                node = super_method(anchor)
                if ctag is not None:
                    explicit_tags[id(node)] = _extract_raw_ctag(ctag)
                return node
            finally:
                self_any._yamtype_depth = depth - 1

        def compose_sequence_node(self, anchor: Any) -> Any:
            return self._compose_container_node(anchor, cast(Any, super()).compose_sequence_node)

        def compose_mapping_node(self, anchor: Any) -> Any:
            return self._compose_container_node(anchor, cast(Any, super()).compose_mapping_node)

    return _StrictComposer


def _has_preceding_unquoted_tag(prefix: str) -> bool:
    """Return True iff prefix ends with an unquoted YAML !tag followed by horizontal whitespace."""
    trimmed = prefix.rstrip(" \t")
    if len(trimmed) == len(prefix) or not trimmed:
        return False

    in_single = False
    in_double = False
    token_start: int | None = None
    last_token: tuple[int, int] | None = None
    i = 0
    n = len(trimmed)
    while i < n:
        ch = trimmed[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and trimmed[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
        elif in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
        else:
            in_tag = token_start is not None and trimmed[token_start] == "!"
            at_boundary = i == 0 or trimmed[i - 1] in _QUOTE_BOUNDARY_CHARS
            if not in_tag and ch == "'" and at_boundary:
                in_single = True
                token_start = None
                last_token = None
            elif not in_tag and ch == '"' and at_boundary:
                in_double = True
                token_start = None
                last_token = None
            elif ch == "#" and (i == 0 or trimmed[i - 1] in (" ", "\t")):
                return False
            elif ch in " \t,[]{}" or (not in_tag and ch == ":"):
                if token_start is not None:
                    last_token = (token_start, i)
                    token_start = None
                else:
                    last_token = None
            elif token_start is None:
                token_start = i
                last_token = None
        i += 1

    if in_single or in_double:
        return False
    if token_start is not None:
        last_token = (token_start, n)
    if last_token is None or last_token[1] != n:
        return False

    tok_start, tok_end = last_token
    if tok_start > 0 and trimmed[tok_start - 1] not in _TAG_BEFORE_CHARS:
        return False
    token = trimmed[tok_start:tok_end]
    if len(token) < 2 or token[0] != "!" or not token[1].isalpha():
        return False
    if token.endswith("?") or "!" in token[1:]:
        return False
    return all(ch not in ' \t,[]{}!"' for ch in token[1:])


def _strip_entry_prefix(code_part: str) -> str | None:
    """Strip leading block sequence '-' and/or mapping 'key:' prefix, returning the value text."""
    s = code_part.strip()
    had_seq = False
    while s.startswith("-") and (len(s) == 1 or s[1] in (" ", "\t")):
        had_seq = True
        s = s[1:].lstrip(" \t")
    if not s:
        return None
    if s.startswith("!"):
        return s if had_seq else None

    n = len(s)
    if s[0] == "'":
        i = 1
        while i < n:
            if s[i] == "'":
                if i + 1 < n and s[i + 1] == "'":
                    i += 2
                    continue
                i += 1
                break
            i += 1
        else:
            return None
        while i < n and s[i] in (" ", "\t"):
            i += 1
        if i < n and s[i] == ":":
            return s[i + 1 :].lstrip(" \t")
        return None

    if s[0] == '"':
        i = 1
        while i < n:
            if s[i] == "\\" and i + 1 < n:
                i += 2
                continue
            if s[i] == '"':
                i += 1
                break
            i += 1
        else:
            return None
        while i < n and s[i] in (" ", "\t"):
            i += 1
        if i < n and s[i] == ":":
            return s[i + 1 :].lstrip(" \t")
        return None

    for i in range(n):
        if s[i] == ":" and i + 1 < n and s[i + 1] in (" ", "\t"):
            return s[i + 1 :].lstrip(" \t")
    return None


def _has_spaced_tag_parens(code_part: str) -> bool:
    """Return True iff code_part is a YAML entry whose value is a !tag(...) containing spaces."""
    val = _strip_entry_prefix(code_part)
    if not val or len(val) < 4 or val[0] != "!":
        return False
    i = 1
    n = len(val)
    while i < n and val[i].isascii() and val[i].isalpha():
        i += 1
    if i == 1 or i >= n or val[i] != "(":
        return False
    depth = 0
    has_space = False
    while i < n:
        ch = val[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return has_space and val[i + 1 :] in ("", "?")
        elif ch in (" ", "\t") and depth > 0:
            has_space = True
        elif ch == '"':
            return False
        i += 1
    return False


def _tag_syntax_hint(
    text: str,
    exc: MarkedYAMLError,
    problem: str,
    line_idx: int | None,
    col_idx: int | None,
) -> str | None:
    """Return a static hint when a YAML syntax error matches a common yamtype !tag typo."""
    context_raw: object = getattr(exc, "context", None)
    context = str(context_raw) if context_raw is not None else ""

    if context == "while scanning a tag":
        if "found ','" in problem:
            return (
                "yamtype tags use ';' instead of ',' and no spaces inside parameters, "
                "e.g. '!float(0.0;1.0)'"
            )
        if "found '['" in problem or "found '{'" in problem:
            return (
                "put a space between a !tag and flow collections, "
                "and avoid '[', ']', '{', '}' inside tags"
            )
        if "found ']'" in problem or "found '}'" in problem:
            return "YAML 1.2 tags cannot contain '[', ']', '{', or '}'"
    if context == "while scanning an tag" and "expected '!'" in problem:
        return "'!' is not allowed inside a tag; in !env default=, encode '!' as '%21'"

    if line_idx is not None:
        lines = _YAML_LINE_SPLIT_RE.split(text)
        if col_idx is not None and 0 <= line_idx < len(lines):
            src_line = lines[line_idx]
            if (
                0 <= col_idx < len(src_line)
                and src_line[col_idx] == "?"
                and _has_preceding_unquoted_tag(src_line[:col_idx])
            ):
                return "write '?' directly after the tag with no space, e.g. '!str? null'"
        if problem in (
            "mapping values are not allowed here",
            "expected <block end>, but found '<block mapping start>'",
        ) and 0 < line_idx < len(lines):
            curr_line = lines[line_idx]
            curr_indent = len(curr_line) - len(curr_line.lstrip(" "))
            prev_idx = line_idx - 1
            while prev_idx >= 0:
                prev_line = lines[prev_idx]
                comment_idx = _find_inline_comment_idx(prev_line)
                code_part = prev_line[:comment_idx] if comment_idx is not None else prev_line
                if code_part.strip():
                    prev_indent = len(prev_line) - len(prev_line.lstrip(" "))
                    if curr_indent > prev_indent and _has_spaced_tag_parens(code_part):
                        return (
                            "yamtype tags cannot contain spaces inside parameters, "
                            "e.g. '!dict(str;int)'"
                        )
                    break
                prev_idx -= 1

    return None


def compose_yaml(
    text: str,
    file_path: Path,
) -> tuple[Node | None, dict[int, str], list[Diagnostic]]:
    """Compose a YAML document into a ruamel Node graph in strictly read-only mode."""
    file_str = str(file_path)
    explicit_tags: dict[int, str] = {}
    diagnostics: list[Diagnostic] = []

    yaml = YAML(typ="base", pure=True)
    yaml.Scanner = _RawTagScanner
    yaml.Composer = _make_strict_composer(file_str, explicit_tags, diagnostics)

    try:
        node = cast(Node | None, cast(Any, yaml).compose(text))
    except (_MaxDepthExceeded, RecursionError):
        diagnostics.append(
            Diagnostic(
                code="E006",
                message=f"YAML nesting depth exceeds maximum of {MAX_YAML_DEPTH}",
                file=file_str,
            )
        )
        return None, explicit_tags, diagnostics
    except MarkedYAMLError as exc:
        mark: object = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
        line_val = getattr(mark, "line", None)
        col_val = getattr(mark, "column", None)
        line_idx = int(line_val) if isinstance(line_val, int) else None
        col_idx = int(col_val) if isinstance(col_val, int) else None
        line = line_idx + 1 if line_idx is not None else None
        col = col_idx + 1 if col_idx is not None else None
        problem_raw: object = getattr(exc, "problem", None)
        problem = str(problem_raw) if problem_raw else str(exc)
        hint = _tag_syntax_hint(text, exc, problem, line_idx, col_idx)
        message = (
            f"Malformed YAML syntax: {problem} (hint: {hint})"
            if hint is not None
            else f"Malformed YAML syntax: {problem}"
        )
        diagnostics.append(
            Diagnostic(
                code="E006",
                message=message,
                file=file_str,
                line=line,
                col=col,
            )
        )
        return None, explicit_tags, diagnostics
    except YAMLError as exc:
        diagnostics.append(
            Diagnostic(
                code="E006",
                message=f"Malformed YAML syntax: {exc}",
                file=file_str,
            )
        )
        return None, explicit_tags, diagnostics

    return node, explicit_tags, diagnostics


def read_yaml_text(file_path: Path, config_root: Path) -> tuple[str | None, Diagnostic | None]:
    """Read and UTF-8 decode a contained regular YAML file under config_root."""
    raw_bytes, read_err = safe_read_file_bytes(
        file_path,
        config_root,
        label=f"YAML file '{file_path.name}'",
    )
    if read_err is not None or raw_bytes is None:
        return None, Diagnostic(
            code="E006",
            message=read_err or "Failed to read YAML file",
            file=str(file_path),
        )
    try:
        return raw_bytes.decode("utf-8-sig"), None
    except UnicodeDecodeError as exc:
        return None, Diagnostic(
            code="E006",
            message=f"Failed to read YAML file as UTF-8: {exc}",
            file=str(file_path),
        )


_QUOTE_BOUNDARY_CHARS = frozenset(" \t:,[{-?")


def _find_inline_comment_idx(line: str) -> int | None:
    """Return the index of a YAML 1.2 inline '#' comment on a single line, or None."""
    in_single = False
    in_double = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and line[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
        elif in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
        else:
            at_boundary = i == 0 or line[i - 1] in _QUOTE_BOUNDARY_CHARS
            if ch == "'" and at_boundary:
                in_single = True
            elif ch == '"' and at_boundary:
                in_double = True
            elif ch == "#" and (i == 0 or line[i - 1] in (" ", "\t")):
                return i
        i += 1
    return None


def _extract_inline_comment(line: str) -> str | None:
    """Extract a YAML 1.2 inline # comment from a single source line or line suffix."""
    idx = _find_inline_comment_idx(line)
    if idx is None:
        return None
    comment = line[idx + 1 :].strip()
    return comment if comment else None


def scrape_comment(
    lines: list[str],
    line_idx: int,
    *,
    key_col: int = 0,
    key_end_col: int | None = None,
    val_end_line: int | None = None,
    val_end_col: int | None = None,
) -> str | None:
    """Scrape contiguous # comments directly above 0-based line_idx plus any inline # comment."""
    if line_idx < 0 or line_idx >= len(lines):
        return None
    line = lines[line_idx]

    above: list[str] = []
    if key_col <= 0 or not line[:key_col].strip():
        i = line_idx - 1
        while i >= 0:
            stripped = lines[i].strip()
            if stripped.startswith("#"):
                text = stripped[1:].strip()
                above.append(text)
                i -= 1
            else:
                break
        above.reverse()

    parts = [p for p in above if p]
    inline: str | None = None
    if val_end_line == line_idx and val_end_col is not None:
        tail = line[val_end_col:]
        if tail[:1] in (" ", "\t"):
            stripped_tail = tail.lstrip(" \t")
            if stripped_tail.startswith("#"):
                comment = stripped_tail[1:].strip()
                if comment:
                    inline = comment
    else:
        segment = line[key_end_col:] if key_end_col is not None else line
        inline = _extract_inline_comment(segment)

    if inline:
        parts.append(inline)
    return "\n".join(parts) if parts else None
