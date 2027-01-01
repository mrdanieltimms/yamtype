from __future__ import annotations

import datetime as dt
import math
import re
import unicodedata
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import NamedTuple, cast
from urllib.parse import urlsplit

from ruamel.yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from ._env import lookup_env_raw
from ._grammar import (
    BoolSpec,
    DateSpec,
    DateTimeSpec,
    Diagnostic,
    DictSpec,
    EnumSpec,
    EnvSpec,
    FloatSpec,
    IntSpec,
    ListSpec,
    PathSpec,
    ScalarSpec,
    StrSpec,
    TagSpec,
    UrlSpec,
    YamtypeError,
)

_INT_RE = re.compile(r"^[+-]?[0-9]+$")
_FLOAT_RE = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$")
_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_DATETIME_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}"
    r"(?::[0-9]{2}(?:\.[0-9]+)?)?(?:Z|[+-][0-9]{2}:[0-9]{2})?$"
)
_WHITESPACE_RE = re.compile(r"\s")


class NodeContext(NamedTuple):
    """Location metadata for diagnostics."""

    file: str | None
    line: int | None
    col: int | None
    key: str | None
    raw_tag: str | None


class _ScalarValidationResult(NamedTuple):
    """Structured result of scalar text validation (never raises control-flow exceptions)."""

    ok: bool
    value: object
    code: str = ""
    message: str = ""


def node_pos(node: Node) -> tuple[int | None, int | None]:
    mark: object = getattr(node, "start_mark", None)
    if mark is None:
        return None, None
    line_val = getattr(mark, "line", None)
    col_val = getattr(mark, "column", None)
    return (
        int(line_val) + 1 if isinstance(line_val, int) else None,
        int(col_val) + 1 if isinstance(col_val, int) else None,
    )


def scalar_value(node: ScalarNode) -> str:
    raw: object = getattr(node, "value", "")
    return str(raw)


def node_style(node: Node) -> str | None:
    style: object = getattr(node, "style", None)
    return style if isinstance(style, str) else None


def sequence_items(node: SequenceNode) -> tuple[Node, ...]:
    raw = cast(list[Node], getattr(node, "value", []))
    return tuple(raw)


def mapping_pairs(node: MappingNode) -> tuple[tuple[Node, Node], ...]:
    raw = cast(list[tuple[Node, Node]], getattr(node, "value", []))
    return tuple(raw)


def _with_nullable(spec: ScalarSpec, nullable: bool) -> ScalarSpec:
    return spec._replace(nullable=nullable)


def validate_env_var_name(
    node: Node,
    ctx: NodeContext,
) -> tuple[str | None, Diagnostic | None]:
    """Validate that a YAML node for !env is a valid environment variable name."""
    line, col = node_pos(node)
    if not isinstance(node, ScalarNode):
        return None, Diagnostic(
            code="E002",
            message="Expected scalar environment variable name for '!env'",
            file=ctx.file,
            line=line,
            col=col,
            key=ctx.key,
            tag=ctx.raw_tag,
        )
    raw_val = scalar_value(node)
    style = node_style(node)
    if style is None and raw_val == "":
        return None, Diagnostic(
            code="E002",
            message="Empty scalar is not allowed for '!env'; specify an environment variable name",
            file=ctx.file,
            line=line,
            col=col,
            key=ctx.key,
            tag=ctx.raw_tag,
            value="",
        )
    if style is None and raw_val in ("null", "~"):
        return None, Diagnostic(
            code="E002",
            message="Null is not a valid environment variable name for '!env'",
            file=ctx.file,
            line=line,
            col=col,
            key=ctx.key,
            tag=ctx.raw_tag,
            value=raw_val,
        )
    if (
        not raw_val
        or "=" in raw_val
        or _WHITESPACE_RE.search(raw_val)
        or any(
            ord(ch) < 0x20 or ord(ch) == 0x7F or unicodedata.category(ch) in ("Cc", "Cf")
            for ch in raw_val
        )
    ):
        return None, Diagnostic(
            code="E002",
            message=f"Invalid environment variable name {raw_val!r}",
            file=ctx.file,
            line=line,
            col=col,
            key=ctx.key,
            tag=ctx.raw_tag,
            value=raw_val,
        )
    return raw_val, None


