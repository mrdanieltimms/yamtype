from __future__ import annotations

import math
import re
from collections.abc import Callable
from typing import NamedTuple, NoReturn, TypeAlias, TypeVar
from urllib.parse import unquote

_NumT = TypeVar("_NumT", int, float)

_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
INT_RE = re.compile(r"^[+-]?[0-9]+$")
FLOAT_RE = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$")
_DIGITS_UNDERSCORE = r"[0-9]+(?:_[0-9]+)*"
INT_UNDERSCORE_RE = re.compile(r"^[+-]?[0-9]+(?:_[0-9]+)+$")
FLOAT_UNDERSCORE_RE = re.compile(
    rf"^[+-]?(?:{_DIGITS_UNDERSCORE}(?:\.(?:{_DIGITS_UNDERSCORE})?)?|\.{_DIGITS_UNDERSCORE})"
    rf"(?:[eE][+-]?{_DIGITS_UNDERSCORE})?$"
)
_FORBIDDEN_TAG_CHARS = frozenset(" \t\r\n,[]{}!")
_ENUM_FORBIDDEN_CHARS = frozenset(" \t\r\n,[]{}();=!")
_TAG_NAME_RE = re.compile(r"[a-z]+")
MAX_TAG_DEPTH = 64


class Diagnostic(NamedTuple):
    """Structured validation or configuration diagnostic."""

    code: str
    message: str
    file: str | None = None
    line: int | None = None
    col: int | None = None
    key: str | None = None
    tag: str | None = None
    value: str | None = None

    def format_human(self) -> str:
        loc_parts: list[str] = []
        if self.file is not None:
            loc = self.file
            if self.line is not None:
                loc = f"{loc}:{self.line}"
                if self.col is not None:
                    loc = f"{loc}:{self.col}"
            loc_parts.append(loc)
        if self.key is not None:
            loc_parts.append(self.key)
        prefix = f"[{self.code}]"
        if loc_parts:
            return f"{prefix} {' '.join(loc_parts)}: {self.message}"
        return f"{prefix} {self.message}"

    def to_dict(self) -> dict[str, str | int | None]:
        return {
            "code": self.code,
            "message": self.message,
            "file": self.file,
            "line": self.line,
            "col": self.col,
            "key": self.key,
            "tag": self.tag,
            "value": self.value,
        }


class YamtypeError(ValueError):
    """Raised when configuration loading, validation, or env resolution fails."""

    def __init__(self, diagnostics: tuple[Diagnostic, ...] | Diagnostic) -> None:
        if isinstance(diagnostics, Diagnostic):
            diagnostics = (diagnostics,)
        self.diagnostics: tuple[Diagnostic, ...] = diagnostics
        super().__init__("\n".join(d.format_human() for d in diagnostics))

    def __reduce__(self) -> tuple[type[YamtypeError], tuple[tuple[Diagnostic, ...]]]:
        return (YamtypeError, (self.diagnostics,))


def raise_yamtype_error(diagnostics: tuple[Diagnostic, ...] | Diagnostic) -> NoReturn:
    """Raise YamtypeError with cleared exception context so caller chains never leak."""
    err = YamtypeError(diagnostics)
    err.__context__ = None
    raise err from None


class TagParseError(ValueError):
    """Internal parse error for invalid !tag syntax (mapped to E003)."""


class StrSpec(NamedTuple):
    min_len: int | None = None
    max_len: int | None = None
    nullable: bool = False


class IntSpec(NamedTuple):
    ge: int | None = None
    gt: int | None = None
    le: int | None = None
    lt: int | None = None
    nullable: bool = False


class FloatSpec(NamedTuple):
    ge: float | None = None
    gt: float | None = None
    le: float | None = None
    lt: float | None = None
    nullable: bool = False


class BoolSpec(NamedTuple):
    nullable: bool = False


class EnumSpec(NamedTuple):
    choices: tuple[str, ...]
    nullable: bool = False


class DateSpec(NamedTuple):
    nullable: bool = False


class DateTimeSpec(NamedTuple):
    nullable: bool = False


