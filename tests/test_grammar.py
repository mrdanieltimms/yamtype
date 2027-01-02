from __future__ import annotations

import pytest

from yamtype._grammar import (
    BoolSpec,
    DateSpec,
    DateTimeSpec,
    DictSpec,
    EnumSpec,
    EnvSpec,
    FloatSpec,
    IntSpec,
    ListSpec,
    PathSpec,
    StrSpec,
    TagParseError,
    UrlSpec,
    parse_tag,
)


def test_parse_basic_scalar_tags() -> None:
    assert parse_tag("!str") == StrSpec()
    assert parse_tag("!str?") == StrSpec(nullable=True)
    assert parse_tag("!str(min=1;max=10)") == StrSpec(min_len=1, max_len=10)
    assert parse_tag("!str(max=0)") == StrSpec(max_len=0)
    assert parse_tag("!str(min=0;max=0)?") == StrSpec(min_len=0, max_len=0, nullable=True)

    assert parse_tag("!int") == IntSpec()
    assert parse_tag("!int?") == IntSpec(nullable=True)
    assert parse_tag("!int(1;64)") == IntSpec(ge=1, le=64)
    assert parse_tag("!int(-100;-1)") == IntSpec(ge=-100, le=-1)
    assert parse_tag("!int(ge=0;lt=100)") == IntSpec(ge=0, lt=100)
    assert parse_tag("!int(gt=-5;le=5)?") == IntSpec(gt=-5, le=5, nullable=True)

    assert parse_tag("!float") == FloatSpec()
    assert parse_tag("!float(0.0;1.0)") == FloatSpec(ge=0.0, le=1.0)
    assert parse_tag("!float(1e-6;1e3)") == FloatSpec(ge=1e-6, le=1e3)
    assert parse_tag("!float(gt=0;lt=1)?") == FloatSpec(gt=0.0, lt=1.0, nullable=True)

    assert parse_tag("!bool") == BoolSpec()
    assert parse_tag("!bool?") == BoolSpec(nullable=True)

    assert parse_tag("!date") == DateSpec()
    assert parse_tag("!date?") == DateSpec(nullable=True)

    assert parse_tag("!datetime") == DateTimeSpec()
    assert parse_tag("!datetime?") == DateTimeSpec(nullable=True)

    assert parse_tag("!path") == PathSpec()
    assert parse_tag("!path(exists)") == PathSpec(exists=True)
    assert parse_tag("!path(exists)?") == PathSpec(exists=True, nullable=True)

    assert parse_tag("!url") == UrlSpec()
    assert parse_tag("!url?") == UrlSpec(nullable=True)


def test_parse_enum_tag() -> None:
    assert parse_tag("!enum(a;b;c)") == EnumSpec(choices=("a", "b", "c"))
    assert parse_tag("!enum(gemini-2.5-pro;gpt-4.1_mini;v1.0)?") == EnumSpec(
        choices=("gemini-2.5-pro", "gpt-4.1_mini", "v1.0"),
        nullable=True,
    )
    assert parse_tag("!enum(solo)") == EnumSpec(choices=("solo",))


def test_parse_nested_containers() -> None:
    assert parse_tag("!list(float(0.0;1.0);min=1)") == ListSpec(
        item=FloatSpec(ge=0.0, le=1.0),
        min_len=1,
    )
    assert parse_tag("!list(list(int(ge=0));min=1;max=5)?") == ListSpec(
        item=ListSpec(item=IntSpec(ge=0)),
        min_len=1,
        max_len=5,
        nullable=True,
    )
    assert parse_tag("!list(str?)") == ListSpec(item=StrSpec(nullable=True))
    assert parse_tag("!dict(str;int(ge=0))") == DictSpec(
        key=StrSpec(),
        value=IntSpec(ge=0),
    )
    assert parse_tag("!dict(enum(us-east-1;eu-west-1);list(float(0.0;1.0);min=1);max=4)?") == (
        DictSpec(
            key=EnumSpec(choices=("us-east-1", "eu-west-1")),
            value=ListSpec(item=FloatSpec(ge=0.0, le=1.0), min_len=1),
            max_len=4,
            nullable=True,
        )
    )


