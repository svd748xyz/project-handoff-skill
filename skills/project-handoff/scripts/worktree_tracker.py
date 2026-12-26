#!/usr/bin/env python3
"""Pure-Python Git fast-path and racy-safe dirty worktree fingerprinting."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import posixpath
import re
import stat
import struct
import subprocess
import time
import zlib
from pathlib import Path
from typing import Any, Callable

STATE_DIR = ".agent-handoff"
HANDOFF_FILE = "handoff.json"
PROJECT_DOC_FILE = "project-doc.json"
SNAPSHOT_FILE = "worktree.snapshot.json"
EVIDENCE_CACHE_FILE = "evidence.cache.json"
DELTA_FILE = "delta.json"
LEGACY_HANDOFF_NAME = "项目开发交接.md"
NO_GIT = "not-a-git-repository"

SMALL_FILE_LIMIT = 2 * 1024 * 1024
HASH_CHUNK_BYTES = 1024 * 1024
MAX_LOG_LINES = 30
_RACY_WINDOW_NS = 50_000_000

EXCLUDED_REL_PREFIXES = (
    f"{STATE_DIR}/",
    STATE_DIR,
    LEGACY_HANDOFF_NAME,
    f"{LEGACY_HANDOFF_NAME}.candidate",
)
_EXCL_PREFIXES = tuple(p.rstrip("/") for p in EXCLUDED_REL_PREFIXES)
_EXCL_PREFIXES_CI = tuple(p.casefold() for p in _EXCL_PREFIXES)
GIT_EXCLUDES = tuple(
    f":(exclude){p}"
    for p in (
        STATE_DIR,
        f"{STATE_DIR}/**",
        LEGACY_HANDOFF_NAME,
        f"{LEGACY_HANDOFF_NAME}.candidate",
    )
)

LEGACY_META_RE = re.compile(
    r"<!--\s*project-handoff-meta\s*\r?\n(?P<body>.*?)\r?\n-->",
    re.DOTALL,
)
LEGACY_SECTION_RE = re.compile(r"<!--\s*section:\s*([a-z0-9-]+)\s*-->")

_SLASH_RE = re.compile(r"/+")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")
_SIMPLE_CHAR_CLASS_RE = re.compile(r"\[[A-Za-z0-9_]+\]")

_CFG_BAIL_RE = re.compile(
    r"(?im)^\s*(?:bare\s*=\s*true|sparsecheckout\s*=\s*true|"
    r"excludesfile\s*=|attributesfile\s*=|showuntrackedfiles\s*=|worktree\s*=)"
)
_FILEMODE_FALSE_RE = re.compile(r"(?im)^\s*filemode\s*=\s*false\b")
_IGNORECASE_TRUE_RE = re.compile(r"(?im)^\s*ignorecase\s*=\s*true\b")
_IGNORECASE_FALSE_RE = re.compile(r"(?im)^\s*ignorecase\s*=\s*false\b")
_BARE_TRUE_RE = re.compile(r"(?im)^\s*bare\s*=\s*true\b")
_EXCLUDESFILE_CFG_RE = re.compile(r"(?im)^\s*excludesfile\s*=")

_GIT_SPECIAL_NAMES = {".git", ".gitignore", ".gitattributes"}
_GIT_OVERRIDE_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
_GIT_CONFIG_ENV = ("GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT")

# Store-time racy-safe module caches (only populated when st_mtime_ns < t0 - 50ms).
_IDX_CACHE: dict[
    str,
    tuple[int, int, int, dict[str, tuple[int, int, int, int, bytes]], str | None],
] = {}
_TXT_CACHE: dict[str, tuple[int, int, int, str]] = {}
_TREE_CACHE: dict[str, str] = {}
_BLOB_CACHE: dict[str, tuple[int, int, int, bytes, str, bool]] = {}


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _rcache(path: Path) -> str | None:
    """Read a text file with a store-time racy-safe stat cache."""
    try:
        st = path.stat()
        key = str(path)
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        cached = _TXT_CACHE.get(key)
        if cached is not None and cached[:3] == sig:
            return cached[3]
        t0 = time.time_ns()
        text = _read_text(path)
        if st.st_mtime_ns < t0 - _RACY_WINDOW_NS:
            if len(_TXT_CACHE) > 64:
                _TXT_CACHE.clear()
            _TXT_CACHE[key] = (*sig, text)
        return text
    except OSError:
        return None


def resolve_root(root: Path) -> Path:
    resolved = root.expanduser().resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError(f"project root must be an existing directory: {root}")
    return resolved


def state_dir(root: Path) -> Path:
    return root / STATE_DIR


def _norm_git_path(path_str: str) -> str:
    """Normalize a Git porcelain path without stripping leading filename spaces."""
    s = path_str.replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.rstrip("/")


def norm_rel(path_str: str) -> str:
    """Idempotently normalize a repo-relative path string."""
    raw_stripped = path_str.strip()
    s = path_str.replace("\\", "/")
    while True:
        prev = s
        s = s.strip()
        while s.startswith("./"):
            s = s[2:].lstrip()
        if not s:
            return ""
        s = _SLASH_RE.sub("/", s)
        s = "/" if s == "/" else posixpath.normpath(s)
        if s == "." and raw_stripped != ".":
            return ""
        if s == prev:
            return s


def is_handoff_internal(rel: str) -> bool:
    """Return True if rel points to handoff-managed state files."""
    if not rel:
        return False
    if not rel[0].isspace() and rel[0] not in ".项\\/" and ".." not in rel:
        return False
    normalized = norm_rel(rel)
    if not normalized:
        return False
    if os.name == "nt":
        key = normalized.casefold()
        prefixes = _EXCL_PREFIXES_CI
    else:
        key = normalized
        prefixes = _EXCL_PREFIXES
    return any(key == p or key.startswith(p + "/") for p in prefixes)


def _is_link_or_reparse(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or (
        os.name == "nt" and bool(getattr(st, "st_file_attributes", 0) & 0x400)
    )


def safe_resolve_child(root: Path, rel_path: str) -> tuple[Path | None, str | None]:
    """Resolve rel_path strictly inside root, rejecting escapes and special paths."""
    if not isinstance(rel_path, str):
        return None, "path must be a string"
    if "\x00" in rel_path:
        return None, f"NUL byte in path: {rel_path!r}"
    raw = rel_path.strip().replace("\\", "/")
    if not raw:
        return None, "empty path"
    if raw[0] == "/" or _DRIVE_RE.match(raw):
        return None, f"path must be repo-relative, not absolute: {rel_path}"

    normalized = norm_rel(raw)
    if not normalized:
        return None, "empty path"
    if (
        normalized.startswith("/")
        or any(_DRIVE_RE.match(part) for part in normalized.split("/"))
        or (os.name == "nt" and ":" in normalized)
    ):
        return None, f"path must be repo-relative, not absolute: {rel_path}"
    if normalized == ".." or normalized.startswith("../"):
        return None, f"path escapes project root: {rel_path}"

    candidate = Path(normalized)
    if candidate.is_absolute() or candidate.drive or candidate.root:
        return None, f"path must be repo-relative, not absolute: {rel_path}"

    cur = root
    needs_full_resolve = False
    for part in normalized.split("/"):
        if not part or part == ".":
            continue
        cur = cur / part
        try:
            st = os.lstat(cur)
            if _is_link_or_reparse(st):
                needs_full_resolve = True
                break
        except FileNotFoundError:
            break
        except OSError:
            needs_full_resolve = True
            break

    if not needs_full_resolve:
        return (root if normalized == "." else root / candidate), None

    try:
        base = root.resolve(strict=False)
        resolved = (base / candidate).resolve(strict=False)
        resolved.relative_to(base)
        return resolved, None
    except ValueError:
        return None, f"path escapes project root: {rel_path}"
    except OSError as exc:
        return None, f"cannot resolve {rel_path}: {exc}"


def git_run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.quotepath=false", "-C", str(root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def git_run_bytes(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.quotepath=false", "-C", str(root), *args],
        capture_output=True,
        check=False,
    )


def file_fingerprint(
    path: Path,
    *,
    cached: dict[str, Any] | None = None,
    snap_mtime_ns: int | None = None,
    preloaded_dg: str | None = None,
    st: os.stat_result | None = None,
) -> dict[str, Any]:
    """Compute a deterministic content/stat fingerprint for a file or directory."""
    if st is None:
        try:
            st = path.lstat()
        except FileNotFoundError:
            return {"kind": "missing", "digest": "missing"}
        except OSError as exc:
            return {"kind": "error", "digest": f"error:{exc}"}

    if _is_link_or_reparse(st):
        try:
            target = os.fsencode(os.readlink(path))
            return {"kind": "link", "digest": "link:" + hashlib.sha256(target).hexdigest()}
        except OSError as exc:
            return {"kind": "error", "digest": f"error:{exc}"}

    if stat.S_ISDIR(st.st_mode):
        # Explicit directory watches include nested changes without following links.
        hasher = hashlib.sha256()
        max_mtime, count = st.st_mtime_ns, 0
        stack = [path]
        try:
            while stack:
                directory = stack.pop()
                with os.scandir(directory) as entries:
                    for entry in sorted(entries, key=lambda item: item.name):
                        if entry.name.casefold() in {".git", STATE_DIR}:
                            continue
                        est = entry.stat(follow_symlinks=False)
                        child = Path(entry.path)
                        max_mtime = max(max_mtime, est.st_mtime_ns)
                        if stat.S_ISDIR(est.st_mode) and not _is_link_or_reparse(est):
                            stack.append(child)
                            digest = "dir"
                        else:
                            fp = file_fingerprint(child, st=est)
                            if fp["kind"] == "error":
                                return fp
                            digest = fp["digest"]
                        count += 1
                        hasher.update(os.fsencode(child.relative_to(path)) + b"\0" + digest.encode() + b"\0")
        except OSError as exc:
            return {"kind": "error", "digest": f"error:{exc}"}
        return {"kind": "dir", "entries": count, "mtime_ns": max_mtime,
                "digest": "tree:" + hasher.hexdigest()}

    if not stat.S_ISREG(st.st_mode):
        return {"kind": "error", "digest": "error:unsupported file type"}

    size = st.st_size
    mtime_ns = st.st_mtime_ns
    ino = st.st_ino
    mode = st.st_mode

    if preloaded_dg is not None:
        return {
            "kind": "file",
            "size": size,
            "mtime_ns": mtime_ns,
            "ino": ino,
            "mode": mode,
            "digest": preloaded_dg,
        }

    if (
        cached is not None
        and snap_mtime_ns is not None
        and cached.get("kind") == "file"
        and str(cached.get("digest", "")).startswith("sha256:")
        and cached.get("size") == size
        and cached.get("mtime_ns") == mtime_ns
        and mtime_ns < snap_mtime_ns
        and (cached.get("ino") is None or cached.get("ino") == ino)
    ):
        return {
            "kind": cached["kind"],
            "size": size,
            "mtime_ns": mtime_ns,
            "ino": ino,
            "mode": mode,
            "digest": cached["digest"],
        }

    try:
        if size <= SMALL_FILE_LIMIT:
            digest = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
            kind = "file"
        else:
            hasher = hashlib.sha256()
            with open(path, "rb") as fh:
                for chunk in iter(lambda: fh.read(HASH_CHUNK_BYTES), b""):
                    hasher.update(chunk)
            digest = "sha256:" + hasher.hexdigest()
            kind = "file_large"
    except OSError as exc:
        return {"kind": "error", "digest": f"error:{exc}"}

    return {
        "kind": kind,
        "size": size,
        "mtime_ns": mtime_ns,
        "ino": ino,
        "mode": mode,
        "digest": digest,
    }


def read_slice_info(
    root: Path,
    rel_path: str,
    lines: list[int] | None = None,
    *,
    max_inline_chars: int = 1800,
    redact: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Read a numbered line slice and compute its SHA-256 digest."""
    resolved, err = safe_resolve_child(root, rel_path)
    if err or resolved is None:
        return {"status": "invalid_path", "error": err or "invalid path"}

    try:
        st = resolved.stat()
    except FileNotFoundError:
        return {"status": "deleted", "error": f"file not found: {rel_path}"}
    except OSError as exc:
        return {"status": "unreadable", "error": str(exc)}

    if not stat.S_ISREG(st.st_mode):
        return {"status": "not_a_file", "error": f"not a regular file: {rel_path}"}

    if lines is not None and (
        not isinstance(lines, list)
        or len(lines) != 2
        or not all(type(x) is int for x in lines)
        or lines[0] < 1
        or lines[1] < lines[0]
    ):
        return {"status": "invalid_lines", "error": f"invalid line range {lines!r}"}

    try:
        raw = resolved.read_bytes()
    except OSError as exc:
        return {"status": "unreadable", "error": str(exc)}

    if (
        len(raw) > 65536
        and raw.isascii()
        and b"\r" not in raw
        and b"\x0c" not in raw
        and b"\x0b" not in raw
    ):
        nl_count = raw.count(b"\n")
        total = nl_count if raw.endswith(b"\n") else nl_count + 1
        start_line, end_line = (1, min(total, 120)) if lines is None else (lines[0], lines[1])
        if lines is not None and (start_line > total or end_line > total):
            return {
                "status": "out_of_bounds",
                "total_lines": total,
                "error": f"{rel_path} has {total} lines; [{start_line}, {end_line}] exceeds EOF",
            }
        pos = 0
        for _ in range(start_line - 1):
            pos = raw.find(b"\n", pos) + 1
        cur = pos
        for _ in range(end_line - start_line + 1):
            nxt = raw.find(b"\n", cur)
            cur = len(raw) if nxt < 0 else nxt + 1
            if nxt < 0:
                break
        slice_lines = raw[pos:cur].decode("ascii").splitlines()
        used = [start_line, end_line]
    else:
        all_lines = raw.decode("utf-8", "replace").splitlines()
        total = len(all_lines)
        if lines is not None:
            start_line, end_line = lines
            if total == 0 or start_line > total or end_line > total:
                return {
                    "status": "out_of_bounds",
                    "total_lines": total,
                    "error": f"{rel_path} has {total} lines; [{start_line}, {end_line}] exceeds EOF",
                }
            slice_lines = all_lines[start_line - 1 : end_line]
            used = [start_line, end_line]
        else:
            cap = min(total, 120)
            slice_lines = all_lines[:cap]
            used = [1, cap] if total > 0 else [0, 0]

    slice_digest = "sha256:" + hashlib.sha256(
        "\n".join(slice_lines).encode("utf-8")
    ).hexdigest()
    numbered = "\n".join(
        f"{used[0] + idx}: {line}" for idx, line in enumerate(slice_lines)
    )
    if redact is not None:
        numbered = redact(numbered)
    truncated = len(numbered) > max_inline_chars
    if truncated:
        numbered = numbered[:max_inline_chars].rstrip() + "\n... [truncated]"

    return {
        "status": "ok",
        "total_lines": total,
        "lines": used,
        "slice_sha256": slice_digest,
        "text": numbered,
        "truncated": truncated,
    }


