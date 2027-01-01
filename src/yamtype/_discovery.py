from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import BinaryIO, Literal

from ._env import MAX_CONFIG_FILE_BYTES, is_existing_non_dir, open_safe_regular_file
from ._grammar import Diagnostic

EnvSource = Literal["YAMTYPE_ENV", "--env"]

_PREFILTER_CHUNK_BYTES: int = 4096
_YAML_SUFFIXES: tuple[str, str] = (".yaml", ".yml")

DEFAULT_PRUNED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "build",
        "dist",
        ".tox",
        ".nox",
    }
)


class UseEnvironType:
    """Sentinel type indicating a parameter should fall back to os.environ."""


USE_ENVIRON = UseEnvironType()


def _has_root_marker(directory: Path) -> bool:
    return any(is_existing_non_dir(directory / name) for name in (".yamtype", "pyproject.toml"))


def find_config_root(root_env: str | UseEnvironType | None = USE_ENVIRON) -> Path:
    """Resolve the project root directory.

    1. If YAMTYPE_ROOT is set (including empty string), require it to resolve to an existing
       directory (fail closed with FileNotFoundError otherwise).
    2. Otherwise walk upward from cwd to the nearest ancestor containing `.yamtype` or
       `pyproject.toml`, never scanning filesystem root '/'.
    """
    env_val = os.environ.get("YAMTYPE_ROOT") if isinstance(root_env, UseEnvironType) else root_env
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
        if not root.exists() or not root.is_dir():
            raise FileNotFoundError(f"YAMTYPE_ROOT={root} does not exist or is not a directory")
        if root == root.parent:
            raise FileNotFoundError(f"Refusing to scan filesystem root {root} as YAMTYPE_ROOT")
        return root

    cur = Path.cwd().resolve()
    while cur != cur.parent:
        if _has_root_marker(cur):
            return cur
        cur = cur.parent

    raise FileNotFoundError(
        f"Could not find .yamtype or pyproject.toml in {Path.cwd().resolve()} "
        "or any ancestor directory"
    )


def _classify_prefilter_line(
    line: bytes,
    *,
    saw_doc_start: bool,
) -> Literal["skip", "doc_start", "match", "reject"]:
    stripped = line.strip(b" \t")
    if not stripped or stripped.startswith(b"#"):
        return "skip"
    if not saw_doc_start and (
        line == b"%YAML"
        or line.startswith((b"%YAML ", b"%YAML\t"))
        or line == b"%TAG"
        or line.startswith((b"%TAG ", b"%TAG\t"))
    ):
        return "skip"
    if not saw_doc_start and (line == b"---" or line.startswith((b"--- ", b"---\t"))):
        rest = line[3:].lstrip(b" \t")
        if not rest or rest.startswith(b"#"):
            return "doc_start"
        return "match" if rest.startswith(b"!yamtype") else "reject"
    return "match" if stripped.startswith(b"!yamtype") else "reject"


