#!/usr/bin/env python3
"""Git & pure-read dirty worktree fingerprinting for project-handoff v4."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path
from typing import Any

STATE_DIR = ".agent-handoff"
HANDOFF_FILE = "handoff.json"
PROJECT_DOC_FILE = "project-doc.json"
SNAPSHOT_FILE = "worktree.snapshot.json"
EVIDENCE_CACHE_FILE = "evidence.cache.json"
DELTA_FILE = "delta.json"
LEGACY_HANDOFF_NAME = "项目开发交接.md"
NO_GIT = "not-a-git-repository"

SMALL_FILE_LIMIT = 2 * 1024 * 1024  # 2 MiB exact sha256; larger uses fast head+tail+size
FAST_CHUNK_BYTES = 64 * 1024
MAX_LOG_LINES = 30

EXCLUDED_REL_PREFIXES = (
    f"{STATE_DIR}/",
    STATE_DIR,
    LEGACY_HANDOFF_NAME,
    f"{LEGACY_HANDOFF_NAME}.candidate",
)

GIT_EXCLUDES = (
    f":(exclude){STATE_DIR}",
    f":(exclude){STATE_DIR}/**",
    f":(exclude){LEGACY_HANDOFF_NAME}",
    f":(exclude){LEGACY_HANDOFF_NAME}.candidate",
)

LEGACY_META_RE = re.compile(
    r"<!--\s*project-handoff-meta\s*\r?\n(?P<body>.*?)\r?\n-->",
    re.DOTALL,
)
LEGACY_SECTION_RE = re.compile(r"<!--\s*section:\s*([a-z0-9-]+)\s*-->")


def resolve_root(root: Path) -> Path:
    resolved = root.expanduser().resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError(f"project root must be an existing directory: {root}")
    return resolved


def state_dir(root: Path) -> Path:
    return root / STATE_DIR


def norm_rel(path_str: str) -> str:
    cleaned = path_str.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/")


def is_handoff_internal(rel: str) -> bool:
    norm = norm_rel(rel)
    if not norm:
        return False
    for prefix in EXCLUDED_REL_PREFIXES:
        p = prefix.rstrip("/")
        if norm == p or norm.startswith(p + "/"):
            return True
    return False


def safe_resolve_child(root: Path, rel_path: str) -> tuple[Path | None, str | None]:
    """Resolve a repo-relative path safely inside root."""
    norm = norm_rel(rel_path)
    if not norm:
        return None, "empty path"
    candidate = Path(norm)
    if candidate.is_absolute():
        return None, f"path must be repo-relative, not absolute: {rel_path}"
    try:
        resolved = (root / candidate).resolve(strict=False)
    except OSError as exc:
        return None, f"cannot resolve path {rel_path}: {exc}"
    try:
        resolved.relative_to(root)
    except ValueError:
        return None, f"path escapes project root: {rel_path}"
    return resolved, None


def git_run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "core.quotepath=false", "-C", str(root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def git_run_bytes(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-c", "core.quotepath=false", "-C", str(root), *args],
        capture_output=True,
        check=False,
    )


def file_fingerprint(path: Path) -> dict[str, Any]:
    """Compute a fast, deterministic fingerprint for a file or directory."""
    try:
        st = path.stat()
    except FileNotFoundError:
        return {"kind": "missing", "digest": "missing"}
    except OSError as exc:
        return {"kind": "error", "digest": f"error:{exc}"}

    if path.is_dir():
        entries = 0
        max_mtime = st.st_mtime_ns
        try:
            with os.scandir(path) as it:
                for entry in it:
                    entries += 1
                    try:
                        est = entry.stat(follow_symlinks=False)
                        if est.st_mtime_ns > max_mtime:
                            max_mtime = est.st_mtime_ns
                    except OSError:
                        pass
        except OSError:
            pass
        return {
            "kind": "dir",
            "entries": entries,
            "mtime_ns": max_mtime,
            "digest": f"dir:{entries}:{max_mtime}",
        }

    size = st.st_size
    mtime_ns = st.st_mtime_ns
    try:
        if size <= SMALL_FILE_LIMIT:
            digest = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
            kind = "file"
        else:
            h = hashlib.sha256()
            with open(path, "rb") as fh:
                h.update(fh.read(FAST_CHUNK_BYTES))
                fh.seek(max(0, size - FAST_CHUNK_BYTES))
                h.update(fh.read(FAST_CHUNK_BYTES))
            digest = f"fast64:{size}:{h.hexdigest()}"
            kind = "file_large"
    except OSError as exc:
        return {"kind": "error", "digest": f"error:{exc}"}

    return {
        "kind": kind,
        "size": size,
        "mtime_ns": mtime_ns,
        "digest": digest,
    }


def read_slice_info(
    root: Path,
    rel_path: str,
    lines: list[int] | None = None,
    *,
    max_inline_chars: int = 1800,
) -> dict[str, Any]:
    """Inspect a file or [start, end] line slice and return its hash and optional text."""
    resolved, err = safe_resolve_child(root, rel_path)
    if err or resolved is None:
        return {"status": "invalid_path", "error": err or "invalid path"}
    if not resolved.exists():
        return {"status": "deleted", "error": f"file not found: {rel_path}"}
    if not resolved.is_file():
        return {"status": "not_a_file", "error": f"path is not a regular file: {rel_path}"}

    try:
        raw = resolved.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {"status": "unreadable", "error": str(exc)}

    all_lines = raw.splitlines()
    total = len(all_lines)
    if lines is not None:
        if (
            not isinstance(lines, list)
            or len(lines) != 2
            or not all(isinstance(x, int) for x in lines)
        ):
            return {"status": "invalid_lines", "error": "lines must be [start, end] integers"}
        start, end = lines
        if start < 1 or end < start:
            return {
                "status": "invalid_lines",
                "error": f"invalid line range [{start}, {end}]",
            }
        if total == 0:
            return {
                "status": "out_of_bounds",
                "total_lines": 0,
                "error": f"{rel_path} is empty; cannot read lines [{start}, {end}]",
            }
        if start > total or end > total:
            return {
                "status": "out_of_bounds",
                "total_lines": total,
                "error": f"{rel_path} has {total} lines; range [{start}, {end}] exceeds EOF",
            }
        sliced = all_lines[start - 1 : end]
        used_range = [start, end]
    else:
        cap = min(total, 120)
        sliced = all_lines[:cap]
        used_range = [1, cap] if total > 0 else [0, 0]

    body = "\n".join(sliced)
    digest = "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()
    numbered = "\n".join(
        f"{used_range[0] + idx}: {line}" for idx, line in enumerate(sliced)
    )
    truncated = False
    if len(numbered) > max_inline_chars:
        numbered = numbered[:max_inline_chars].rstrip() + "\n... [truncated]"
        truncated = True

    return {
        "status": "ok",
        "total_lines": total,
        "lines": used_range,
        "slice_sha256": digest,
        "text": numbered,
        "truncated": truncated,
    }


def _parse_porcelain_z(raw: bytes) -> dict[str, str]:
    """Parse `git status --porcelain -z` into {relpath: xy_status}."""
    entries: dict[str, str] = {}
    if not raw:
        return entries
    tokens = raw.split(b"\x00")
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok:
            continue
        line = tok.decode("utf-8", errors="replace")
        if len(line) < 4:
            continue
        xy = line[:2]
        path = norm_rel(line[3:])
        # Renames/copies consume an additional NUL-terminated original path token.
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            if i < len(tokens):
                i += 1
        if not path or is_handoff_internal(path):
            continue
        entries[path] = xy
    return entries


def capture_worktree(root: Path) -> dict[str, Any]:
    """Capture Git metadata and pure-read dirty worktree fingerprints (no Git mutations)."""
    try:
        inside = git_run(root, "rev-parse", "--is-inside-work-tree")
    except FileNotFoundError:
        return {
            "is_git": False,
            "branch": NO_GIT,
            "head_sha": NO_GIT,
            "scope_path": "",
            "working_tree_state": NO_GIT,
            "status_entries": {},
            "files": {},
            "worktree_digest": NO_GIT,
        }
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        return {
            "is_git": False,
            "branch": NO_GIT,
            "head_sha": NO_GIT,
            "scope_path": "",
            "working_tree_state": NO_GIT,
            "status_entries": {},
            "files": {},
            "worktree_digest": NO_GIT,
        }

    prefix_proc = git_run(root, "rev-parse", "--show-prefix")
    scope_path = (
        norm_rel(prefix_proc.stdout.strip()) if prefix_proc.returncode == 0 else ""
    )
    sym = git_run(root, "symbolic-ref", "--short", "HEAD")
    branch = sym.stdout.strip() if sym.returncode == 0 and sym.stdout.strip() else "detached"
    head_proc = git_run(root, "rev-parse", "HEAD")
    head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else "unborn"

    # Resolve repo top-level because porcelain -z paths are relative to git toplevel.
    top_proc = git_run(root, "rev-parse", "--show-toplevel")
    top_dir = Path(top_proc.stdout.strip()).resolve() if top_proc.returncode == 0 else root

    st_proc = git_run_bytes(
        root, "status", "--porcelain", "-z", "--untracked-files=normal", "--", "."
    )
    if st_proc.returncode != 0:
        raise ValueError(
            "git status failed: " + st_proc.stderr.decode("utf-8", errors="replace").strip()
        )
    raw_entries = _parse_porcelain_z(st_proc.stdout)

    # Normalize paths relative to `root` when working inside a monorepo subdirectory.
    status_entries: dict[str, str] = {}
    files: dict[str, dict[str, Any]] = {}
    scope_prefix = (scope_path + "/") if scope_path else ""
    for top_rel, xy in raw_entries.items():
        if scope_prefix:
            if not top_rel.startswith(scope_prefix):
                continue
            rel = top_rel[len(scope_prefix) :]
        else:
            rel = top_rel
        if is_handoff_internal(rel):
            continue
        status_entries[rel] = xy
        fp = file_fingerprint(root / rel)
        fp["xy"] = xy
        files[rel] = fp

    # Compute deterministic Merkle-like digest of current dirty state.
    h = hashlib.sha256()
    for rel in sorted(files):
        entry = files[rel]
        h.update(f"{rel}|{entry.get('xy','')}|{entry.get('digest','')}\n".encode("utf-8"))
    wt_digest = "sha256:" + h.hexdigest()

    return {
        "is_git": True,
        "repo_root": str(top_dir),
        "branch": branch,
        "head_sha": head_sha,
        "scope_path": scope_path,
        "working_tree_state": "dirty" if status_entries else "clean",
        "status_entries": status_entries,
        "files": files,
        "worktree_digest": wt_digest,
    }


def diff_worktree(
    root: Path,
    current: dict[str, Any],
    previous_snapshot: dict[str, Any] | None,
    *,
    prev_head: str | None = None,
    prev_branch: str | None = None,
    prev_scope: str | None = None,
) -> dict[str, Any]:
    """Compare current worktree against previous snapshot (detects dirty-tree delta even on same HEAD)."""
    result: dict[str, Any] = {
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
        return result

    curr_branch = current["branch"]
    curr_head = current["head_sha"]
    curr_scope = current.get("scope_path", "")

    if prev_branch and prev_branch != NO_GIT and prev_branch != curr_branch:
        result["branch_changed"] = True
        result["branch_change"] = f"{prev_branch} -> {curr_branch}"

    if prev_scope is not None and prev_scope != curr_scope:
        result["scope_changed"] = True
        result["scope_change"] = f"{prev_scope or '<root>'} -> {curr_scope or '<root>'}"

    if prev_head and prev_head not in {NO_GIT, "unborn"} and curr_head != "unborn":
        if prev_head != curr_head:
            result["head_changed"] = True
            exists = git_run(root, "cat-file", "-e", f"{prev_head}^{{commit}}").returncode == 0
            if not exists:
                result["baseline_missing"] = True
            else:
                anc = git_run(root, "merge-base", "--is-ancestor", prev_head, "HEAD").returncode == 0
                if not anc:
                    result["history_rewritten"] = True
                log_lines = git_run(
                    root, "log", "--oneline", f"{prev_head}..HEAD", "--", "."
                ).stdout.splitlines()
                result["commits_since_prev"] = log_lines[:MAX_LOG_LINES]
                if len(log_lines) > MAX_LOG_LINES:
                    result["commits_truncated"] = len(log_lines) - MAX_LOG_LINES
                names = git_run(
                    root, "diff", "--name-only", f"{prev_head}..HEAD", "--", ".", *GIT_EXCLUDES
                ).stdout.splitlines()
                result["committed_files_since_prev"] = [
                    norm_rel(n) for n in names if n.strip() and not is_handoff_internal(n)
                ]

    curr_files: dict[str, dict[str, Any]] = current.get("files", {})
    if previous_snapshot is not None:
        prev_files: dict[str, dict[str, Any]] = previous_snapshot.get("files", {})
        added = []
        modified = []
        deleted = []
        unchanged = 0
        for rel, fp in sorted(curr_files.items()):
            old = prev_files.get(rel)
            xy = str(fp.get("xy", ""))
            is_del = ("D" in xy) or (fp.get("kind") == "missing")
            if old is None:
                if is_del:
                    deleted.append(rel)
                elif "M" in xy:
                    modified.append(rel)
                else:
                    added.append(rel)
            elif old.get("digest") != fp.get("digest") or old.get("xy") != xy:
                if is_del:
                    deleted.append(rel)
                else:
                    modified.append(rel)
            else:
                unchanged += 1
        removed = sorted(rel for rel in prev_files if rel not in curr_files)

        result["dirty_added"] = added
        result["dirty_modified"] = modified
        result["dirty_deleted"] = deleted
        result["dirty_removed"] = removed
        result["unchanged_preexisting_dirty_count"] = unchanged
        result["dirty_drift"] = bool(added or modified or deleted or removed)
    else:
        # First snapshot: classify current dirty files cleanly.
        result["dirty_added"] = sorted(
            rel for rel, fp in curr_files.items() if fp.get("xy") == "??" or "A" in str(fp.get("xy", ""))
        )
        result["dirty_deleted"] = sorted(
            rel for rel, fp in curr_files.items() if "D" in str(fp.get("xy", ""))
        )
        result["dirty_modified"] = sorted(
            rel
            for rel, fp in curr_files.items()
            if rel not in result["dirty_added"] and rel not in result["dirty_deleted"]
        )
        result["dirty_drift"] = False

    result["has_drift"] = bool(
        result["branch_changed"]
        or result["scope_changed"]
        or result["head_changed"]
        or result["dirty_drift"]
    )
    return result


def parse_legacy_markdown(path: Path) -> dict[str, Any] | None:
    """Leniently read a legacy v3.2 项目开发交接.md for seamless migration."""
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    meta: dict[str, str] = {}
    m = LEGACY_META_RE.search(text)
    if m:
        for line in m.group("body").splitlines():
            k, sep, v = line.partition(":")
            if sep:
                meta[k.strip()] = v.strip()

    sections: dict[str, str] = {}
    markers = list(LEGACY_SECTION_RE.finditer(text))
    for idx, mk in enumerate(markers):
        sec_id = mk.group(1)
        end = markers[idx + 1].start() if idx + 1 < len(markers) else len(text)
        body = text[mk.end() : end]
        body = re.sub(r"(?m)^##\s+.*$", "", body, count=1).strip()
        sections[sec_id] = body

    return {
        "legacy_path": str(path),
        "meta": meta,
        "sections": sections,
        "char_count": len(text),
    }
