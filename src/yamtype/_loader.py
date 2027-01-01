from __future__ import annotations

import keyword
import os
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import NamedTuple

from ruamel.yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from ._discovery import (
    DEFAULT_PRUNED_DIRS as DEFAULT_PRUNED_DIRS,
)
from ._discovery import (
    USE_ENVIRON as USE_ENVIRON,
)
from ._discovery import (
    EnvSource as EnvSource,
)
from ._discovery import (
    NearMissHeader,
    discover_yamtype_files_detailed,
    rel_posix_under_root,
    resolve_active_env_arg,
    resolve_active_overlays,
    scan_overlays_by_base,
    stream_has_yamtype_header,
    validate_include_paths,
    validate_overlay_environments,
)
from ._discovery import (
    UseEnvironType as UseEnvironType,
)
from ._discovery import (
    discover_overlays_by_base as discover_overlays_by_base,
)
from ._discovery import (
    discover_yamtype_files as discover_yamtype_files,
)
from ._discovery import (
    find_config_root as find_config_root,
)
from ._env import (
    EMPTY_ENV_MAP,
    ProjectSettings,
    load_dotenv_map,
    load_project_settings,
    parse_dotenv_env_flag,
    resolve_dotenv_path,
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
    merge_key_diagnostic,
    node_pos,
    node_style,
    overlay_tag_diagnostic,
    resolve_env_value,
    scalar_value,
    sequence_items,
    validate_env_default,
    validate_env_var_name,
    validate_yaml_node,
)
from ._yaml import (
    MAX_YAML_DEPTH as MAX_YAML_DEPTH,
)
from ._yaml import (
    AliasSentinelNode,
    compose_yaml,
    read_yaml_text,
)
from ._yaml import (
    scrape_comment as scrape_comment,
)

_UseEnvironType = UseEnvironType
_stream_has_yamtype_header = stream_has_yamtype_header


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
    source_file: str | None = None
    source_line: int | None = None
    base_file: str | None = None
    base_line: int | None = None
    overridden: bool = False
    env_var: str | None = None

    @property
    def source(self) -> str | None:
        if self.source_file is None:
            return None
        return (
            f"{self.source_file}:{self.source_line}"
            if self.source_line is not None
            else self.source_file
        )


class SectionIR(NamedTuple):
    """Untagged mapping section or mounted namespace in the config IR tree."""

    name: str
    path: tuple[str, ...]
    entries: tuple[SectionIR | LeafIR, ...]
    doc: str | None
    invalid_keys: tuple[str, ...] = ()
    source: str | None = None


class LoadedConfigIR(NamedTuple):
    """Result of loading discovered !yamtype files (plus optional active overlays)."""

    root_path: Path
    config_files: tuple[Path, ...]
    dotenv_setting: bool | str
    root: SectionIR
    active_overlays: tuple[Path, ...]
    active_env: str | None = None


class CheckResult(NamedTuple):
    """Result of validating discovered !yamtype files and sibling overlays."""

    root_path: Path
    config_files: tuple[Path, ...]
    overlay_files: tuple[Path, ...]
    diagnostics: tuple[Diagnostic, ...]
    dotenv_setting: bool | str = False
    active_root: SectionIR | None = None
    warnings: tuple[Diagnostic, ...] = ()
    active_env: str | None = None
    skipped_subprojects: tuple[str, ...] = ()
    missing_dotenv: str | None = None


class _ParsedBaseFile(NamedTuple):
    """Internal representation of a single parsed !yamtype base file."""

    path: Path
    rel_path: str
    mount_name: str | None
    section: SectionIR
    top_key_positions: Mapping[str, tuple[int | None, int | None]]


_RESERVED_TOP_LEVEL_API: Mapping[str, str] = {
    "check": "yamtype.check()",
    "reload": "yamtype.reload()",
    "to_dict": "yamtype.to_dict()",
}


def _validate_identifier_name(
    name: str,
    *,
    is_top_level: bool,
    dotted: str,
    file_str: str,
    line: int | None,
    col: int | None,
    kind: str = "key",
) -> Diagnostic | None:
    def _e004(message: str) -> Diagnostic:
        return Diagnostic(
            code="E004",
            message=message,
            file=file_str,
            line=line,
            col=col,
            key=dotted,
            value=name,
        )

    if unicodedata.normalize("NFKC", name) != name:
        return _e004(f"Invalid {kind} {name!r}: identifier must be NFKC-normalized")

    if not name.isidentifier() or keyword.iskeyword(name):
        return _e004(f"Invalid {kind} {name!r}: must be a valid non-keyword Python identifier")

    if name.startswith("_"):
        return _e004(f"Invalid {kind} {name!r}: names starting with '_' are reserved")

    if name == "keys":
        return _e004(f"Invalid {kind} 'keys': reserved for section.keys() and **section unpacking")

    if is_top_level and name in _RESERVED_TOP_LEVEL_API:
        return _e004(
            f"Invalid top-level {kind} {name!r}: reserved for {_RESERVED_TOP_LEVEL_API[name]}"
        )

    return None