def stream_has_yamtype_header(
    fh: BinaryIO,
    max_bytes: int = MAX_CONFIG_FILE_BYTES,
) -> bool:
    total_read = 0
    first_chunk = True
    saw_doc_start = False
    in_discarded_line = False
    buf = b""

    while True:
        remaining = max_bytes - total_read
        chunk = fh.read(min(_PREFILTER_CHUNK_BYTES, remaining)) if remaining > 0 else b""
        if not chunk:
            return (
                bool(buf)
                and not in_discarded_line
                and _classify_prefilter_line(buf, saw_doc_start=saw_doc_start) == "match"
            )
        total_read += len(chunk)
        if first_chunk:
            first_chunk = False
            if chunk.startswith(b"\xef\xbb\xbf"):
                chunk = chunk[3:]
        chunk = chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n")

        if in_discarded_line:
            nl_idx = chunk.find(b"\n")
            if nl_idx == -1:
                continue
            chunk = chunk[nl_idx + 1 :]
            in_discarded_line = False

        buf += chunk

        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            result = _classify_prefilter_line(line, saw_doc_start=saw_doc_start)
            if result == "match":
                return True
            if result == "reject":
                return False
            if result == "doc_start":
                saw_doc_start = True

        if buf:
            partial = buf.lstrip(b" \t")
            if not partial:
                buf = b" "
                continue
            if partial.startswith(b"#"):
                buf = b""
                in_discarded_line = True
                continue
            if not saw_doc_start and buf.startswith((b"%YAML ", b"%YAML\t", b"%TAG ", b"%TAG\t")):
                buf = b""
                in_discarded_line = True
                continue
            if not saw_doc_start and (
                b"%YAML".startswith(buf) or b"%TAG".startswith(buf) or b"---".startswith(buf)
            ):
                continue
            if not saw_doc_start and buf.startswith((b"--- ", b"---\t")):
                rest = buf[3:].lstrip(b" \t")
                if rest.startswith(b"!yamtype"):
                    return True
                if rest.startswith(b"#"):
                    saw_doc_start = True
                    buf = b""
                    in_discarded_line = True
                    continue
                if not rest:
                    buf = b"--- "
                    continue
                if b"!yamtype".startswith(rest):
                    continue
                return False
            if partial.startswith(b"!yamtype"):
                return True
            if b"!yamtype".startswith(partial):
                continue
            return False


class _ExcludeMatcher:
    """Match POSIX relative paths against exclude rules, safely handling case-insensitive FSes."""

    __slots__ = ("_casefold_map", "_exact", "_resolved_root")

    def __init__(self, resolved_root: Path, exclude: Sequence[str]) -> None:
        self._resolved_root = resolved_root
        self._exact: frozenset[str] = frozenset(exclude)
        cf_map: dict[str, list[str]] = {}
        for item in exclude:
            cf_map.setdefault(item.casefold(), []).append(item)
        self._casefold_map: dict[str, tuple[str, ...]] = {k: tuple(v) for k, v in cf_map.items()}

    def _matches_segment(self, rel_segment: str) -> bool:
        if rel_segment in self._exact:
            return True
        candidates = self._casefold_map.get(rel_segment.casefold())
        if not candidates:
            return False
        try:
            seg_stat = os.lstat(self._resolved_root / rel_segment)
        except OSError:
            return False
        if seg_stat.st_ino == 0:
            return False
        for orig in candidates:
            try:
                orig_stat = os.lstat(self._resolved_root / orig)
            except OSError:
                continue
            if os.path.samestat(seg_stat, orig_stat):
                return True
        return False

    def is_excluded(self, rel_posix: str) -> bool:
        if not self._exact:
            return False
        if self._matches_segment(rel_posix):
            return True
        idx = rel_posix.find("/")
        while idx != -1:
            if self._matches_segment(rel_posix[:idx]):
                return True
            idx = rel_posix.find("/", idx + 1)
        return False


def _inspect_yamtype_header(
    path: Path,
    resolved_root: Path,
) -> Literal["yamtype", "plain", "unreadable", "skip"]:
    """Classify a candidate YAML path under resolved_root without leaking outside-root files.

    Returns:
      - 'yamtype': contained regular file starting with !yamtype
      - 'plain': contained regular file without !yamtype header
      - 'unreadable': contained regular file that could not be opened/read (e.g. EACCES)
      - 'skip': escaping symlink, broken symlink, symlink loop, or non-regular file
    """
    opened = open_safe_regular_file(path, resolved_root, label="YAML file", root_resolved=True)
    if opened.fh is None:
        return "unreadable" if opened.is_contained_regular else "skip"
    try:
        with opened.fh:
            return "yamtype" if stream_has_yamtype_header(opened.fh) else "plain"
    except OSError:
        return "unreadable"