def _parse_porcelain_z(raw: bytes) -> dict[str, str]:
    out: dict[str, str] = {}
    tokens = raw.split(b"\x00") if raw else []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        idx += 1
        if len(tok) < 4:
            continue
        line = tok.decode("utf-8", "replace")
        xy = line[:2]
        path = _norm_git_path(line[3:])
        if "R" in xy or "C" in xy:
            idx += 1
        if path and not is_handoff_internal(path):
            out[path] = xy
    return out


def _blob_sha1(data: bytes) -> bytes:
    header = f"blob {len(data)}\x00".encode("ascii")
    return hashlib.sha1(header + data).digest()


def _find_git(root: Path) -> tuple[Path, Path, Path, str] | None:
    """Locate (repo_top, git_dir, common_dir, scope_path) without spawning git."""
    try:
        for cur in (root, *root.parents):
            dot_git = cur / ".git"
            if dot_git.is_dir():
                git_dir = dot_git
            elif dot_git.is_file():
                lines = _read_text(dot_git).splitlines()
                if not lines:
                    return None
                first = lines[0].strip()
                if not first.lower().startswith("gitdir:"):
                    return None
                git_dir = (cur / first.split(":", 1)[1].strip()).resolve(strict=False)
                if not git_dir.is_dir():
                    return None
            else:
                continue

            if (
                root == git_dir
                or git_dir in root.parents
                or (root != cur and ".git" in root.relative_to(cur).parts)
            ):
                return None

            common_file = git_dir / "commondir"
            common_dir = git_dir
            if common_file.is_file():
                common_rel = _read_text(common_file).strip()
                if common_rel:
                    common_dir = (git_dir / common_rel).resolve(strict=False)

            cfg = _rcache(common_dir / "config")
            if cfg and _BARE_TRUE_RE.search(cfg):
                return None

            scope_path = "" if root == cur else norm_rel(str(root.relative_to(cur)))
            return cur, git_dir, common_dir, scope_path
    except (OSError, IndexError):
        return None
    return None