def test_parse_env_tags_and_percent_decoding() -> None:
    assert parse_tag("!env") == EnvSpec(inner=StrSpec(min_len=1))
    assert parse_tag("!env?") == EnvSpec(inner=StrSpec(min_len=1), nullable=True)
    assert parse_tag("!env(str)") == EnvSpec(inner=StrSpec(min_len=1))
    assert parse_tag("!env(str)?") == EnvSpec(inner=StrSpec(min_len=1), nullable=True)
    assert parse_tag("!env(str(min=0))") == EnvSpec(inner=StrSpec(min_len=0))
    assert parse_tag("!env(str(min=0))?") == EnvSpec(inner=StrSpec(min_len=0), nullable=True)
    assert parse_tag("!env(str(min=0;max=0))") == EnvSpec(inner=StrSpec(min_len=0, max_len=0))
    assert parse_tag("!env(str(max=10))") == EnvSpec(inner=StrSpec(min_len=1, max_len=10))
    assert parse_tag("!env(str(min=2;max=10))") == EnvSpec(inner=StrSpec(min_len=2, max_len=10))
    assert parse_tag("!env(int(1;64);default=4)") == EnvSpec(
        inner=IntSpec(ge=1, le=64),
        has_default=True,
        default="4",
    )
    assert parse_tag("!env(default=hello%20world)") == EnvSpec(
        inner=StrSpec(min_len=1),
        has_default=True,
        default="hello world",
    )
    assert parse_tag("!env(str;default=100%25%3Ba%29b)") == EnvSpec(
        inner=StrSpec(min_len=1),
        has_default=True,
        default="100%;a)b",
    )
    assert parse_tag("!env(str;default=hello%21)") == EnvSpec(
        inner=StrSpec(min_len=1),
        has_default=True,
        default="hello!",
    )
    assert parse_tag("!env(str;default=%C3%A9)") == EnvSpec(
        inner=StrSpec(min_len=1),
        has_default=True,
        default="é",
    )
    assert parse_tag("!env(str;default=a=b)") == EnvSpec(
        inner=StrSpec(min_len=1),
        has_default=True,
        default="a=b",
    )
    assert parse_tag("!env(str(min=0);default=)") == EnvSpec(
        inner=StrSpec(min_len=0),
        has_default=True,
        default="",
    )
    assert parse_tag("!env(str;default=)") == EnvSpec(
        inner=StrSpec(min_len=1),
        has_default=True,
        default="",
    )
    # !env(url;default=...) preserves URL percent-encoding verbatim (both arg orders & nullable)
    assert parse_tag("!env(url;default=https://example.com/a%20b?x=1)") == EnvSpec(
        inner=UrlSpec(),
        has_default=True,
        default="https://example.com/a%20b?x=1",
    )
    assert parse_tag("!env(default=https://example.com/a%20b?x=1;url)") == EnvSpec(
        inner=UrlSpec(),
        has_default=True,
        default="https://example.com/a%20b?x=1",
    )
    assert parse_tag(
        "!env(url;default=https://example.com/a%2Fb?next=https%3A%2F%2Fa.com%3Fx%3D1%26y%3D2#sec)?"
    ) == EnvSpec(
        inner=UrlSpec(),
        has_default=True,
        default="https://example.com/a%2Fb?next=https%3A%2F%2Fa.com%3Fx%3D1%26y%3D2#sec",
        nullable=True,
    )
    assert parse_tag("!env(url;default=https://example.com/100%25/%C3%A9/a%3Bb/c%2Cd)") == EnvSpec(
        inner=UrlSpec(),
        has_default=True,
        default="https://example.com/100%25/%C3%A9/a%3Bb/c%2Cd",
    )
    assert parse_tag("!env(url;default=https://example.com/a%2520b)") == EnvSpec(
        inner=UrlSpec(),
        has_default=True,
        default="https://example.com/a%2520b",
    )
    assert parse_tag(
        "!env(url;default=https://en.wikipedia.org/wiki/Python_(programming_language))"
    ) == EnvSpec(
        inner=UrlSpec(),
        has_default=True,
        default="https://en.wikipedia.org/wiki/Python_(programming_language)",
    )
    assert parse_tag("!env(url;default=https://example.com/%FF)") == EnvSpec(
        inner=UrlSpec(),
        has_default=True,
        default="https://example.com/%FF",
    )
    # Non-URL !env(str;default=...) still percent-decodes %20 -> space
    assert parse_tag("!env(str;default=https://example.com/a%20b)") == EnvSpec(
        inner=StrSpec(min_len=1),
        has_default=True,
        default="https://example.com/a b",
    )