def _parse_yamtype_header_tag(
    raw_tag: str | None,
    *,
    file_str: str,
    line: int | None,
    col: int | None,
    diagnostics: list[Diagnostic],
) -> tuple[bool, str | None]:
    """Parse a root !yamtype or !yamtype(<name>) header tag.

    Returns (ok, mount_name) where mount_name is None for bare `!yamtype` (flat mount
    directly on yp.*) and `<name>` for `!yamtype(<name>)` (mounted under yp.<name>.*).
    """
    if raw_tag == "!yamtype":
        return True, None

    if raw_tag is None:
        diagnostics.append(
            Diagnostic(
                code="E003",
                message=(
                    "Missing root '!yamtype' or '!yamtype(<name>)' header tag "
                    "(ensure a newline separates the header tag from the first key)"
                ),
                file=file_str,
                line=line,
                col=col,
            )
        )
        return False, None

    if not raw_tag.startswith("!yamtype(") or not raw_tag.endswith(")"):
        diagnostics.append(
            Diagnostic(
                code="E003",
                message=(
                    f"Malformed yamtype header tag {raw_tag!r}: "
                    "expected '!yamtype' or '!yamtype(<name>)'"
                ),
                file=file_str,
                line=line,
                col=col,
                tag=raw_tag,
            )
        )
        return False, None

    inner = raw_tag[len("!yamtype(") : -1]
    if not inner or any(ch in inner for ch in (";", "=", "(", ")", " ", "\t", ",")):
        diagnostics.append(
            Diagnostic(
                code="E003",
                message=(
                    f"Malformed yamtype header tag {raw_tag!r}: "
                    "expected '!yamtype' or '!yamtype(<name>)' with a single namespace name"
                ),
                file=file_str,
                line=line,
                col=col,
                tag=raw_tag,
            )
        )
        return False, None

    name_err = _validate_identifier_name(
        inner,
        is_top_level=True,
        dotted=inner,
        file_str=file_str,
        line=line,
        col=col,
        kind="mount namespace",
    )
    if name_err is not None:
        diagnostics.append(name_err._replace(tag=raw_tag))
        return False, None

    return True, inner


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
    if isinstance(key_node, AliasSentinelNode):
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
    dotted = ".".join((*parent_path, key)) if parent_path else key
    if style is None and key == "<<":
        diagnostics.append(merge_key_diagnostic(file=file_str, line=line, col=col, key=dotted))
        return None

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

    err = _validate_identifier_name(
        key,
        is_top_level=is_top_level,
        dotted=dotted,
        file_str=file_str,
        line=line,
        col=col,
        kind="key",
    )
    if err is not None:
        diagnostics.append(err)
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
    rel_file: str,
    explicit_tags: Mapping[int, str],
    diagnostics: list[Diagnostic],
    mapping_factory: Callable[[dict[object, object]], object],
    top_key_positions: dict[str, tuple[int | None, int | None]] | None = None,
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

        k_line, k_col = node_pos(key_node)
        if top_key_positions is not None and is_top_level:
            top_key_positions[key] = (k_line, k_col)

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

        if isinstance(val_node, AliasSentinelNode):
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
                    rel_file=rel_file,
                    explicit_tags=explicit_tags,
                    diagnostics=diagnostics,
                    mapping_factory=mapping_factory,
                    depth=depth + 1,
                )
                source_loc = f"{rel_file}:{k_line}" if k_line is not None else rel_file
                entries.append(sub._replace(doc=doc, source=source_loc))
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
            diagnostics.append(ctx.diag("E003", str(exc)))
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
                    source_file=rel_file,
                    source_line=k_line,
                    base_file=rel_file,
                    base_line=k_line,
                    overridden=False,
                    env_var=var_name,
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
                source_file=rel_file,
                source_line=k_line,
                base_file=rel_file,
                base_line=k_line,
                overridden=False,
                env_var=None,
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
        diagnostics.append(
            overlay_tag_diagnostic(
                explicit_tags[id(node)],
                file=file_str,
                line=line,
                col=col,
                key=key,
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
    overlay_rel_file: str,
    base_rel_path: str,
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
        if isinstance(key_node, AliasSentinelNode):
            continue
        if id(key_node) in explicit_tags:
            diagnostics.append(
                overlay_tag_diagnostic(
                    explicit_tags[id(key_node)],
                    file=file_str,
                    line=k_line,
                    col=k_col,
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
                merge_key_diagnostic(file=file_str, line=k_line, col=k_col, key=dotted)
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

        if isinstance(val_node, AliasSentinelNode):
            continue

        if key not in base_by_name:
            if key not in base.invalid_keys:
                diagnostics.append(
                    Diagnostic(
                        code="E010",
                        message=(
                            f"Unknown key {dotted!r} in overlay (not defined in {base_rel_path})"
                        ),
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
            diagnostics.append(
                overlay_tag_diagnostic(
                    explicit_tags[id(val_node)],
                    file=file_str,
                    line=v_line,
                    col=v_col,
                    key=dotted,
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
                overlay_rel_file=overlay_rel_file,
                base_rel_path=base_rel_path,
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
                redact_var=base_entry.env_var,
            )
            overrides[key] = base_entry._replace(
                value=validated,
                ctx=ctx,
                source_file=overlay_rel_file,
                source_line=k_line,
                overridden=True,
            )

    merged_entries = tuple(overrides.get(entry.name, entry) for entry in base.entries)
    return base._replace(entries=merged_entries)


def _load_base_file(
    config_file: Path,
    config_root: Path,
    *,
    mapping_factory: Callable[[dict[object, object]], object] = dict,
) -> tuple[_ParsedBaseFile | None, list[Diagnostic]]:
    text, read_err = read_yaml_text(config_file, config_root)
    if read_err is not None or text is None:
        return None, [read_err] if read_err is not None else []
    lines = text.splitlines()
    root_node, explicit_tags, diagnostics = compose_yaml(text, config_file)
    file_str = str(config_file)
    rel_posix = rel_posix_under_root(config_file, config_root)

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

    r_line, r_col = node_pos(root_node)
    raw_root_tag = explicit_tags.get(id(root_node))
    header_ok, mount_name = _parse_yamtype_header_tag(
        raw_root_tag,
        file_str=file_str,
        line=r_line,
        col=r_col,
        diagnostics=diagnostics,
    )
    if not header_ok:
        return None, diagnostics

    if not isinstance(root_node, MappingNode):
        diagnostics.append(
            Diagnostic(
                code="E006",
                message="Document root must be a YAML mapping",
                file=file_str,
                line=r_line,
                col=r_col,
            )
        )
        return None, diagnostics

    if mount_name is not None:
        root_mark: object = getattr(root_node, "start_mark", None)
        root_line_idx = getattr(root_mark, "line", None)
        root_col_idx = getattr(root_mark, "column", None)
        header_doc = (
            scrape_comment(
                lines,
                root_line_idx,
                key_col=0,
                key_end_col=root_col_idx if isinstance(root_col_idx, int) else None,
            )
            if isinstance(root_line_idx, int)
            else None
        )
        header_source = f"{rel_posix}:{r_line}" if r_line is not None else rel_posix
        section = _parse_base_section(
            root_node,
            name=mount_name,
            path=(mount_name,),
            lines=lines,
            config_root=config_root,
            file_str=file_str,
            rel_file=rel_posix,
            explicit_tags=explicit_tags,
            diagnostics=diagnostics,
            mapping_factory=mapping_factory,
        )
        section = section._replace(doc=header_doc, source=header_source)
        return (
            _ParsedBaseFile(
                path=config_file,
                rel_path=rel_posix,
                mount_name=mount_name,
                section=section,
                top_key_positions={mount_name: (r_line, r_col)},
            ),
            diagnostics,
        )

    top_key_positions: dict[str, tuple[int | None, int | None]] = {}
    section = _parse_base_section(
        root_node,
        name="",
        path=(),
        lines=lines,
        config_root=config_root,
        file_str=file_str,
        rel_file=rel_posix,
        explicit_tags=explicit_tags,
        diagnostics=diagnostics,
        mapping_factory=mapping_factory,
        top_key_positions=top_key_positions,
    )
    return (
        _ParsedBaseFile(
            path=config_file,
            rel_path=rel_posix,
            mount_name=None,
            section=section,
            top_key_positions=top_key_positions,
        ),
        diagnostics,
    )


def _find_cross_file_collisions(
    parsed_files: Sequence[_ParsedBaseFile],
    diagnostics: list[Diagnostic],
) -> dict[Path, set[str]]:
    """Detect cross-file E013 namespace / top-level key collisions and record diagnostics."""
    claimed: dict[str, str] = {}
    collisions_by_file: dict[Path, set[str]] = {}

    for parsed in parsed_files:
        for key_name, (k_line, k_col) in parsed.top_key_positions.items():
            if key_name in claimed:
                collisions_by_file.setdefault(parsed.path, set()).add(key_name)
                diagnostics.append(
                    Diagnostic(
                        code="E013",
                        message=(
                            f"Duplicate namespace or top-level key {key_name!r}: "
                            f"defined in both '{claimed[key_name]}' and '{parsed.rel_path}'"
                        ),
                        file=str(parsed.path),
                        line=k_line,
                        col=k_col,
                        key=key_name,
                        value=key_name,
                    )
                )
            else:
                claimed[key_name] = parsed.rel_path

    return collisions_by_file


def _merge_parsed_files(
    parsed_files: Sequence[_ParsedBaseFile],
    sections_by_path: Mapping[Path, SectionIR],
    diagnostics: list[Diagnostic] | None = None,
) -> SectionIR:
    """Merge per-file SectionIR trees onto root (optionally checking E013 collisions)."""
    collisions_by_file = (
        _find_cross_file_collisions(parsed_files, diagnostics) if diagnostics is not None else {}
    )
    merged_entries: list[SectionIR | LeafIR] = []
    merged_invalid: list[str] = []

    for parsed in parsed_files:
        section = sections_by_path[parsed.path]
        colliding = collisions_by_file.get(parsed.path, set())
        if parsed.mount_name is not None:
            if parsed.mount_name not in colliding:
                merged_entries.append(section)
        else:
            for entry in section.entries:
                if entry.name not in colliding:
                    merged_entries.append(entry)
            for bad_key in section.invalid_keys:
                if bad_key not in colliding:
                    merged_invalid.append(bad_key)

    return SectionIR(
        name="",
        path=(),
        entries=tuple(merged_entries),
        doc=None,
        invalid_keys=tuple(merged_invalid),
    )


def _apply_overlay_file(
    base: SectionIR,
    overlay_path: Path,
    config_root: Path,
    *,
    base_rel_path: str,
    mapping_factory: Callable[[dict[object, object]], object] = dict,
) -> tuple[SectionIR, list[Diagnostic]]:
    text, read_err = read_yaml_text(overlay_path, config_root)
    if read_err is not None or text is None:
        return base, [read_err] if read_err is not None else []
    root_node, explicit_tags, diagnostics = compose_yaml(text, overlay_path)
    file_str = str(overlay_path)
    overlay_rel_file = rel_posix_under_root(overlay_path, config_root)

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
        diagnostics.append(
            overlay_tag_diagnostic(
                explicit_tags[id(root_node)],
                file=file_str,
                line=line,
                col=col,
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
        overlay_rel_file=overlay_rel_file,
        base_rel_path=base_rel_path,
        explicit_tags=explicit_tags,
        diagnostics=diagnostics,
        mapping_factory=mapping_factory,
    )
    return merged, diagnostics


def _discover_and_parse_base_files(
    root_env: str | UseEnvironType | None,
    mapping_factory: Callable[[dict[object, object]], object],
) -> tuple[
    Path,
    ProjectSettings,
    tuple[Path, ...],
    tuple[NearMissHeader, ...],
    tuple[str, ...],
    list[_ParsedBaseFile],
    list[Diagnostic],
]:
    config_root = find_config_root(root_env)
    settings = load_project_settings(config_root)
    parse_dotenv_env_flag()

    if settings.include is not None:
        include_diags = validate_include_paths(config_root, settings.include)
        if include_diags:
            raise YamtypeError(tuple(include_diags))

    discovery = discover_yamtype_files_detailed(
        config_root,
        exclude=settings.exclude,
        include=settings.include,
    )
    base_files = discovery.base_files
    near_misses = discovery.near_misses
    skipped_subprojects = discovery.skipped_subprojects
    if not base_files:
        msg = f"No !yamtype YAML files found under project root {config_root}"
        if near_misses:
            hints = ", ".join(f"{nm.rel_path}:{nm.line} ({nm.tag!r})" for nm in near_misses[:3])
            msg += (
                f" (found near-miss header(s): {hints} — "
                "did you mean '!yamtype' or '!yamtype(<name>)'?)"
            )
        if skipped_subprojects:
            shown = ", ".join(skipped_subprojects[:3])
            extra = (
                f" (+ {len(skipped_subprojects) - 3} more)" if len(skipped_subprojects) > 3 else ""
            )
            msg += f" (skipped sub-project(s): {shown}{extra} — add to 'include' to scan)"
        raise FileNotFoundError(msg)

    parsed_files: list[_ParsedBaseFile] = []
    diagnostics: list[Diagnostic] = []
    for base_path in base_files:
        parsed, file_diags = _load_base_file(
            base_path,
            config_root,
            mapping_factory=mapping_factory,
        )
        diagnostics.extend(file_diags)
        if parsed is not None:
            parsed_files.append(parsed)

    return (
        config_root,
        settings,
        base_files,
        near_misses,
        skipped_subprojects,
        parsed_files,
        diagnostics,
    )


def load_config_ir(
    *,
    root_env: str | UseEnvironType | None = USE_ENVIRON,
    env_name: str | UseEnvironType | None = USE_ENVIRON,
    env_source: EnvSource = "YAMTYPE_ENV",
    ignore_overlay: bool = False,
    mapping_factory: Callable[[dict[object, object]], object] = dict,
) -> LoadedConfigIR:
    """Discover and load !yamtype YAML files (plus optional active overlays) into a validated IR."""
    (
        config_root,
        settings,
        base_files,
        _near_misses,
        _skipped_subprojects,
        parsed_files,
        diagnostics,
    ) = _discover_and_parse_base_files(
        root_env,
        mapping_factory,
    )

    _find_cross_file_collisions(parsed_files, diagnostics)
    if diagnostics:
        raise YamtypeError(tuple(diagnostics))

    sections_by_path: dict[Path, SectionIR] = {p.path: p.section for p in parsed_files}
    active_env = resolve_active_env_arg(env_name, ignore_overlay=ignore_overlay)
    active_overlays: tuple[Path, ...] = ()

    if active_env is not None:
        active_map, env_diags = resolve_active_overlays(
            base_files,
            active_env,
            config_root,
            exclude=settings.exclude,
            env_source=env_source,
            allowed_environments=settings.environments,
        )
        if env_diags:
            raise YamtypeError(tuple(env_diags))

        ov_diags: list[Diagnostic] = []
        matched_overlays: list[tuple[str, Path]] = []
        for parsed in parsed_files:
            ov_path = active_map.get(parsed.path)
            if ov_path is None:
                continue
            matched_overlays.append(
                (rel_posix_under_root(ov_path, config_root, root_resolved=True), ov_path)
            )
            updated, file_ov_diags = _apply_overlay_file(
                parsed.section,
                ov_path,
                config_root,
                base_rel_path=parsed.rel_path,
                mapping_factory=mapping_factory,
            )
            ov_diags.extend(file_ov_diags)
            sections_by_path[parsed.path] = updated

        if ov_diags:
            raise YamtypeError(tuple(ov_diags))

        matched_overlays.sort(key=lambda pair: pair[0])
        active_overlays = tuple(p for _, p in matched_overlays)

    merged_root = _merge_parsed_files(parsed_files, sections_by_path)
    return LoadedConfigIR(
        root_path=config_root,
        config_files=base_files,
        dotenv_setting=settings.dotenv,
        root=merged_root,
        active_overlays=active_overlays,
        active_env=active_env,
    )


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
    root_env: str | UseEnvironType | None = USE_ENVIRON,
    env_name: str | UseEnvironType | None = USE_ENVIRON,
    env_source: EnvSource = "YAMTYPE_ENV",
    ignore_overlay: bool = False,
    strict_env: bool = False,
    check_all_overlays: bool = True,
    mapping_factory: Callable[[dict[object, object]], object] = dict,
) -> CheckResult:
    """Validate discovered !yamtype files, sibling overlays (or active overlays), and !env vars."""
    (
        config_root,
        settings,
        base_files,
        near_misses,
        skipped_subprojects,
        parsed_files,
        diagnostics,
    ) = _discover_and_parse_base_files(
        root_env,
        mapping_factory,
    )

    active_env = resolve_active_env_arg(env_name, ignore_overlay=ignore_overlay)
    check_env_allowlist = (
        not check_all_overlays
        and active_env is None
        and not ignore_overlay
        and settings.environments is not None
    )
    scanned_overlays = (
        scan_overlays_by_base(config_root, base_files, exclude=settings.exclude)
        if (check_all_overlays or active_env is not None or check_env_allowlist)
        else None
    )
    active_map: dict[Path, Path] = {}
    if active_env is not None:
        active_map, env_diags = resolve_active_overlays(
            base_files,
            active_env,
            config_root,
            exclude=settings.exclude,
            scanned_overlays=scanned_overlays,
            env_source=env_source,
            allowed_environments=settings.environments,
        )
        # Avoid duplicating ambiguity diagnostics if check_all_overlays also reports them
        if check_all_overlays:
            diagnostics.extend(d for d in env_diags if d.code != "E013")
        else:
            diagnostics.extend(env_diags)

    overlays_by_base: dict[Path, tuple[Path, ...]] = {}
    if check_all_overlays:
        overlays_by_base, ov_disc_diags = discover_overlays_by_base(
            config_root,
            base_files,
            exclude=settings.exclude,
            scanned_overlays=scanned_overlays,
            allowed_environments=settings.environments,
        )
        diagnostics.extend(d for d in ov_disc_diags if d not in diagnostics)
    elif check_env_allowlist:
        assert scanned_overlays is not None and settings.environments is not None
        diagnostics.extend(
            validate_overlay_environments(base_files, scanned_overlays, settings.environments)
        )

    active_sections_by_path: dict[Path, SectionIR] = {p.path: p.section for p in parsed_files}
    checked_overlays_list: list[tuple[str, Path]] = []

    for parsed in parsed_files:
        active_ov = active_map.get(parsed.path)
        targets = (
            overlays_by_base.get(parsed.path, ())
            if check_all_overlays
            else ((active_ov,) if active_ov is not None else ())
        )
        for ov_path in targets:
            checked_overlays_list.append(
                (rel_posix_under_root(ov_path, config_root, root_resolved=True), ov_path)
            )
            is_active = active_ov is not None and ov_path == active_ov
            merged, ov_diags = _apply_overlay_file(
                parsed.section,
                ov_path,
                config_root,
                base_rel_path=parsed.rel_path,
                mapping_factory=mapping_factory if is_active else dict,
            )
            diagnostics.extend(ov_diags)
            if is_active:
                active_sections_by_path[parsed.path] = merged

    checked_overlays_list.sort(key=lambda pair: pair[0])
    checked_overlays = tuple(p for _, p in checked_overlays_list)

    active_root: SectionIR | None = None
    if parsed_files:
        active_root = _merge_parsed_files(parsed_files, active_sections_by_path, diagnostics)

    if strict_env and active_root is not None:
        dotenv_map: Mapping[str, str] = EMPTY_ENV_MAP
        dotenv_failed = False
        if _has_missing_os_env(active_root):
            try:
                dotenv_map = load_dotenv_map(config_root, settings.dotenv)
            except YamtypeError as exc:
                diagnostics.extend(exc.diagnostics)
                dotenv_failed = True
        if not dotenv_failed:
            _validate_section_envs(
                active_root,
                config_root,
                settings.dotenv,
                dotenv_map,
                diagnostics,
            )

    overlay_rel_set: set[str] = set()
    if scanned_overlays is not None:
        for ov_items in scanned_overlays.values():
            for cand_rel, _, _ in ov_items:
                overlay_rel_set.add(cand_rel)

    near_miss_warnings = tuple(
        Diagnostic(
            code="W001",
            message=(
                f"Possible typo in header tag {nm.tag!r} — ignored as non-yamtype file "
                "(did you mean '!yamtype' or '!yamtype(<name>)'?)"
            ),
            file=str(nm.path),
            line=nm.line,
            col=nm.col,
            tag=nm.tag,
        )
        for nm in near_misses
        if nm.rel_path not in overlay_rel_set
    )

    missing_dotenv: str | None = None
    try:
        configured_dotenv_path = resolve_dotenv_path(config_root, settings.dotenv)
    except YamtypeError:
        configured_dotenv_path = None
    if configured_dotenv_path is not None and not os.path.lexists(configured_dotenv_path):
        missing_dotenv = rel_posix_under_root(
            configured_dotenv_path, config_root, root_resolved=True
        )

    return CheckResult(
        root_path=config_root,
        config_files=base_files,
        overlay_files=checked_overlays,
        diagnostics=tuple(diagnostics),
        dotenv_setting=settings.dotenv,
        active_root=active_root,
        warnings=near_miss_warnings,
        active_env=active_env,
        skipped_subprojects=skipped_subprojects,
        missing_dotenv=missing_dotenv,
    )