class PathSpec(NamedTuple):
    exists: bool = False
    nullable: bool = False


_URL_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*$")


class UrlSpec(NamedTuple):
    schemes: tuple[str, ...] = ("http", "https")
    nullable: bool = False


class ListSpec(NamedTuple):
    item: TagSpec
    min_len: int | None = None
    max_len: int | None = None
    nullable: bool = False


class DictSpec(NamedTuple):
    key: ScalarSpec
    value: TagSpec
    min_len: int | None = None
    max_len: int | None = None
    nullable: bool = False


class EnvSpec(NamedTuple):
    inner: ScalarSpec
    has_default: bool = False
    default: str | None = None
    nullable: bool = False


ScalarSpec: TypeAlias = (
    StrSpec
    | IntSpec
    | FloatSpec
    | BoolSpec
    | EnumSpec
    | DateSpec
    | DateTimeSpec
    | PathSpec
    | UrlSpec
)
TagSpec: TypeAlias = ScalarSpec | ListSpec | DictSpec | EnvSpec


def parse_tag(raw: str) -> TagSpec:
    """Parse a YAML !tag string into a typed TagSpec IR record."""
    if not raw.startswith("!") or len(raw) < 2:
        raise TagParseError(f"Invalid tag {raw!r}: must start with '!'")
    if raw.startswith(("!!", "!<")):
        raise TagParseError(f"Unsupported YAML tag {raw!r}: use yamtype !tags")
    body = raw[1:]
    for ch in body:
        if ch in _FORBIDDEN_TAG_CHARS:
            raise TagParseError(f"Invalid character {ch!r} in tag {raw!r}")
    spec, end = _parse_expr(
        body,
        0,
        allow_env=True,
        allow_containers=True,
        allow_nullable=True,
        depth=0,
    )
    if end != len(body):
        raise TagParseError(f"Unexpected trailing characters {body[end:]!r} in tag {raw!r}")
    return spec


def _parse_expr(
    text: str,
    pos: int,
    *,
    allow_env: bool,
    allow_containers: bool,
    allow_nullable: bool,
    depth: int,
    container_context: str = "",
) -> tuple[TagSpec, int]:
    if depth > MAX_TAG_DEPTH:
        raise TagParseError(f"Tag nesting depth exceeds maximum of {MAX_TAG_DEPTH}")
    match = _TAG_NAME_RE.match(text, pos)
    if match is None:
        raise TagParseError(f"Expected tag name at position {pos} in {text!r}")
    name = match.group(0)
    pos = match.end()

    args: tuple[str, ...] | None = None
    if pos < len(text) and text[pos] == "(":
        args, pos = _extract_args(text, pos, base_depth=depth, tag_name=name)

    nullable = False
    if pos < len(text) and text[pos] == "?":
        if not allow_nullable:
            raise TagParseError(f"Nullable '?' modifier is not allowed on inner type {name!r}")
        nullable = True
        pos += 1

    spec = _build_spec(
        name,
        args,
        nullable=nullable,
        allow_env=allow_env,
        allow_containers=allow_containers,
        depth=depth,
        container_context=container_context,
    )
    return spec, pos


def _extract_args(
    text: str,
    open_pos: int,
    *,
    base_depth: int = 0,
    tag_name: str = "",
) -> tuple[tuple[str, ...], int]:
    """Extract semicolon-separated top-level arguments inside balanced parentheses."""
    assert text[open_pos] == "("
    depth = 0
    args: list[str] = []
    start = open_pos + 1
    i = open_pos + 1
    n = len(text)
    bound_hint = (
        f" (hint: use named bounds like '!{tag_name}(ge=0)' or '!{tag_name}(le=1)' "
        "for one-sided limits)"
        if tag_name in ("int", "float")
        else ""
    )

    while i < n:
        ch = text[i]
        if ch == "(":
            depth += 1
            if base_depth + depth > MAX_TAG_DEPTH:
                raise TagParseError(f"Tag nesting depth exceeds maximum of {MAX_TAG_DEPTH}")
        elif ch == ")":
            if depth == 0:
                part = text[start:i]
                if not part:
                    if not args:
                        raise TagParseError(f"Empty parameter list '()' in {text!r}")
                    raise TagParseError(f"Empty trailing parameter in {text!r}{bound_hint}")
                args.append(part)
                return tuple(args), i + 1
            depth -= 1
        elif ch == ";" and depth == 0:
            part = text[start:i]
            if not part:
                raise TagParseError(f"Empty parameter before ';' in {text!r}{bound_hint}")
            args.append(part)
            start = i + 1
        i += 1

    raise TagParseError(
        f"Unclosed '(' in {text!r} (yamtype tags use ';' instead of ',' and cannot contain spaces)"
    )


