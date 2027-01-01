from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from . import __version__
from ._discovery import rel_posix_under_root
from ._grammar import Diagnostic, YamtypeError
from ._loader import USE_ENVIRON, check_project, load_config_ir
from ._stubs import VenvMismatchError, sync_stubs
from ._tree import format_tree_human, format_tree_json


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="yamtype",
        description="Typed YAML configuration validator and PEP 561 stub generator.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"yamtype {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command")

    check_parser = subparsers.add_parser(
        "check",
        help="Validate all discovered !yamtype YAML files and sibling overlays.",
    )
    check_parser.add_argument(
        "--strict-env",
        action="store_true",
        help="Require and validate all !env variables against os.environ/.env/default.",
    )
    check_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit validation results as JSON.",
    )

    sync_parser = subparsers.add_parser(
        "sync",
        help="Generate colocated __init__.pyi stub for IDE autocomplete and static type checkers.",
    )
    sync_parser.add_argument(
        "--check",
        action="store_true",
        dest="check_only",
        help=(
            "Verify that the existing stub matches discovered !yamtype files verbatim "
            "(exit 1 if stale)."
        ),
    )
    sync_parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Write (or check) the stub at a custom file path instead of site-packages.",
    )

    tree_parser = subparsers.add_parser(
        "tree",
        help="Print resolved configuration keys, tags, secret-safe values, and source locations.",
    )
    tree_parser.add_argument(
        "--env",
        dest="env_name",
        default=None,
        help="Preview config with *.<name>.yaml overlays applied (overrides YAMTYPE_ENV).",
    )
    tree_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit the resolved configuration tree as JSON.",
    )

    return parser


def _stream_encoding(stream: object) -> str | None:
    encoding = getattr(stream, "encoding", None)
    if not isinstance(encoding, str) or not encoding:
        return None
    return encoding


def _safe_print(text: str, *, file: TextIO | None = None) -> None:
    stream = sys.stdout if file is None else file
    try:
        print(text, file=stream)
    except UnicodeEncodeError:
        encoding = _stream_encoding(stream) or "ascii"
        try:
            safe_text = text.encode(encoding, errors="backslashreplace").decode(encoding)
        except (LookupError, UnicodeError):
            safe_text = text.encode("ascii", errors="backslashreplace").decode("ascii")
        try:
            print(safe_text, file=stream)
        except UnicodeEncodeError:
            print(text.encode("ascii", errors="backslashreplace").decode("ascii"), file=stream)


def _print_diagnostics(
    diagnostics: Sequence[Diagnostic],
    *,
    as_json: bool,
    warnings: Sequence[Diagnostic] = (),
    include_warnings_key: bool = False,
    missing_dotenv: str | None = None,
    include_missing_dotenv_key: bool = False,
) -> None:
    if as_json:
        payload: dict[str, object] = {
            "ok": len(diagnostics) == 0,
            "diagnostics": [d.to_dict() for d in diagnostics],
        }
        if include_warnings_key or warnings:
            payload["warnings"] = [w.to_dict() for w in warnings]
        if include_missing_dotenv_key or missing_dotenv is not None:
            payload["missing_dotenv"] = missing_dotenv
        print(json.dumps(payload, indent=2))
    else:
        for diag in diagnostics:
            _safe_print(diag.format_human(), file=sys.stderr)
        for warn in warnings:
            _safe_print(warn.format_human(), file=sys.stderr)
        if missing_dotenv is not None and (
            not diagnostics or any(d.code == "E005" for d in diagnostics)
        ):
            _safe_print(
                f"Note: configured dotenv file {missing_dotenv!r} not found "
                "(ignored; set YAMTYPE_DOTENV=0 to silence)",
                file=sys.stderr,
            )