def _fail_scalar(message: str, *, code: str = "E002") -> _ScalarValidationResult:
    return _ScalarValidationResult(ok=False, value=None, code=code, message=message)


def validate_scalar_text(
    raw: str,
    spec: ScalarSpec,
    config_root: Path,
    *,
    is_plain_yaml: bool | None = None,
    redact_var: str | None = None,
) -> _ScalarValidationResult:
    """Validate and coerce a raw scalar string according to a ScalarSpec.

    Returns a structured result without raising control-flow exceptions so secret-bearing
    frames are never retained on exc.__context__ or tracebacks.
    If `redact_var` is set, failure messages never contain `raw` (using `<$VAR>` instead).
    `is_plain_yaml`: True for unquoted YAML scalar, False for quoted/block YAML scalar,
    None for non-YAML string sources (environment variables or `default=`).
    """
    display = f"<${redact_var}>" if redact_var is not None else repr(raw)

    if isinstance(spec, StrSpec):
        if spec.min_len is not None and len(raw) < spec.min_len:
            if redact_var is not None:
                return _fail_scalar(
                    f"String {display} is shorter than minimum length {spec.min_len}"
                )
            return _fail_scalar(
                f"String {display} has length {len(raw)}, expected >= {spec.min_len}"
            )
        if spec.max_len is not None and len(raw) > spec.max_len:
            if redact_var is not None:
                return _fail_scalar(f"String {display} exceeds maximum length {spec.max_len}")
            return _fail_scalar(
                f"String {display} has length {len(raw)}, expected <= {spec.max_len}"
            )
        return _ScalarValidationResult(ok=True, value=raw)

    if isinstance(spec, IntSpec):
        if is_plain_yaml is False:
            return _fail_scalar(f"Expected unquoted base-10 integer, got quoted {display}")
        if not _INT_RE.fullmatch(raw):
            return _fail_scalar(f"Expected base-10 integer, got {display}")
        try:
            val_i = int(raw)
        except ValueError:
            return _fail_scalar(f"Integer {display} is out of convertible range")
        if spec.ge is not None and val_i < spec.ge:
            shown = display if redact_var is not None else str(val_i)
            return _fail_scalar(f"Integer {shown} must be >= {spec.ge}")
        if spec.gt is not None and val_i <= spec.gt:
            shown = display if redact_var is not None else str(val_i)
            return _fail_scalar(f"Integer {shown} must be > {spec.gt}")
        if spec.le is not None and val_i > spec.le:
            shown = display if redact_var is not None else str(val_i)
            return _fail_scalar(f"Integer {shown} must be <= {spec.le}")
        if spec.lt is not None and val_i >= spec.lt:
            shown = display if redact_var is not None else str(val_i)
            return _fail_scalar(f"Integer {shown} must be < {spec.lt}")
        return _ScalarValidationResult(ok=True, value=val_i)

    if isinstance(spec, FloatSpec):
        if is_plain_yaml is False:
            return _fail_scalar(f"Expected unquoted number, got quoted {display}")
        if not _FLOAT_RE.fullmatch(raw):
            return _fail_scalar(f"Expected finite number, got {display}")
        try:
            val_f = float(raw)
        except (ValueError, OverflowError):
            return _fail_scalar(f"Expected finite number, got {display}")
        if not math.isfinite(val_f):
            return _fail_scalar(f"Expected finite number, got {display}")
        if spec.ge is not None and val_f < spec.ge:
            shown = display if redact_var is not None else str(val_f)
            return _fail_scalar(f"Float {shown} must be >= {spec.ge}")
        if spec.gt is not None and val_f <= spec.gt:
            shown = display if redact_var is not None else str(val_f)
            return _fail_scalar(f"Float {shown} must be > {spec.gt}")
        if spec.le is not None and val_f > spec.le:
            shown = display if redact_var is not None else str(val_f)
            return _fail_scalar(f"Float {shown} must be <= {spec.le}")
        if spec.lt is not None and val_f >= spec.lt:
            shown = display if redact_var is not None else str(val_f)
            return _fail_scalar(f"Float {shown} must be < {spec.lt}")
        return _ScalarValidationResult(ok=True, value=val_f)

    if isinstance(spec, BoolSpec):
        if is_plain_yaml is False:
            return _fail_scalar(
                f"Expected unquoted boolean 'true' or 'false', got quoted {display}"
            )
        if raw == "true":
            return _ScalarValidationResult(ok=True, value=True)
        if raw == "false":
            return _ScalarValidationResult(ok=True, value=False)
        return _fail_scalar(f"Expected lowercase 'true' or 'false', got {display}")

    if isinstance(spec, EnumSpec):
        if raw not in spec.choices:
            choices_str = ", ".join(repr(c) for c in spec.choices)
            return _fail_scalar(f"Value {display} is not one of ({choices_str})")
        return _ScalarValidationResult(ok=True, value=raw)

    if isinstance(spec, DateSpec):
        if not _DATE_RE.fullmatch(raw):
            return _fail_scalar(f"Invalid ISO date {display}: expected YYYY-MM-DD")
        try:
            return _ScalarValidationResult(ok=True, value=dt.date.fromisoformat(raw))
        except ValueError:
            return _fail_scalar(f"Invalid calendar date {display}")

    if isinstance(spec, DateTimeSpec):
        if not _DATETIME_RE.fullmatch(raw):
            return _fail_scalar(
                f"Invalid ISO datetime {display}: expected YYYY-MM-DD[T ]HH:MM[:SS[.fff]][Z|±HH:MM]"
            )
        normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        try:
            return _ScalarValidationResult(ok=True, value=dt.datetime.fromisoformat(normalized))
        except ValueError:
            return _fail_scalar(f"Invalid calendar datetime {display}")

    if isinstance(spec, PathSpec):
        redacted_msg = f"Invalid or inaccessible path {display}"
        if not raw or "\x00" in raw:
            return _fail_scalar(
                redacted_msg if redact_var is not None else f"Invalid path {display}"
            )
        try:
            p = Path(raw)
            if not p.is_absolute():
                p = (config_root / p).resolve()
            if spec.exists and not p.exists():
                if redact_var is not None:
                    return _fail_scalar(redacted_msg)
                return _fail_scalar(f"Path does not exist: {str(p)!r}")
        except (OSError, ValueError, RuntimeError):
            return _fail_scalar(
                redacted_msg if redact_var is not None else f"Invalid path {display}"
            )
        return _ScalarValidationResult(ok=True, value=p)

    assert isinstance(spec, UrlSpec)
    if (
        not raw
        or "\\" in raw
        or _WHITESPACE_RE.search(raw)
        or any(
            ord(ch) < 0x20 or ord(ch) == 0x7F or unicodedata.category(ch) in ("Cc", "Cf")
            for ch in raw
        )
    ):
        return _fail_scalar(
            f"Invalid URL {display}: must not be empty or contain whitespace, "
            "backslashes, control, or zero-width characters"
        )
    try:
        parsed = urlsplit(raw)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError:
        return _fail_scalar(f"Invalid URL {display}")
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not hostname:
        return _fail_scalar(f"Invalid URL {display}: requires http/https scheme and non-empty host")
    return _ScalarValidationResult(ok=True, value=raw)