def _read_head(git_dir: Path, common_dir: Path) -> tuple[str, str] | None:
    """Read (branch, head_sha) directly from .git/HEAD and loose/packed refs."""
    try:
        if (git_dir / "reftable").is_dir() or (common_dir / "reftable").is_dir():
            return None
        head_txt = (_rcache(git_dir / "HEAD") or "").strip()
        if head_txt.startswith("ref: "):
            ref = head_txt[5:].strip()
            if not ref.startswith("refs/heads/"):
                return None
            branch = ref[11:]
            for base in (git_dir, common_dir):
                sha = (_rcache(base / ref) or "").strip()
                if sha:
                    return (branch, sha) if _HEX_RE.match(sha) else None
            packed = _rcache(common_dir / "packed-refs") or ""
            for line in packed.splitlines():
                if not line or line[0] in "#^":
                    continue
                parts = line.split(" ", 1)
                if len(parts) == 2 and parts[1].strip() == ref and _HEX_RE.match(parts[0]):
                    return branch, parts[0]
            return branch, "unborn"
        return ("detached", head_txt) if _HEX_RE.match(head_txt) else None
    except OSError:
        return None


def _parse_commit_tree_line(payload: bytes) -> str | None:
    if b"\n" not in payload:
        return None
    first_line = payload.split(b"\n", 1)[0]
    if not first_line.startswith(b"tree ") or len(first_line) != 45:
        return None
    tree_sha = first_line[5:].decode("ascii", "ignore")
    return tree_sha if _HEX40_RE.match(tree_sha) else None