def _cmd_check(*, strict_env: bool, as_json: bool) -> int:
    try:
        result = check_project(strict_env=strict_env, check_all_overlays=True)
    except FileNotFoundError as exc:
        _safe_print(f"error: {exc}", file=sys.stderr)
        return 2
    except YamtypeError as exc:
        _print_diagnostics(
            exc.diagnostics,
            as_json=as_json,
            include_warnings_key=True,
            include_missing_dotenv_key=True,
        )
        return 1

    if result.diagnostics:
        _print_diagnostics(
            result.diagnostics,
            as_json=as_json,
            warnings=result.warnings,
            include_warnings_key=True,
            missing_dotenv=result.missing_dotenv,
            include_missing_dotenv_key=True,
        )
        return 1

    if as_json:
        payload: dict[str, object] = {
            "ok": True,
            "files": [str(p) for p in result.config_files],
            "overlays": [str(p) for p in result.overlay_files],
            "diagnostics": [],
            "warnings": [w.to_dict() for w in result.warnings],
            "skipped_subprojects": list(result.skipped_subprojects),
            "missing_dotenv": result.missing_dotenv,
        }
        print(json.dumps(payload, indent=2))
    else:
        for warn in result.warnings:
            _safe_print(warn.format_human(), file=sys.stderr)
        file_count = len(result.config_files)
        ov_count = len(result.overlay_files)
        warn_count = len(result.warnings)
        if file_count == 1:
            file_label = rel_posix_under_root(result.config_files[0], result.root_path)
        else:
            file_label = f"{file_count} files"
        if ov_count == 0:
            summary = f"OK: {file_label} valid"
        elif ov_count == 1:
            summary = f"OK: {file_label} (+ 1 overlay) valid"
        else:
            summary = f"OK: {file_label} (+ {ov_count} overlays) valid"
        if warn_count == 1:
            summary += " (1 warning)"
        elif warn_count > 1:
            summary += f" ({warn_count} warnings)"
        _safe_print(summary)
        if result.skipped_subprojects:
            shown = ", ".join(result.skipped_subprojects[:5])
            extra = (
                f" (+ {len(result.skipped_subprojects) - 5} more)"
                if len(result.skipped_subprojects) > 5
                else ""
            )
            _safe_print(
                f"Note: skipped sub-project(s) with own pyproject.toml/.yamtype: "
                f"{shown}{extra} (add to 'include' to scan)"
            )
        if result.missing_dotenv is not None:
            _safe_print(
                f"Note: configured dotenv file {result.missing_dotenv!r} not found "
                "(ignored; set YAMTYPE_DOTENV=0 to silence)"
            )
    return 0


def _cmd_sync(*, check_only: bool, out: Path | None) -> int:
    try:
        result = sync_stubs(out=out, check_only=check_only)
    except (FileNotFoundError, VenvMismatchError, OSError) as exc:
        _safe_print(f"error: {exc}", file=sys.stderr)
        return 2
    except YamtypeError as exc:
        _print_diagnostics(exc.diagnostics, as_json=False)
        return 1

    if not result.up_to_date:
        if result.diagnostic is not None:
            _safe_print(result.diagnostic.format_human(), file=sys.stderr)
        return 1

    if check_only:
        _safe_print(f"OK: stub up to date at {result.target_path}")
    else:
        _safe_print(f"Synced stub to {result.target_path}")
    return 0


def _cmd_tree(*, env_name: str | None, as_json: bool) -> int:
    try:
        loaded = load_config_ir(
            env_name=USE_ENVIRON if env_name is None else env_name,
            env_source="YAMTYPE_ENV" if env_name is None else "--env",
        )
    except FileNotFoundError as exc:
        _safe_print(f"error: {exc}", file=sys.stderr)
        return 2
    except YamtypeError as exc:
        _print_diagnostics(exc.diagnostics, as_json=as_json)
        return 1

    if as_json:
        print(format_tree_json(loaded))
    else:
        rendered = format_tree_human(loaded, encoding=_stream_encoding(sys.stdout))
        try:
            print(rendered)
        except UnicodeEncodeError:
            _safe_print(format_tree_human(loaded, encoding="ascii"))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "check":
        return _cmd_check(strict_env=bool(args.strict_env), as_json=bool(args.as_json))
    if args.command == "sync":
        return _cmd_sync(check_only=bool(args.check_only), out=args.out)
    if args.command == "tree":
        return _cmd_tree(env_name=args.env_name, as_json=bool(args.as_json))

    parser.print_usage(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
