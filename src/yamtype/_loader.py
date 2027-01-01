from __future__ import annotations

import keyword
import os
import stat
import unicodedata
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, NamedTuple, cast

from ruamel.yaml import YAML
from ruamel.yaml.composer import Composer
from ruamel.yaml.error import MarkedYAMLError, YAMLError
from ruamel.yaml.events import AliasEvent
from ruamel.yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode
from ruamel.yaml.scanner import Scanner, ScannerError
from ruamel.yaml.tokens import TagToken

from ._env import (
    EMPTY_ENV_MAP,
    load_dotenv_map,
    load_dotenv_setting,
    parse_dotenv_env_flag,
    safe_read_file_bytes,
)
from ._grammar import (
    Diagnostic,
    EnvSpec,
    TagParseError,
    TagSpec,
    YamtypeError,
    parse_tag,
)
from ._validator import (
    NodeContext,
    mapping_pairs,
    node_pos,
    node_style,
    resolve_env_value,
    scalar_value,
    sequence_items,
    validate_env_default,
    validate_env_var_name,
    validate_yaml_node,
)


class EnvBindingIR(NamedTuple):
    """Unresolved !env leaf binding stored in the pure IR tree."""

    var_name: str
    spec: EnvSpec
    ctx: NodeContext


class LeafIR(NamedTuple):
    """Typed leaf entry in the config IR tree."""

    name: str
    path: tuple[str, ...]
    spec: TagSpec
    raw_tag: str
    value: object
    doc: str | None
    ctx: NodeContext


class SectionIR(NamedTuple):
    """Untagged mapping section in the config IR tree."""

    name: str
    path: tuple[str, ...]
    entries: tuple[SectionIR | LeafIR, ...]
    doc: str | None
    invalid_keys: tuple[str, ...] = ()


class LoadedConfigIR(NamedTuple):
    """Result of loading config.yaml (plus optional active overlay)."""

    root_path: Path
    config_file: Path
    dotenv_setting: bool | str
    root: SectionIR
    active_overlay: Path | None


class CheckResult(NamedTuple):
    """Result of validating config.yaml and all sibling overlays."""

    root_path: Path
    config_file: Path
    overlay_files: tuple[Path, ...]
    diagnostics: tuple[Diagnostic, ...]
    dotenv_setting: bool | str = False
    active_root: SectionIR | None = None


MAX_YAML_DEPTH: int = 64


class _MaxDepthExceeded(Exception):
    """Internal error raised when YAML nesting depth exceeds MAX_YAML_DEPTH."""


class _UseEnvironType:
    """Sentinel type indicating a parameter should fall back to os.environ."""


USE_ENVIRON = _UseEnvironType()


class _AliasSentinelNode(ScalarNode):
    """Placeholder node returned when an unsupported YAML alias is encountered."""

    _yamtype_alias: bool = True


_TAG_END_CHARS = "\0 \t\r\n\x85\u2028\u2029"
_FLOW_TAG_END_CHARS = _TAG_END_CHARS + ",]}"
_SHORTHAND_TAG_PUNCT = frozenset("-;/?:@&=+$_.~*'()%")
_VERBATIM_URI_PUNCT = frozenset("-;/?:@&=+$,_.!~*'()[]%")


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
                return _AliasSentinelNode(
                    "tag:yaml.org,2002:null",
                    "",
                    mark,
                    getattr(event, "end_mark", None),
                )
            return cast(Any, super()).compose_node(parent, index)

        def compose_scalar_node(self, anchor: Any) -> Any:
            self_any: Any = self
            event: Any = self_any.parser.peek_event()
            ctag: object = getattr(event, "ctag", None)
            node = cast(Any, super()).compose_scalar_node(anchor)
            if ctag is not None:
                explicit_tags[id(node)] = _extract_raw_ctag(ctag)
            return node

        def compose_sequence_node(self, anchor: Any) -> Any:
            self_any: Any = self
            depth = cast(int, getattr(self_any, "_yamtype_depth", 0)) + 1
            if depth > MAX_YAML_DEPTH:
                raise _MaxDepthExceeded(f"YAML nesting depth exceeds maximum of {MAX_YAML_DEPTH}")
            self_any._yamtype_depth = depth
            try:
                event: Any = self_any.parser.peek_event()
                ctag: object = getattr(event, "ctag", None)
                node = cast(Any, super()).compose_sequence_node(anchor)
                if ctag is not None:
                    explicit_tags[id(node)] = _extract_raw_ctag(ctag)
                return node
            finally:
                self_any._yamtype_depth = depth - 1

        def compose_mapping_node(self, anchor: Any) -> Any:
            self_any: Any = self
            depth = cast(int, getattr(self_any, "_yamtype_depth", 0)) + 1
            if depth > MAX_YAML_DEPTH:
                raise _MaxDepthExceeded(f"YAML nesting depth exceeds maximum of {MAX_YAML_DEPTH}")
            self_any._yamtype_depth = depth
            try:
                event: Any = self_any.parser.peek_event()
                ctag: object = getattr(event, "ctag", None)
                node = cast(Any, super()).compose_mapping_node(anchor)
                if ctag is not None:
                    explicit_tags[id(node)] = _extract_raw_ctag(ctag)
                return node
            finally:
                self_any._yamtype_depth = depth - 1

    return _StrictComposer