def _read_packed_commit_tree_sha(common_dir: Path, head_sha: str) -> str | None:
    """Resolve a non-delta OBJ_COMMIT's tree SHA-1 from Git packfile index v2."""
    pack_dir = common_dir / "objects" / "pack"
    if not pack_dir.is_dir():
        return None

    target = bytes.fromhex(head_sha)
    first_byte = target[0]

    try:
        with os.scandir(pack_dir) as it:
            idx_paths = [
                Path(entry.path)
                for entry in it
                if entry.name.endswith(".idx") and entry.is_file()
            ]
    except OSError:
        return None

    for idx_path in idx_paths:
        pack_path = idx_path.with_suffix(".pack")
        if not pack_path.is_file():
            continue
        try:
            with open(idx_path, "rb") as idx_fh:
                header = idx_fh.read(1032)
                if len(header) != 1032 or header[:4] != b"\xfftOc":
                    continue
                if struct.unpack_from(">I", header, 4)[0] != 2:
                    continue

                lo = (
                    0
                    if first_byte == 0
                    else struct.unpack_from(">I", header, 8 + (first_byte - 1) * 4)[0]
                )
                hi = struct.unpack_from(">I", header, 8 + first_byte * 4)[0]
                total = struct.unpack_from(">I", header, 8 + 255 * 4)[0]
                if lo >= hi or hi > total:
                    continue

                found_idx: int | None = None
                count = hi - lo
                if count <= 4096:
                    idx_fh.seek(1032 + lo * 20)
                    bucket = idx_fh.read(count * 20)
                    if len(bucket) != count * 20:
                        continue
                    left, right = 0, count - 1
                    while left <= right:
                        mid = (left + right) // 2
                        cand = bucket[mid * 20 : (mid + 1) * 20]
                        if cand == target:
                            found_idx = lo + mid
                            break
                        if cand < target:
                            left = mid + 1
                        else:
                            right = mid - 1
                else:
                    left, right = lo, hi - 1
                    while left <= right:
                        mid = (left + right) // 2
                        idx_fh.seek(1032 + mid * 20)
                        cand = idx_fh.read(20)
                        if len(cand) != 20:
                            break
                        if cand == target:
                            found_idx = mid
                            break
                        if cand < target:
                            left = mid + 1
                        else:
                            right = mid - 1

                if found_idx is None:
                    continue

                idx_fh.seek(1032 + 24 * total + found_idx * 4)
                off32_raw = idx_fh.read(4)
                if len(off32_raw) != 4:
                    return None
                off32 = struct.unpack(">I", off32_raw)[0]
                if off32 & 0x80000000:
                    idx64 = off32 & 0x7FFFFFFF
                    idx_fh.seek(1032 + 28 * total + idx64 * 8)
                    off64_raw = idx_fh.read(8)
                    if len(off64_raw) != 8:
                        return None
                    pack_offset = struct.unpack(">Q", off64_raw)[0]
                else:
                    pack_offset = off32

            if pack_offset < 12:
                return None

            with open(pack_path, "rb") as pack_fh:
                pack_fh.seek(pack_offset)
                chunk = pack_fh.read(512)
            if not chunk:
                return None

            byte0 = chunk[0]
            obj_type = (byte0 >> 4) & 7
            # Only handle non-delta OBJ_COMMIT (type 1); bail cleanly on deltas.
            if obj_type != 1:
                return None
            pos = 1
            while byte0 & 0x80:
                if pos >= len(chunk):
                    return None
                byte0 = chunk[pos]
                pos += 1

            payload = zlib.decompressobj().decompress(chunk[pos:], 128)
            return _parse_commit_tree_line(payload)
        except (OSError, struct.error, zlib.error, ValueError, OverflowError):
            continue

    return None


def _read_commit_tree_sha(
    common_dir: Path,
    head_sha: str,
    prev_snapshot: dict[str, Any] | None,
) -> str | None:
    """Resolve HEAD commit's root tree SHA-1 from cache, snapshot, loose object, or pack."""
    cached = _TREE_CACHE.get(head_sha)
    if cached is not None:
        return cached

    if (
        prev_snapshot is not None
        and prev_snapshot.get("head_sha") == head_sha
        and _HEX40_RE.match(str(prev_snapshot.get("head_tree_sha", "")))
    ):
        tree_sha = str(prev_snapshot["head_tree_sha"])
        _TREE_CACHE[head_sha] = tree_sha
        return tree_sha

    loose_path = common_dir / "objects" / head_sha[:2] / head_sha[2:]
    if loose_path.is_file():
        raw = zlib.decompress(loose_path.read_bytes())
        nul = raw.find(b"\x00")
        if nul >= 0:
            tree_sha = _parse_commit_tree_line(raw[nul + 1 : nul + 80])
            if tree_sha is not None:
                _TREE_CACHE[head_sha] = tree_sha
                return tree_sha

    tree_sha = _read_packed_commit_tree_sha(common_dir, head_sha)
    if tree_sha is not None:
        _TREE_CACHE[head_sha] = tree_sha
    return tree_sha