def _build_spec(
    name: str,
    args: tuple[str, ...] | None,
    *,
    nullable: bool,
    allow_env: bool,
    allow_containers: bool,
    depth: int,
    container_context: str = "",
) -> TagSpec:
    if name == "str":
        min_len, max_len = _parse_min_max(name, args)
        return StrSpec(min_len=min_len, max_len=max_len, nullable=nullable)

    if name == "int":
        ge, gt, le, lt = _parse_int_bounds(args)
        return IntSpec(ge=ge, gt=gt, le=le, lt=lt, nullable=nullable)

    if name == "float":
        ge_f, gt_f, le_f, lt_f = _parse_float_bounds(args)
        return FloatSpec(ge=ge_f, gt=gt_f, le=le_f, lt=lt_f, nullable=nullable)

    if name == "bool":
        _forbid_args(name, args)
        return BoolSpec(nullable=nullable)

    if name == "enum":
        return _parse_enum(args, nullable=nullable)

    if name == "date":
        _forbid_args(name, args)
        return DateSpec(nullable=nullable)

    if name == "datetime":
        _forbid_args(name, args)
        return DateTimeSpec(nullable=nullable)

    if name == "path":
        return _parse_path(args, nullable=nullable)

    if name == "url":
        return _parse_url(args, nullable=nullable)

    if name == "list":
        if not allow_containers:
            if container_context == "env":
                raise TagParseError(
                    "!env(...) supports scalar inner types only "
                    "(str, int, float, bool, enum, url, path, date, datetime), not 'list'"
                )
            if container_context == "dict_key":
                raise TagParseError("Dict key type must be a scalar type, not 'list'")
            raise TagParseError("Nested container type 'list' is not allowed here")
        return _parse_list(args, nullable=nullable, depth=depth)

    if name == "dict":
        if not allow_containers:
            if container_context == "env":
                raise TagParseError(
                    "!env(...) supports scalar inner types only "
                    "(str, int, float, bool, enum, url, path, date, datetime), not 'dict'"
                )
            if container_context == "dict_key":
                raise TagParseError("Dict key type must be a scalar type, not 'dict'")
            raise TagParseError("Nested container type 'dict' is not allowed here")
        return _parse_dict(args, nullable=nullable, depth=depth)

    if name == "env":
        if not allow_env:
            raise TagParseError("Nested 'env' tag is not allowed")
        return _parse_env(args, nullable=nullable, depth=depth)

    raise TagParseError(f"Unknown tag '!{name}'")


def _forbid_args(name: str, args: tuple[str, ...] | None) -> None:
    if args is not None:
        raise TagParseError(f"Tag '!{name}' does not accept parameters")


def _parse_non_neg_int(raw: str, param_name: str, tag_name: str) -> int:
    if not INT_RE.fullmatch(raw):
        if INT_UNDERSCORE_RE.fullmatch(raw):
            raise TagParseError(
                f"Parameter '{param_name}' on '!{tag_name}' must be an integer: {raw!r} "
                "(YAML 1.2 integers do not allow '_' separators)"
            )
        raise TagParseError(
            f"Parameter '{param_name}' on '!{tag_name}' must be an integer: {raw!r}"
        )
    try:
        val = int(raw)
    except ValueError:
        raise TagParseError(
            f"Parameter '{param_name}' on '!{tag_name}' is out of convertible integer range"
        ) from None
    if val < 0:
        raise TagParseError(f"Parameter '{param_name}' on '!{tag_name}' must be >= 0: {val}")
    return val