def _compose_yaml(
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
        line = int(line_val) + 1 if isinstance(line_val, int) else None
        col = int(col_val) + 1 if isinstance(col_val, int) else None
        problem_raw: object = getattr(exc, "problem", None)
        problem = str(problem_raw) if problem_raw else str(exc)
        diagnostics.append(
            Diagnostic(
                code="E006",
                message=f"Malformed YAML syntax: {problem}",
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


_QUOTE_BOUNDARY_CHARS = frozenset(" \t:,[{-?")


def _extract_inline_comment(line: str) -> str | None:
    """Extract a YAML 1.2 inline # comment from a single source line or line suffix."""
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
                comment = line[i + 1 :].strip()
                return comment if comment else None
        i += 1
    return None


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


def _validate_root_config_file(config_file: Path, resolved_root: Path) -> None:
    """Verify config.yaml resolves inside config_root and is a regular file."""
    try:
        resolved_cfg = config_file.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        err = YamtypeError(
            Diagnostic(
                code="E006",
                message="Failed to resolve 'config.yaml': broken symlink or symlink loop",
                file=str(config_file),
            )
        )
        err.__context__ = None
        raise err from None
    if not resolved_cfg.is_relative_to(resolved_root):
        err = YamtypeError(
            Diagnostic(
                code="E006",
                message="Refusing to read 'config.yaml': path resolves outside config root",
                file=str(config_file),
            )
        )
        err.__context__ = None
        raise err from None
    try:
        st = os.stat(resolved_cfg)
    except OSError:
        err = YamtypeError(
            Diagnostic(
                code="E006",
                message="Failed to stat 'config.yaml'",
                file=str(config_file),
            )
        )
        err.__context__ = None
        raise err from None
    if not stat.S_ISREG(st.st_mode):
        err = YamtypeError(
            Diagnostic(
                code="E006",
                message="Refusing to read 'config.yaml': not a regular file",
                file=str(config_file),
            )
        )
        err.__context__ = None
        raise err from None


def find_config_root(root_env: str | _UseEnvironType | None = USE_ENVIRON) -> Path:
    """Resolve the single config.yaml root directory.

    If YAMTYPE_ROOT is set (including empty string), require config.yaml there (fail closed).
    Otherwise walk upward from cwd without scanning subdirectories or filesystem root '/'.
    """
    env_val = os.environ.get("YAMTYPE_ROOT") if isinstance(root_env, _UseEnvironType) else root_env
    if env_val is not None:
        if env_val == "":
            raise FileNotFoundError("Invalid YAMTYPE_ROOT='': empty path is not allowed")
        if "\x00" in env_val:
            raise FileNotFoundError(f"Invalid YAMTYPE_ROOT={env_val!r}: contains null byte")
        try:
            root = Path(env_val).resolve()
        except (OSError, RuntimeError, ValueError):
            raise FileNotFoundError(
                f"Invalid YAMTYPE_ROOT={env_val!r}: cannot resolve path"
            ) from None
        cfg = root / "config.yaml"
        if not os.path.lexists(cfg) or (not cfg.is_symlink() and cfg.is_dir()):
            raise FileNotFoundError(f"config.yaml not found in YAMTYPE_ROOT={root}")
        _validate_root_config_file(cfg, root)
        return root

    cur = Path.cwd().resolve()
    while cur != cur.parent:
        cfg = cur / "config.yaml"
        if os.path.lexists(cfg) and not (not cfg.is_symlink() and cfg.is_dir()):
            _validate_root_config_file(cfg, cur)
            return cur
        cur = cur.parent

    raise FileNotFoundError(
        f"Could not find config.yaml in {Path.cwd().resolve()} or any ancestor directory"
    )


def _validate_section_key(
    key_node: Node,
    *,
    is_top_level: bool,
    parent_path: tuple[str, ...],
    file_str: str,
    seen: set[str],
    diagnostics: list[Diagnostic],
) -> str | None:
    line, col = node_pos(key_node)
    if isinstance(key_node, _AliasSentinelNode):
        return None
    if not isinstance(key_node, ScalarNode):
        diagnostics.append(
            Diagnostic(
                code="E004",
                message="Mapping key must be a string identifier",
                file=file_str,
                line=line,
                col=col,
            )
        )
        return None

    key = scalar_value(key_node)
    style = node_style(key_node)
    if style is None and key == "<<":
        diagnostics.append(
            Diagnostic(
                code="E011",
                message="YAML merge key '<<' is not supported",
                file=file_str,
                line=line,
                col=col,
                key=".".join((*parent_path, key)) if parent_path else key,
                value="<<",
            )
        )
        return None

    dotted = ".".join((*parent_path, key)) if parent_path else key

    if key in seen:
        diagnostics.append(
            Diagnostic(
                code="E009",
                message=f"Duplicate key {key!r} in YAML mapping",
                file=file_str,
                line=line,
                col=col,
                key=dotted,
                value=key,
            )
        )
        return None
    seen.add(key)

    if unicodedata.normalize("NFKC", key) != key:
        diagnostics.append(
            Diagnostic(
                code="E004",
                message=f"Invalid key {key!r}: identifier must be NFKC-normalized",
                file=file_str,
                line=line,
                col=col,
                key=dotted,
                value=key,
            )
        )
        return None

    if not key.isidentifier() or keyword.iskeyword(key):
        diagnostics.append(
            Diagnostic(
                code="E004",
                message=f"Invalid key {key!r}: must be a valid non-keyword Python identifier",
                file=file_str,
                line=line,
                col=col,
                key=dotted,
                value=key,
            )
        )
        return None

    if key.startswith("_"):
        diagnostics.append(
            Diagnostic(
                code="E004",
                message=f"Invalid key {key!r}: keys starting with '_' are reserved",
                file=file_str,
                line=line,
                col=col,
                key=dotted,
                value=key,
            )
        )
        return None

    if key == "keys":
        diagnostics.append(
            Diagnostic(
                code="E004",
                message="Invalid key 'keys': reserved to preserve dict(section) iteration",
                file=file_str,
                line=line,
                col=col,
                key=dotted,
                value=key,
            )
        )
        return None

    if is_top_level and key == "check":
        diagnostics.append(
            Diagnostic(
                code="E004",
                message="Invalid top-level key 'check': reserved for yamtype.check()",
                file=file_str,
                line=line,
                col=col,
                key=dotted,
                value=key,
            )
        )
        return None

    return key


def _parse_base_section(
    mapping_node: MappingNode,
    *,
    name: str,
    path: tuple[str, ...],
    lines: list[str],
    config_root: Path,
    file_str: str,
    explicit_tags: Mapping[int, str],
    diagnostics: list[Diagnostic],
    mapping_factory: Callable[[dict[object, object]], object],
    depth: int = 0,
) -> SectionIR:
    if depth > MAX_YAML_DEPTH:
        line, col = node_pos(mapping_node)
        diagnostics.append(
            Diagnostic(
                code="E006",
                message=f"YAML nesting depth exceeds maximum of {MAX_YAML_DEPTH}",
                file=file_str,
                line=line,
                col=col,
            )
        )
        return SectionIR(name=name, path=path, entries=(), doc=None)
    seen: set[str] = set()
    entries: list[SectionIR | LeafIR] = []
    invalid_keys: list[str] = []
    is_top_level = len(path) == 0

    pairs = mapping_pairs(mapping_node)
    for key_node, val_node in pairs:
        if id(key_node) in explicit_tags:
            k_line, k_col = node_pos(key_node)
            diagnostics.append(
                Diagnostic(
                    code="E003",
                    message=f"Unexpected tag {explicit_tags[id(key_node)]!r} on mapping key",
                    file=file_str,
                    line=k_line,
                    col=k_col,
                    tag=explicit_tags[id(key_node)],
                )
            )
            continue

        key = _validate_section_key(
            key_node,
            is_top_level=is_top_level,
            parent_path=path,
            file_str=file_str,
            seen=seen,
            diagnostics=diagnostics,
        )
        if key is None:
            continue

        child_path = (*path, key)
        dotted = ".".join(child_path)
        key_mark: object = getattr(key_node, "start_mark", None)
        key_end_mark: object = getattr(key_node, "end_mark", None)
        val_end_mark: object = getattr(val_node, "end_mark", None)
        key_line_idx = getattr(key_mark, "line", None)
        key_col_idx = getattr(key_mark, "column", 0)
        key_end_col_idx = getattr(key_end_mark, "column", None)
        val_end_line_idx = getattr(val_end_mark, "line", None)
        val_end_col_idx = getattr(val_end_mark, "column", None)
        doc = (
            scrape_comment(
                lines,
                key_line_idx,
                key_col=key_col_idx if isinstance(key_col_idx, int) else 0,
                key_end_col=key_end_col_idx if isinstance(key_end_col_idx, int) else None,
                val_end_line=val_end_line_idx if isinstance(val_end_line_idx, int) else None,
                val_end_col=val_end_col_idx if isinstance(val_end_col_idx, int) else None,
            )
            if isinstance(key_line_idx, int)
            else None
        )

        if isinstance(val_node, _AliasSentinelNode):
            invalid_keys.append(key)
            continue

        raw_tag = explicit_tags.get(id(val_node))
        v_line, v_col = node_pos(val_node)

        if raw_tag is None:
            if isinstance(val_node, MappingNode):
                sub = _parse_base_section(
                    val_node,
                    name=key,
                    path=child_path,
                    lines=lines,
                    config_root=config_root,
                    file_str=file_str,
                    explicit_tags=explicit_tags,
                    diagnostics=diagnostics,
                    mapping_factory=mapping_factory,
                    depth=depth + 1,
                )
                entries.append(sub._replace(doc=doc))
            else:
                raw_val = scalar_value(val_node) if isinstance(val_node, ScalarNode) else None
                diagnostics.append(
                    Diagnostic(
                        code="E001",
                        message=f"Untagged leaf value at {dotted!r}: every leaf must have a !tag",
                        file=file_str,
                        line=v_line,
                        col=v_col,
                        key=dotted,
                        value=raw_val,
                    )
                )
                invalid_keys.append(key)
            continue

        ctx = NodeContext(
            file=file_str,
            line=v_line,
            col=v_col,
            key=dotted,
            raw_tag=raw_tag,
        )
        try:
            spec = parse_tag(raw_tag)
        except TagParseError as exc:
            diagnostics.append(
                Diagnostic(
                    code="E003",
                    message=str(exc),
                    file=file_str,
                    line=v_line,
                    col=v_col,
                    key=dotted,
                    tag=raw_tag,
                )
            )
            invalid_keys.append(key)
            continue

        if isinstance(spec, EnvSpec):
            var_name, err = validate_env_var_name(val_node, ctx)
            if err is not None:
                diagnostics.append(err)
                invalid_keys.append(key)
                continue
            assert var_name is not None
            default_err = validate_env_default(spec, config_root, ctx)
            if default_err is not None:
                diagnostics.append(default_err)
                invalid_keys.append(key)
                continue
            binding = EnvBindingIR(var_name=var_name, spec=spec, ctx=ctx)
            entries.append(
                LeafIR(
                    name=key,
                    path=child_path,
                    spec=spec,
                    raw_tag=raw_tag,
                    value=binding,
                    doc=doc,
                    ctx=ctx,
                )
            )
            continue

        validated = validate_yaml_node(
            val_node,
            spec,
            config_root,
            ctx,
            explicit_tags=explicit_tags,
            in_overlay=False,
            diagnostics=diagnostics,
            mapping_factory=mapping_factory,
            check_self_tag=False,
        )
        entries.append(
            LeafIR(
                name=key,
                path=child_path,
                spec=spec,
                raw_tag=raw_tag,
                value=validated,
                doc=doc,
                ctx=ctx,
            )
        )

    return SectionIR(
        name=name,
        path=path,
        entries=tuple(entries),
        doc=None,
        invalid_keys=tuple(invalid_keys),
    )


def _check_subtree_for_overlay_tags(
    node: Node,
    *,
    file_str: str,
    key: str | None,
    explicit_tags: Mapping[int, str],
    diagnostics: list[Diagnostic],
) -> None:
    if id(node) in explicit_tags:
        line, col = node_pos(node)
        tag = explicit_tags[id(node)]
        diagnostics.append(
            Diagnostic(
                code="E008",
                message=f"Tags are not allowed in overlay files: found {tag!r}",
                file=file_str,
                line=line,
                col=col,
                key=key,
                tag=tag,
            )
        )
    if isinstance(node, SequenceNode):
        for idx, child in enumerate(sequence_items(node)):
            child_key = f"{key}[{idx}]" if key else f"[{idx}]"
            _check_subtree_for_overlay_tags(
                child,
                file_str=file_str,
                key=child_key,
                explicit_tags=explicit_tags,
                diagnostics=diagnostics,
            )
    elif isinstance(node, MappingNode):
        for k_node, v_node in mapping_pairs(node):
            _check_subtree_for_overlay_tags(
                k_node,
                file_str=file_str,
                key=key,
                explicit_tags=explicit_tags,
                diagnostics=diagnostics,
            )
            k_name = scalar_value(k_node) if isinstance(k_node, ScalarNode) else "?"
            child_key = f"{key}.{k_name}" if key else k_name
            _check_subtree_for_overlay_tags(
                v_node,
                file_str=file_str,
                key=child_key,
                explicit_tags=explicit_tags,
                diagnostics=diagnostics,
            )


def _merge_overlay_section(
    base: SectionIR,
    overlay_node: MappingNode,
    *,
    config_root: Path,
    file_str: str,
    explicit_tags: Mapping[int, str],
    diagnostics: list[Diagnostic],
    mapping_factory: Callable[[dict[object, object]], object],
    depth: int = 0,
) -> SectionIR:
    if depth > MAX_YAML_DEPTH:
        line, col = node_pos(overlay_node)
        diagnostics.append(
            Diagnostic(
                code="E006",
                message=f"YAML nesting depth exceeds maximum of {MAX_YAML_DEPTH}",
                file=file_str,
                line=line,
                col=col,
            )
        )
        return base
    base_by_name: dict[str, SectionIR | LeafIR] = {entry.name: entry for entry in base.entries}
    overrides: dict[str, SectionIR | LeafIR] = {}
    seen: set[str] = set()

    pairs = mapping_pairs(overlay_node)
    for key_node, val_node in pairs:
        k_line, k_col = node_pos(key_node)
        if isinstance(key_node, _AliasSentinelNode):
            continue
        if id(key_node) in explicit_tags:
            tag = explicit_tags[id(key_node)]
            diagnostics.append(
                Diagnostic(
                    code="E008",
                    message=f"Tags are not allowed in overlay files: found {tag!r}",
                    file=file_str,
                    line=k_line,
                    col=k_col,
                    tag=tag,
                )
            )
            continue

        if not isinstance(key_node, ScalarNode):
            diagnostics.append(
                Diagnostic(
                    code="E010",
                    message="Unknown non-scalar key in overlay file",
                    file=file_str,
                    line=k_line,
                    col=k_col,
                )
            )
            continue

        key = scalar_value(key_node)
        style = node_style(key_node)
        dotted = ".".join((*base.path, key)) if base.path else key

        if style is None and key == "<<":
            diagnostics.append(
                Diagnostic(
                    code="E011",
                    message="YAML merge key '<<' is not supported",
                    file=file_str,
                    line=k_line,
                    col=k_col,
                    key=dotted,
                    value="<<",
                )
            )
            continue

        if key in seen:
            diagnostics.append(
                Diagnostic(
                    code="E009",
                    message=f"Duplicate key {key!r} in overlay mapping",
                    file=file_str,
                    line=k_line,
                    col=k_col,
                    key=dotted,
                    value=key,
                )
            )
            continue
        seen.add(key)

        if isinstance(val_node, _AliasSentinelNode):
            continue

        if key not in base_by_name:
            if key not in base.invalid_keys:
                diagnostics.append(
                    Diagnostic(
                        code="E010",
                        message=f"Unknown key {dotted!r} in overlay (not defined in config.yaml)",
                        file=file_str,
                        line=k_line,
                        col=k_col,
                        key=dotted,
                        value=key,
                    )
                )
            _check_subtree_for_overlay_tags(
                val_node,
                file_str=file_str,
                key=dotted,
                explicit_tags=explicit_tags,
                diagnostics=diagnostics,
            )
            continue

        v_line, v_col = node_pos(val_node)
        if id(val_node) in explicit_tags:
            tag = explicit_tags[id(val_node)]
            diagnostics.append(
                Diagnostic(
                    code="E008",
                    message=f"Tags are not allowed in overlay files: found {tag!r}",
                    file=file_str,
                    line=v_line,
                    col=v_col,
                    key=dotted,
                    tag=tag,
                )
            )
            continue

        base_entry = base_by_name[key]
        if isinstance(base_entry, SectionIR):
            if not isinstance(val_node, MappingNode):
                diagnostics.append(
                    Diagnostic(
                        code="E002",
                        message=f"Expected mapping section for {dotted!r} in overlay",
                        file=file_str,
                        line=v_line,
                        col=v_col,
                        key=dotted,
                    )
                )
                continue
            overrides[key] = _merge_overlay_section(
                base_entry,
                val_node,
                config_root=config_root,
                file_str=file_str,
                explicit_tags=explicit_tags,
                diagnostics=diagnostics,
                mapping_factory=mapping_factory,
                depth=depth + 1,
            )
        else:
            ctx = NodeContext(
                file=file_str,
                line=v_line,
                col=v_col,
                key=dotted,
                raw_tag=base_entry.raw_tag,
            )
            validated = validate_yaml_node(
                val_node,
                base_entry.spec,
                config_root,
                ctx,
                explicit_tags=explicit_tags,
                in_overlay=True,
                diagnostics=diagnostics,
                mapping_factory=mapping_factory,
                check_self_tag=False,
            )
            overrides[key] = base_entry._replace(value=validated, ctx=ctx)

    merged_entries = tuple(overrides.get(entry.name, entry) for entry in base.entries)
    return base._replace(entries=merged_entries)


def _read_yaml_text(file_path: Path, config_root: Path) -> tuple[str | None, Diagnostic | None]:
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


def _load_base_file(
    config_root: Path,
    *,
    mapping_factory: Callable[[dict[object, object]], object] = dict,
) -> tuple[SectionIR | None, list[Diagnostic]]:
    config_file = config_root / "config.yaml"
    text, read_err = _read_yaml_text(config_file, config_root)
    if read_err is not None or text is None:
        return None, [read_err] if read_err is not None else []
    lines = text.splitlines()
    root_node, explicit_tags, diagnostics = _compose_yaml(text, config_file)
    file_str = str(config_file)

    if root_node is None:
        if not diagnostics:
            diagnostics.append(
                Diagnostic(
                    code="E006",
                    message="Document root must be a YAML mapping, got empty document",
                    file=file_str,
                    line=1,
                    col=1,
                )
            )
        return None, diagnostics

    if id(root_node) in explicit_tags:
        line, col = node_pos(root_node)
        diagnostics.append(
            Diagnostic(
                code="E006",
                message=(
                    f"Document root must be an untagged YAML mapping, "
                    f"found tag {explicit_tags[id(root_node)]!r}"
                ),
                file=file_str,
                line=line,
                col=col,
                tag=explicit_tags[id(root_node)],
            )
        )
        return None, diagnostics

    if not isinstance(root_node, MappingNode):
        line, col = node_pos(root_node)
        diagnostics.append(
            Diagnostic(
                code="E006",
                message="Document root must be a YAML mapping",
                file=file_str,
                line=line,
                col=col,
            )
        )
        return None, diagnostics

    section = _parse_base_section(
        root_node,
        name="",
        path=(),
        lines=lines,
        config_root=config_root,
        file_str=file_str,
        explicit_tags=explicit_tags,
        diagnostics=diagnostics,
        mapping_factory=mapping_factory,
    )
    return section, diagnostics


def _is_valid_overlay_file(candidate: Path, resolved_root: Path) -> bool:
    try:
        resolved_candidate = candidate.resolve(strict=True)
        if not resolved_candidate.is_relative_to(resolved_root):
            return False
        st = os.stat(resolved_candidate)
        return stat.S_ISREG(st.st_mode)
    except (OSError, RuntimeError, ValueError):
        return False


def _same_file(first: Path, second: Path) -> bool:
    try:
        return os.path.samefile(first, second)
    except OSError:
        return first.resolve() == second.resolve()


def _resolve_overlay_path(config_root: Path, env_name: str) -> Path | None:
    if (
        not env_name
        or "\x00" in env_name
        or "/" in env_name
        or "\\" in env_name
        or ".." in env_name
    ):
        return None
    candidate = config_root / f"config.{env_name}.yaml"
    if not _is_valid_overlay_file(candidate, config_root.resolve()):
        return None
    return candidate


def _apply_overlay_file(
    base: SectionIR,
    overlay_path: Path,
    config_root: Path,
    *,
    mapping_factory: Callable[[dict[object, object]], object] = dict,
) -> tuple[SectionIR, list[Diagnostic]]:
    text, read_err = _read_yaml_text(overlay_path, config_root)
    if read_err is not None or text is None:
        return base, [read_err] if read_err is not None else []
    root_node, explicit_tags, diagnostics = _compose_yaml(text, overlay_path)
    file_str = str(overlay_path)

    if root_node is None:
        if not diagnostics:
            diagnostics.append(
                Diagnostic(
                    code="E006",
                    message="Overlay document root must be a YAML mapping, got empty document",
                    file=file_str,
                    line=1,
                    col=1,
                )
            )
        return base, diagnostics

    if id(root_node) in explicit_tags:
        line, col = node_pos(root_node)
        tag = explicit_tags[id(root_node)]
        diagnostics.append(
            Diagnostic(
                code="E008",
                message=f"Tags are not allowed in overlay files: found {tag!r}",
                file=file_str,
                line=line,
                col=col,
                tag=tag,
            )
        )
        return base, diagnostics

    if not isinstance(root_node, MappingNode):
        line, col = node_pos(root_node)
        diagnostics.append(
            Diagnostic(
                code="E006",
                message="Overlay document root must be a YAML mapping",
                file=file_str,
                line=line,
                col=col,
            )
        )
        return base, diagnostics

    merged = _merge_overlay_section(
        base,
        root_node,
        config_root=config_root,
        file_str=file_str,
        explicit_tags=explicit_tags,
        diagnostics=diagnostics,
        mapping_factory=mapping_factory,
    )
    return merged, diagnostics


def _resolve_active_env_arg(
    env_name: str | _UseEnvironType | None,
    *,
    ignore_overlay: bool,
) -> str | None:
    if ignore_overlay:
        return None
    if isinstance(env_name, _UseEnvironType):
        return os.environ.get("YAMTYPE_ENV")
    return env_name


def _missing_overlay_diagnostic(config_root: Path, active_env: str) -> Diagnostic:
    if active_env == "":
        return Diagnostic(
            code="E012",
            message=(
                "YAMTYPE_ENV='' is set to an empty string; "
                "unset YAMTYPE_ENV to load base config.yaml without an overlay"
            ),
            file=str(config_root / "config..yaml"),
        )
    expected = config_root / f"config.{active_env}.yaml"
    return Diagnostic(
        code="E012",
        message=(
            f"YAMTYPE_ENV={active_env!r} is set, but overlay file '{expected.name}' does not exist"
        ),
        file=str(expected),
    )


def load_config_ir(
    *,
    root_env: str | _UseEnvironType | None = USE_ENVIRON,
    env_name: str | _UseEnvironType | None = USE_ENVIRON,
    ignore_overlay: bool = False,
    mapping_factory: Callable[[dict[object, object]], object] = dict,
) -> LoadedConfigIR:
    """Load config.yaml and optional active overlay into a validated IR tree."""
    config_root = find_config_root(root_env)
    dotenv_setting = load_dotenv_setting(config_root)
    parse_dotenv_env_flag()
    config_file = config_root / "config.yaml"

    base_section, diagnostics = _load_base_file(config_root, mapping_factory=mapping_factory)
    if diagnostics or base_section is None:
        raise YamtypeError(tuple(diagnostics))

    active_env = _resolve_active_env_arg(env_name, ignore_overlay=ignore_overlay)
    active_overlay: Path | None = None
    merged = base_section

    if active_env is not None:
        overlay_path = _resolve_overlay_path(config_root, active_env)
        if overlay_path is None:
            raise YamtypeError(_missing_overlay_diagnostic(config_root, active_env))
        active_overlay = overlay_path
        merged, ov_diags = _apply_overlay_file(
            base_section,
            overlay_path,
            config_root,
            mapping_factory=mapping_factory,
        )
        if ov_diags:
            raise YamtypeError(tuple(ov_diags))

    return LoadedConfigIR(
        root_path=config_root,
        config_file=config_file,
        dotenv_setting=dotenv_setting,
        root=merged,
        active_overlay=active_overlay,
    )


def discover_overlays(config_root: Path) -> tuple[Path, ...]:
    """Return all sibling config.<env>.yaml files in deterministic sorted order."""
    resolved_root = config_root.resolve()
    overlays: list[Path] = []
    for candidate in config_root.glob("config.*.yaml"):
        env_part = candidate.name[len("config.") : -len(".yaml")]
        if not env_part or ".." in env_part:
            continue
        if _is_valid_overlay_file(candidate, resolved_root):
            overlays.append(candidate)
    return tuple(sorted(overlays))


def _has_missing_os_env(section: SectionIR) -> bool:
    for entry in section.entries:
        if isinstance(entry, SectionIR):
            if _has_missing_os_env(entry):
                return True
        elif isinstance(entry.value, EnvBindingIR) and entry.value.var_name not in os.environ:
            return True
    return False


def _validate_section_envs(
    section: SectionIR,
    config_root: Path,
    dotenv_setting: bool | str,
    dotenv_map: Mapping[str, str],
    diagnostics: list[Diagnostic],
) -> None:
    for entry in section.entries:
        if isinstance(entry, SectionIR):
            _validate_section_envs(entry, config_root, dotenv_setting, dotenv_map, diagnostics)
        elif isinstance(entry.value, EnvBindingIR):
            binding = entry.value
            try:
                resolve_env_value(
                    binding.var_name,
                    binding.spec,
                    config_root,
                    dotenv_setting,
                    ctx=binding.ctx,
                    dotenv_map=dotenv_map,
                )
            except YamtypeError as exc:
                diagnostics.extend(exc.diagnostics)


def check_project(
    *,
    root_env: str | _UseEnvironType | None = USE_ENVIRON,
    env_name: str | _UseEnvironType | None = USE_ENVIRON,
    ignore_overlay: bool = False,
    strict_env: bool = False,
    check_all_overlays: bool = True,
    mapping_factory: Callable[[dict[object, object]], object] = dict,
) -> CheckResult:
    """Validate config.yaml, sibling overlays (or active overlay), and optionally all !env vars."""
    config_root = find_config_root(root_env)
    dotenv_setting = load_dotenv_setting(config_root)
    parse_dotenv_env_flag()
    config_file = config_root / "config.yaml"
    overlays = discover_overlays(config_root) if check_all_overlays else ()

    base_section, diagnostics = _load_base_file(
        config_root,
        mapping_factory=mapping_factory,
    )

    active_env = _resolve_active_env_arg(env_name, ignore_overlay=ignore_overlay)
    active_overlay_path: Path | None = None
    if active_env is not None:
        active_overlay_path = _resolve_overlay_path(config_root, active_env)
        if active_overlay_path is None:
            diagnostics.append(_missing_overlay_diagnostic(config_root, active_env))

    active_section: SectionIR | None = base_section
    checked_overlays = overlays
    if base_section is not None:
        if check_all_overlays:
            matched_active = False
            for ov_path in overlays:
                merged, ov_diags = _apply_overlay_file(
                    base_section,
                    ov_path,
                    config_root,
                    mapping_factory=mapping_factory,
                )
                diagnostics.extend(ov_diags)
                if active_overlay_path is not None and _same_file(ov_path, active_overlay_path):
                    active_section = merged
                    matched_active = True
            if active_overlay_path is not None and not matched_active:
                merged, ov_diags = _apply_overlay_file(
                    base_section,
                    active_overlay_path,
                    config_root,
                    mapping_factory=mapping_factory,
                )
                diagnostics.extend(ov_diags)
                active_section = merged
        elif active_overlay_path is not None:
            checked_overlays = (active_overlay_path,)
            merged, ov_diags = _apply_overlay_file(
                base_section,
                active_overlay_path,
                config_root,
                mapping_factory=mapping_factory,
            )
            diagnostics.extend(ov_diags)
            active_section = merged

        if strict_env and active_section is not None:
            dotenv_map: Mapping[str, str] = EMPTY_ENV_MAP
            dotenv_failed = False
            if _has_missing_os_env(active_section):
                try:
                    dotenv_map = load_dotenv_map(config_root, dotenv_setting)
                except YamtypeError as exc:
                    diagnostics.extend(exc.diagnostics)
                    dotenv_failed = True
            if not dotenv_failed:
                _validate_section_envs(
                    active_section,
                    config_root,
                    dotenv_setting,
                    dotenv_map,
                    diagnostics,
                )

    return CheckResult(
        root_path=config_root,
        config_file=config_file,
        overlay_files=checked_overlays,
        diagnostics=tuple(diagnostics),
        dotenv_setting=dotenv_setting,
        active_root=active_section,
    )