def validate_env_default(
    spec: EnvSpec,
    config_root: Path,
    ctx: NodeContext,
) -> Diagnostic | None:
    """Validate an !env tag's default= value eagerly during schema loading."""
    if not spec.has_default:
        return None
    assert spec.default is not None
    inner_for_static = (
        spec.inner._replace(exists=False)
        if isinstance(spec.inner, PathSpec) and spec.inner.exists
        else spec.inner
    )
    res = validate_scalar_text(spec.default, inner_for_static, config_root, is_plain_yaml=None)
    if not res.ok:
        return Diagnostic(
            code=res.code,
            message=f"Invalid default value for '!env': {res.message}",
            file=ctx.file,
            line=ctx.line,
            col=ctx.col,
            key=ctx.key,
            tag=ctx.raw_tag,
            value=spec.default,
        )
    return None


def _try_resolve_env_scalar(
    var_name: str,
    spec: EnvSpec,
    config_root: Path,
    dotenv_setting: bool | str,
    dotenv_map: Mapping[str, str] | None,
) -> tuple[bool, _ScalarValidationResult | None]:
    """Lookup & validate an env scalar in a separate frame so raw_val stays off caller frames."""
    raw_val: str | None = None
    try:
        found, raw_val = lookup_env_raw(var_name, config_root, dotenv_setting, dotenv_map)
        if not found:
            return False, None
        assert raw_val is not None
        res = validate_scalar_text(
            raw_val,
            spec.inner,
            config_root,
            is_plain_yaml=None,
            redact_var=var_name,
        )
        return True, res
    finally:
        dotenv_map = None
        raw_val = None


