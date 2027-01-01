from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from . import __version__
from ._grammar import Diagnostic, YamtypeError
from ._loader import check_project
from ._stubs import VenvMismatchError, sync_stubs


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
        help="Validate config.yaml and all sibling config.*.yaml overlays.",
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
        help="Verify that the existing stub matches config.yaml verbatim (exit 1 if stale).",
    )
    sync_parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Write (or check) the stub at a custom file path instead of site-packages.",
    )

    return parser


def _print_diagnostics(diagnostics: Sequence[Diagnostic], *, as_json: bool) -> None:
    if as_json:
        payload = {
            "ok": len(diagnostics) == 0,
            "diagnostics": [d.to_dict() for d in diagnostics],
        }
        print(json.dumps(payload, indent=2))
    else:
        for diag in diagnostics:
            print(diag.format_human(), file=sys.stderr)


def _cmd_check(*, strict_env: bool, as_json: bool) -> int:
    try:
        result = check_project(strict_env=strict_env, check_all_overlays=True)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except YamtypeError as exc:
        _print_diagnostics(exc.diagnostics, as_json=as_json)
        return 1

    if result.diagnostics:
        _print_diagnostics(result.diagnostics, as_json=as_json)
        return 1

    if as_json:
        payload = {
            "ok": True,
            "config": str(result.config_file),
            "overlays": [str(p) for p in result.overlay_files],
            "diagnostics": [],
        }
        print(json.dumps(payload, indent=2))
    else:
        ov_count = len(result.overlay_files)
        if ov_count == 0:
            print(f"OK: {result.config_file.name} valid")
        elif ov_count == 1:
            print(f"OK: {result.config_file.name} (+ 1 overlay) valid")
        else:
            print(f"OK: {result.config_file.name} (+ {ov_count} overlays) valid")
    return 0


def _cmd_sync(*, check_only: bool, out: Path | None) -> int:
    try:
        result = sync_stubs(out=out, check_only=check_only)
    except (FileNotFoundError, VenvMismatchError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except YamtypeError as exc:
        _print_diagnostics(exc.diagnostics, as_json=False)
        return 1

    if not result.up_to_date:
        if result.diagnostic is not None:
            print(result.diagnostic.format_human(), file=sys.stderr)
        return 1

    if check_only:
        print(f"OK: stub up to date at {result.target_path}")
    else:
        print(f"Synced stub to {result.target_path}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "check":
        return _cmd_check(strict_env=bool(args.strict_env), as_json=bool(args.as_json))
    if args.command == "sync":
        return _cmd_sync(check_only=bool(args.check_only), out=args.out)

    parser.print_usage(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
