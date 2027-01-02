from __future__ import annotations

import datetime as dt
import hashlib
import math
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple, cast
from urllib.parse import SplitResult, urlsplit

from ruamel.yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from ._env import (
    check_not_symlink_loop,
    dotenv_file_signature,
    has_control_or_format_char,
    is_existing_non_dir,
    is_valid_env_var_name,
    lookup_dotenv_raw_with_sig,
)
from ._grammar import (
    FLOAT_RE,
    FLOAT_UNDERSCORE_RE,
    INT_RE,
    INT_UNDERSCORE_RE,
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
    raise_yamtype_error,
)

_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_DATETIME_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ](?:[01][0-9]|2[0-3]):[0-5][0-9]"
    r"(?::[0-5][0-9](?:\.[0-9]+)?)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?$"
)
_WHITESPACE_RE = re.compile(r"\s")


class NodeContext(NamedTuple):
    """Location metadata for diagnostics."""

    file: str | None
    line: int | None
    col: int | None
    key: str | None
    raw_tag: str | None

    def diag(
        self,
        code: str,
        message: str,
        *,
        value: str | None = None,
    ) -> Diagnostic:
        return Diagnostic(
            code=code,
            message=message,
            file=self.file,
            line=self.line,
            col=self.col,
            key=self.key,
            tag=self.raw_tag,
            value=value,
        )


def overlay_tag_diagnostic(
    tag: str,
    *,
    file: str | None,
    line: int | None,
    col: int | None,
    key: str | None = None,
) -> Diagnostic:
    """Construct the standard E008 diagnostic for explicit tags inside overlay files."""
    return Diagnostic(
        code="E008",
        message=f"Tags are not allowed in overlay files: found {tag!r}",
        file=file,
        line=line,
        col=col,
        key=key,
        tag=tag,
    )


def merge_key_diagnostic(
    *,
    file: str | None,
    line: int | None,
    col: int | None,
    key: str | None = None,
    tag: str | None = None,
) -> Diagnostic:
    """Construct the standard E011 diagnostic for unsupported YAML '<<' merge keys."""
    return Diagnostic(
        code="E011",
        message="YAML merge key '<<' is not supported",
        file=file,
        line=line,
        col=col,
        key=key,
        tag=tag,
        value="<<",
    )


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


def _check_numeric_bounds(
    val: int | float,
    spec: IntSpec | FloatSpec,
    type_label: str,
    shown: str,
) -> _ScalarValidationResult | None:
    try:
        if spec.ge is not None and val < spec.ge:
            return _fail_scalar(f"{type_label} {shown} must be >= {spec.ge}")
        if spec.gt is not None and val <= spec.gt:
            return _fail_scalar(f"{type_label} {shown} must be > {spec.gt}")
        if spec.le is not None and val > spec.le:
            return _fail_scalar(f"{type_label} {shown} must be <= {spec.le}")
        if spec.lt is not None and val >= spec.lt:
            return _fail_scalar(f"{type_label} {shown} must be < {spec.lt}")
        return None
    finally:
        val = 0


