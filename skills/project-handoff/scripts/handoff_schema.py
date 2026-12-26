#!/usr/bin/env python3
"""Table-driven typed schema, closed secret engine, anti-hallucination, and doc hygiene."""

from __future__ import annotations

import functools
import json
import os
import re
import stat
import struct
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import worktree_tracker as wt

HANDOFF_SCHEMA_VERSION = 6
PROJECT_DOC_SCHEMA_VERSION = 1

HANDOFF_WARN_BYTES = 5_500
HANDOFF_MAX_BYTES = 9_500
PROJECT_DOC_WARN_BYTES = 4_500
PROJECT_DOC_MAX_BYTES = 7_500

MAX_PREREAD_ITEMS = 5
MAX_MODULES = 25
MAX_COMMANDS = 12
MAX_REPO_DECISIONS = 20
STALE_CLOCK_TOLERANCE_SEC = 2.0

WORK_STATUSES = {"verified", "implemented_unverified", "pending"}
VERIFICATION_STATUSES = {"verified", "implemented_unverified", "pending", "stale"}
GROUNDING_TYPES = {
    "transcript",
    "recorded",
    "live_probe",
    "self_reported",
    "external_manual",
    "inherited",
}
ENFORCEMENT_TYPES = {
    "irreducible",
    "lint_candidate",
    "test_candidate",
    "type_candidate",
    "enforced",
}
SCOPE_TYPES = {"task", "repo"}
DECISION_STATUSES = {"active", "superseded"}
PRECONDITION_KINDS = {
    "file_exists",
    "path_absent",
    "text_contains",
    "file_mtime_tail",
    "process_absent",
    "env_set",
    "git_clean_path",
    "manual",
}
COMMAND_ROLES = {"build", "test", "lint", "verify", "sync", "package", "dev", "other"}
ROOT_RULE_CANDIDATES = ("AGENTS.md", "CLAUDE.md", "GEMINI.md")

_SECRET_KEYS = (
    r"api[_-]?key|access[_-]?token|auth[_-]?token|token|password|"
    r"passwd|cookie|client[_-]?secret|secret|private[_-]?key"
)
_SECRET_KEY_FULL_RE = re.compile(rf"(?i)^(?:.*[^a-z0-9])?(?:{_SECRET_KEYS})$")
PRIVATE_KEY_RE = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")
AWS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")
TOKEN_RE = re.compile(
    r"\b(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|"
    r"github_pat_[A-Za-z0-9_]{30,}|xox[abprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{35})"
)
_SECRET_VAL_PATTERN = (
    r"""(?:"((?:\\.|[^"\\\r\n])+)"|'((?:\\.|[^'\\\r\n])+)'|`([^`\r\n]+)`|"""
    r"""(\[redacted(?:-private-key)?\](?=$|[\s,;)}"'`\]!?:：])|"""
    r"""[$%<{*][^\s,;}\r\n&/=:]*|[^\s,;}\r\n&]+))"""
)
BEARER_RE = re.compile(rf"(?im)(\bauthorization\s*:\s*bearer\s+){_SECRET_VAL_PATTERN}")
SECRET_ASSIGNMENT_RE = re.compile(
    rf"(?im)(?<![a-z0-9])({_SECRET_KEYS})\b\s*[:=：]\s*{_SECRET_VAL_PATTERN}"
)