def discover_yamtype_files(
    config_root: Path,
    *,
    exclude: Sequence[str] = (),
) -> tuple[Path, ...]:
    """Recursively discover !yamtype-tagged *.yaml/*.yml files sorted by POSIX relative path."""
    resolved_root = config_root.resolve()
    matcher = _ExcludeMatcher(resolved_root, exclude)
    found: list[tuple[str, Path]] = []

    for dirpath, dirnames, filenames in os.walk(resolved_root, topdown=True, followlinks=False):
        cur_dir = Path(dirpath)
        rel_dir = cur_dir.relative_to(resolved_root)
        rel_dir_prefix = "" if rel_dir == Path(".") else rel_dir.as_posix() + "/"

        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in DEFAULT_PRUNED_DIRS or d.startswith(".."):
                continue
            if matcher.is_excluded(f"{rel_dir_prefix}{d}"):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in filenames:
            if not fname.endswith(_YAML_SUFFIXES):
                continue
            rel_file_posix = f"{rel_dir_prefix}{fname}"
            if matcher.is_excluded(rel_file_posix):
                continue
            candidate = cur_dir / fname
            if _inspect_yamtype_header(candidate, resolved_root) == "yamtype":
                found.append((rel_file_posix, candidate))

    found.sort(key=lambda pair: pair[0])
    return tuple(path for _, path in found)


def _same_existing_file(first: Path, second: Path) -> bool:
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _is_valid_env_name(env_name: str) -> bool:
    if not env_name:
        return False
    return not (
        "\x00" in env_name
        or "/" in env_name
        or "\\" in env_name
        or ".." in env_name
        or env_name.startswith(".")
        or env_name.endswith(".")
    )


def normalize_path_for_root(path: Path, resolved_root: Path) -> Path | None:
    """Resolve only path's parent directory (preserving symlinked leaf names) under root."""
    if path.name in ("", ".", ".."):
        return None
    try:
        norm_parent = path.parent.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    if not norm_parent.is_relative_to(resolved_root):
        return None
    return norm_parent / path.name


def rel_posix_under_root(
    path: Path,
    config_root: Path,
    *,
    root_resolved: bool = False,
) -> str:
    """Return path's POSIX path relative to config_root, handling symlinked roots cleanly."""
    if path.name in ("", ".", ".."):
        return path.name
    try:
        resolved_root = config_root if root_resolved else config_root.resolve()
        norm_parent = path.parent.resolve()
    except (OSError, RuntimeError, ValueError):
        return path.name
    if not norm_parent.is_relative_to(resolved_root):
        return path.name
    return (norm_parent / path.name).relative_to(resolved_root).as_posix()


def _ambiguous_overlay_diag(
    base_rel: str,
    env_label: str,
    first_rel: str,
    second_rel: str,
    second_path: Path,
) -> Diagnostic:
    return Diagnostic(
        code="E013",
        message=(
            f"Ambiguous overlays for '{base_rel}' in environment {env_label!r}: "
            f"both '{first_rel}' and '{second_rel}' exist"
        ),
        file=str(second_path),
    )


def _overlay_owner_base(
    cand_stem: str,
    cand_ext: str,
    dir_bases_longest_first: Sequence[Path],
    stems_with_both_exts: frozenset[str],
) -> tuple[Path, str] | None:
    """Return (owning_base_path, env_part) using longest matching base stem in a directory."""
    for base_path in dir_bases_longest_first:
        prefix = base_path.stem + "."
        if not cand_stem.startswith(prefix):
            continue
        env_part = cand_stem[len(prefix) :]
        if not _is_valid_env_name(env_part):
            continue
        if base_path.stem in stems_with_both_exts and cand_ext != base_path.suffix:
            continue
        return base_path, env_part
    return None


def _group_bases_by_dir(
    base_files: Sequence[Path],
) -> dict[Path, tuple[list[Path], frozenset[str]]]:
    by_dir: dict[Path, list[Path]] = {}
    for base_path in base_files:
        by_dir.setdefault(base_path.parent, []).append(base_path)

    grouped: dict[Path, tuple[list[Path], frozenset[str]]] = {}
    for parent_dir, bases in by_dir.items():
        exts_by_stem: dict[str, set[str]] = {}
        for b in bases:
            exts_by_stem.setdefault(b.stem, set()).add(b.suffix)
        both_exts = frozenset(stem for stem, exts in exts_by_stem.items() if len(exts) > 1)
        longest_first = sorted(bases, key=lambda p: (-len(p.stem), p.name))
        grouped[parent_dir] = (longest_first, both_exts)
    return grouped