def validate_env_var_name(
    node: Node,
    ctx: NodeContext,
) -> tuple[str | None, Diagnostic | None]:
    """Validate that a YAML node for !env is a valid environment variable name."""
    line, col = node_pos(node)
    pos_ctx = ctx._replace(line=line, col=col)
    if not isinstance(node, ScalarNode):
        return None, pos_ctx.diag(
            "E002",
            "Expected scalar environment variable name for '!env'",
        )
    raw_val = scalar_value(node)
    style = node_style(node)
    if style is None and raw_val == "":
        return None, pos_ctx.diag(
            "E002",
            "Empty scalar is not allowed for '!env'; specify an environment variable name",
            value="",
        )
    if style is None and raw_val in ("null", "~"):
        return None, pos_ctx.diag(
            "E002",
            "Null is not a valid environment variable name for '!env'",
            value=raw_val,
        )
    if not is_valid_env_var_name(raw_val):
        return None, pos_ctx.diag(
            "E002",
            f"Invalid environment variable name {raw_val!r}",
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
    try:
        display = f"<${redact_var}>" if redact_var is not None else repr(raw)
        val_i: int | None = None
        val_f: float | None = None
        normalized: str | None = None
        p: Path | None = None
        raw_target: Path | None = None
        parsed: SplitResult | None = None
        hostname: str | None = None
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
            if not INT_RE.fullmatch(raw):
                if redact_var is None and INT_UNDERSCORE_RE.fullmatch(raw):
                    return _fail_scalar(
                        f"Expected base-10 integer, got {display} "
                        "(YAML 1.2 integers do not allow '_' separators)"
                    )
                if redact_var is None and ("e" in raw or "E" in raw) and FLOAT_RE.fullmatch(raw):
                    return _fail_scalar(
                        f"Expected base-10 integer, got {display} "
                        "(scientific notation is only valid on '!float')"
                    )
                return _fail_scalar(f"Expected base-10 integer, got {display}")
            val_i = int(raw)
            shown = display if redact_var is not None else str(val_i)
            bound_err = _check_numeric_bounds(val_i, spec, "Integer", shown)
            if bound_err is not None:
                return bound_err
            return _ScalarValidationResult(ok=True, value=val_i)

        if isinstance(spec, FloatSpec):
            if is_plain_yaml is False:
                return _fail_scalar(f"Expected unquoted number, got quoted {display}")
            if not FLOAT_RE.fullmatch(raw):
                if redact_var is None and "_" in raw and FLOAT_UNDERSCORE_RE.fullmatch(raw):
                    return _fail_scalar(
                        f"Expected finite number, got {display} "
                        "(YAML 1.2 numbers do not allow '_' separators)"
                    )
                return _fail_scalar(f"Expected finite number, got {display}")
            val_f = float(raw)
            if not math.isfinite(val_f):
                return _fail_scalar(f"Expected finite number, got {display}")
            shown = display if redact_var is not None else str(val_f)
            bound_err = _check_numeric_bounds(val_f, spec, "Float", shown)
            if bound_err is not None:
                return bound_err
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
            return _ScalarValidationResult(ok=True, value=dt.date.fromisoformat(raw))

        if isinstance(spec, DateTimeSpec):
            if not _DATETIME_RE.fullmatch(raw):
                return _fail_scalar(
                    f"Invalid ISO datetime {display}: "
                    "expected YYYY-MM-DD[T ]HH:MM[:SS[.fff]][Z|±HH:MM]"
                )
            normalized = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
            return _ScalarValidationResult(ok=True, value=dt.datetime.fromisoformat(normalized))

        if isinstance(spec, PathSpec):
            redacted_msg = f"Invalid or inaccessible path {display}"
            if not raw or "\x00" in raw:
                return _fail_scalar(
                    redacted_msg if redact_var is not None else f"Invalid path {display}"
                )
            if raw == "~" or raw.startswith(("~/", "~\\")):
                return _fail_scalar(
                    redacted_msg
                    if redact_var is not None
                    else (
                        f"Path {display} starts with '~', which is not expanded "
                        "(use a project-relative path, an absolute path, or '!env(path)')"
                    )
                )
            p = Path(raw)
            if not p.is_absolute():
                raw_target = config_root / p
                check_not_symlink_loop(raw_target)
                p = raw_target.resolve()
            check_not_symlink_loop(p)
            if spec.exists and not p.exists():
                if redact_var is not None:
                    return _fail_scalar(redacted_msg)
                return _fail_scalar(f"Path does not exist: {str(p)!r}")
            return _ScalarValidationResult(ok=True, value=p)

        assert isinstance(spec, UrlSpec)
        if not raw or "\\" in raw or _WHITESPACE_RE.search(raw) or has_control_or_format_char(raw):
            return _fail_scalar(
                f"Invalid URL {display}: must not be empty or contain whitespace, "
                "backslashes, control, or zero-width characters"
            )
        parsed = urlsplit(raw)
        hostname = parsed.hostname
        _ = parsed.port
        allowed_schemes = "/".join(spec.schemes)
        path_only_schemes = ("sqlite", "duckdb", "file")
        if parsed.scheme not in spec.schemes:
            if all(s in path_only_schemes for s in spec.schemes):
                suffix = " and non-empty path"
            elif all(s not in path_only_schemes for s in spec.schemes):
                suffix = " and non-empty host"
            else:
                suffix = ""
            return _fail_scalar(f"Invalid URL {display}: requires {allowed_schemes} scheme{suffix}")
        if parsed.scheme in ("sqlite", "duckdb"):
            if not ((parsed.netloc and hostname) or parsed.path.strip("/")):
                return _fail_scalar(
                    f"Invalid URL {display}: requires {allowed_schemes} scheme and non-empty path"
                )
        elif parsed.scheme == "file":
            if not ((parsed.netloc and hostname) or parsed.path):
                return _fail_scalar(
                    f"Invalid URL {display}: requires {allowed_schemes} scheme and non-empty path"
                )
        elif not parsed.netloc or not hostname:
            return _fail_scalar(
                f"Invalid URL {display}: requires {allowed_schemes} scheme and non-empty host"
            )
        return _ScalarValidationResult(ok=True, value=raw)
    except (ValueError, OverflowError, OSError, RuntimeError) as exc:
        shown_err = f"<${redact_var}>" if redact_var is not None else repr(raw)
        if isinstance(spec, IntSpec) and isinstance(exc, ValueError):
            return _fail_scalar(f"Integer {shown_err} is out of convertible range")
        if isinstance(spec, FloatSpec) and isinstance(exc, (ValueError, OverflowError)):
            return _fail_scalar(f"Expected finite number, got {shown_err}")
        if isinstance(spec, DateSpec) and isinstance(exc, ValueError):
            return _fail_scalar(f"Invalid calendar date {shown_err}")
        if isinstance(spec, DateTimeSpec) and isinstance(exc, ValueError):
            return _fail_scalar(f"Invalid calendar datetime {shown_err}")
        if isinstance(spec, PathSpec):
            if redact_var is not None:
                return _fail_scalar(f"Invalid or inaccessible path {shown_err}")
            return _fail_scalar(f"Invalid path {shown_err}")
        if isinstance(spec, UrlSpec) and isinstance(exc, ValueError):
            return _fail_scalar(f"Invalid URL {shown_err}")
        raise
    finally:
        if redact_var is not None:
            raw = ""
            val_i = val_f = normalized = p = raw_target = parsed = hostname = None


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
        return ctx.diag(
            res.code,
            f"Invalid default value for '!env': {res.message}",
            value=spec.default,
        )
    return None


def _hash_env_raw(raw_val: str) -> bytes:
    """Hash a raw env value into a one-way digest without leaving raw_val on caller frames."""
    try:
        return hashlib.sha256(raw_val.encode("utf-8", errors="surrogatepass")).digest()
    finally:
        raw_val = ""


def current_env_fingerprint(
    var_name: str,
    config_root: Path,
    dotenv_setting: bool | str,
) -> tuple[object, ...] | None:
    """Return a secret-free fingerprint for the current env source of var_name, or None."""
    raw_val: str | None = None
    try:
        raw_val = os.environ.get(var_name)
        if raw_val is not None:
            return ("env", _hash_env_raw(raw_val))
        raw_flag = os.environ.get("YAMTYPE_DOTENV")
        sig = dotenv_file_signature(config_root, dotenv_setting, raw_flag=raw_flag)
        if sig is None:
            return None
        return ("fallback", raw_flag, sig)
    finally:
        raw_val = None


def _validate_env_raw_val(
    raw_val: str,
    var_name: str,
    spec: EnvSpec,
    config_root: Path,
) -> _ScalarValidationResult:
    """Validate an env var's raw string value, handling empty-string semantics safely."""
    res: _ScalarValidationResult | None = None
    try:
        if raw_val == "":
            if spec.nullable and not (isinstance(spec.inner, StrSpec) and spec.inner.min_len == 0):
                return _ScalarValidationResult(ok=True, value=None)
            res = validate_scalar_text(
                raw_val,
                spec.inner,
                config_root,
                is_plain_yaml=None,
                redact_var=var_name,
            )
            if not res.ok:
                if spec.has_default:
                    if isinstance(spec.inner, StrSpec):
                        return _fail_scalar(
                            f"Environment variable <${var_name}> is set to an empty string '', "
                            f"overriding default={spec.default!r} "
                            f"(unset {var_name!r} to use default, or use '!env(str(min=0))' "
                            "to allow empty strings)"
                        )
                    return _fail_scalar(
                        f"Environment variable <${var_name}> is set to an empty string '', "
                        f"overriding default={spec.default!r} "
                        f"(unset {var_name!r} to use default, or use '!env(...)?' "
                        "to treat empty as None)"
                    )
                if isinstance(spec.inner, StrSpec) and spec.inner.min_len == 1:
                    return _fail_scalar(
                        f"String <${var_name}> is shorter than minimum length 1 "
                        "(empty string '' is rejected by default; use '!env(str(min=0))' "
                        "to allow empty strings or '!env(str)?' to treat empty as None)"
                    )
            return res
        return validate_scalar_text(
            raw_val,
            spec.inner,
            config_root,
            is_plain_yaml=None,
            redact_var=var_name,
        )
    finally:
        raw_val = ""
        res = None


def _try_resolve_env_scalar(
    var_name: str,
    spec: EnvSpec,
    config_root: Path,
    dotenv_setting: bool | str,
    dotenv_map: Mapping[str, str] | None,
) -> tuple[bool, _ScalarValidationResult | None, tuple[object, ...] | None]:
    """Lookup & validate an env scalar in a separate frame so raw_val stays off caller frames."""
    raw_val: str | None = None
    res: _ScalarValidationResult | None = None
    try:
        raw_val = os.environ.get(var_name)
        if raw_val is not None:
            res = _validate_env_raw_val(raw_val, var_name, spec, config_root)
            fp: tuple[object, ...] | None = ("env", _hash_env_raw(raw_val)) if res.ok else None
            return True, res, fp

        found, raw_val, fp = lookup_dotenv_raw_with_sig(
            var_name,
            config_root,
            dotenv_setting,
            dotenv_map,
        )
        if not found:
            return False, None, fp
        assert raw_val is not None
        res = _validate_env_raw_val(raw_val, var_name, spec, config_root)
        return True, res, fp if res.ok else None
    finally:
        dotenv_map = raw_val = res = None


def resolve_env_with_fingerprint(
    var_name: str,
    spec: EnvSpec,
    config_root: Path,
    dotenv_setting: bool | str,
    *,
    ctx: NodeContext | None = None,
    dotenv_map: Mapping[str, str] | None = None,
) -> tuple[object, tuple[object, ...] | None]:
    """Resolve and validate an !env variable, returning (value, secret-free fingerprint)."""
    base_ctx = ctx if ctx is not None else NodeContext(None, None, None, None, None)
    res: _ScalarValidationResult | None = None
    try:
        found, res, fingerprint = _try_resolve_env_scalar(
            var_name,
            spec,
            config_root,
            dotenv_setting,
            dotenv_map,
        )
        dotenv_map = None
        if found:
            assert res is not None
            if res.ok:
                return res.value, fingerprint
            code = res.code
            message = res.message
            res = None
            fingerprint = None
            raise_yamtype_error(base_ctx.diag(code, message, value=f"<${var_name}>"))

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
                return default_res.value, fingerprint
            fingerprint = None
            raise_yamtype_error(
                base_ctx.diag(default_res.code, default_res.message, value=spec.default)
            )

        if spec.nullable:
            return None, fingerprint

        fingerprint = None
        dotenv_hint = ""
        if (
            dotenv_setting is False
            and os.environ.get("YAMTYPE_DOTENV") is None
            and is_existing_non_dir(config_root / ".env")
        ):
            dotenv_hint = (
                " (note: '.env' exists in project root, but dotenv loading is disabled; "
                "set YAMTYPE_DOTENV=1 or dotenv = true for local dev)"
            )
        raise_yamtype_error(
            base_ctx.diag(
                "E005",
                f"Missing required environment variable {var_name!r}{dotenv_hint}",
                value=var_name,
            )
        )
    finally:
        dotenv_map = res = None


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
    val: object = None
    try:
        val, _ = resolve_env_with_fingerprint(
            var_name,
            spec,
            config_root,
            dotenv_setting,
            ctx=ctx,
            dotenv_map=dotenv_map,
        )
        return val
    finally:
        dotenv_map = val = None


def validate_yaml_node(
    node: Node,
    spec: TagSpec,
    config_root: Path,
    ctx: NodeContext,
    *,
    explicit_tags: Mapping[int, str],
    in_overlay: bool,
    diagnostics: list[Diagnostic],
    check_self_tag: bool = False,
    redact_var: str | None = None,
) -> object:
    """Validate a ruamel.yaml Node against a TagSpec, appending diagnostics on failure."""
    if getattr(node, "_yamtype_alias", False):
        return None
    line, col = node_pos(node)

    def _fail(
        message: str,
        *,
        code: str = "E002",
        at_line: int | None = line,
        at_col: int | None = col,
        key: str | None = ctx.key,
        tag: str | None = ctx.raw_tag,
        value: str | None = None,
    ) -> None:
        diagnostics.append(
            Diagnostic(
                code=code,
                message=message,
                file=ctx.file,
                line=at_line,
                col=at_col,
                key=key,
                tag=tag,
                value=value,
            )
        )

    if check_self_tag and id(node) in explicit_tags:
        found_tag = explicit_tags[id(node)]
        if in_overlay:
            diagnostics.append(
                overlay_tag_diagnostic(
                    found_tag,
                    file=ctx.file,
                    line=line,
                    col=col,
                    key=ctx.key,
                )
            )
        else:
            _fail(
                f"Unexpected explicit tag {found_tag!r} inside typed container",
                code="E003",
                tag=found_tag,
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
            check_self_tag=False,
            redact_var=redact_var,
        )

    # Strict null check for any ScalarNode
    if isinstance(node, ScalarNode):
        style = node_style(node)
        if style is None:
            plain_val: str | None = None
            try:
                plain_val = scalar_value(node)
                if plain_val == "":
                    _fail(
                        "Empty/blank scalar value is not allowed; "
                        "use explicit 'null' or '~' for nullable tags, or '\"\"' for empty string",
                        value="",
                    )
                    return None
                if plain_val in ("null", "~"):
                    if spec.nullable:
                        return None
                    _fail("Null value is not allowed for non-nullable tag", value=plain_val)
                    return None
                if plain_val in ("NULL", "Null"):
                    if spec.nullable:
                        if isinstance(spec, StrSpec):
                            _fail(
                                f"Unquoted {plain_val!r} is not allowed on nullable string tag; "
                                "use lowercase 'null' or '~' for null, or quote "
                                f"'\"{plain_val}\"' for a literal string",
                                value=plain_val,
                            )
                        else:
                            _fail(
                                f"Unquoted {plain_val!r} is not a valid null literal; "
                                "use lowercase 'null' or '~' for null",
                                value=plain_val,
                            )
                        return None
                    if isinstance(spec, StrSpec):
                        _fail(
                            f"Unquoted {plain_val!r} is ambiguous as a YAML 1.2 null literal; "
                            f"quote '\"{plain_val}\"' for a literal string "
                            "(or use '!str? null' for null)",
                            value=plain_val,
                        )
                        return None
            finally:
                if redact_var is not None:
                    plain_val = None

    if isinstance(spec, ListSpec):
        if not isinstance(node, SequenceNode):
            _fail("Expected YAML sequence for '!list'")
            return None
        items_nodes = sequence_items(node)
        if spec.min_len is not None and len(items_nodes) < spec.min_len:
            _fail(f"List has {len(items_nodes)} items, expected >= {spec.min_len}")
        if spec.max_len is not None and len(items_nodes) > spec.max_len:
            _fail(f"List has {len(items_nodes)} items, expected <= {spec.max_len}")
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
                    check_self_tag=True,
                )
            )
        return out_items

    if isinstance(spec, DictSpec):
        if not isinstance(node, MappingNode):
            _fail("Expected YAML mapping for '!dict'")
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
                    merge_key_diagnostic(
                        file=ctx.file,
                        line=k_line,
                        col=k_col,
                        key=ctx.key,
                        tag=ctx.raw_tag,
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
                check_self_tag=True,
            )
            if len(diagnostics) > before_k:
                skipped_entries = True
                continue

            if coerced_k in seen_coerced:
                _fail(
                    f"Duplicate key {coerced_k!r} in '!dict' mapping",
                    code="E009",
                    at_line=k_line,
                    at_col=k_col,
                    key=f"{ctx.key}.{coerced_k}" if ctx.key else str(coerced_k),
                    value=str(coerced_k),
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
                check_self_tag=True,
            )
            out_dict[coerced_k] = coerced_v

        if spec.min_len is not None and not skipped_entries and len(out_dict) < spec.min_len:
            _fail(f"Dict has {len(out_dict)} entries, expected >= {spec.min_len}")
        if spec.max_len is not None and len(out_dict) > spec.max_len:
            _fail(f"Dict has {len(out_dict)} entries, expected <= {spec.max_len}")
        return out_dict

    # ScalarSpec
    if not isinstance(node, ScalarNode):
        _fail(f"Expected YAML scalar value for {ctx.raw_tag or type(spec).__name__}")
        return None

    raw_val: str | None = None
    style = node_style(node)
    try:
        raw_val = scalar_value(node)
        res = validate_scalar_text(
            raw_val,
            spec,
            config_root,
            is_plain_yaml=(style is None),
            redact_var=redact_var,
        )
        if not res.ok:
            shown = raw_val if redact_var is None else f"<${redact_var}>"
            _fail(res.message, code=res.code, value=shown)
            return None
        return res.value
    finally:
        if redact_var is not None:
            raw_val = None