def _load_index(
    idx_path: Path,
) -> tuple[dict[str, tuple[int, int, int, int, bytes]], str | None, int] | None:
    """Parse a Git v2/v3 index file and its cached root TREE extension."""
    st = idx_path.stat()
    key = str(idx_path)
    sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    cached = _IDX_CACHE.get(key)
    if cached is not None and cached[:3] == sig:
        return cached[3], cached[4], st.st_mtime_ns

    t0 = time.time_ns()
    buf = idx_path.read_bytes()
    if len(buf) < 32 or buf[:4] != b"DIRC":
        return None
    version, count = struct.unpack_from(">II", buf, 4)
    if version not in (2, 3):
        return None

    pos = 12
    end = len(buf) - 20
    entries: dict[str, tuple[int, int, int, int, bytes]] = {}

    for _ in range(count):
        if pos + 62 > end:
            return None
        _, _, mtime_s, mtime_ns, _, _, mode, _, _, size, sha, flags = struct.unpack_from(
            ">IIIIIIIIII20sH", buf, pos
        )
        # Bail on assume-unchanged (0x8000), merge stages (0x3000), symlinks, or submodules.
        if (flags & 0xB000) or mode not in (0o100644, 0o100755):
            return None
        entry_start = pos
        pos += 62
        if version == 3 and (flags & 0x4000):
            if pos + 2 > end:
                return None
            ext_flags = struct.unpack_from(">H", buf, pos)[0]
            # Bail on skip-worktree (0x4000) or intent-to-add (0x2000).
            if ext_flags & 0x6000:
                return None
            pos += 2
        nul = buf.find(b"\x00", pos, end)
        if nul < 0:
            return None
        rel = buf[pos:nul].decode("utf-8", "surrogateescape")
        entries[rel] = (mtime_s, mtime_ns, size, mode, sha)
        pos = entry_start + ((nul - entry_start + 8) & ~7)

    root_tree: str | None = None
    while pos + 8 <= end:
        ext_sig = buf[pos : pos + 4]
        ext_size = struct.unpack_from(">I", buf, pos + 4)[0]
        pos += 8
        if pos + ext_size > end:
            return None
        if ext_sig == b"TREE" and buf[pos : pos + 1] == b"\x00":
            nl = buf.find(b"\n", pos + 1, pos + ext_size)
            if nl > pos and nl + 21 <= pos + ext_size:
                parts = buf[pos + 1 : nl].split()
                if len(parts) == 2:
                    try:
                        entry_count = int(parts[0])
                    except ValueError:
                        return None
                    if entry_count >= 0:
                        root_tree = buf[nl + 1 : nl + 21].hex()
        pos += ext_size

    if st.st_mtime_ns < t0 - _RACY_WINDOW_NS:
        if len(_IDX_CACHE) > 16:
            _IDX_CACHE.clear()
        _IDX_CACHE[key] = (*sig, entries, root_tree)
    return entries, root_tree, st.st_mtime_ns


def _has_noncomment(path: Path) -> bool:
    text = _rcache(path) or ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return True
    return False


def _ignore_might_match(txt: str, paths: list[str], ignore_case: bool) -> bool:
    """Sound segment-tail over-approximation for gitignore(5) matching.

    Returns False ONLY when provably zero paths in `paths` (or their ancestor
    directories) can be matched by any pattern in `txt`. Any complex syntax
    (negation, escapes, general bracket classes, wildcards, leading spaces,
    invalid UTF-8, or non-ASCII cased letters under ignorecase) returns True
    so the caller falls back to `git status`.
    """
    if "\ufffd" in txt or "\x00" in txt:
        return True
    if txt.startswith("\ufeff"):
        txt = txt[1:]

    tails: list[str] = []
    for raw_line in txt.split("\n"):
        raw = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if "\r" in raw:
            return True
        if not raw or raw.startswith("#"):
            continue
        if "\\" in raw:
            return True
        pattern = raw.rstrip(" ")
        if not pattern:
            continue
        if pattern[0] in ("!", " ", "\t"):
            return True
        if "[" in pattern or "]" in pattern:
            stripped = _SIMPLE_CHAR_CLASS_RE.sub("", pattern)
            if "[" in stripped or "]" in stripped:
                return True
        if ignore_case and not pattern.isascii():
            if any(
                ord(ch) >= 128 and (ch.lower() != ch or ch.upper() != ch or ch.casefold() != ch)
                for ch in pattern
            ):
                return True
        tail = pattern.rstrip("/").rsplit("/", 1)[-1]
        if not tail or tail == "*" or "**" in tail:
            return True
        tails.append(tail.casefold() if ignore_case else tail)

    if not tails:
        return False

    for rel in paths:
        segments = (rel.casefold() if ignore_case else rel).split("/")
        for seg in segments:
            for tail in tails:
                if fnmatch.fnmatchcase(seg, tail):
                    return True
    return False


def _has_global_ignore(untracked_repo_paths: list[str], ignore_case: bool) -> bool:
    if os.environ.get("GIT_CONFIG_GLOBAL") or os.environ.get("GIT_CONFIG_SYSTEM"):
        return True
    home = Path.home()
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
    for cfg_path in (home / ".gitconfig", xdg / "git" / "config"):
        cfg_txt = _rcache(cfg_path)
        if cfg_txt and _EXCLUDESFILE_CFG_RE.search(cfg_txt):
            return True
    xdg_ignore = _rcache(xdg / "git" / "ignore")
    if xdg_ignore and _ignore_might_match(xdg_ignore, untracked_repo_paths, ignore_case):
        return True
    return False


def _collect_dir_specials(dir_path: Path, ignore_case: bool) -> tuple[bool, list[str]]:
    """Inspect a directory for .gitattributes (bail) and .gitignore (collect text)."""
    texts: list[str] = []
    with os.scandir(dir_path) as it:
        for entry in it:
            name = entry.name.lower() if ignore_case else entry.name
            if name == ".gitattributes":
                return True, []
            if name == ".gitignore":
                est = entry.stat(follow_symlinks=False)
                if _is_link_or_reparse(est) or not stat.S_ISREG(est.st_mode):
                    return True, []
                txt = _rcache(Path(entry.path))
                if txt is None:
                    return True, []
                texts.append(txt)
    return False, texts


def _scan_untracked_dir(
    dir_path: str,
    rel_prefix: str,
    ignore_case: bool,
) -> list[str] | None:
    """Collect all files inside an untracked directory, or return None to bail."""
    files: list[str] = []
    stack = [(dir_path, rel_prefix)]
    while stack:
        cur_path, cur_rel = stack.pop()
        with os.scandir(cur_path) as it:
            for entry in it:
                name = entry.name.lower() if ignore_case else entry.name
                if name in _GIT_SPECIAL_NAMES:
                    return None
                est = entry.stat(follow_symlinks=False)
                if _is_link_or_reparse(est):
                    return None
                child_rel = f"{cur_rel}/{entry.name}"
                if stat.S_ISDIR(est.st_mode):
                    stack.append((entry.path, child_rel))
                else:
                    files.append(child_rel)
    return files