def scan_overlays_by_base(
    config_root: Path,
    base_files: Sequence[Path],
    *,
    exclude: Sequence[str] = (),
) -> dict[Path, list[tuple[str, str, Path]]]:
    """Scan sibling untagged overlays per discovered base file using real on-disk filenames."""
    resolved_root = config_root.resolve()
    matcher = _ExcludeMatcher(resolved_root, exclude)

    norm_to_orig: dict[Path, Path] = {}
    norm_bases: list[Path] = []
    per_base_env: dict[Path, list[tuple[str, str, Path]]] = {b: [] for b in base_files}
    for base_path in base_files:
        norm_base = normalize_path_for_root(base_path, resolved_root)
        if norm_base is None:
            continue
        norm_to_orig[norm_base] = base_path
        norm_bases.append(norm_base)

    norm_base_set = frozenset(norm_bases)
    grouped = _group_bases_by_dir(norm_bases)
    for parent_dir, (longest_first, both_exts) in grouped.items():
        try:
            entries = sorted(parent_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for candidate in entries:
            if not candidate.name.endswith(_YAML_SUFFIXES) or candidate in norm_base_set:
                continue
            cand_rel = candidate.relative_to(resolved_root).as_posix()
            if matcher.is_excluded(cand_rel):
                continue
            owner = _overlay_owner_base(candidate.stem, candidate.suffix, longest_first, both_exts)
            if owner is None:
                continue
            if _inspect_yamtype_header(candidate, resolved_root) not in ("plain", "unreadable"):
                continue
            norm_owner, env_part = owner
            per_base_env[norm_to_orig[norm_owner]].append((cand_rel, env_part, candidate))

    for items in per_base_env.values():
        items.sort(key=lambda item: item[0])
    return per_base_env


def _env_matches_overlay(
    base_stem: str,
    ov_path: Path,
    env_part: str,
    target_env: str,
) -> bool:
    if env_part == target_env:
        return True
    if env_part.casefold() != target_env.casefold():
        return False
    probe = ov_path.parent / f"{base_stem}.{target_env}{ov_path.suffix}"
    return _same_existing_file(ov_path, probe)


def _e012_empty_env(env_source: EnvSource, config_root: Path) -> Diagnostic:
    if env_source == "--env":
        msg = "--env '' is empty; specify a non-empty environment name or omit --env"
    else:
        msg = (
            "YAMTYPE_ENV='' is set to an empty string; "
            "unset YAMTYPE_ENV to load base config without overlays"
        )
    return Diagnostic(code="E012", message=msg, file=str(config_root))


def _e012_invalid_env(active_env: str, env_source: EnvSource, config_root: Path) -> Diagnostic:
    if env_source == "--env":
        msg = f"--env {active_env!r} is invalid; no valid matching overlay file exists"
    else:
        msg = f"YAMTYPE_ENV={active_env!r} is set, but no valid matching overlay file exists"
    return Diagnostic(code="E012", message=msg, file=str(config_root))


def _e012_missing_overlay(
    active_env: str,
    env_source: EnvSource,
    resolved_root: Path,
) -> Diagnostic:
    if env_source == "--env":
        msg = (
            f"--env {active_env!r} was specified, but no matching '*.{active_env}.yaml' "
            f"or '*.{active_env}.yml' overlay file exists under {resolved_root}"
        )
    else:
        msg = (
            f"YAMTYPE_ENV={active_env!r} is set, but no matching '*.{active_env}.yaml' "
            f"or '*.{active_env}.yml' overlay file exists under {resolved_root}"
        )
    return Diagnostic(code="E012", message=msg, file=str(resolved_root))


def resolve_active_overlays(
    base_files: Sequence[Path],
    active_env: str,
    config_root: Path,
    *,
    exclude: Sequence[str] = (),
    scanned_overlays: Mapping[Path, Sequence[tuple[str, str, Path]]] | None = None,
    env_source: EnvSource = "YAMTYPE_ENV",
) -> tuple[dict[Path, Path], list[Diagnostic]]:
    """Resolve matching untagged overlay files for the active environment across all base files."""
    if active_env == "":
        return {}, [_e012_empty_env(env_source, config_root)]
    if not _is_valid_env_name(active_env):
        return {}, [_e012_invalid_env(active_env, env_source, config_root)]

    resolved_root = config_root.resolve()
    per_base = (
        scanned_overlays
        if scanned_overlays is not None
        else scan_overlays_by_base(resolved_root, base_files, exclude=exclude)
    )
    active_map: dict[Path, Path] = {}
    diags: list[Diagnostic] = []

    for base_path in base_files:
        matches: list[tuple[str, Path]] = []
        for cand_rel, env_part, cand_path in per_base.get(base_path, ()):
            if _env_matches_overlay(base_path.stem, cand_path, env_part, active_env):
                matches.append((cand_rel, cand_path))

        if len(matches) > 1:
            base_rel = rel_posix_under_root(base_path, resolved_root, root_resolved=True)
            diags.append(
                _ambiguous_overlay_diag(
                    base_rel,
                    active_env,
                    matches[0][0],
                    matches[1][0],
                    matches[1][1],
                )
            )
        elif len(matches) == 1:
            active_map[base_path] = matches[0][1]

    if not active_map and not diags:
        diags.append(_e012_missing_overlay(active_env, env_source, resolved_root))
    return active_map, diags


def resolve_active_env_arg(
    env_name: str | UseEnvironType | None,
    *,
    ignore_overlay: bool,
) -> str | None:
    if ignore_overlay:
        return None
    if isinstance(env_name, UseEnvironType):
        return os.environ.get("YAMTYPE_ENV")
    return env_name


def discover_overlays_by_base(
    config_root: Path,
    base_files: Sequence[Path],
    *,
    exclude: Sequence[str] = (),
    scanned_overlays: Mapping[Path, Sequence[tuple[str, str, Path]]] | None = None,
) -> tuple[dict[Path, tuple[Path, ...]], list[Diagnostic]]:
    """Return sibling untagged overlays mapped per discovered base file, plus ambiguity errors."""
    resolved_root = config_root.resolve()
    per_base = (
        scanned_overlays
        if scanned_overlays is not None
        else scan_overlays_by_base(resolved_root, base_files, exclude=exclude)
    )
    result: dict[Path, tuple[Path, ...]] = {}
    diags: list[Diagnostic] = []

    for base_path in base_files:
        items = list(per_base.get(base_path, ()))
        seen_envs: list[tuple[str, str]] = []
        base_rel = rel_posix_under_root(base_path, resolved_root, root_resolved=True)
        for cand_rel, env_part, cand_path in items:
            conflict_rel: str | None = None
            for prev_rel, prev_env in seen_envs:
                if _env_matches_overlay(base_path.stem, cand_path, env_part, prev_env):
                    conflict_rel = prev_rel
                    break
            if conflict_rel is not None:
                diags.append(
                    _ambiguous_overlay_diag(base_rel, env_part, conflict_rel, cand_rel, cand_path)
                )
            else:
                seen_envs.append((cand_rel, env_part))
        result[base_path] = tuple(cand_path for _, _, cand_path in items)

    return result, diags


def discover_overlays(
    config_root: Path,
    *,
    base_files: Sequence[Path] | None = None,
    exclude: Sequence[str] = (),
) -> tuple[Path, ...]:
    """Return all sibling untagged overlays across discovered base files in sorted POSIX order."""
    resolved_root = config_root.resolve()
    bases = (
        tuple(base_files)
        if base_files is not None
        else discover_yamtype_files(resolved_root, exclude=exclude)
    )
    by_base, _ = discover_overlays_by_base(resolved_root, bases, exclude=exclude)
    all_overlays: list[tuple[str, Path]] = []
    for ovs in by_base.values():
        for ov in ovs:
            all_overlays.append((rel_posix_under_root(ov, resolved_root, root_resolved=True), ov))
    all_overlays.sort(key=lambda pair: pair[0])
    return tuple(p for _, p in all_overlays)