def resolve_env_value(
    var_name: str,
    spec: EnvSpec,
    config_root: Path,
    dotenv_setting: bool | str,
    *,
    ctx: NodeContext | None = None,
    dotenv_map: Mapping[str, str] | None = None,
) -> object:
    """Resolve and validate an !env variable with zero-leak secret guarantees."""
    file = ctx.file if ctx is not None else None
    line = ctx.line if ctx is not None else None
    col = ctx.col if ctx is not None else None
    key = ctx.key if ctx is not None else None
    raw_tag = ctx.raw_tag if ctx is not None else None

    try:
        found, res = _try_resolve_env_scalar(
            var_name,
            spec,
            config_root,
            dotenv_setting,
            dotenv_map,
        )
    finally:
        dotenv_map = None
    if found:
        assert res is not None
        if res.ok:
            return res.value
        code = res.code
        message = res.message
        res = None
        err = YamtypeError(
            Diagnostic(
                code=code,
                message=message,
                file=file,
                line=line,
                col=col,
                key=key,
                tag=raw_tag,
                value=f"<${var_name}>",
            )
        )
        err.__context__ = None
        raise err from None

    if spec.has_default:
        assert spec.default is not None
        default_res = validate_scalar_text(
            spec.default,
            spec.inner,
            config_root,
            is_plain_yaml=None,
            redact_var=None,
        )
        if default_res.ok:
            return default_res.value
        err = YamtypeError(
            Diagnostic(
                code=default_res.code,
                message=default_res.message,
                file=file,
                line=line,
                col=col,
                key=key,
                tag=raw_tag,
                value=spec.default,
            )
        )
        err.__context__ = None
        raise err from None

    if spec.nullable:
        return None

    err = YamtypeError(
        Diagnostic(
            code="E005",
            message=f"Missing required environment variable '<${var_name}>'",
            file=file,
            line=line,
            col=col,
            key=key,
            tag=raw_tag,
            value=f"<${var_name}>",
        )
    )
    err.__context__ = None
    raise err from None