def _parse_min_max(tag_name: str, args: tuple[str, ...] | None) -> tuple[int | None, int | None]:
    if args is None:
        return None, None
    min_len: int | None = None
    max_len: int | None = None
    for arg in args:
        if "=" not in arg:
            raise TagParseError(
                f"Invalid parameter {arg!r} on '!{tag_name}': expected 'min=N' or 'max=N'"
            )
        k, v = arg.split("=", 1)
        if k == "min":
            if min_len is not None:
                raise TagParseError(f"Duplicate 'min' parameter on '!{tag_name}'")
            min_len = _parse_non_neg_int(v, "min", tag_name)
        elif k == "max":
            if max_len is not None:
                raise TagParseError(f"Duplicate 'max' parameter on '!{tag_name}'")
            max_len = _parse_non_neg_int(v, "max", tag_name)
        else:
            raise TagParseError(f"Unknown parameter {k!r} on '!{tag_name}'")
    if min_len is not None and max_len is not None and min_len > max_len:
        raise TagParseError(f"Invalid bounds on '!{tag_name}': min={min_len} > max={max_len}")
    return min_len, max_len


def _parse_int_literal(raw: str) -> int:
    if not INT_RE.fullmatch(raw):
        if INT_UNDERSCORE_RE.fullmatch(raw):
            raise TagParseError(
                f"Invalid integer bound {raw!r} (YAML 1.2 integers do not allow '_' separators)"
            )
        raise TagParseError(f"Invalid integer bound {raw!r}")
    try:
        return int(raw)
    except ValueError:
        raise TagParseError(f"Integer bound {raw!r} is out of convertible range") from None


def _parse_float_literal(raw: str) -> float:
    if not FLOAT_RE.fullmatch(raw):
        if "_" in raw and FLOAT_UNDERSCORE_RE.fullmatch(raw):
            raise TagParseError(
                f"Invalid float bound {raw!r} (YAML 1.2 numbers do not allow '_' separators)"
            )
        raise TagParseError(f"Invalid float bound {raw!r}")
    val = float(raw)
    if not math.isfinite(val):
        raise TagParseError(f"Non-finite float bound {raw!r}")
    return val


def _validate_numeric_bounds(
    tag_name: str,
    ge: int | float | None,
    gt: int | float | None,
    le: int | float | None,
    lt: int | float | None,
) -> None:
    if ge is not None and le is not None and ge > le:
        raise TagParseError(f"Contradictory bounds on '!{tag_name}': {ge} > {le}")
    if ge is not None and lt is not None and ge >= lt:
        raise TagParseError(f"Contradictory bounds on '!{tag_name}': ge={ge} >= lt={lt}")
    if gt is not None and le is not None and gt >= le:
        raise TagParseError(f"Contradictory bounds on '!{tag_name}': gt={gt} >= le={le}")
    if gt is not None and lt is not None and gt >= lt:
        raise TagParseError(f"Contradictory bounds on '!{tag_name}': gt={gt} >= lt={lt}")


