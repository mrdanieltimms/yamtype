from __future__ import annotations

import os
import re
import stat
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import BinaryIO, Literal, NamedTuple

from ._env import (
    MAX_CONFIG_FILE_BYTES,
    check_not_symlink_loop,
    is_existing_non_dir,
    is_valid_env_name,
    open_safe_regular_file,
)
from ._grammar import Diagnostic

EnvSource = Literal["YAMTYPE_ENV", "--env"]

_PREFILTER_CHUNK_BYTES: int = 4096
_MAX_HEADER_TOKEN_BYTES: int = 64
_YAML_SUFFIXES: tuple[str, str] = (".yaml", ".yml")
_NEAR_MISS_STEM_RE = re.compile(r"^!+([A-Za-z0-9_-]+)")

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
        "site-packages",
        "dist-packages",
        "tests",
        "mlruns",
        "mlartifacts",
        "wandb",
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


def _damerau_levenshtein(a: str, b: str) -> int:
    """Compute optimal string alignment (Damerau-Levenshtein) edit distance."""
    if a == b:
        return 0
    len_a, len_b = len(a), len(b)
    if len_a == 0:
        return len_b
    if len_b == 0:
        return len_a
    d = [[0] * (len_b + 1) for _ in range(len_a + 1)]
    for i in range(len_a + 1):
        d[i][0] = i
    for j in range(len_b + 1):
        d[0][j] = j
    for i in range(1, len_a + 1):
        for j in range(1, len_b + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            best = min(
                d[i - 1][j] + 1,
                d[i][j - 1] + 1,
                d[i - 1][j - 1] + cost,
            )
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                best = min(best, d[i - 2][j - 2] + 1)
            d[i][j] = best
    return d[len_a][len_b]


def _is_near_miss_yamtype_header(token: str) -> bool:
    """Return True if a non-!yamtype leading tag token looks like a typo for !yamtype."""
    if not token.startswith("!") or token.startswith("!<"):
        return False
    if token == "!yamtype" or token.startswith("!yamtype("):
        return False
    match = _NEAR_MISS_STEM_RE.match(token)
    if match is None:
        return False
    stem = match.group(1)
    norm = stem.lower().replace("-", "").replace("_", "")
    if norm == "yamtype":
        return True
    if not (5 <= len(norm) <= 10):
        return False
    dist = _damerau_levenshtein(norm, "yamtype")
    if dist <= 1:
        return True
    return dist == 2 and ("yam" in norm or "yml" in norm or norm.startswith("ya"))


def _suggest_closest_env(env_name: str, allowed: Sequence[str]) -> str | None:
    if not allowed:
        return None
    target = env_name.casefold()
    best_match: str | None = None
    best_dist: int | None = None
    for cand in allowed:
        dist = _damerau_levenshtein(target, cand.casefold())
        max_dist = 1 if len(cand) <= 3 else 2
        if dist <= max_dist and (best_dist is None or dist < best_dist):
            best_dist = dist
            best_match = cand
    return best_match


class _HeaderInspection(NamedTuple):
    kind: Literal["yamtype", "near_miss", "plain"]
    tag: str | None = None
    line: int | None = None
    col: int | None = None


class NearMissHeader(NamedTuple):
    """A non-yamtype YAML file whose leading tag looks like a typo for !yamtype."""

    path: Path
    rel_path: str
    tag: str
    line: int
    col: int


class DiscoveryResult(NamedTuple):
    """Discovered !yamtype base files along with near-miss warnings and skipped sub-projects."""

    base_files: tuple[Path, ...]
    near_misses: tuple[NearMissHeader, ...]
    skipped_subprojects: tuple[str, ...] = ()


def _extract_header_token(rest: bytes) -> str:
    limit = min(len(rest), _MAX_HEADER_TOKEN_BYTES)
    end = 0
    while end < limit:
        b = rest[end]
        if b <= 0x20 or b == 0x7F or b == 0x23:  # whitespace, control, DEL, '#'
            break
        end += 1
    return rest[:end].decode("utf-8", errors="replace")


def _has_header_token_terminator(rest: bytes) -> bool:
    if len(rest) >= _MAX_HEADER_TOKEN_BYTES:
        return True
    return any(b <= 0x20 or b == 0x7F or b == 0x23 for b in rest)


def _is_exact_yamtype_header(rest: bytes) -> bool:
    """Return True iff rest begins with exact '!yamtype' (not a stem typo like '!yamtypes')."""
    if not rest.startswith(b"!yamtype"):
        return False
    if len(rest) == 8:
        return True
    b = rest[8]
    # Stem continuation chars (letters, digits, '_', '-') mean a tag-name typo (e.g. '!yamtypes')
    return not (0x41 <= b <= 0x5A or 0x61 <= b <= 0x7A or 0x30 <= b <= 0x39 or b in (0x5F, 0x2D))


def _classify_comment_near_miss(
    rest: bytes,
    *,
    line_no: int,
    col: int,
) -> _HeaderInspection | None:
    """Detect commented-out '# !yamtype' / '#!yamtype' (or typo) headers."""
    after_hash = rest[1:]
    ws_after = len(after_hash) - len(after_hash.lstrip(b" \t"))
    body = after_hash[ws_after:]
    if not body.startswith(b"!"):
        return None
    token = _extract_header_token(body)
    if _is_exact_yamtype_header(body) or _is_near_miss_yamtype_header(token):
        prefix = "# " if ws_after > 0 else "#"
        return _HeaderInspection("near_miss", tag=f"{prefix}{token}", line=line_no, col=col)
    return None


def _classify_header_token(rest: bytes, *, line_no: int, col: int) -> _HeaderInspection:
    if _is_exact_yamtype_header(rest):
        return _HeaderInspection("yamtype", line=line_no, col=col)
    if not rest.startswith(b"!"):
        return _HeaderInspection("plain")
    token = _extract_header_token(rest)
    if _is_near_miss_yamtype_header(token):
        return _HeaderInspection("near_miss", tag=token, line=line_no, col=col)
    if rest.startswith(b"!yamtype"):
        return _HeaderInspection("yamtype", line=line_no, col=col)
    return _HeaderInspection("plain")


def _classify_prefilter_line(
    line: bytes,
    *,
    saw_doc_start: bool,
    leading_ws: int,
    dashes_ws: int = 0,
    line_no: int,
) -> tuple[Literal["skip", "doc_start", "done"], _HeaderInspection]:
    ws = len(line) - len(line.lstrip(b" \t"))
    rest = line[ws:]
    if not rest:
        return "skip", _HeaderInspection("plain")
    if rest.startswith(b"#"):
        commented = _classify_comment_near_miss(rest, line_no=line_no, col=1 + leading_ws + ws)
        return "skip", commented if commented is not None else _HeaderInspection("plain")
    at_col_zero = leading_ws == 0 and ws == 0
    if (
        not saw_doc_start
        and at_col_zero
        and (
            line == b"%YAML"
            or line.startswith((b"%YAML ", b"%YAML\t"))
            or line == b"%TAG"
            or line.startswith((b"%TAG ", b"%TAG\t"))
        )
    ):
        return "skip", _HeaderInspection("plain")
    if (
        not saw_doc_start
        and at_col_zero
        and (line == b"---" or line.startswith((b"--- ", b"---\t")))
    ):
        after_dashes = line[3:]
        ws_after = len(after_dashes) - len(after_dashes.lstrip(b" \t"))
        doc_rest = after_dashes[ws_after:]
        if not doc_rest:
            return "doc_start", _HeaderInspection("plain")
        if doc_rest.startswith(b"#"):
            commented = _classify_comment_near_miss(
                doc_rest, line_no=line_no, col=1 + 3 + dashes_ws + ws_after
            )
            return "doc_start", commented if commented is not None else _HeaderInspection("plain")
        return "done", _classify_header_token(
            doc_rest, line_no=line_no, col=1 + 3 + dashes_ws + ws_after
        )
    return "done", _classify_header_token(rest, line_no=line_no, col=1 + leading_ws + ws)


def _inspect_header_stream(
    fh: BinaryIO,
    max_bytes: int = MAX_CONFIG_FILE_BYTES,
) -> _HeaderInspection:
    total_read = 0
    first_chunk = True
    saw_doc_start = False
    in_discarded_line = False
    prev_cr = False
    line_no = 1
    leading_ws = 0
    dashes_ws = 0
    buf = b""
    commented_near_miss: _HeaderInspection | None = None

    def _finish_plain_or_comment() -> _HeaderInspection:
        if commented_near_miss is not None:
            return commented_near_miss
        return _HeaderInspection("plain")

    while True:
        remaining = max_bytes - total_read
        chunk = fh.read(min(_PREFILTER_CHUNK_BYTES, remaining)) if remaining > 0 else b""
        if not chunk:
            if buf and not in_discarded_line:
                action, inspection = _classify_prefilter_line(
                    buf,
                    saw_doc_start=saw_doc_start,
                    leading_ws=leading_ws,
                    dashes_ws=dashes_ws,
                    line_no=line_no,
                )
                if action == "done":
                    return inspection if inspection.kind != "plain" else _finish_plain_or_comment()
                if (
                    action in ("skip", "doc_start")
                    and inspection.kind == "near_miss"
                    and commented_near_miss is None
                ):
                    commented_near_miss = inspection
            return _finish_plain_or_comment()

        total_read += len(chunk)
        if first_chunk:
            first_chunk = False
            if chunk.startswith(b"\xef\xbb\xbf"):
                chunk = chunk[3:]
        if prev_cr:
            prev_cr = False
            if chunk.startswith(b"\n"):
                chunk = chunk[1:]
        if chunk.endswith(b"\r"):
            prev_cr = True
        chunk = chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n")

        if in_discarded_line:
            nl_idx = chunk.find(b"\n")
            if nl_idx == -1:
                continue
            chunk = chunk[nl_idx + 1 :]
            in_discarded_line = False
            line_no += 1
            leading_ws = 0
            dashes_ws = 0

        buf += chunk

        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            action, inspection = _classify_prefilter_line(
                line,
                saw_doc_start=saw_doc_start,
                leading_ws=leading_ws,
                dashes_ws=dashes_ws,
                line_no=line_no,
            )
            if action == "done":
                return inspection if inspection.kind != "plain" else _finish_plain_or_comment()
            if action == "doc_start":
                saw_doc_start = True
                if inspection.kind == "near_miss" and commented_near_miss is None:
                    commented_near_miss = inspection
            elif inspection.kind == "near_miss" and commented_near_miss is None:
                commented_near_miss = inspection
            line_no += 1
            leading_ws = 0
            dashes_ws = 0

        if buf:
            ws = len(buf) - len(buf.lstrip(b" \t"))
            partial = buf[ws:]
            if not partial:
                leading_ws += len(buf)
                buf = b""
                continue
            if partial.startswith(b"#"):
                if commented_near_miss is None and len(partial) < _MAX_HEADER_TOKEN_BYTES + 16:
                    continue
                if commented_near_miss is None:
                    commented = _classify_comment_near_miss(
                        partial, line_no=line_no, col=1 + leading_ws + ws
                    )
                    if commented is not None:
                        commented_near_miss = commented
                buf = b""
                leading_ws = 0
                dashes_ws = 0
                in_discarded_line = True
                continue
            at_col_zero = leading_ws == 0 and ws == 0
            if not saw_doc_start and at_col_zero:
                if buf.startswith((b"%YAML ", b"%YAML\t", b"%TAG ", b"%TAG\t")):
                    buf = b""
                    in_discarded_line = True
                    continue
                if b"%YAML".startswith(buf) or b"%TAG".startswith(buf) or b"---".startswith(buf):
                    continue
                if buf.startswith((b"--- ", b"---\t")):
                    after_dashes = buf[3:]
                    ws_after = len(after_dashes) - len(after_dashes.lstrip(b" \t"))
                    doc_rest = after_dashes[ws_after:]
                    if doc_rest.startswith(b"#"):
                        if (
                            commented_near_miss is None
                            and len(doc_rest) < _MAX_HEADER_TOKEN_BYTES + 16
                        ):
                            continue
                        if commented_near_miss is None:
                            commented = _classify_comment_near_miss(
                                doc_rest, line_no=line_no, col=1 + 3 + dashes_ws + ws_after
                            )
                            if commented is not None:
                                commented_near_miss = commented
                        saw_doc_start = True
                        buf = b""
                        dashes_ws = 0
                        in_discarded_line = True
                        continue
                    if not doc_rest:
                        if ws_after > 1024:
                            dashes_ws += ws_after - 1
                            buf = b"--- "
                        continue
                    doc_col = 1 + 3 + dashes_ws + ws_after
                    if doc_rest.startswith(b"!"):
                        if len(doc_rest) > 8 and _is_exact_yamtype_header(doc_rest):
                            return _HeaderInspection("yamtype", line=line_no, col=doc_col)
                        if _has_header_token_terminator(doc_rest):
                            insp = _classify_header_token(doc_rest, line_no=line_no, col=doc_col)
                            return insp if insp.kind != "plain" else _finish_plain_or_comment()
                        continue
                    return _finish_plain_or_comment()
            if partial.startswith(b"!"):
                if len(partial) > 8 and _is_exact_yamtype_header(partial):
                    return _HeaderInspection("yamtype", line=line_no, col=1 + leading_ws + ws)
                if _has_header_token_terminator(partial):
                    insp = _classify_header_token(partial, line_no=line_no, col=1 + leading_ws + ws)
                    return insp if insp.kind != "plain" else _finish_plain_or_comment()
                continue
            return _finish_plain_or_comment()


def stream_has_yamtype_header(
    fh: BinaryIO,
    max_bytes: int = MAX_CONFIG_FILE_BYTES,
) -> bool:
    return _inspect_header_stream(fh, max_bytes=max_bytes).kind == "yamtype"


class _ExcludeMatcher:
    """Match POSIX relative paths against exclude rules, safely handling case-insensitive FSes."""

    __slots__ = ("_casefold_map", "_exact", "_resolved_root")

    def __init__(self, resolved_root: Path, exclude: Sequence[str]) -> None:
        self._resolved_root = resolved_root
        expanded: list[str] = []
        seen: set[str] = set()
        for item in exclude:
            if item not in seen:
                seen.add(item)
                expanded.append(item)
            if "/" in item:
                # Resolve symlinked parent directories under root (without resolving leaf symlinks)
                # so rules like `exclude = ["linked_dir/skip.yaml"]` apply when walking via
                # `include = ["linked_dir"]` (whose target dir is resolved under root).
                candidate = resolved_root / item
                try:
                    check_not_symlink_loop(candidate.parent)
                    resolved_parent = candidate.parent.resolve(strict=True)
                    if resolved_parent != candidate.parent:
                        check_not_symlink_loop(resolved_parent)
                except (OSError, RuntimeError, ValueError):
                    continue
                if not resolved_parent.is_relative_to(resolved_root):
                    continue
                canon_parent = _canonicalize_case_under_root(resolved_parent, resolved_root)
                resolved_rel = (canon_parent / candidate.name).relative_to(resolved_root).as_posix()
                if resolved_rel not in seen:
                    seen.add(resolved_rel)
                    expanded.append(resolved_rel)

        self._exact: frozenset[str] = frozenset(expanded)
        cf_map: dict[str, list[str]] = {}
        for item in expanded:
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


def _inspect_yamtype_header_detailed(
    path: Path,
    resolved_root: Path,
) -> tuple[Literal["yamtype", "near_miss", "plain", "unreadable", "skip"], _HeaderInspection]:
    """Classify a candidate YAML path under resolved_root without leaking outside-root files."""
    opened = open_safe_regular_file(path, resolved_root, label="YAML file", root_resolved=True)
    if opened.fh is None:
        status: Literal["unreadable", "skip"] = (
            "unreadable" if opened.is_contained_regular else "skip"
        )
        return status, _HeaderInspection("plain")
    try:
        with opened.fh:
            insp = _inspect_header_stream(opened.fh)
            return insp.kind, insp
    except OSError:
        return "unreadable", _HeaderInspection("plain")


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
    status, _ = _inspect_yamtype_header_detailed(path, resolved_root)
    return "plain" if status == "near_miss" else status


def file_has_yamtype_header(path: Path, resolved_root: Path) -> bool:
    """Return True if path is a contained regular YAML file starting with a !yamtype header."""
    return _inspect_yamtype_header(path, resolved_root) == "yamtype"


def _is_venv_dir(directory: Path) -> bool:
    """Return True if directory looks like a Python or Conda virtual environment."""
    if is_existing_non_dir(directory / "pyvenv.cfg"):
        return True
    conda_meta = directory / "conda-meta"
    if not conda_meta.is_symlink() and conda_meta.is_dir():
        return True
    for bin_name, scripts in (
        ("bin", ("activate",)),
        ("Scripts", ("activate", "activate.bat", "Activate.ps1")),
    ):
        bin_dir = directory / bin_name
        if not bin_dir.is_symlink() and any(is_existing_non_dir(bin_dir / s) for s in scripts):
            return True
    return False


def _effective_include_file(candidate: Path, resolved_target: Path, resolved_root: Path) -> Path:
    return _canonicalize_case_under_root(
        (candidate.parent.resolve(strict=True) / candidate.name)
        if candidate.is_symlink()
        else resolved_target,
        resolved_root,
    )


def _classify_subdir_prune(
    cur_dir: Path,
    dirname: str,
    rel_dir_prefix: str,
    matcher: _ExcludeMatcher,
) -> Literal["keep", "prune", "subproject"]:
    if dirname.startswith(".") or dirname in DEFAULT_PRUNED_DIRS:
        return "prune"
    if matcher.is_excluded(f"{rel_dir_prefix}{dirname}"):
        return "prune"
    subdir = cur_dir / dirname
    if subdir.is_symlink():
        return "prune"
    if _is_venv_dir(subdir) or os.path.lexists(subdir / ".git"):
        return "prune"
    if _has_root_marker(subdir):
        return "subproject"
    return "keep"


def validate_include_paths(
    config_root: Path,
    include: Sequence[str],
) -> list[Diagnostic]:
    """Validate configured `include` paths exist as contained files/dirs under config_root."""
    resolved_root = config_root.resolve()
    diags: list[Diagnostic] = []
    for rel_entry in include:
        candidate = resolved_root / rel_entry
        try:
            check_not_symlink_loop(candidate)
            resolved_target = candidate.resolve(strict=True)
            if resolved_target != candidate:
                check_not_symlink_loop(resolved_target)
        except FileNotFoundError:
            diags.append(
                Diagnostic(
                    code="E006",
                    message=(
                        f"Configured 'include' path {rel_entry!r} does not exist "
                        f"under project root {resolved_root}"
                    ),
                    file=str(candidate),
                )
            )
            continue
        except (OSError, RuntimeError, ValueError):
            diags.append(
                Diagnostic(
                    code="E006",
                    message=(
                        f"Failed to resolve configured 'include' path {rel_entry!r}: "
                        "broken symlink, symlink loop, or inaccessible path"
                    ),
                    file=str(candidate),
                )
            )
            continue
        if not resolved_target.is_relative_to(resolved_root):
            diags.append(
                Diagnostic(
                    code="E006",
                    message=(
                        f"Refusing to scan configured 'include' path {rel_entry!r}: "
                        "path resolves outside project root"
                    ),
                    file=str(candidate),
                )
            )
            continue
        try:
            st = os.stat(resolved_target)
        except OSError:
            diags.append(
                Diagnostic(
                    code="E006",
                    message=f"Failed to stat configured 'include' path {rel_entry!r}",
                    file=str(candidate),
                )
            )
            continue
        if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
            diags.append(
                Diagnostic(
                    code="E006",
                    message=(
                        f"Configured 'include' path {rel_entry!r} is neither a regular file "
                        "nor a directory"
                    ),
                    file=str(candidate),
                )
            )
            continue
        if stat.S_ISREG(st.st_mode):
            effective_file = _effective_include_file(candidate, resolved_target, resolved_root)
            if not effective_file.name.endswith(_YAML_SUFFIXES):
                diags.append(
                    Diagnostic(
                        code="E006",
                        message=(
                            f"Configured 'include' file {rel_entry!r} must have a "
                            "'.yaml' or '.yml' extension"
                        ),
                        file=str(candidate),
                    )
                )
    return diags


def _scan_dir_for_yamtype(
    start_dir: Path,
    resolved_root: Path,
    matcher: _ExcludeMatcher,
    seen_rel: set[str],
    found: list[tuple[str, Path]],
    near_misses: list[tuple[str, NearMissHeader]],
    skipped_subprojects: set[str],
) -> None:
    for dirpath, dirnames, filenames in os.walk(start_dir, topdown=True, followlinks=False):
        cur_dir = Path(dirpath)
        rel_dir = cur_dir.relative_to(resolved_root)
        rel_dir_prefix = "" if rel_dir == Path(".") else rel_dir.as_posix() + "/"

        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            reason = _classify_subdir_prune(cur_dir, d, rel_dir_prefix, matcher)
            if reason == "subproject":
                skipped_subprojects.add(f"{rel_dir_prefix}{d}")
                continue
            if reason == "prune":
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in filenames:
            if not fname.endswith(_YAML_SUFFIXES):
                continue
            rel_file_posix = f"{rel_dir_prefix}{fname}"
            if rel_file_posix in seen_rel or matcher.is_excluded(rel_file_posix):
                continue
            seen_rel.add(rel_file_posix)
            candidate = cur_dir / fname
            status, insp = _inspect_yamtype_header_detailed(candidate, resolved_root)
            if status == "yamtype":
                found.append((rel_file_posix, candidate))
            elif status == "near_miss" and insp.tag is not None:
                near_misses.append(
                    (
                        rel_file_posix,
                        NearMissHeader(
                            path=candidate,
                            rel_path=rel_file_posix,
                            tag=insp.tag,
                            line=insp.line or 1,
                            col=insp.col or 1,
                        ),
                    )
                )


def _same_lstat_entry(first: Path, second: Path) -> bool:
    try:
        st1 = os.lstat(first)
        st2 = os.lstat(second)
    except OSError:
        return False
    return st1.st_ino != 0 and os.path.samestat(st1, st2)


def _canonicalize_case_under_root(path: Path, resolved_root: Path) -> Path:
    """Resolve real on-disk component casing under resolved_root (handles case-insensitive FS)."""
    try:
        rel_parts = path.relative_to(resolved_root).parts
    except ValueError:
        return path
    cur = resolved_root
    for part in rel_parts:
        candidate = cur / part
        matched: str | None = None
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    if entry.name == part:
                        matched = entry.name
                        break
                    if entry.name.casefold() == part.casefold() and _same_lstat_entry(
                        Path(entry.path), candidate
                    ):
                        matched = entry.name
                        break
        except OSError:
            return path
        cur = cur / (matched if matched is not None else part)
    return cur


def discover_yamtype_files_detailed(
    config_root: Path,
    *,
    exclude: Sequence[str] = (),
    include: Sequence[str] | None = None,
) -> DiscoveryResult:
    """Recursively discover !yamtype-tagged *.yaml/*.yml files and near-miss headers."""
    resolved_root = config_root.resolve()
    matcher = _ExcludeMatcher(resolved_root, exclude)
    seen_rel: set[str] = set()
    found: list[tuple[str, Path]] = []
    near_misses: list[tuple[str, NearMissHeader]] = []
    skipped_subprojects: set[str] = set()

    if include is None:
        _scan_dir_for_yamtype(
            resolved_root,
            resolved_root,
            matcher,
            seen_rel,
            found,
            near_misses,
            skipped_subprojects,
        )
    else:
        for rel_entry in include:
            if matcher.is_excluded(rel_entry):
                continue
            candidate = resolved_root / rel_entry
            try:
                check_not_symlink_loop(candidate)
                resolved_target = candidate.resolve(strict=True)
                if resolved_target != candidate:
                    check_not_symlink_loop(resolved_target)
            except (OSError, RuntimeError, ValueError):
                continue
            if not resolved_target.is_relative_to(resolved_root):
                continue
            try:
                st = os.stat(resolved_target)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                walk_root = _canonicalize_case_under_root(resolved_target, resolved_root)
                rel_walk = walk_root.relative_to(resolved_root).as_posix()
                if rel_walk != "." and matcher.is_excluded(rel_walk):
                    continue
                _scan_dir_for_yamtype(
                    walk_root,
                    resolved_root,
                    matcher,
                    seen_rel,
                    found,
                    near_misses,
                    skipped_subprojects,
                )
            elif stat.S_ISREG(st.st_mode):
                effective_file = _effective_include_file(candidate, resolved_target, resolved_root)
                if not effective_file.name.endswith(_YAML_SUFFIXES):
                    continue
                rel_file_posix = rel_posix_under_root(
                    effective_file, resolved_root, root_resolved=True
                )
                if rel_file_posix in seen_rel or matcher.is_excluded(rel_file_posix):
                    continue
                seen_rel.add(rel_file_posix)
                status, insp = _inspect_yamtype_header_detailed(effective_file, resolved_root)
                if status == "yamtype":
                    found.append((rel_file_posix, effective_file))
                elif status == "near_miss" and insp.tag is not None:
                    near_misses.append(
                        (
                            rel_file_posix,
                            NearMissHeader(
                                path=effective_file,
                                rel_path=rel_file_posix,
                                tag=insp.tag,
                                line=insp.line or 1,
                                col=insp.col or 1,
                            ),
                        )
                    )

    found.sort(key=lambda pair: pair[0])
    near_misses.sort(key=lambda pair: pair[0])
    return DiscoveryResult(
        base_files=tuple(path for _, path in found),
        near_misses=tuple(nm for _, nm in near_misses),
        skipped_subprojects=tuple(sorted(skipped_subprojects)),
    )


def list_scanned_dirs(
    config_root: Path,
    *,
    exclude: Sequence[str] = (),
    include: Sequence[str] | None = None,
) -> tuple[Path, ...]:
    """Return all non-pruned directories scanned during YAML discovery under config_root."""
    resolved_root = config_root.resolve()
    matcher = _ExcludeMatcher(resolved_root, exclude)
    start_dirs: list[Path] = []
    if include is None:
        start_dirs.append(resolved_root)
    else:
        for rel_entry in include:
            if matcher.is_excluded(rel_entry):
                continue
            cand = resolved_root / rel_entry
            try:
                resolved_target = cand.resolve(strict=True)
                st = os.stat(resolved_target)
            except (OSError, RuntimeError, ValueError):
                continue
            if resolved_target.is_relative_to(resolved_root) and stat.S_ISDIR(st.st_mode):
                start_dirs.append(resolved_target)

    seen_dirs: set[Path] = set()
    scanned: list[Path] = []
    for start in start_dirs:
        for dirpath, dirnames, _filenames in os.walk(start, topdown=True, followlinks=False):
            cur_dir = Path(dirpath)
            try:
                rel_dir = cur_dir.relative_to(resolved_root)
            except ValueError:
                dirnames[:] = []
                continue
            rel_prefix = "" if rel_dir == Path(".") else rel_dir.as_posix() + "/"
            dirnames[:] = [
                d
                for d in sorted(dirnames)
                if _classify_subdir_prune(cur_dir, d, rel_prefix, matcher) == "keep"
            ]
            if cur_dir not in seen_dirs:
                seen_dirs.add(cur_dir)
                scanned.append(cur_dir)
    return tuple(scanned)


def discover_yamtype_files(
    config_root: Path,
    *,
    exclude: Sequence[str] = (),
    include: Sequence[str] | None = None,
) -> tuple[Path, ...]:
    """Recursively discover !yamtype-tagged *.yaml/*.yml files sorted by POSIX relative path."""
    return discover_yamtype_files_detailed(
        config_root,
        exclude=exclude,
        include=include,
    ).base_files


def _same_existing_file(first: Path, second: Path) -> bool:
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _is_valid_env_name(env_name: str) -> bool:
    return is_valid_env_name(env_name)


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


def _format_allowed_envs_suffix(env_name: str, allowed_environments: Sequence[str]) -> str:
    if not allowed_environments:
        return "'environments' is configured as empty (no overlays allowed)"
    listed = ", ".join(repr(e) for e in allowed_environments)
    suggestion = _suggest_closest_env(env_name, allowed_environments)
    hint = f" (did you mean {suggestion!r}?)" if suggestion is not None else ""
    return f"allowed environments: ({listed}){hint}"


def _e014_unlisted_active_env(
    active_env: str,
    allowed_environments: Sequence[str],
    env_source: EnvSource,
    config_root: Path,
) -> Diagnostic:
    suffix = _format_allowed_envs_suffix(active_env, allowed_environments)
    prefix = f"--env {active_env!r}" if env_source == "--env" else f"YAMTYPE_ENV={active_env!r}"
    msg = f"{prefix} is not in configured environments; {suffix}"
    return Diagnostic(code="E014", message=msg, file=str(config_root))


def _e014_unlisted_overlay_file(
    cand_rel: str,
    env_part: str,
    allowed_environments: Sequence[str],
    cand_path: Path,
) -> Diagnostic:
    suffix = _format_allowed_envs_suffix(env_part, allowed_environments)
    msg = f"Overlay '{cand_rel}' has unlisted environment {env_part!r}; {suffix}"
    return Diagnostic(code="E014", message=msg, file=str(cand_path))


def validate_overlay_environments(
    base_files: Sequence[Path],
    per_base: Mapping[Path, Sequence[tuple[str, str, Path]]],
    allowed_environments: Sequence[str],
) -> list[Diagnostic]:
    """Return E014 diagnostics for any sibling overlay whose env is not in allowed_environments."""
    allowed_set = frozenset(allowed_environments)
    diags: list[Diagnostic] = []
    for base_path in base_files:
        for cand_rel, env_part, cand_path in per_base.get(base_path, ()):
            if env_part not in allowed_set:
                diags.append(
                    _e014_unlisted_overlay_file(cand_rel, env_part, allowed_environments, cand_path)
                )
    return diags


def resolve_active_overlays(
    base_files: Sequence[Path],
    active_env: str,
    config_root: Path,
    *,
    exclude: Sequence[str] = (),
    scanned_overlays: Mapping[Path, Sequence[tuple[str, str, Path]]] | None = None,
    env_source: EnvSource = "YAMTYPE_ENV",
    allowed_environments: Sequence[str] | None = None,
) -> tuple[dict[Path, Path], list[Diagnostic]]:
    """Resolve matching untagged overlay files for the active environment across all base files."""
    if active_env == "":
        return {}, [_e012_empty_env(env_source, config_root)]
    if not _is_valid_env_name(active_env):
        return {}, [_e012_invalid_env(active_env, env_source, config_root)]

    resolved_root = config_root.resolve()
    allowed_set = frozenset(allowed_environments) if allowed_environments is not None else None
    if allowed_set is not None and active_env not in allowed_set:
        assert allowed_environments is not None
        return {}, [
            _e014_unlisted_active_env(active_env, allowed_environments, env_source, resolved_root)
        ]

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
            if allowed_set is not None:
                assert allowed_environments is not None
                if env_part not in allowed_set:
                    diags.append(
                        _e014_unlisted_overlay_file(
                            cand_rel, env_part, allowed_environments, cand_path
                        )
                    )
                is_match = env_part == active_env
            else:
                is_match = _env_matches_overlay(base_path.stem, cand_path, env_part, active_env)
            if is_match:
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

    if not active_map and not diags and allowed_set is None:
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
    allowed_environments: Sequence[str] | None = None,
) -> tuple[dict[Path, tuple[Path, ...]], list[Diagnostic]]:
    """Return sibling untagged overlays mapped per discovered base file, plus overlay errors."""
    resolved_root = config_root.resolve()
    per_base = (
        scanned_overlays
        if scanned_overlays is not None
        else scan_overlays_by_base(resolved_root, base_files, exclude=exclude)
    )
    allowed_set = frozenset(allowed_environments) if allowed_environments is not None else None
    result: dict[Path, tuple[Path, ...]] = {}
    diags: list[Diagnostic] = []

    for base_path in base_files:
        items = list(per_base.get(base_path, ()))
        seen_envs: list[tuple[str, str]] = []
        base_rel = rel_posix_under_root(base_path, resolved_root, root_resolved=True)
        for cand_rel, env_part, cand_path in items:
            if allowed_set is not None and env_part not in allowed_set:
                assert allowed_environments is not None
                diags.append(
                    _e014_unlisted_overlay_file(cand_rel, env_part, allowed_environments, cand_path)
                )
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