def _fast_status(
    repo: Path,
    git_dir: Path,
    common_dir: Path,
    root: Path,
    scope_path: str,
    head_sha: str,
    prev_snapshot: dict[str, Any] | None,
    snap_mtime_ns: int | None,
) -> tuple[dict[str, str], dict[str, str], dict[str, os.stat_result], str, int] | None:
    """Pure-Python Git status fast-path with conservative bail-out to `git status`."""
    try:
        if (
            not _HEX40_RE.match(head_sha)
            or any(os.environ.get(k) for k in _GIT_CONFIG_ENV)
            or _has_noncomment(common_dir / "info" / "attributes")
        ):
            return None

        check_exec = os.name != "nt"
        ignore_case = os.name == "nt"
        cfg = _rcache(common_dir / "config")
        if cfg:
            if _CFG_BAIL_RE.search(cfg):
                return None
            if _FILEMODE_FALSE_RE.search(cfg):
                check_exec = False
            if _IGNORECASE_TRUE_RE.search(cfg):
                ignore_case = True
            elif _IGNORECASE_FALSE_RE.search(cfg):
                ignore_case = False

        idx_info = _load_index(git_dir / "index")
        if idx_info is None:
            return None
        all_entries, root_tree, idx_mtime_ns = idx_info

        head_tree = _read_commit_tree_sha(common_dir, head_sha, prev_snapshot)
        if not root_tree or not head_tree or root_tree != head_tree:
            return None

        scope_prefix = f"{scope_path}/" if scope_path else ""
        scoped: dict[str, tuple[int, int, int, int, bytes]] = {}
        tracked_dirs: set[str] = {""}
        for path_key, meta in all_entries.items():
            if scope_prefix and not path_key.startswith(scope_prefix):
                continue
            rel = path_key[len(scope_prefix) :] if scope_prefix else path_key
            if is_handoff_internal(rel):
                continue
            scoped[rel] = meta
            slash = rel.find("/")
            while slash != -1:
                tracked_dirs.add(rel[:slash])
                slash = rel.find("/", slash + 1)

        scoped_ci = {k.casefold() for k in scoped} if ignore_case else set()
        tracked_dirs_ci = {k.casefold() for k in tracked_dirs} if ignore_case else set()

        ign_texts: list[str] = []
        exclude_path = common_dir / "info" / "exclude"
        if exclude_path.exists():
            excl_txt = _rcache(exclude_path)
            if excl_txt is None:
                return None
            ign_texts.append(excl_txt)

        if scope_path:
            cur = repo
            ancestors = [cur]
            for part in scope_path.split("/")[:-1]:
                cur = cur / part
                ancestors.append(cur)
            for anc in ancestors:
                bail, texts = _collect_dir_specials(anc, ignore_case)
                if bail:
                    return None
                ign_texts.extend(texts)

        prev_files: dict[str, Any] = {}
        if (
            prev_snapshot is not None
            and snap_mtime_ns is not None
            and prev_snapshot.get("head_sha") == head_sha
            and prev_snapshot.get("index_mtime_ns") == idx_mtime_ns
            and isinstance(prev_snapshot.get("files"), dict)
        ):
            prev_files = prev_snapshot["files"]

        status: dict[str, str] = {}
        preloaded_digests: dict[str, str] = {}
        stat_map: dict[str, os.stat_result] = {}
        seen: set[str] = set()
        untracked_paths: list[str] = []

        idx_s, idx_ns = divmod(idx_mtime_ns, 1_000_000_000)
        stack = [(str(root), "")]

        while stack:
            dir_path, dir_rel = stack.pop()
            with os.scandir(dir_path) as it:
                for entry in it:
                    name = entry.name
                    name_key = name.lower() if ignore_case else name
                    if name_key == ".git" or (not dir_rel and is_handoff_internal(name)):
                        continue
                    if name_key == ".gitattributes":
                        return None

                    est = entry.stat(follow_symlinks=False)
                    if _is_link_or_reparse(est):
                        return None

                    if name_key == ".gitignore":
                        if not stat.S_ISREG(est.st_mode):
                            return None
                        ign_txt = _rcache(Path(entry.path))
                        if ign_txt is None:
                            return None
                        ign_texts.append(ign_txt)

                    rel = f"{dir_rel}/{name}" if dir_rel else name

                    if stat.S_ISDIR(est.st_mode):
                        if rel in tracked_dirs:
                            stack.append((entry.path, rel))
                        elif ignore_case and rel.casefold() in tracked_dirs_ci:
                            return None
                        else:
                            sub_files = _scan_untracked_dir(entry.path, rel, ignore_case)
                            if sub_files is None:
                                return None
                            if sub_files:
                                status.update(dict.fromkeys(sub_files, "??"))
                                untracked_paths.extend(sub_files)
                        continue

                    meta = scoped.get(rel)
                    if meta is None:
                        if ignore_case and rel.casefold() in scoped_ci:
                            return None
                        status[rel] = "??"
                        stat_map[rel] = est
                        untracked_paths.append(rel)
                        continue

                    seen.add(rel)
                    ems, emns, esz, emode, esha = meta
                    fs, fns = divmod(est.st_mtime_ns, 1_000_000_000)
                    exec_ok = (not check_exec) or (
                        bool(est.st_mode & 0o111) == (emode == 0o100755)
                    )
                    not_racy_idx = ems < idx_s or (
                        emns != 0 and ems == idx_s and emns < idx_ns
                    )
                    if (
                        est.st_size == esz
                        and fs == ems
                        and (emns == 0 or fns == emns)
                        and exec_ok
                        and not_racy_idx
                    ):
                        continue

                    cached_fp = prev_files.get(rel)
                    if (
                        isinstance(cached_fp, dict)
                        and cached_fp.get("xy") == " M"
                        and snap_mtime_ns is not None
                        and cached_fp.get("size") == est.st_size
                        and cached_fp.get("mtime_ns") == est.st_mtime_ns
                        and est.st_mtime_ns < snap_mtime_ns
                        and (cached_fp.get("ino") is None or cached_fp.get("ino") == est.st_ino)
                        and (not check_exec or cached_fp.get("mode") == est.st_mode)
                    ):
                        status[rel] = " M"
                        stat_map[rel] = est
                        continue

                    entry_path = entry.path
                    blob_cached = _BLOB_CACHE.get(entry_path)
                    if (
                        blob_cached is not None
                        and blob_cached[0] == est.st_size
                        and blob_cached[1] == est.st_mtime_ns
                        and blob_cached[2] == est.st_ino
                    ):
                        if blob_cached[3] == esha and exec_ok:
                            continue
                        if not blob_cached[5]:
                            status[rel] = " M"
                            stat_map[rel] = est
                            if blob_cached[4]:
                                preloaded_digests[rel] = blob_cached[4]
                            continue

                    t0 = time.time_ns()
                    if est.st_size > SMALL_FILE_LIMIT or not stat.S_ISREG(est.st_mode):
                        # Avoid allocating an entire large blob just to determine Git status.
                        return None
                    with open(entry_path, "rb") as blob_fh:
                        data = blob_fh.read()
                    blob_sha1 = _blob_sha1(data)
                    has_crlf = b"\r\n" in data
                    sha256_dg = (
                        "sha256:" + hashlib.sha256(data).hexdigest()
                        if len(data) <= SMALL_FILE_LIMIT
                        else ""
                    )
                    if est.st_mtime_ns < t0 - _RACY_WINDOW_NS:
                        if len(_BLOB_CACHE) > 256:
                            _BLOB_CACHE.clear()
                        _BLOB_CACHE[entry_path] = (
                            est.st_size,
                            est.st_mtime_ns,
                            est.st_ino,
                            blob_sha1,
                            sha256_dg,
                            has_crlf,
                        )

                    if blob_sha1 == esha and exec_ok:
                        continue
                    if (
                        has_crlf
                        and _blob_sha1(data.replace(b"\r\n", b"\n")) == esha
                        and exec_ok
                    ):
                        # Outcome depends on core.autocrlf -> fall back to real git.
                        return None
                    status[rel] = " M"
                    stat_map[rel] = est
                    if sha256_dg:
                        preloaded_digests[rel] = sha256_dg

        if untracked_paths:
            repo_untracked = (
                [scope_prefix + p for p in untracked_paths]
                if scope_prefix
                else untracked_paths
            )
            for ign_txt in ign_texts:
                if _ignore_might_match(ign_txt, repo_untracked, ignore_case):
                    return None
            if _has_global_ignore(repo_untracked, ignore_case):
                return None

        for rel in scoped:
            if rel not in seen:
                status[rel] = " D"

        return status, preloaded_digests, stat_map, head_tree, idx_mtime_ns
    except (OSError, zlib.error):
        return None