def _parse_numeric_bounds(
    tag_name: str,
    args: tuple[str, ...] | None,
    parse_literal: Callable[[str], _NumT],
) -> tuple[_NumT | None, _NumT | None, _NumT | None, _NumT | None]:
    if args is None:
        return None, None, None, None

    has_named = any("=" in a for a in args)
    has_pos = any("=" not in a for a in args)
    if has_named and has_pos:
        raise TagParseError(
            f"Cannot mix positional range '(lo;hi)' with named bounds on '!{tag_name}'"
        )

    if has_pos:
        if len(args) != 2:
            raise TagParseError(
                f"Positional range on '!{tag_name}' requires exactly two bounds '(lo;hi)'"
            )
        lo = parse_literal(args[0])
        hi = parse_literal(args[1])
        if lo > hi:
            raise TagParseError(f"Invalid range on '!{tag_name}': {lo} > {hi}")
        return lo, None, hi, None

    ge: _NumT | None = None
    gt: _NumT | None = None
    le: _NumT | None = None
    lt: _NumT | None = None
    for arg in args:
        k, v = arg.split("=", 1)
        if k not in ("ge", "gt", "le", "lt"):
            raise TagParseError(f"Unknown bound parameter {k!r} on '!{tag_name}'")
        val = parse_literal(v)
        if k == "ge":
            if ge is not None or gt is not None:
                raise TagParseError(f"Duplicate lower bound on '!{tag_name}'")
            ge = val
        elif k == "gt":
            if ge is not None or gt is not None:
                raise TagParseError(f"Duplicate lower bound on '!{tag_name}'")
            gt = val
        elif k == "le":
            if le is not None or lt is not None:
                raise TagParseError(f"Duplicate upper bound on '!{tag_name}'")
            le = val
        else:
            if le is not None or lt is not None:
                raise TagParseError(f"Duplicate upper bound on '!{tag_name}'")
            lt = val

    _validate_numeric_bounds(tag_name, ge, gt, le, lt)
    return ge, gt, le, lt


def _parse_int_bounds(
    args: tuple[str, ...] | None,
) -> tuple[int | None, int | None, int | None, int | None]:
    ge, gt, le, lt = _parse_numeric_bounds("int", args, _parse_int_literal)
    if gt is not None and lt is not None and gt + 1 >= lt:
        raise TagParseError(f"Contradictory bounds on '!int': no integer satisfies {gt} < x < {lt}")
    return ge, gt, le, lt


def _parse_float_bounds(
    args: tuple[str, ...] | None,
) -> tuple[float | None, float | None, float | None, float | None]:
    return _parse_numeric_bounds("float", args, _parse_float_literal)


def _parse_enum(args: tuple[str, ...] | None, *, nullable: bool) -> EnumSpec:
    if args is None or len(args) == 0:
        raise TagParseError("Tag '!enum' requires one or more choices: '!enum(a;b;c)'")
    seen: set[str] = set()
    choices: list[str] = []
    for tok in args:
        if not tok:
            raise TagParseError("Empty choice in '!enum'")
        for ch in tok:
            if ch in _ENUM_FORBIDDEN_CHARS:
                raise TagParseError(f"Invalid character {ch!r} in '!enum' choice {tok!r}")
        if tok in seen:
            raise TagParseError(f"Duplicate choice {tok!r} in '!enum'")
        seen.add(tok)
        choices.append(tok)
    return EnumSpec(choices=tuple(choices), nullable=nullable)


def _parse_path(args: tuple[str, ...] | None, *, nullable: bool) -> PathSpec:
    if args is None:
        return PathSpec(exists=False, nullable=nullable)
    if args == ("exists",):
        return PathSpec(exists=True, nullable=nullable)
    raise TagParseError(
        f"Invalid parameter(s) {args!r} on '!path': only optional 'exists' flag is supported"
    )


def _parse_url(args: tuple[str, ...] | None, *, nullable: bool) -> UrlSpec:
    if args is None:
        return UrlSpec(schemes=("http", "https"), nullable=nullable)
    seen: set[str] = set()
    schemes: list[str] = []
    for tok in args:
        if not _URL_SCHEME_RE.fullmatch(tok):
            raise TagParseError(
                f"Invalid URL scheme {tok!r} on '!url': "
                "expected lowercase RFC 3986 scheme name (e.g. 'https', 's3', 'postgresql')"
            )
        if tok in seen:
            raise TagParseError(f"Duplicate URL scheme {tok!r} on '!url'")
        seen.add(tok)
        schemes.append(tok)
    return UrlSpec(schemes=tuple(schemes), nullable=nullable)


def _parse_subexpr(
    raw: str,
    *,
    allow_containers: bool,
    allow_nullable: bool,
    depth: int,
    container_context: str = "",
) -> TagSpec:
    spec, end = _parse_expr(
        raw,
        0,
        allow_env=False,
        allow_containers=allow_containers,
        allow_nullable=allow_nullable,
        depth=depth + 1,
        container_context=container_context,
    )
    if end != len(raw):
        raise TagParseError(f"Unexpected trailing characters {raw[end:]!r} in sub-type {raw!r}")
    return spec