@pytest.mark.parametrize(
    "bad_tag",
    [
        "",
        "!",
        "str",
        "!!str",
        "!<tag:yaml.org,2002:str>",
        "!unknown",
        "!str()",
        "!str(min=-1)",
        "!str(min=5;max=2)",
        "!str(min=1;min=2)",
        "!str(max=1;max=2)",
        "!str(min=abc)",
        f"!str(min={'9' * 5000})",
        "!str(1;5)",
        "!str(foo=1)",
        "!str??",
        "!str?extra",
        "!str (min=1)",
        "!str,int",
        "!int(1)",
        "!int(1;2;3)",
        "!int(5;1)",
        "!int(1;10;ge=0)",
        "!int(ge=5;gt=6)",
        "!int(ge=5;ge=6)",
        "!int(le=5;lt=6)",
        "!int(le=5;le=6)",
        "!int(foo=1)",
        "!int(ge=5;le=4)",
        "!int(ge=5;lt=5)",
        "!int(gt=5;le=5)",
        "!int(gt=5;lt=5)",
        "!int(gt=5;lt=6)",
        "!int(gt=0;lt=1)",
        f"!int(1;{'9' * 5000})",
        "!int(1.5;2.5)",
        "!int(0x10;0x20)",
        "!float(nan;1.0)",
        "!float(0.0;inf)",
        "!float(1e500;1e501)",
        "!float(1.0;0.0)",
        "!float(1.0)",
        "!float(1.0;2.0;ge=0.0)",
        "!float(ge=1.0;gt=2.0)",
        "!float(ge=1.0;ge=2.0)",
        "!float(le=1.0;lt=2.0)",
        "!float(le=1.0;le=2.0)",
        "!float(foo=1.0)",
        "!float(ge=1.0;lt=1.0)",
        "!bool(true)",
        "!date(iso)",
        "!datetime(utc)",
        "!url()",
        "!url(HTTPS)",
        "!url(http;http)",
        "!url(123)",
        "!url(http://)",
        "!path(nope)",
        "!path(exists;exists)",
        "!enum",
        "!enum()",
        "!enum(a;;b)",
        "!enum(;a)",
        "!enum(a;)",
        "!enum(a;a)",
        "!enum(a=b)",
        "!enum(a!;b)",
        "!list",
        "!list()",
        "!list(str(min=1)extra)",
        "!list(env)",
        "!list(!str)",
        "!list(int",
        "!list(int))",
        "!dict",
        "!dict(str)",
        "!dict(list(int);str)",
        "!dict(str?;int)",
        "!dict(env;str)",
        "!dict(str;env)",
        "!env()",
        "!env(env)",
        "!env(list(str))",
        "!env(dict(str;int))",
        "!env(int?)",
        "!env(int;str)",
        "!env(default=1;default=2)",
        "!env(foo=bar)",
        "!env(str;default=%ZZ)",
        "!env(str;default=%2)",
        "!env(str;default=abc%)",
        "!env(str;default=%FF)",
        "!env(str;default=hello!)",
        "!env(url;default=https://example.com/%ZZ)",
        "!env(url;default=https://example.com/%2)",
        "!env(url;default=https://example.com/bad%)",
        "!env(default=https://example.com/%ZZ;url)",
        "!env(str(max=0))",
        "!env(str(max=0))?",
        "!env(str(max=0);default=)",
        "!env(default=;str(max=0))",
    ],
)
def test_invalid_tags_rejected(bad_tag: str) -> None:
    with pytest.raises(TagParseError):
        parse_tag(bad_tag)


def test_unknown_numeric_bound_parameter_message() -> None:
    with pytest.raises(TagParseError, match="Unknown bound parameter 'foo' on '!int'"):
        parse_tag("!int(foo=notanumber)")
    with pytest.raises(TagParseError, match="Unknown bound parameter 'bar' on '!float'"):
        parse_tag("!float(bar=notanumber)")


def test_underscore_numeric_bound_hints() -> None:
    for hinted in ("!int(1;1_000_000)", "!float(0.0;1_000.5)", "!str(max=1_000)"):
        with pytest.raises(TagParseError, match="'_' separators"):
            parse_tag(hinted)
    for non_hinted in ("!int(1;_100)", "!int(1;100_)", "!int(1;1__000)", "!float(0.0;1_.5)"):
        with pytest.raises(TagParseError) as exc_info:
            parse_tag(non_hinted)
        assert "'_' separators" not in str(exc_info.value)


def test_diagnostic_formatting_and_to_dict() -> None:
    from yamtype._grammar import Diagnostic, YamtypeError

    d = Diagnostic(
        code="E002",
        message="bad value",
        file="config.yaml",
        line=10,
        col=4,
        key="model.lr",
        tag="!float(0.0;1.0)",
        value="2.0",
    )
    assert d.format_human() == "[E002] config.yaml:10:4 model.lr: bad value"
    assert d.to_dict() == {
        "code": "E002",
        "message": "bad value",
        "file": "config.yaml",
        "line": 10,
        "col": 4,
        "key": "model.lr",
        "tag": "!float(0.0;1.0)",
        "value": "2.0",
    }

    minimal = Diagnostic(code="E006", message="plain error")
    assert minimal.format_human() == "[E006] plain error"
    err = YamtypeError(minimal)
    assert str(err) == "[E006] plain error"