def validate_yaml_node(
    node: Node,
    spec: TagSpec,
    config_root: Path,
    ctx: NodeContext,
    *,
    explicit_tags: Mapping[int, str],
    in_overlay: bool,
    diagnostics: list[Diagnostic],
    mapping_factory: Callable[[dict[object, object]], object] = dict,
    check_self_tag: bool = False,
) -> object:
    """Validate a ruamel.yaml Node against a TagSpec, appending diagnostics on failure."""
    if getattr(node, "_yamtype_alias", False):
        return None
    line, col = node_pos(node)

    if check_self_tag and id(node) in explicit_tags:
        found_tag = explicit_tags[id(node)]
        code = "E008" if in_overlay else "E003"
        msg = (
            f"Tags are not allowed in overlay files: found {found_tag!r}"
            if in_overlay
            else f"Unexpected explicit tag {found_tag!r} inside typed container"
        )
        diagnostics.append(
            Diagnostic(
                code=code,
                message=msg,
                file=ctx.file,
                line=line,
                col=col,
                key=ctx.key,
                tag=found_tag,
            )
        )
        return None

    if isinstance(spec, EnvSpec):
        # Overlay literal override of an !env key validates directly against spec.inner
        effective = _with_nullable(spec.inner, spec.nullable)
        return validate_yaml_node(
            node,
            effective,
            config_root,
            ctx,
            explicit_tags=explicit_tags,
            in_overlay=in_overlay,
            diagnostics=diagnostics,
            mapping_factory=mapping_factory,
            check_self_tag=False,
        )

    # Strict null check for any ScalarNode
    if isinstance(node, ScalarNode):
        raw_val = scalar_value(node)
        style = node_style(node)
        if style is None and raw_val == "":
            diagnostics.append(
                Diagnostic(
                    code="E002",
                    message=(
                        "Empty/blank scalar value is not allowed; "
                        "use explicit 'null' or '~' for nullable tags, or '\"\"' for empty string"
                    ),
                    file=ctx.file,
                    line=line,
                    col=col,
                    key=ctx.key,
                    tag=ctx.raw_tag,
                    value="",
                )
            )
            return None
        if style is None and raw_val in ("null", "~"):
            if spec.nullable:
                return None
            diagnostics.append(
                Diagnostic(
                    code="E002",
                    message="Null value is not allowed for non-nullable tag",
                    file=ctx.file,
                    line=line,
                    col=col,
                    key=ctx.key,
                    tag=ctx.raw_tag,
                    value=raw_val,
                )
            )
            return None

    if isinstance(spec, ListSpec):
        if not isinstance(node, SequenceNode):
            diagnostics.append(
                Diagnostic(
                    code="E002",
                    message="Expected YAML sequence for '!list'",
                    file=ctx.file,
                    line=line,
                    col=col,
                    key=ctx.key,
                    tag=ctx.raw_tag,
                )
            )
            return None
        items_nodes = sequence_items(node)
        if spec.min_len is not None and len(items_nodes) < spec.min_len:
            diagnostics.append(
                Diagnostic(
                    code="E002",
                    message=f"List has {len(items_nodes)} items, expected >= {spec.min_len}",
                    file=ctx.file,
                    line=line,
                    col=col,
                    key=ctx.key,
                    tag=ctx.raw_tag,
                )
            )
        if spec.max_len is not None and len(items_nodes) > spec.max_len:
            diagnostics.append(
                Diagnostic(
                    code="E002",
                    message=f"List has {len(items_nodes)} items, expected <= {spec.max_len}",
                    file=ctx.file,
                    line=line,
                    col=col,
                    key=ctx.key,
                    tag=ctx.raw_tag,
                )
            )
        out_items: list[object] = []
        for idx, item_node in enumerate(items_nodes):
            item_key = f"{ctx.key}[{idx}]" if ctx.key is not None else f"[{idx}]"
            item_ctx = NodeContext(
                file=ctx.file,
                line=line,
                col=col,
                key=item_key,
                raw_tag=ctx.raw_tag,
            )
            out_items.append(
                validate_yaml_node(
                    item_node,
                    spec.item,
                    config_root,
                    item_ctx,
                    explicit_tags=explicit_tags,
                    in_overlay=in_overlay,
                    diagnostics=diagnostics,
                    mapping_factory=mapping_factory,
                    check_self_tag=True,
                )
            )
        return tuple(out_items)

    if isinstance(spec, DictSpec):
        if not isinstance(node, MappingNode):
            diagnostics.append(
                Diagnostic(
                    code="E002",
                    message="Expected YAML mapping for '!dict'",
                    file=ctx.file,
                    line=line,
                    col=col,
                    key=ctx.key,
                    tag=ctx.raw_tag,
                )
            )
            return None
        pairs = mapping_pairs(node)
        seen_coerced: set[object] = set()
        out_dict: dict[object, object] = {}
        skipped_entries = False

        for k_node, v_node in pairs:
            if getattr(k_node, "_yamtype_alias", False):
                skipped_entries = True
                continue
            k_line, k_col = node_pos(k_node)
            if (
                isinstance(k_node, ScalarNode)
                and node_style(k_node) is None
                and scalar_value(k_node) == "<<"
            ):
                diagnostics.append(
                    Diagnostic(
                        code="E011",
                        message="YAML merge key '<<' is not supported",
                        file=ctx.file,
                        line=k_line,
                        col=k_col,
                        key=ctx.key,
                        tag=ctx.raw_tag,
                        value="<<",
                    )
                )
                skipped_entries = True
                continue

            k_ctx = NodeContext(
                file=ctx.file,
                line=k_line,
                col=k_col,
                key=ctx.key,
                raw_tag=ctx.raw_tag,
            )
            before_k = len(diagnostics)
            coerced_k = validate_yaml_node(
                k_node,
                spec.key,
                config_root,
                k_ctx,
                explicit_tags=explicit_tags,
                in_overlay=in_overlay,
                diagnostics=diagnostics,
                mapping_factory=mapping_factory,
                check_self_tag=True,
            )
            if len(diagnostics) > before_k:
                skipped_entries = True
                continue

            if coerced_k in seen_coerced:
                diagnostics.append(
                    Diagnostic(
                        code="E009",
                        message=f"Duplicate key {coerced_k!r} in '!dict' mapping",
                        file=ctx.file,
                        line=k_line,
                        col=k_col,
                        key=f"{ctx.key}.{coerced_k}" if ctx.key else str(coerced_k),
                        tag=ctx.raw_tag,
                        value=str(coerced_k),
                    )
                )
                skipped_entries = True
                continue
            seen_coerced.add(coerced_k)

            v_key = f"{ctx.key}[{coerced_k!r}]" if ctx.key is not None else f"[{coerced_k!r}]"
            v_ctx = NodeContext(
                file=ctx.file,
                line=k_line,
                col=k_col,
                key=v_key,
                raw_tag=ctx.raw_tag,
            )
            coerced_v = validate_yaml_node(
                v_node,
                spec.value,
                config_root,
                v_ctx,
                explicit_tags=explicit_tags,
                in_overlay=in_overlay,
                diagnostics=diagnostics,
                mapping_factory=mapping_factory,
                check_self_tag=True,
            )
            out_dict[coerced_k] = coerced_v

        if spec.min_len is not None and not skipped_entries and len(out_dict) < spec.min_len:
            diagnostics.append(
                Diagnostic(
                    code="E002",
                    message=f"Dict has {len(out_dict)} entries, expected >= {spec.min_len}",
                    file=ctx.file,
                    line=line,
                    col=col,
                    key=ctx.key,
                    tag=ctx.raw_tag,
                )
            )
        if spec.max_len is not None and len(out_dict) > spec.max_len:
            diagnostics.append(
                Diagnostic(
                    code="E002",
                    message=f"Dict has {len(out_dict)} entries, expected <= {spec.max_len}",
                    file=ctx.file,
                    line=line,
                    col=col,
                    key=ctx.key,
                    tag=ctx.raw_tag,
                )
            )
        return mapping_factory(out_dict)

    # ScalarSpec
    if not isinstance(node, ScalarNode):
        diagnostics.append(
            Diagnostic(
                code="E002",
                message=f"Expected YAML scalar value for {ctx.raw_tag or type(spec).__name__}",
                file=ctx.file,
                line=line,
                col=col,
                key=ctx.key,
                tag=ctx.raw_tag,
            )
        )
        return None

    raw_val = scalar_value(node)
    style = node_style(node)
    res = validate_scalar_text(
        raw_val,
        spec,
        config_root,
        is_plain_yaml=(style is None),
        redact_var=None,
    )
    if not res.ok:
        diagnostics.append(
            Diagnostic(
                code=res.code,
                message=res.message,
                file=ctx.file,
                line=line,
                col=col,
                key=ctx.key,
                tag=ctx.raw_tag,
                value=raw_val,
            )
        )
        return None
    return res.value