def _parse_list(args: tuple[str, ...] | None, *, nullable: bool, depth: int) -> ListSpec:
    if args is None or len(args) < 1:
        raise TagParseError("Tag '!list' requires an element type: '!list(T)'")
    item = _parse_subexpr(args[0], allow_containers=True, allow_nullable=True, depth=depth)
    min_len, max_len = _parse_min_max("list", args[1:] if len(args) > 1 else None)
    return ListSpec(item=item, min_len=min_len, max_len=max_len, nullable=nullable)


def _parse_dict(args: tuple[str, ...] | None, *, nullable: bool, depth: int) -> DictSpec:
    if args is None or len(args) < 2:
        raise TagParseError("Tag '!dict' requires key and value types: '!dict(K;V)'")
    key_spec = _parse_subexpr(
        args[0],
        allow_containers=False,
        allow_nullable=False,
        depth=depth,
        container_context="dict_key",
    )
    assert not isinstance(key_spec, (ListSpec, DictSpec, EnvSpec))
    val_spec = _parse_subexpr(args[1], allow_containers=True, allow_nullable=True, depth=depth)
    min_len, max_len = _parse_min_max("dict", args[2:] if len(args) > 2 else None)
    return DictSpec(
        key=key_spec,
        value=val_spec,
        min_len=min_len,
        max_len=max_len,
        nullable=nullable,
    )


def _validate_percent_escapes(raw: str) -> None:
    i = 0
    n = len(raw)
    while i < n:
        if raw[i] == "%":
            if i + 2 >= n or raw[i + 1] not in _HEX_DIGITS or raw[i + 2] not in _HEX_DIGITS:
                raise TagParseError(f"Malformed percent escape in default={raw!r} at index {i}")
            i += 3
        else:
            i += 1


def _decode_percent_default(raw: str) -> str:
    _validate_percent_escapes(raw)
    try:
        return unquote(raw, errors="strict")
    except UnicodeDecodeError as exc:
        raise TagParseError(f"Invalid UTF-8 percent escape in default={raw!r}: {exc}") from None


def _parse_env(args: tuple[str, ...] | None, *, nullable: bool, depth: int) -> EnvSpec:
    if args is None:
        return EnvSpec(
            inner=StrSpec(min_len=1),
            has_default=False,
            default=None,
            nullable=nullable,
        )

    inner: ScalarSpec | None = None
    has_default = False
    raw_default: str | None = None

    for arg in args:
        if arg.startswith("default="):
            if has_default:
                raise TagParseError("Duplicate 'default=' parameter on '!env'")
            has_default = True
            raw_default = arg[len("default=") :]
        elif "=" in arg and "(" not in arg:
            k = arg.split("=", 1)[0]
            raise TagParseError(f"Unknown parameter {k!r} on '!env'")
        else:
            if inner is not None:
                raise TagParseError("Duplicate inner type on '!env'")
            parsed = _parse_subexpr(
                arg,
                allow_containers=False,
                allow_nullable=False,
                depth=depth,
                container_context="env",
            )
            assert not isinstance(parsed, (ListSpec, DictSpec, EnvSpec))
            inner = parsed

    if inner is None:
        inner = StrSpec(min_len=1)
    elif isinstance(inner, StrSpec) and inner.min_len is None:
        if inner.max_len is not None and inner.max_len < 1:
            raise TagParseError(
                "Invalid bounds on '!env(str)': '!env' strings default to min=1 "
                f"(conflicts with max={inner.max_len}); "
                "pass 'min=0' explicitly to allow empty strings"
            )
        inner = inner._replace(min_len=1)

    default_val: str | None = None
    if has_default:
        assert raw_default is not None
        if isinstance(inner, UrlSpec):
            _validate_percent_escapes(raw_default)
            default_val = raw_default
        else:
            default_val = _decode_percent_default(raw_default)

    return EnvSpec(
        inner=inner,
        has_default=has_default,
        default=default_val,
        nullable=nullable,
    )
