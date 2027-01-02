from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from . import __version__
from ._discovery import find_config_root, rel_posix_under_root
from ._grammar import Diagnostic, YamtypeError
from ._loader import USE_ENVIRON, SectionIR, check_project, load_config_ir
from ._stubs import VenvMismatchError, sync_stubs
from ._style import (
    Styler,
    format_diagnostic_cli,
    format_display_path,
    format_duration,
    should_use_color,
)
from ._tree import build_tree_error_payload, format_tree_human, format_tree_json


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
        "--env",
        dest="env_name",
        default=None,
        help=(
            "Scope --strict-env validation to a specific overlay environment (ignores YAMTYPE_ENV)."
        ),
    )
    check_parser.add_argument(
        "--fail-on-warnings",
        action="store_true",
        help="Exit with code 1 if any warnings (e.g. W001, W002) are emitted.",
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
        help=("Verify that the existing stub matches discovered !yamtype files (exit 1 if stale)."),
    )
    sync_parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Write (or check) the stub at a custom file path instead of site-packages.",
    )
    sync_parser.add_argument(
        "--no-line-numbers",
        action="store_true",
        help="Omit :line numbers from stub docstrings to avoid churn on blank-line edits.",
    )
    sync_parser.add_argument(
        "--semantic",
        action="store_true",
        help="With --check, ignore docstrings and line numbers and check only type signatures.",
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


def _best_effort_root_path() -> Path | None:
    try:
        return find_config_root(USE_ENVIRON)
    except (FileNotFoundError, YamtypeError):
        return None


def _best_effort_root_str() -> str | None:
    root = _best_effort_root_path()
    return str(root) if root is not None else None


def _styler_for(stream: TextIO) -> Styler:
    return Styler(color=should_use_color(stream), encoding=_stream_encoding(stream))


def _count_keys(section: SectionIR | None) -> int:
    if section is None:
        return 0
    total = 0
    for entry in section.entries:
        if isinstance(entry, SectionIR):
            total += _count_keys(entry)
        else:
            total += 1
    return total


def _print_cli_error(message: str) -> None:
    styler = _styler_for(sys.stderr)
    _safe_print(f"{styler.bold_red('error')}: {message}", file=sys.stderr)


def _format_files_and_overlays(file_count: int, overlay_count: int) -> str:
    file_word = "file" if file_count == 1 else "files"
    if overlay_count == 0:
        return f"{file_count} {file_word}"
    ov_word = "overlay" if overlay_count == 1 else "overlays"
    return f"{file_count} {file_word} + {overlay_count} {ov_word}"


def _check_json_payload(
    *,
    ok: bool,
    root: str | None,
    files: Sequence[str],
    overlays: Sequence[str],
    diagnostics: Sequence[Diagnostic],
    warnings: Sequence[Diagnostic],
    skipped_subprojects: Sequence[str],
    missing_dotenv: str | None,
) -> dict[str, object]:
    return {
        "ok": ok,
        "root": root,
        "files": list(files),
        "overlays": list(overlays),
        "diagnostics": [d.to_dict() for d in diagnostics],
        "warnings": [w.to_dict() for w in warnings],
        "skipped_subprojects": list(skipped_subprojects),
        "missing_dotenv": missing_dotenv,
    }


def _print_human_diagnostics(
    diagnostics: Sequence[Diagnostic],
    *,
    warnings: Sequence[Diagnostic] = (),
    missing_dotenv: str | None = None,
    root_path: Path | None = None,
    show_summary: bool = True,
) -> None:
    styler = _styler_for(sys.stderr)
    blocks: list[str] = [
        format_diagnostic_cli(diag, styler=styler, root_path=root_path, is_warning=False)
        for diag in diagnostics
    ]
    blocks.extend(
        format_diagnostic_cli(warn, styler=styler, root_path=root_path, is_warning=True)
        for warn in warnings
    )
    if blocks:
        _safe_print("\n\n".join(blocks), file=sys.stderr)

    if missing_dotenv is not None and (
        not diagnostics or any(d.code == "E005" for d in diagnostics)
    ):
        _safe_print(
            f"{styler.bold_cyan('note')}: configured dotenv file {missing_dotenv!r} not found "
            "(ignored; set YAMTYPE_DOTENV=0 to silence)",
            file=sys.stderr,
        )

    if show_summary and diagnostics:
        err_count = len(diagnostics)
        err_word = "error" if err_count == 1 else "errors"
        summary = f"Found {err_count} {err_word}"
        if warnings:
            warn_count = len(warnings)
            warn_word = "warning" if warn_count == 1 else "warnings"
            summary += f" and {warn_count} {warn_word}"
        _safe_print(f"\n{styler.bold_red(summary + '.')}", file=sys.stderr)


def _cmd_check(
    *,
    strict_env: bool,
    env_name: str | None,
    fail_on_warnings: bool,
    as_json: bool,
) -> int:
    started = time.perf_counter()
    try:
        result = check_project(
            env_name=env_name,
            env_source="--env" if env_name is not None else "YAMTYPE_ENV",
            ignore_overlay=(env_name is None),
            strict_env=strict_env,
            check_all_overlays=True,
        )
    except FileNotFoundError as exc:
        if as_json:
            payload = _check_json_payload(
                ok=False,
                root=_best_effort_root_str(),
                files=(),
                overlays=(),
                diagnostics=(Diagnostic(code="E006", message=str(exc)),),
                warnings=(),
                skipped_subprojects=(),
                missing_dotenv=None,
            )
            print(json.dumps(payload, indent=2))
        else:
            _print_cli_error(str(exc))
        return 2
    except YamtypeError as exc:
        if as_json:
            payload = _check_json_payload(
                ok=False,
                root=_best_effort_root_str(),
                files=(),
                overlays=(),
                diagnostics=exc.diagnostics,
                warnings=(),
                skipped_subprojects=(),
                missing_dotenv=None,
            )
            print(json.dumps(payload, indent=2))
        else:
            _print_human_diagnostics(exc.diagnostics, root_path=_best_effort_root_path())
        return 1

    elapsed = time.perf_counter() - started
    resolved_root = result.root_path.resolve()
    rel_files = [
        rel_posix_under_root(p, resolved_root, root_resolved=True) for p in result.config_files
    ]
    rel_overlays = [
        rel_posix_under_root(p, resolved_root, root_resolved=True) for p in result.overlay_files
    ]
    failed_on_warnings = fail_on_warnings and bool(result.warnings)
    has_failure = bool(result.diagnostics) or failed_on_warnings

    if has_failure:
        if as_json:
            payload = _check_json_payload(
                ok=False,
                root=str(result.root_path),
                files=rel_files,
                overlays=rel_overlays,
                diagnostics=result.diagnostics,
                warnings=result.warnings,
                skipped_subprojects=result.skipped_subprojects,
                missing_dotenv=result.missing_dotenv,
            )
            print(json.dumps(payload, indent=2))
        else:
            _print_human_diagnostics(
                result.diagnostics,
                warnings=result.warnings,
                missing_dotenv=result.missing_dotenv,
                root_path=resolved_root,
            )
            if not result.diagnostics and failed_on_warnings:
                err_styler = _styler_for(sys.stderr)
                w_count = len(result.warnings)
                w_word = "warning" if w_count == 1 else "warnings"
                _safe_print(
                    f"\n{err_styler.bold_red('error')}: {w_count} {w_word} treated as error "
                    "(--fail-on-warnings)",
                    file=sys.stderr,
                )
        return 1

    if as_json:
        payload = _check_json_payload(
            ok=True,
            root=str(result.root_path),
            files=rel_files,
            overlays=rel_overlays,
            diagnostics=(),
            warnings=result.warnings,
            skipped_subprojects=result.skipped_subprojects,
            missing_dotenv=result.missing_dotenv,
        )
        print(json.dumps(payload, indent=2))
    else:
        if result.warnings:
            _print_human_diagnostics(
                (),
                warnings=result.warnings,
                root_path=resolved_root,
                show_summary=False,
            )
        styler = _styler_for(sys.stdout)
        file_count = len(result.config_files)
        ov_count = len(result.overlay_files)
        warn_count = len(result.warnings)
        key_count = _count_keys(result.active_root)
        file_label = rel_files[0] if file_count == 1 else f"{file_count} files"
        details: list[str] = []
        if ov_count == 1:
            details.append("+ 1 overlay")
        elif ov_count > 1:
            details.append(f"+ {ov_count} overlays")
        if result.active_root is not None:
            key_word = "key" if key_count == 1 else "keys"
            details.append(f"{key_count} {key_word}")
        if result.active_env is not None:
            details.append(f"env: {result.active_env}")
        detail_str = f" ({', '.join(details)})" if details else ""
        warn_str = ""
        if warn_count == 1:
            warn_str = f" {styler.yellow('(1 warning)')}"
        elif warn_count > 1:
            warn_str = f" {styler.yellow(f'({warn_count} warnings)')}"
        timing = styler.dim(f"in {format_duration(elapsed)}")
        _safe_print(
            f"{styler.bold_green(styler.check_glyph)} Checked {styler.bold(file_label)}"
            f"{styler.dim(detail_str)} {timing}{warn_str}"
        )
        if result.skipped_subprojects:
            shown = ", ".join(result.skipped_subprojects[:5])
            extra = (
                f" (+ {len(result.skipped_subprojects) - 5} more)"
                if len(result.skipped_subprojects) > 5
                else ""
            )
            _safe_print(
                f"{styler.bold_cyan('note')}: skipped sub-project(s) with own "
                f"pyproject.toml/.yamtype: {shown}{extra} (add to 'include' to scan)"
            )
        if result.missing_dotenv is not None:
            _safe_print(
                f"{styler.bold_cyan('note')}: configured dotenv file {result.missing_dotenv!r} "
                "not found (ignored; set YAMTYPE_DOTENV=0 to silence)"
            )
    return 0


def _cmd_sync(
    *,
    check_only: bool,
    out: Path | None,
    include_line_numbers: bool,
    semantic: bool,
) -> int:
    if semantic and not check_only:
        _print_cli_error("--semantic can only be used with --check")
        return 2
    started = time.perf_counter()
    try:
        result = sync_stubs(
            out=out,
            check_only=check_only,
            include_line_numbers=include_line_numbers,
            semantic=semantic,
        )
    except (FileNotFoundError, VenvMismatchError, OSError) as exc:
        _print_cli_error(str(exc))
        return 2
    except YamtypeError as exc:
        _print_human_diagnostics(exc.diagnostics, root_path=_best_effort_root_path())
        return 1

    elapsed = time.perf_counter() - started
    if not result.up_to_date:
        if result.diagnostic is not None:
            _print_human_diagnostics(
                (result.diagnostic,),
                root_path=result.root_path,
                show_summary=False,
            )
        return 1

    styler = _styler_for(sys.stdout)
    key_word = "key" if result.key_count == 1 else "keys"
    scope = _format_files_and_overlays(result.file_count, result.overlay_count)
    timing = styler.dim(f"in {format_duration(elapsed)}")
    path_label = format_display_path(result.target_path)

    if check_only:
        headline = (
            f"{styler.bold_green(styler.check_glyph)} Stub up to date "
            f"{styler.dim(f'({result.key_count} {key_word}, {scope})')} {timing}"
        )
    elif result.changed:
        headline = (
            f"{styler.bold_green(styler.check_glyph)} Synced "
            f"{styler.bold(f'{result.key_count} {key_word}')} "
            f"{styler.dim(f'({scope})')} {timing}"
        )
    else:
        headline = (
            f"{styler.bold_green(styler.check_glyph)} Stub already up to date "
            f"{styler.dim(f'({result.key_count} {key_word}, {scope})')} {timing}"
        )
    _safe_print(headline)
    _safe_print(f"  {styler.dim(styler.arrow_glyph)} {styler.dim(path_label)}")
    return 0


def _cmd_tree(*, env_name: str | None, as_json: bool) -> int:
    effective_env_label = env_name if env_name is not None else os.environ.get("YAMTYPE_ENV")
    try:
        loaded = load_config_ir(
            env_name=USE_ENVIRON if env_name is None else env_name,
            env_source="YAMTYPE_ENV" if env_name is None else "--env",
        )
    except FileNotFoundError as exc:
        if as_json:
            payload = build_tree_error_payload(
                (Diagnostic(code="E006", message=str(exc)),),
                env_name=effective_env_label,
                root=_best_effort_root_str(),
            )
            print(json.dumps(payload, indent=2))
        else:
            _print_cli_error(str(exc))
        return 2
    except YamtypeError as exc:
        if as_json:
            payload = build_tree_error_payload(
                exc.diagnostics,
                env_name=effective_env_label,
                root=_best_effort_root_str(),
            )
            print(json.dumps(payload, indent=2))
        else:
            _print_human_diagnostics(exc.diagnostics, root_path=_best_effort_root_path())
        return 1

    if as_json:
        print(format_tree_json(loaded))
    else:
        use_color = should_use_color(sys.stdout)
        rendered = format_tree_human(
            loaded,
            encoding=_stream_encoding(sys.stdout),
            color=use_color,
        )
        try:
            print(rendered)
        except UnicodeEncodeError:
            _safe_print(format_tree_human(loaded, encoding="ascii", color=use_color))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "check":
        return _cmd_check(
            strict_env=bool(args.strict_env),
            env_name=args.env_name,
            fail_on_warnings=bool(args.fail_on_warnings),
            as_json=bool(args.as_json),
        )
    if args.command == "sync":
        return _cmd_sync(
            check_only=bool(args.check_only),
            out=args.out,
            include_line_numbers=not bool(args.no_line_numbers),
            semantic=bool(args.semantic),
        )
    if args.command == "tree":
        return _cmd_tree(env_name=args.env_name, as_json=bool(args.as_json))

    parser.print_usage(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