def _git_status_scoped(root: Path, scope_path: str) -> dict[str, str]:
    proc = git_run_bytes(
        root, "status", "--porcelain", "-z", "--untracked-files=all", "--", "."
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise ValueError(f"git status failed: {err}")
    scope_prefix = f"{scope_path}/" if scope_path else ""
    out: dict[str, str] = {}
    for tracked_rel, xy in _parse_porcelain_z(proc.stdout).items():
        if scope_prefix:
            if not tracked_rel.startswith(scope_prefix):
                continue
            rel = tracked_rel[len(scope_prefix) :]
        else:
            rel = tracked_rel
        if rel and not is_handoff_internal(rel):
            out[rel] = xy
    return out


def capture_worktree(
    root: Path,
    *,
    prev_snapshot: dict[str, Any] | None = None,
    snapshot_mtime_ns: int | None = None,
) -> dict[str, Any]:
    """Capture Git metadata and dirty-file fingerprints for root."""
    not_git = {
        "is_git": False,
        "branch": NO_GIT,
        "head_sha": NO_GIT,
        "scope_path": "",
        "working_tree_state": NO_GIT,
        "status_entries": {},
        "files": {},
        "worktree_digest": NO_GIT,
    }
    env_override = any(os.environ.get(k) for k in _GIT_OVERRIDE_ENV)
    found = None if env_override else _find_git(root)
    if found is None and not env_override:
        return not_git

    snap_file = state_dir(root) / SNAPSHOT_FILE
    if snap_file.is_file() and (prev_snapshot is None or snapshot_mtime_ns is None):
        try:
            snapshot_mtime_ns = snap_file.stat().st_mtime_ns
            if prev_snapshot is None:
                loaded = json.loads(_read_text(snap_file))
                if isinstance(loaded, dict):
                    prev_snapshot = loaded
        except (OSError, ValueError):
            pass

    head_tree: str | None = None
    idx_mtime_ns: int | None = None
    preloaded: dict[str, str] = {}
    stat_map: dict[str, os.stat_result] = {}

    head_info = _read_head(found[1], found[2]) if found is not None else None
    if found is not None and head_info is not None:
        top, git_dir, common_dir, scope_path = found
        branch, head_sha = head_info
        fast = _fast_status(
            top,
            git_dir,
            common_dir,
            root,
            scope_path,
            head_sha,
            prev_snapshot,
            snapshot_mtime_ns,
        )
        if fast is not None:
            status_entries, preloaded, stat_map, head_tree, idx_mtime_ns = fast
        else:
            status_entries = _git_status_scoped(root, scope_path)
    else:
        try:
            inside = git_run(
                root, "rev-parse", "--is-inside-work-tree", "--show-toplevel", "--show-prefix"
            )
        except FileNotFoundError:
            return not_git
        lines = inside.stdout.splitlines()
        if inside.returncode != 0 or not lines or lines[0].strip() != "true":
            return not_git
        top = Path(lines[1].strip()).resolve() if len(lines) > 1 else root
        scope_path = norm_rel(lines[2].strip()) if len(lines) > 2 else ""
        sym = git_run(root, "symbolic-ref", "--short", "HEAD")
        hp = git_run(root, "rev-parse", "HEAD")
        branch = sym.stdout.strip() if (sym.returncode == 0 and sym.stdout.strip()) else "detached"
        head_sha = hp.stdout.strip() if hp.returncode == 0 else "unborn"
        status_entries = _git_status_scoped(root, scope_path)

    prev_files = (
        prev_snapshot.get("files", {})
        if isinstance((prev_snapshot or {}).get("files"), dict)
        else {}
    )
    files: dict[str, Any] = {}
    digest_hasher = hashlib.sha256()
    # A clean tree after a new commit is not the baseline that passed the previous test.
    digest_hasher.update(f"{head_sha}\0{scope_path}\0".encode("utf-8", "surrogateescape"))
    for rel in sorted(status_entries):
        xy = status_entries[rel]
        cached_entry = prev_files.get(rel) if isinstance(prev_files.get(rel), dict) else None
        fp = file_fingerprint(
            root / rel,
            cached=cached_entry,
            snap_mtime_ns=snapshot_mtime_ns,
            preloaded_dg=preloaded.get(rel),
            st=stat_map.get(rel),
        )
        fp["xy"] = xy
        files[rel] = fp
        digest_hasher.update(
            f"{rel}\x00{xy}\x00{fp.get('digest', '')}\n".encode("utf-8", "surrogateescape")
        )

    out: dict[str, Any] = {
        "is_git": True,
        "repo_root": str(top),
        "branch": branch,
        "head_sha": head_sha,
        "scope_path": scope_path,
        "working_tree_state": "dirty" if status_entries else "clean",
        "status_entries": status_entries,
        "files": files,
        "worktree_digest": "sha256:" + digest_hasher.hexdigest(),
    }
    if head_tree:
        out["head_tree_sha"] = head_tree
    if idx_mtime_ns is not None:
        out["index_mtime_ns"] = idx_mtime_ns
    return out


def diff_worktree(
    root: Path,
    current: dict[str, Any],
    previous_snapshot: dict[str, Any] | None,
    *,
    prev_head: str | None = None,
    prev_branch: str | None = None,
    prev_scope: str | None = None,
) -> dict[str, Any]:
    """Compute branch, commit, and dirty-file drift since a previous snapshot."""
    res: dict[str, Any] = {
        "has_previous_snapshot": previous_snapshot is not None,
        "branch_changed": False,
        "scope_changed": False,
        "head_changed": False,
        "history_rewritten": False,
        "baseline_missing": False,
        "commits_since_prev": [],
        "committed_files_since_prev": [],
        "dirty_added": [],
        "dirty_modified": [],
        "dirty_deleted": [],
        "dirty_removed": [],
        "unchanged_preexisting_dirty_count": 0,
        "total_dirty_count": len(current.get("files", {})),
        "dirty_drift": False,
        "has_drift": False,
    }
    if not current.get("is_git"):
        return res

    cur_branch = current["branch"]
    cur_head = current["head_sha"]
    cur_scope = current.get("scope_path", "")

    if prev_branch and prev_branch != NO_GIT and prev_branch != cur_branch:
        res["branch_changed"] = True
        res["branch_change"] = f"{prev_branch} -> {cur_branch}"

    if prev_scope is not None and prev_scope != cur_scope:
        res["scope_changed"] = True
        res["scope_change"] = f"{prev_scope or '<root>'} -> {cur_scope or '<root>'}"

    if (
        prev_head
        and prev_head not in {NO_GIT, "unborn"}
        and cur_head != "unborn"
        and prev_head != cur_head
    ):
        res["head_changed"] = True
        if git_run(root, "cat-file", "-e", f"{prev_head}^{{commit}}").returncode != 0:
            res["baseline_missing"] = True
        else:
            anc = git_run(root, "merge-base", "--is-ancestor", prev_head, "HEAD")
            res["history_rewritten"] = anc.returncode != 0
            logs = git_run(
                root, "log", "--oneline", f"{prev_head}..HEAD", "--", "."
            ).stdout.splitlines()
            res["commits_since_prev"] = logs[:MAX_LOG_LINES]
            if len(logs) > MAX_LOG_LINES:
                res["commits_truncated"] = len(logs) - MAX_LOG_LINES

            raw_names = git_run(
                root, "diff", "--name-only", f"{prev_head}..HEAD", "--", ".", *GIT_EXCLUDES
            ).stdout.splitlines()
            scope_prefix = f"{cur_scope}/" if cur_scope else ""
            committed_files: list[str] = []
            for raw_name in raw_names:
                norm = _norm_git_path(raw_name)
                if not norm:
                    continue
                if scope_prefix:
                    if not norm.startswith(scope_prefix):
                        continue
                    norm = norm[len(scope_prefix) :]
                if norm and not is_handoff_internal(norm):
                    committed_files.append(norm)
            res["committed_files_since_prev"] = committed_files

    cur_files = current.get("files", {})
    prev_files: dict[str, Any] | None = None
    if previous_snapshot is not None:
        raw_prev = previous_snapshot.get("files", {})
        prev_files = raw_prev if isinstance(raw_prev, dict) else {}

    added: list[str] = []
    modified: list[str] = []
    deleted: list[str] = []
    unchanged = 0

    for rel, fp in sorted(cur_files.items()):
        xy = str(fp.get("xy", ""))
        is_deleted = "D" in xy or fp.get("kind") == "missing"
        if prev_files is None:
            if is_deleted:
                deleted.append(rel)
            elif xy == "??" or "A" in xy:
                added.append(rel)
            else:
                modified.append(rel)
        else:
            old = prev_files.get(rel)
            if old is None:
                if is_deleted:
                    deleted.append(rel)
                elif "M" in xy:
                    modified.append(rel)
                else:
                    added.append(rel)
            elif old.get("digest") != fp.get("digest") or old.get("xy") != xy:
                if is_deleted:
                    deleted.append(rel)
                else:
                    modified.append(rel)
            else:
                unchanged += 1

    removed = (
        sorted(rel for rel in prev_files if rel not in cur_files)
        if prev_files is not None
        else []
    )
    dirty_drift = bool(prev_files is not None and (added or modified or deleted or removed))
    res.update(
        dirty_added=added,
        dirty_modified=modified,
        dirty_deleted=deleted,
        dirty_removed=removed,
        unchanged_preexisting_dirty_count=unchanged,
        dirty_drift=dirty_drift,
        has_drift=bool(
            res["branch_changed"]
            or res["scope_changed"]
            or res["head_changed"]
            or dirty_drift
        ),
    )
    return res


def parse_legacy_markdown(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        text = _read_text(path)
    except OSError:
        return None

    meta: dict[str, str] = {}
    meta_match = LEGACY_META_RE.search(text)
    if meta_match:
        for line in meta_match.group("body").splitlines():
            key, sep, val = line.partition(":")
            if sep:
                meta[key.strip()] = val.strip()

    markers = list(LEGACY_SECTION_RE.finditer(text))
    sections: dict[str, str] = {}
    for idx, marker in enumerate(markers):
        end = markers[idx + 1].start() if idx + 1 < len(markers) else len(text)
        body = text[marker.end() : end]
        sections[marker.group(1)] = re.sub(r"(?m)^##\s+.*$", "", body, count=1).strip()

    return {
        "legacy_path": str(path),
        "meta": meta,
        "sections": sections,
        "char_count": len(text),
    }