# Exhaustive mapping of all 4 non-ASCII Unicode code points matching (?i)[a-z].
_UNICODE_CI_TR = str.maketrans({"\u0130": "i", "\u0131": "i", "\u017f": "s", "\u212a": "k"})
_SEC_HINTS = (
    "key",
    "token",
    "passw",
    "cookie",
    "secret",
    "bearer",
    "akia",
    "asia",
    "sk-",
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "ghr_",
    "github_pat_",
    "xox",
    "aiza",
)
_EPH_HINTS = _SEC_HINTS + (
    "运行中",
    "仍在运行",
    "进程",
    "background",
    "pid",
    "<",
    "todo",
    "tbd",
    "fixme",
    "placeholder",
    "填写",
    "待填",
)
_TOK_TR = str.maketrans({ch: " " for ch in "`*_~()[]{}<>:：,，.。;；/\\|\"'!?！？-—"})
_ALNUM_RE = re.compile(r"[A-Za-z0-9]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PROC_NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_ENFORCER_LINE_RE = re.compile(r":\d+$")

SECRET_REFERENCE_PREFIXES = ("$", "%", "<", "{", "*")
SAFE_SECRET_VALUES = {
    "[redacted]",
    "[redacted-private-key]",
    "<redacted>",
    "redacted",
    "已脱敏",
    "未记录",
    "not-recorded",
    "none",
    "null",
    "true",
    "false",
}
EPHEMERAL_STATE_RE = re.compile(
    r"(?:后台运行中|仍在运行|正在运行中|进程仍存活|进程存活|"
    r"running in (?:the )?background|\bpid\s*[:=：]\s*\d+)",
    re.IGNORECASE,
)
PLACEHOLDER_VALUE_RE = re.compile(
    r"^\s*(?:<[^<>\n]{2,120}>|TODO|TBD|FIXME|填写|待填|placeholder)\s*$",
    re.IGNORECASE,
)
WEAK_EVIDENCE_RE = re.compile(
    r"^\s*(?:ok|pass|passed|done|good|works|没问题|通过|正常|完成|已通过|成功)\.?\s*$",
    re.IGNORECASE,
)
RECHECK_FIRST_ACTION_RE = re.compile(
    r"^\s*(?:run\s+)?(?:git\s+status|inspect|resume|核对仓库状态|先检查\s*git\s*status)",
    re.IGNORECASE,
)

_ROOT_RULE_CACHE: dict[str, tuple[tuple[tuple[str, int, int, int], ...], list[str], list[str]]] = {}
_NT_API: Any = None
_WTS_API: Any = None

_SECTION_RULES: dict[
    str,
    tuple[tuple[str, ...], tuple[tuple[str, set[str], str | None], ...]],
] = {
    "constraints": (("rule",), (("enforcement", ENFORCEMENT_TYPES, "irreducible"),)),
    "decisions": (
        ("choice", "why"),
        (("scope", SCOPE_TYPES, "task"), ("status", DECISION_STATUSES, "active")),
    ),
    "work": (("summary",), (("status", WORK_STATUSES, None),)),
    "verifications": (
        ("claim",),
        (
            ("status", VERIFICATION_STATUSES, "verified"),
            ("grounding", GROUNDING_TYPES, "self_reported"),
        ),
    ),
    "pitfalls": (
        ("symptom", "cause", "avoid"),
        (("scope", SCOPE_TYPES, "task"), ("enforcement", ENFORCEMENT_TYPES, "irreducible")),
    ),
    "open": (("question", "smallest_check"), ()),
}


@dataclass
class ValidationReport:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def exit_code(self, *, strict: bool = False) -> int:
        return 1 if (self.errors or (strict and self.warnings)) else 0


def use_utf8_output() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure") and getattr(stream, "encoding", "").lower() != "utf-8":
            stream.reconfigure(encoding="utf-8", errors="replace")


def safe_int(value: Any, default: int = 0) -> int:
    if type(value) is int:
        return value
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _looks_like_secret(raw: str) -> bool:
    cleaned = raw.strip("'\"`.,;!?：:，。；！？")
    if cleaned.casefold() in SAFE_SECRET_VALUES:
        return False
    if cleaned.startswith(SECRET_REFERENCE_PREFIXES):
        return False
    return len(cleaned) >= 6 and bool(_ALNUM_RE.search(cleaned))


def _has_hint(text: str, hints: tuple[str, ...]) -> bool:
    lowered = text.lower() if text.isascii() else text.translate(_UNICODE_CI_TR).lower()
    return any(hint in lowered for hint in hints)


def _value_group_idx(match: re.Match[str]) -> int:
    for group_idx in (2, 3, 4, 5):
        if match.group(group_idx) is not None:
            return group_idx
    return 5


def redact_secrets(text: str) -> str:
    if not text or not _has_hint(text, _SEC_HINTS):
        return text
    if PRIVATE_KEY_RE.search(text):
        text = re.sub(
            r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----.*?"
            r"(?:-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----|\Z)",
            "[redacted-private-key]", text, flags=re.DOTALL,
        )

    def _replace_match(match: re.Match[str]) -> str:
        gi = _value_group_idx(match)
        if not _looks_like_secret(match.group(gi)):
            return match.group(0)
        start0 = match.start(0)
        return (
            match.group(0)[: match.start(gi) - start0]
            + "[redacted]"
            + match.group(0)[match.end(gi) - start0 :]
        )

    text = BEARER_RE.sub(_replace_match, text)
    text = SECRET_ASSIGNMENT_RE.sub(_replace_match, text)
    text = AWS_KEY_RE.sub("[redacted]", text)
    return TOKEN_RE.sub("[redacted]", text)


def find_secrets(text: str) -> list[str]:
    if not text or not _has_hint(text, _SEC_HINTS):
        return []
    hits: set[str] = set()
    for pattern, label in (
        (AWS_KEY_RE, "possible AWS access key"),
        (PRIVATE_KEY_RE, "private-key material"),
        (TOKEN_RE, "possible API token"),
    ):
        if pattern.search(text):
            hits.add(label)

    for match in SECRET_ASSIGNMENT_RE.finditer(text):
        if _looks_like_secret(match.group(_value_group_idx(match))):
            hits.add(f"possible secret assignment for {match.group(1)!r}")

    for match in BEARER_RE.finditer(text):
        if _looks_like_secret(match.group(_value_group_idx(match))):
            hits.add("possible bearer token")
            break

    return sorted(hits)


def parse_iso_timestamp(ts: str) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        normalized = ts[:-1] + "+00:00" if ts.endswith(("Z", "z")) else ts
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else None


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def serialize_compact(obj: dict[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"


def extract_enforcer_path(enforced_by: str) -> str:
    return _ENFORCER_LINE_RE.sub("", enforced_by.split("#", 1)[0].strip())


def root_rule_files(root: Path) -> list[str]:
    return [name for name in ROOT_RULE_CANDIDATES if (root / name).is_file()]


def _normalize_tokens(text: str) -> set[str]:
    if text.isascii():
        return {word for word in text.lower().translate(_TOK_TR).split() if len(word) >= 3}
    tokens: set[str] = set()
    for chunk in text.casefold().translate(_TOK_TR).split():
        if len(chunk) >= 3 and chunk.isascii():
            tokens.add(chunk)
        else:
            for run in _CJK_RE.findall(chunk):
                if len(run) > 1:
                    tokens.update(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


@functools.lru_cache(maxsize=16)
def _root_index(lines: tuple[str, ...]) -> dict[str, list[int]]:
    inverted: dict[str, list[int]] = {}
    for idx, line in enumerate(lines):
        for tok in _normalize_tokens(line):
            inverted.setdefault(tok, []).append(idx)
    return inverted


def load_root_rule_lines(root: Path) -> tuple[list[str], list[str]]:
    sig_items: list[tuple[str, int, int, int]] = []
    found: list[str] = []
    for name in ROOT_RULE_CANDIDATES:
        try:
            st = (root / name).stat()
            if stat.S_ISREG(st.st_mode):
                found.append(name)
                sig_items.append((name, st.st_mtime_ns, st.st_size, st.st_ino))
        except OSError:
            pass

    cache_key = str(root)
    sig = tuple(sig_items)
    cached = _ROOT_RULE_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig:
        return list(cached[1]), list(cached[2])

    t0 = time.time_ns()
    lines: list[str] = []
    for name in found:
        content = (root / name).read_text(encoding="utf-8", errors="replace")
        for line in content.splitlines():
            stripped = line.strip()
            if len(stripped) >= 8:
                lines.append(stripped)

    if all(mtime_ns < t0 - 50_000_000 for _, mtime_ns, _, _ in sig):
        if len(_ROOT_RULE_CACHE) > 16:
            _ROOT_RULE_CACHE.clear()
        _ROOT_RULE_CACHE[cache_key] = (sig, found, lines)
    return list(found), list(lines)


def rule_duplicates_root(rule_text: str, root_lines: list[str]) -> bool:
    if not root_lines:
        return False
    rule_tokens = _normalize_tokens(rule_text)
    if len(rule_tokens) < 4:
        return False
    inv = _root_index(tuple(root_lines))
    counts: dict[int, int] = {}
    for tok in rule_tokens:
        for line_idx in inv.get(tok, ()):
            counts[line_idx] = counts.get(line_idx, 0) + 1
    total = len(rule_tokens)
    return any(count / total >= 0.72 for count in counts.values())


def check_watched_freshness(
    root: Path,
    verification: dict[str, Any],
    *,
    current_worktree_digest: str | None = None,
    current_files: dict[str, dict[str, Any]] | None = None,
) -> tuple[str, list[str]]:
    if not isinstance(verification, dict) or verification.get("status") != "verified":
        status = str(verification.get("status", "pending")) if isinstance(verification, dict) else "pending"
        return status, []

    reasons: list[str] = []
    if verification.get("transcript_contradicted"):
        reasons.append("latest observed result did not confirm success")
    watched_hashes = verification.get("watched_hashes")
    if not isinstance(watched_hashes, dict):
        watched_hashes = {}
    checked_dt = parse_iso_timestamp(str(verification.get("checked_at", "")))

    for rel, expected in watched_hashes.items():
        if rel == "__worktree__":
            if (
                current_worktree_digest
                and expected not in {"", wt.NO_GIT}
                and current_worktree_digest != expected
            ):
                reasons.append("worktree_digest changed since verification")
            continue

        fp = current_files.get(str(rel)) if current_files else None
        if verification.get("watched_paths") or verification.get("inspected_path"):
            # An explicit dependency gets a fresh read even when timestamps were preserved.
            fp = None
        if fp is None:
            resolved, err = wt.safe_resolve_child(root, str(rel))
            if err or resolved is None:
                reasons.append(f"{rel}: invalid path")
                continue
            fp = wt.file_fingerprint(resolved)

        if fp.get("kind") == "error":
            reasons.append(f"{rel}: unreadable")
        elif fp.get("digest") != expected:
            reasons.append(f"{rel}: content changed ({fp.get('kind')})")
        elif (
            checked_dt is not None
            and fp.get("mtime_ns")
            and fp["mtime_ns"] / 1e9 > checked_dt.timestamp() + STALE_CLOCK_TOLERANCE_SEC
        ):
            reasons.append(f"{rel}: modified after checked_at")

    if verification.get("edited_after_check"):
        after_raw = verification.get("files_edited_after")
        after_list = [str(x) for x in after_raw[:5]] if isinstance(after_raw, list) else []
        if after_list:
            reasons.append("transcript recorded edits after check: " + ", ".join(after_list))
        else:
            reasons.append("transcript recorded edits after check")

    return ("stale", reasons) if reasons else ("valid", [])


def _list_running_processes() -> set[str] | None:
    """List running process image names using native OS APIs without spawning subprocesses."""
    global _NT_API, _WTS_API
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        if sys.maxsize > 2**32:
            try:
                if _NT_API is None:
                    _NT_API = [
                        ctypes.windll.ntdll.NtQuerySystemInformation,
                        (ctypes.c_byte * (1024 * 1024))(),
                    ]
                query_fn, buf = _NT_API[0], _NT_API[1]
                ret_len = wintypes.ULONG(0)
                for _ in range(4):
                    rc = query_fn(5, buf, len(buf), ctypes.byref(ret_len))
                    if rc == 0:
                        raw = memoryview(buf)
                        names: set[str] = set()
                        offset = 0
                        unpack = struct.unpack_from
                        while True:
                            next_off, name_bytes, name_ptr = unpack("<I52xH6xQ", raw, offset)
                            if name_bytes and name_ptr:
                                names.add(ctypes.wstring_at(name_ptr, name_bytes // 2).lower())
                            if not next_off:
                                return names
                            offset += next_off
                    if rc != -1073741820:
                        break
                    buf = _NT_API[1] = (ctypes.c_byte * (ret_len.value + 65536))()
            except OSError:
                pass

        if _WTS_API is None:
            class _WtsProcessInfo(ctypes.Structure):
                _fields_ = [
                    ("session_id", wintypes.DWORD),
                    ("process_id", wintypes.DWORD),
                    ("process_name", wintypes.LPWSTR),
                    ("user_sid", ctypes.c_void_p),
                ]

            wts = ctypes.windll.wtsapi32
            wts.WTSEnumerateProcessesW.argtypes = [
                wintypes.HANDLE,
                wintypes.DWORD,
                wintypes.DWORD,
                ctypes.POINTER(ctypes.POINTER(_WtsProcessInfo)),
                ctypes.POINTER(wintypes.DWORD),
            ]
            wts.WTSFreeMemory.argtypes = [ctypes.c_void_p]
            _WTS_API = (wts, _WtsProcessInfo)

        wts, proc_struct = _WTS_API
        ptr = ctypes.POINTER(proc_struct)()
        count = wintypes.DWORD(0)
        if not wts.WTSEnumerateProcessesW(0, 0, 1, ctypes.byref(ptr), ctypes.byref(count)):
            return None
        try:
            return {ptr[i].process_name.lower() for i in range(count.value) if ptr[i].process_name}
        finally:
            wts.WTSFreeMemory(ptr)

    proc_root = Path("/proc")
    if proc_root.is_dir():
        try:
            procs: set[str] = set()
            with os.scandir(proc_root) as it:
                for entry in it:
                    if not entry.name.isdigit():
                        continue
                    try:
                        comm = (proc_root / entry.name / "comm").read_text(
                            encoding="utf-8", errors="replace"
                        ).strip()
                        procs.add(comm)
                    except OSError:
                        continue
            return procs
        except OSError:
            return None
    return None


def evaluate_precondition(
    root: Path,
    probe: dict[str, Any],
    *,
    current_worktree: dict[str, Any] | None = None,
    process_snapshot: set[str] | None = None,
) -> dict[str, Any]:
    if not isinstance(probe, dict):
        return {
            "kind": "invalid",
            "target": "",
            "desc": "",
            "passed": False,
            "detail": "precondition must be an object",
        }

    kind = str(probe.get("kind", "manual"))
    target = str(probe.get("target", "")).strip()
    desc = str(probe.get("desc", "")).strip()

    def _result(passed: bool | None, detail: str) -> dict[str, Any]:
        return {
            "kind": kind,
            "target": target,
            "desc": desc,
            "passed": passed,
            "detail": detail,
        }

    if kind == "manual":
        return _result(None, "manual check required")

    if kind in {"file_exists", "path_absent", "text_contains", "file_mtime_tail", "git_clean_path"}:
        resolved, err = wt.safe_resolve_child(root, target)
        if err or resolved is None:
            return _result(False, err or "invalid target path")

        if kind == "file_exists":
            ok = resolved.exists()
            return _result(ok, "exists" if ok else "missing")

        if kind == "path_absent":
            if not resolved.exists():
                return _result(True, "absent")
            detail = "still exists"
            try:
                if resolved.is_file():
                    size = resolved.stat().st_size
                    if size <= 512:
                        snippet = resolved.read_text(encoding="utf-8", errors="replace").strip()
                        snippet = redact_secrets(snippet.replace("\n", " | "))[:120]
                        detail = f"still exists ({size}B: {snippet})"
            except OSError:
                pass
            return _result(False, detail)

        if kind == "text_contains":
            pattern = str(probe.get("pattern", ""))
            if not pattern:
                return _result(False, "empty pattern")
            if not resolved.is_file():
                return _result(False, "file missing")
            with open(resolved, "rb") as fh:
                found = pattern in fh.read(1024 * 1024).decode("utf-8", "replace")
            return _result(found, f"pattern {'found' if found else 'not found'}")

        if kind == "file_mtime_tail":
            if not resolved.is_file():
                return _result(False, "artifact missing")
            st = resolved.stat()
            mtime_iso = (
                datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
                .astimezone()
                .isoformat(timespec="seconds")
            )
            with open(resolved, "rb") as fh:
                if st.st_size > 8192:
                    fh.seek(st.st_size - 8192)
                tail_chunk = fh.read(8192).decode("utf-8", "replace")
            tail_lines = [line.strip() for line in tail_chunk.splitlines() if line.strip()]
            tail_preview = redact_secrets(" | ".join(tail_lines[-2:]))[:240] if tail_lines else "<empty>"
            return _result(True, f"size={st.st_size}B mtime={mtime_iso} tail={tail_preview}")

        norm_target = wt.norm_rel(target)
        if current_worktree is not None:
            if not current_worktree.get("is_git"):
                return _result(False, "git status failed")
            dirty = current_worktree.get("status_entries") or {}
            if norm_target == ".":
                clean = not dirty
            else:
                clean = norm_target not in dirty and not any(
                    entry.startswith(norm_target + "/") or norm_target.startswith(entry + "/")
                    for entry in dirty
                )
            return _result(clean, "clean" if clean else "modified/untracked")

        proc = wt.git_run(root, "status", "--porcelain", "--", norm_target)
        if proc.returncode != 0:
            return _result(False, "git status failed")
        clean = not proc.stdout.strip()
        return _result(clean, "clean" if clean else "modified/untracked")

    if kind == "env_set":
        if not _ENV_NAME_RE.fullmatch(target):
            return _result(False, "invalid env var name")
        is_set = bool(os.environ.get(target))
        return _result(is_set, "set" if is_set else "unset")

    if kind == "process_absent":
        if not _PROC_NAME_RE.fullmatch(target):
            return _result(False, "invalid process name")
        snap = process_snapshot if process_snapshot is not None else _list_running_processes()
        if snap is not None:
            if os.name == "nt":
                lookup = (target if target.lower().endswith(".exe") else f"{target}.exe").lower()
            else:
                lookup = target
            running = lookup in snap
            return _result(not running, "not running" if not running else f"process {target} is running")
        try:
            running = (
                subprocess.run(
                    ["pgrep", "-x", target], capture_output=True, text=True, check=False
                ).returncode
                == 0
            )
            return _result(not running, "not running" if not running else f"process {target} is running")
        except FileNotFoundError:
            return _result(None, "process listing tool unavailable")

    return _result(False, f"unsupported precondition kind: {kind}")


def _scan_strings(
    obj: Any,
    report: ValidationReport,
    *,
    eph: bool,
    raw_text: str | None = None,
) -> None:
    if raw_text is not None and not _has_hint(raw_text, _EPH_HINTS if eph else _SEC_HINTS):
        return
    seen: set[str] = set()
    prefix = "secret detected: " if eph else "secret detected in project-doc: "

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, str):
            for hit in find_secrets(node):
                if hit not in seen:
                    seen.add(hit)
                    report.errors.append(prefix + hit)
            if eph:
                if PLACEHOLDER_VALUE_RE.match(node):
                    report.errors.append(f"unresolved placeholder at {path}: {node!r}")
                if EPHEMERAL_STATE_RE.search(node) and not path.startswith(("pitfalls", "open")):
                    report.errors.append(f"ephemeral live-process state forbidden at {path}")
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]")
        elif isinstance(node, dict):
            for key, val in node.items():
                key_str = str(key)
                if isinstance(val, str) and _SECRET_KEY_FULL_RE.match(key_str) and _looks_like_secret(val):
                    hit = f"possible secret assignment for {key_str!r}"
                    if hit not in seen:
                        seen.add(hit)
                        report.errors.append(prefix + hit)
                _walk(val, f"{path}.{key_str}" if path else key_str)

    _walk(obj, "")


def _check_budget(
    report: ValidationReport,
    byte_len: int,
    warn_bytes: int,
    max_bytes: int,
    name: str,
) -> None:
    if byte_len > max_bytes:
        report.errors.append(f"{name} is {byte_len} bytes (hard limit {max_bytes} B)")
    elif byte_len > warn_bytes:
        report.warnings.append(f"{name} is {byte_len} bytes (target <= {warn_bytes} B)")


def verification_links(work: dict[str, Any], checks: list[dict[str, Any]]) -> list[str]:
    """Link work only to fresh evidence covering all its files, including combined checks."""
    requested = work.get("verification_ids")
    if requested is not None and (not isinstance(requested, list) or not requested
                                  or not all(isinstance(v, str) and v.strip() for v in requested)):
        return []
    paths = work.get("files", [])
    if not isinstance(paths, list):
        return []
    files = {wt.norm_rel(str(path)) for path in paths}
    covered: set[str] = set()
    linked: list[str] = []
    for check in checks:
        vid = str(check.get("id", ""))
        if not vid or (requested is not None and vid not in requested):
            continue
        if check.get("status") != "verified" or check.get("freshness") != "valid":
            continue
        if check.get("grounding") not in ("transcript", "recorded", "external_manual") and not (
            check.get("inspected_path") and not check.get("cmd")
        ):
            continue
        targets = check.get("watched_paths") or []
        if not targets and check.get("inspected_path"):
            targets = [check["inspected_path"]]
        if not targets:
            targets = check.get("inspected_artifacts") or []
        if not isinstance(targets, list):
            continue
        if targets:
            scope = {wt.norm_rel(str(p)) for p in targets}
            overlap = {f for f in files if any(
                p == "." or f == p or f.startswith(p + "/") for p in scope
            )}
        else:
            hashes = check.get("watched_hashes") or {}
            if not isinstance(hashes, dict):
                continue
            overlap = files if "__worktree__" in hashes else files.intersection(hashes)
        if files and not overlap:
            continue
        if not files and requested is None and len(checks) != 1:
            continue
        linked.append(vid)
        covered.update(overlap)
    if covered != files or (requested is not None and set(requested) != set(linked)):
        return []
    return linked


def reconcile_work(work: list[dict[str, Any]], checks: list[dict[str, Any]]) -> list[str]:
    """Never advertise stale, unrelated or merely reported results as verified work."""
    warnings: list[str] = []
    for item in work:
        if item.get("status") != "verified":
            continue
        linked = verification_links(item, checks)
        if linked:
            item["verification_ids"] = linked
        else:
            item["status"] = "implemented_unverified"
            warnings.append(f"UNVERIFIED_WORK: {item.get('id')} lacks fresh evidence for its files")
    return warnings


def validate_handoff(
    root: Path,
    doc: dict[str, Any],
    *,
    evidence_cache: dict[str, Any] | None = None,
    deleted_paths: set[str] | None = None,
    current_worktree_digest: str | None = None,
    current_files: dict[str, dict[str, Any]] | None = None,
    serialized_bytes: int | None = None,
    serialized_text: str | None = None,
    preread_infos: dict[int, dict[str, Any]] | None = None,
    freshness_map: dict[str, tuple[str, list[str]]] | None = None,
    root_lines: list[str] | None = None,
) -> ValidationReport:
    report = ValidationReport()
    del_set = deleted_paths or set()
    add_err = report.errors.append
    add_warn = report.warnings.append

    if not isinstance(doc, dict):
        add_err("handoff must be an object")
        return report

    if serialized_text is None and serialized_bytes is None:
        try:
            serialized_text = serialize_compact(doc)
        except TypeError:
            pass

    for req_key in (
        "meta",
        "goal",
        "constraints",
        "decisions",
        "work",
        "verifications",
        "pitfalls",
        "open",
        "next",
    ):
        if req_key not in doc:
            add_err(f"missing key: {req_key!r}")

    meta = doc.get("meta")
    if isinstance(meta, dict):
        if meta.get("schema") != HANDOFF_SCHEMA_VERSION:
            add_err(f"meta.schema must be {HANDOFF_SCHEMA_VERSION}")
        if not parse_iso_timestamp(str(meta.get("updated_at", ""))):
            add_err("meta.updated_at invalid ISO-8601")
        scope = str(meta.get("session_scope", "")).strip()
        if not scope or len(scope) > 300 or "\n" in scope or "\r" in scope:
            add_err("meta.session_scope must be single-line <= 300 chars")
        for key in ("head_sha", "branch", "working_tree_state"):
            if not str(meta.get(key, "")).strip():
                add_err(f"meta.{key} empty")
    else:
        add_err("meta must be an object")

    goal = doc.get("goal")
    if isinstance(goal, dict):
        for key in ("objective", "phase"):
            if not str(goal.get(key, "")).strip():
                add_err(f"goal.{key} empty")
    else:
        add_err("goal must be an object")

    _scan_strings(doc, report, eph=True, raw_text=serialized_text)

    rlines = root_lines if root_lines is not None else load_root_rule_lines(root)[1]
    parsed: dict[str, list[dict[str, Any]]] = {}

    for sec, (required_fields, enum_checks) in _SECTION_RULES.items():
        items = doc.get(sec)
        if not isinstance(items, list):
            add_err(f"{sec} must be a list")
            parsed[sec] = []
            continue
        ids: list[str] = []
        valid_items: list[dict[str, Any]] = []
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                add_err(f"{sec}[{idx}] must be an object")
                continue
            item_id = str(item.get("id", "")).strip()
            if item_id:
                ids.append(item_id)
            else:
                add_err(f"{sec}[{idx}].id empty")
            label = item_id or "?"
            for field_name in required_fields:
                if not str(item.get(field_name, "")).strip():
                    add_err(f"{sec}[{label}].{field_name} empty")
            for enum_key, allowed, default_val in enum_checks:
                val = item.get(enum_key, default_val) if default_val is not None else item.get(enum_key)
                if not isinstance(val, str) or val not in allowed:
                    add_err(f"{sec}[{label}].{enum_key} invalid: {val!r}")
            valid_items.append(item)

        dups = [item_id for item_id, cnt in Counter(ids).items() if cnt > 1]
        if dups:
            add_err(f"duplicate IDs in {sec}: {', '.join(dups)}")
        parsed[sec] = valid_items

    for item in parsed["constraints"]:
        cid = item.get("id", "?")
        rule = str(item.get("rule", "")).strip()
        cc = safe_int(item.get("carry_count", 0))
        if rule and rule_duplicates_root(rule, rlines) and not item.get("allow_root_overlap"):
            add_warn(f"constraints[{cid}] duplicates root AGENTS.md/CLAUDE.md")
        if cc >= 3 and not item.get("long_running"):
            add_warn(f"constraints[{cid}] survived {cc} handoffs; graduate to code/AGENTS.md")

    for sec, field_name, fatal in (("decisions", "affected_paths", False), ("work", "files", True)):
        for item in parsed[sec]:
            iid = item.get("id", "?")
            paths = item.get(field_name)
            if paths is not None and not isinstance(paths, list):
                add_err(f"{sec}[{iid}].{field_name} must be a list")
                continue
            for raw_p in paths or ():
                res, err = wt.safe_resolve_child(root, str(raw_p))
                if err:
                    add_err(f"{sec}[{iid}].{field_name} invalid: {err}")
                elif res is not None and not res.exists() and wt.norm_rel(str(raw_p)) not in del_set:
                    msg = f"{sec}[{iid}].{field_name} non-existent path: {wt.norm_rel(str(raw_p))}"
                    (add_err if fatal else add_warn)(msg)

    usable_checks: list[dict[str, Any]] = []
    transcript_harvested = bool((evidence_cache or {}).get("transcript_harvested"))
    for item in parsed["verifications"]:
        if item.get("status", "verified") != "verified":
            continue
        vid = str(item.get("id", "?"))
        grounding = item.get("grounding", "self_reported")
        cmd = str(item.get("cmd", "")).strip()
        evidence = str(item.get("evidence", "")).strip()
        exit_code = item.get("exit_code")
        err_before = len(report.errors)

        if not evidence or WEAK_EVIDENCE_RE.match(evidence):
            add_err(f"verifications[{vid}] requires concrete evidence, got {evidence!r}")

        if grounding != "external_manual":
            if not cmd and not item.get("inspected_path"):
                add_err(f"verifications[{vid}] requires cmd or inspected_path")
            if cmd and not (type(exit_code) is int and exit_code == 0):
                add_err(f"verifications[{vid}] exit_code={exit_code!r} (must be 0)")
            inspected = item.get("inspected_path")
            if inspected:
                res, err = wt.safe_resolve_child(root, str(inspected))
                if err or res is None or not res.exists():
                    add_err(f"verifications[{vid}].inspected_path missing: {wt.norm_rel(str(inspected))}")
        elif (not isinstance(item.get("inspected_artifacts"), list) or not item["inspected_artifacts"]
              or not all(isinstance(p, str) and p.strip() for p in item["inspected_artifacts"])):
            add_err(f"verifications[{vid}] external_manual requires inspected_artifacts")

        if transcript_harvested and cmd and grounding not in ("external_manual", "inherited"):
            if item.get("transcript_contradicted"):
                add_err(
                    f"verifications[{vid}] HALLUCINATION BLOCKED: "
                    f"{cmd!r} exited with code {item.get('transcript_latest_exit_code')}"
                )
            elif not item.get("transcript_check_id"):
                add_err(
                    f"verifications[{vid}] HALLUCINATION BLOCKED: "
                    f"{cmd!r} never observed with exit_code=0"
                )

        if freshness_map and vid in freshness_map:
            freshness, reasons = freshness_map[vid]
        else:
            freshness, reasons = check_watched_freshness(
                root,
                item,
                current_worktree_digest=current_worktree_digest,
                current_files=current_files,
            )
        if freshness == "stale":
            add_warn(f"verifications[{vid}] is stale ({'; '.join(reasons)})")

        if len(report.errors) == err_before and freshness == "valid":
            usable_checks.append({**item, "freshness": freshness})

    for work_item in parsed["work"]:
        if work_item.get("status") == "verified" and not verification_links(work_item, usable_checks):
            add_warn(f"UNVERIFIED_WORK: {work_item.get('id')} lacks fresh evidence for its files")

    for item in parsed["pitfalls"]:
        cc = safe_int(item.get("carry_count", 0))
        enf = item.get("enforcement", "irreducible")
        if cc >= 2 and enf in ("lint_candidate", "test_candidate", "type_candidate"):
            add_warn(f"pitfalls[{item.get('id', '?')}] {enf} survived {cc} handoffs")

    nxt = doc.get("next")
    if isinstance(nxt, dict):
        first_action = str(nxt.get("first_action", "")).strip()
        if not first_action:
            add_err("next.first_action empty")
        elif RECHECK_FIRST_ACTION_RE.match(first_action):
            add_warn("next.first_action starts with repo re-check")

        if not str(nxt.get("acceptance", "")).strip():
            add_err("next.acceptance empty")

        preconditions = nxt.get("preconditions")
        if preconditions is not None and not isinstance(preconditions, list):
            add_err("next.preconditions must be a list")
        else:
            for idx, probe in enumerate(preconditions or ()):
                if not isinstance(probe, dict):
                    add_err(f"next.preconditions[{idx}] must be an object")
                    continue
                kind = probe.get("kind", "manual")
                if not isinstance(kind, str) or kind not in PRECONDITION_KINDS:
                    add_err(f"next.preconditions[{idx}].kind invalid: {kind!r}")
                if kind != "manual" and not str(probe.get("target", "")).strip():
                    add_err(f"next.preconditions[{idx}] requires target")
                if kind == "text_contains" and not str(probe.get("pattern", "")):
                    add_err(f"next.preconditions[{idx}] text_contains requires pattern")

        preread = nxt.get("preread")
        if preread is not None and not isinstance(preread, list):
            add_err("next.preread must be a list")
        else:
            pr_list = preread or []
            if len(pr_list) > MAX_PREREAD_ITEMS:
                add_err(f"next.preread has {len(pr_list)} items; hard limit is {MAX_PREREAD_ITEMS}")
            for idx, item in enumerate(pr_list):
                if not isinstance(item, dict):
                    add_err(f"next.preread[{idx}] must be an object")
                    continue
                rel_p = str(item.get("path", "")).strip()
                if not rel_p:
                    add_err(f"next.preread[{idx}].path empty")
                    continue
                if not str(item.get("reason", "")).strip():
                    add_err(f"next.preread[{idx}].reason empty")
                info = (
                    preread_infos[idx]
                    if (preread_infos is not None and idx in preread_infos)
                    else wt.read_slice_info(root, rel_p, item.get("lines"))
                )
                if info["status"] != "ok":
                    add_err(f"next.preread[{idx}] broken reference: {info.get('error')}")
    else:
        add_err("next must be an object")

    byte_len = (
        serialized_bytes
        if serialized_bytes is not None
        else len((serialized_text if serialized_text is not None else serialize_compact(doc)).encode("utf-8"))
    )
    _check_budget(report, byte_len, HANDOFF_WARN_BYTES, HANDOFF_MAX_BYTES, "handoff.json")
    return report


def validate_project_doc(
    root: Path,
    doc: dict[str, Any],
    *,
    serialized_bytes: int | None = None,
    serialized_text: str | None = None,
) -> ValidationReport:
    report = ValidationReport()
    add_err = report.errors.append
    add_warn = report.warnings.append

    if not isinstance(doc, dict):
        add_err("project-doc must be an object")
        return report

    if serialized_text is None and serialized_bytes is None:
        try:
            serialized_text = serialize_compact(doc)
        except TypeError:
            pass

    if doc.get("schema") != PROJECT_DOC_SCHEMA_VERSION:
        add_err(f"project-doc.schema must be {PROJECT_DOC_SCHEMA_VERSION}")

    _scan_strings(doc, report, eph=False, raw_text=serialized_text)

    for key, cap in (
        ("commands", MAX_COMMANDS),
        ("modules", MAX_MODULES),
        ("invariants", None),
        ("decisions", MAX_REPO_DECISIONS),
    ):
        val = doc.get(key)
        if val is not None and not isinstance(val, list):
            add_err(f"project-doc.{key} must be a list")
        elif isinstance(val, list) and cap is not None and len(val) > cap:
            hint = "drop_" + key
            candidates = [str(item.get("id") or item.get("path")) for item in val if isinstance(item, dict)]
            add_err(f"project-doc.{key} exceeds max {cap} by {len(val) - cap}. "
                    f"Select entries to remove via project_doc.{hint} from {candidates!r}")

    for idx, cmd_item in enumerate(doc["commands"] if isinstance(doc.get("commands"), list) else ()):
        if not isinstance(cmd_item, dict) or not str(cmd_item.get("cmd", "")).strip():
            add_err(f"project-doc.commands[{idx}].cmd empty")
        elif not isinstance(cmd_item.get("role", "other"), str) or cmd_item.get("role", "other") not in COMMAND_ROLES:
            add_err(f"project-doc.commands[{idx}].role invalid: {cmd_item.get('role')!r}")

    for idx, mod in enumerate(doc["modules"] if isinstance(doc.get("modules"), list) else ()):
        if not isinstance(mod, dict):
            add_err(f"project-doc.modules[{idx}] must be an object")
            continue
        rel_p = str(mod.get("path", ""))
        res, err = wt.safe_resolve_child(root, rel_p)
        if err or res is None:
            add_err(f"project-doc.modules[{idx}].path invalid: {err}")
        elif not res.exists():
            add_warn(f"BROKEN_MODULE_PATH: {wt.norm_rel(rel_p)}")

    for idx, inv in enumerate(doc["invariants"] if isinstance(doc.get("invariants"), list) else ()):
        if not isinstance(inv, dict) or not str(inv.get("rule", "")).strip():
            add_err(f"project-doc.invariants[{idx}].rule empty")
            continue
        enforced_by = str(inv.get("enforced_by", "")).strip()
        if enforced_by:
            res, err = wt.safe_resolve_child(root, extract_enforcer_path(enforced_by))
            if err or res is None or not res.exists():
                add_warn(f"BROKEN_ENFORCER: invariants[{inv.get('id', idx)}] -> {enforced_by}")

    for idx, dec in enumerate(doc["decisions"] if isinstance(doc.get("decisions"), list) else ()):
        if not isinstance(dec, dict):
            continue
        affected = dec.get("affected_paths")
        if affected is not None and not isinstance(affected, list):
            add_err(f"project-doc.decisions[{idx}].affected_paths must be a list")
        elif affected:
            any_alive = False
            for raw_p in affected:
                res, err = wt.safe_resolve_child(root, str(raw_p))
                if res is not None and not err and res.exists():
                    any_alive = True
                    break
            if not any_alive:
                add_warn(f"OBSOLETE_DECISION: decisions[{dec.get('id', '?')}]")

    byte_len = (
        serialized_bytes
        if serialized_bytes is not None
        else len((serialized_text if serialized_text is not None else serialize_compact(doc)).encode("utf-8"))
    )
    _check_budget(report, byte_len, PROJECT_DOC_WARN_BYTES, PROJECT_DOC_MAX_BYTES, "project-doc.json")
    return report
