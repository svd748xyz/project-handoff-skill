#!/usr/bin/env python3
"""Strict typed schema, secret redaction, anti-hallucination & doc-hygiene engine."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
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

SECRET_ASSIGNMENT_RE = re.compile(
    r"(?im)(?<![a-z0-9])(api[_-]?key|access[_-]?token|auth[_-]?token|token|"
    r"password|passwd|cookie|client[_-]?secret|secret|private[_-]?key)\b"
    r"\s*[:=：]\s*([^\s`\"',}\]]+)"
)
BEARER_RE = re.compile(r"(?im)(\bauthorization\s*:\s*bearer\s+)([^\s`\"',}\]]+)")
AWS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")
TOKEN_RE = re.compile(
    r"\b(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}"
    r"|gh[pousr]_[A-Za-z0-9]{30,}"
    r"|github_pat_[A-Za-z0-9_]{30,}"
    r"|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|AIza[0-9A-Za-z_-]{35})"
)
PRIVATE_KEY_RE = re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")
SECRET_REFERENCE_PREFIXES = ("$", "%", "<", "{", "*")
SAFE_SECRET_VALUES = {
    "[redacted]",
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
ROOT_RULE_CANDIDATES = ("AGENTS.md", "CLAUDE.md", "GEMINI.md")


@dataclass
class ValidationReport:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def exit_code(self, *, strict: bool = False) -> int:
        if self.errors:
            return 1
        if strict and self.warnings:
            return 1
        return 0


def use_utf8_output() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _looks_like_secret(raw: str) -> bool:
    value = raw.strip("'\".,;，。；")
    if value.casefold() in SAFE_SECRET_VALUES or value.startswith(SECRET_REFERENCE_PREFIXES):
        return False
    return len(value) >= 6 and bool(re.search(r"[A-Za-z0-9]", value))


def redact_secrets(text: str) -> str:
    text = PRIVATE_KEY_RE.sub("[redacted-private-key]", text)
    text = AWS_KEY_RE.sub("[redacted]", text)
    text = TOKEN_RE.sub("[redacted]", text)

    def _rep_bearer(m: re.Match[str]) -> str:
        return f"{m.group(1)}[redacted]" if _looks_like_secret(m.group(2)) else m.group(0)

    def _rep_assign(m: re.Match[str]) -> str:
        if _looks_like_secret(m.group(2)):
            full = m.group(0)
            val = m.group(2)
            idx = full.rfind(val)
            return full[:idx] + "[redacted]"
        return m.group(0)

    text = BEARER_RE.sub(_rep_bearer, text)
    text = SECRET_ASSIGNMENT_RE.sub(_rep_assign, text)
    return text


def find_secrets(text: str) -> list[str]:
    hits: list[str] = []
    if AWS_KEY_RE.search(text):
        hits.append("possible AWS access key")
    if PRIVATE_KEY_RE.search(text):
        hits.append("private-key material")
    if TOKEN_RE.search(text):
        hits.append("possible API token")
    for m in SECRET_ASSIGNMENT_RE.finditer(text):
        if _looks_like_secret(m.group(2)):
            hits.append(f"possible secret assignment for {m.group(1)!r}")
    for m in BEARER_RE.finditer(text):
        if _looks_like_secret(m.group(2)):
            hits.append("possible bearer token")
    return sorted(set(hits))


def parse_iso_timestamp(ts: str) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def serialize_compact(obj: dict[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2) + "\n"


def _walk_strings(obj: Any, path: str = "") -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if isinstance(obj, str):
        out.append((path, obj))
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            out.extend(_walk_strings(item, f"{path}[{i}]"))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            nxt = f"{path}.{k}" if path else str(k)
            out.extend(_walk_strings(v, nxt))
    return out


def _normalize_tokens(text: str) -> set[str]:
    cleaned = re.sub(r"[`*_~()\[\]{}<>:：,，.。;；/\\|\"'!?！？\-—]+", " ", text.casefold())
    tokens: set[str] = set()
    for chunk in cleaned.split():
        if len(chunk) >= 3 and chunk.isascii():
            tokens.add(chunk)
        else:
            # CJK 2-grams for lightweight overlap detection
            cjk = re.findall(r"[\u4e00-\u9fff]+", chunk)
            for run in cjk:
                if len(run) == 1:
                    continue
                for i in range(len(run) - 1):
                    tokens.add(run[i : i + 2])
    return tokens


def load_root_rule_lines(root: Path) -> tuple[list[str], list[str]]:
    found_files: list[str] = []
    lines: list[str] = []
    for name in ROOT_RULE_CANDIDATES:
        p = root / name
        if p.is_file():
            found_files.append(name)
            try:
                for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                    stripped = line.strip()
                    if len(stripped) >= 8:
                        lines.append(stripped)
            except OSError:
                pass
    return found_files, lines


def rule_duplicates_root(rule_text: str, root_lines: list[str]) -> bool:
    """Return True if rule_text substantially repeats a line already in AGENTS.md/CLAUDE.md."""
    if not root_lines:
        return False
    rule_toks = _normalize_tokens(rule_text)
    if len(rule_toks) < 4:
        return False
    for line in root_lines:
        line_toks = _normalize_tokens(line)
        if not line_toks:
            continue
        overlap = len(rule_toks & line_toks) / len(rule_toks)
        if overlap >= 0.72:
            return True
    return False


def check_watched_freshness(
    root: Path,
    verification: dict[str, Any],
    *,
    current_worktree_digest: str | None = None,
) -> tuple[str, list[str]]:
    """Return (freshness, changed_reasons) for a verification item."""
    if verification.get("status") != "verified":
        return verification.get("status", "pending"), []

    reasons: list[str] = []
    watched_hashes: dict[str, str] = verification.get("watched_hashes") or {}
    checked_dt = parse_iso_timestamp(str(verification.get("checked_at", "")))

    for rel, expected_digest in watched_hashes.items():
        if rel == "__worktree__":
            if (
                current_worktree_digest
                and expected_digest not in {"", wt.NO_GIT}
                and current_worktree_digest != expected_digest
            ):
                reasons.append("worktree_digest changed since verification")
            continue
        resolved, err = wt.safe_resolve_child(root, rel)
        if err or resolved is None:
            reasons.append(f"{rel}: invalid path")
            continue
        fp = wt.file_fingerprint(resolved)
        if fp.get("digest") != expected_digest:
            reasons.append(f"{rel}: content changed ({fp.get('kind')})")
        elif checked_dt is not None and fp.get("mtime_ns"):
            mtime_sec = fp["mtime_ns"] / 1_000_000_000.0
            if mtime_sec > checked_dt.timestamp() + STALE_CLOCK_TOLERANCE_SEC:
                reasons.append(f"{rel}: modified after checked_at")

    if verification.get("edited_after_check"):
        after = verification.get("files_edited_after") or []
        reasons.append(
            "transcript recorded edits after check: " + ", ".join(after[:5])
            if after
            else "transcript recorded edits after check"
        )

    if reasons:
        return "stale", reasons
    return "valid", []


def evaluate_precondition(root: Path, probe: dict[str, Any]) -> dict[str, Any]:
    """Safely evaluate a structured read-only precondition without shell interpolation."""
    kind = str(probe.get("kind", "manual"))
    target = str(probe.get("target", "")).strip()
    desc = str(probe.get("desc", "")).strip()
    out: dict[str, Any] = {
        "kind": kind,
        "target": target,
        "desc": desc,
        "passed": None,
        "detail": "",
    }

    if kind == "manual":
        out["detail"] = "manual check required"
        return out

    if kind in {"file_exists", "path_absent", "text_contains", "file_mtime_tail", "git_clean_path"}:
        resolved, err = wt.safe_resolve_child(root, target)
        if err or resolved is None:
            out["passed"] = False
            out["detail"] = err or "invalid target path"
            return out

        if kind == "file_exists":
            ok = resolved.exists()
            out["passed"] = ok
            out["detail"] = "exists" if ok else "missing"
            return out

        if kind == "path_absent":
            ok = not resolved.exists()
            out["passed"] = ok
            if ok:
                out["detail"] = "absent"
            elif resolved.is_file() and resolved.stat().st_size <= 512:
                snippet = redact_secrets(
                    resolved.read_text(encoding="utf-8", errors="replace").strip().replace("\n", " | ")
                )[:120]
                out["detail"] = f"still exists ({resolved.stat().st_size}B: {snippet})"
            else:
                out["detail"] = "still exists"
            return out

        if kind == "text_contains":
            pattern = str(probe.get("pattern", ""))
            if not resolved.is_file():
                out["passed"] = False
                out["detail"] = "file missing"
                return out
            text = resolved.read_text(encoding="utf-8", errors="replace")[: 1024 * 1024]
            ok = pattern in text
            out["passed"] = ok
            out["detail"] = f"pattern {'found' if ok else 'not found'}"
            return out

        if kind == "file_mtime_tail":
            if not resolved.is_file():
                out["passed"] = False
                out["detail"] = "artifact not landed yet (missing)"
                return out
            st = resolved.stat()
            mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).astimezone().isoformat(
                timespec="seconds"
            )
            lines = [
                ln.strip()
                for ln in resolved.read_text(encoding="utf-8", errors="replace").splitlines()
                if ln.strip()
            ]
            tail = redact_secrets(" | ".join(lines[-2:]))[:240] if lines else "<empty>"
            out["passed"] = True
            out["detail"] = f"size={st.st_size}B mtime={mtime} tail={tail}"
            return out

        if kind == "git_clean_path":
            proc = wt.git_run(root, "status", "--porcelain", "--", wt.norm_rel(target))
            if proc.returncode != 0:
                out["passed"] = False
                out["detail"] = "git status failed"
                return out
            clean = not proc.stdout.strip()
            out["passed"] = clean
            out["detail"] = "clean" if clean else "modified/untracked"
            return out

    if kind == "env_set":
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", target):
            out["passed"] = False
            out["detail"] = "invalid env var name"
            return out
        ok = bool(os.environ.get(target))
        out["passed"] = ok
        out["detail"] = "set" if ok else "unset"
        return out

    if kind == "process_absent":
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", target):
            out["passed"] = False
            out["detail"] = "invalid process name"
            return out
        try:
            if os.name == "nt":
                exe = target if target.lower().endswith(".exe") else f"{target}.exe"
                proc = subprocess.run(
                    ["tasklist", "/FI", f"IMAGENAME eq {exe}", "/NH"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
                running = exe.lower() in proc.stdout.lower()
            else:
                proc = subprocess.run(
                    ["pgrep", "-x", target],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                running = proc.returncode == 0
            out["passed"] = not running
            out["detail"] = "not running" if not running else f"process {target} is running"
        except FileNotFoundError:
            proc_root = Path("/proc")
            if proc_root.is_dir():
                running = False
                for entry in proc_root.iterdir():
                    if entry.name.isdigit():
                        try:
                            if (entry / "comm").read_text(encoding="utf-8", errors="replace").strip() == target:
                                running = True
                                break
                        except OSError:
                            pass
                out["passed"] = not running
                out["detail"] = "not running" if not running else f"process {target} is running"
            else:
                out["passed"] = None
                out["detail"] = "process listing tool unavailable"
        return out

    out["passed"] = False
    out["detail"] = f"unsupported precondition kind: {kind}"
    return out


def validate_handoff(
    root: Path,
    doc: dict[str, Any],
    *,
    evidence_cache: dict[str, Any] | None = None,
    deleted_paths: set[str] | None = None,
    current_worktree_digest: str | None = None,
) -> ValidationReport:
    """Strictly validate handoff.json structure, grounding, references, secrets, and size."""
    report = ValidationReport()
    deleted_set = deleted_paths or set()

    if not isinstance(doc, dict):
        report.errors.append("handoff document must be a JSON object")
        return report

    required_top = (
        "meta",
        "goal",
        "constraints",
        "decisions",
        "work",
        "verifications",
        "pitfalls",
        "open",
        "next",
    )
    for key in required_top:
        if key not in doc:
            report.errors.append(f"missing top-level key: {key!r}")

    # Meta checks
    meta = doc.get("meta")
    if isinstance(meta, dict):
        if meta.get("schema") != HANDOFF_SCHEMA_VERSION:
            report.errors.append(
                f"meta.schema must be {HANDOFF_SCHEMA_VERSION}, got {meta.get('schema')!r}"
            )
        if not parse_iso_timestamp(str(meta.get("updated_at", ""))):
            report.errors.append("meta.updated_at must be an ISO-8601 timestamp with timezone")
        scope = str(meta.get("session_scope", "")).strip()
        if not scope:
            report.errors.append("meta.session_scope must not be empty")
        elif len(scope) > 300:
            report.errors.append("meta.session_scope must be <= 300 chars")
        elif "\n" in scope or "\r" in scope:
            report.errors.append("meta.session_scope must be single-line")
        for k in ("head_sha", "branch", "working_tree_state"):
            if not str(meta.get(k, "")).strip():
                report.errors.append(f"meta.{k} must not be empty")
    else:
        report.errors.append("meta must be an object")

    # Goal checks
    goal = doc.get("goal")
    if isinstance(goal, dict):
        if not str(goal.get("objective", "")).strip():
            report.errors.append("goal.objective must not be empty")
        if not str(goal.get("phase", "")).strip():
            report.errors.append("goal.phase must not be empty")
    else:
        report.errors.append("goal must be an object")

    # Global string scans: secrets, placeholders, ephemeral state
    raw_serialized = serialize_compact(doc)
    for hit in find_secrets(raw_serialized):
        report.errors.append(f"secret detected: {hit}")

    for path, val in _walk_strings(doc):
        if PLACEHOLDER_VALUE_RE.match(val):
            report.errors.append(f"unresolved placeholder at {path}: {val!r}")
        if EPHEMERAL_STATE_RE.search(val):
            # Allow only inside pitfalls (recording past failure) or open questions
            if not (path.startswith("pitfalls") or path.startswith("open")):
                report.errors.append(
                    f"ephemeral live-process state forbidden at {path}; "
                    "use next.preconditions with kind='file_mtime_tail' or open[] instead"
                )

    # Helper for unique ID lists
    def _check_id_list(key: str) -> list[dict[str, Any]]:
        items = doc.get(key)
        if not isinstance(items, list):
            report.errors.append(f"{key} must be a list")
            return []
        ids: list[str] = []
        valid_items: list[dict[str, Any]] = []
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                report.errors.append(f"{key}[{idx}] must be an object")
                continue
            item_id = str(item.get("id", "")).strip()
            if not item_id:
                report.errors.append(f"{key}[{idx}].id must not be empty")
            else:
                ids.append(item_id)
            valid_items.append(item)
        dups = [k for k, c in Counter(ids).items() if c > 1]
        if dups:
            report.errors.append(f"duplicate IDs in {key}: {', '.join(dups)}")
        return valid_items

    _, root_lines = load_root_rule_lines(root)

    # Constraints
    constraints = _check_id_list("constraints")
    for item in constraints:
        cid = item.get("id", "?")
        rule = str(item.get("rule", "")).strip()
        if not rule:
            report.errors.append(f"constraints[{cid}].rule must not be empty")
        enf = item.get("enforcement", "irreducible")
        if enf not in ENFORCEMENT_TYPES:
            report.errors.append(f"constraints[{cid}].enforcement invalid: {enf!r}")
        if rule and rule_duplicates_root(rule, root_lines) and not item.get("allow_root_overlap"):
            report.warnings.append(
                f"constraints[{cid}] duplicates root AGENTS.md/CLAUDE.md; drop it to save tokens"
            )
        if item.get("carry_count", 0) >= 3 and not item.get("long_running"):
            report.warnings.append(
                f"constraints[{cid}] survived {item.get('carry_count')} handoffs; "
                "graduate to code lint/test or AGENTS.md"
            )

    # Decisions
    decisions = _check_id_list("decisions")
    for item in decisions:
        did = item.get("id", "?")
        if not str(item.get("choice", "")).strip():
            report.errors.append(f"decisions[{did}].choice must not be empty")
        if not str(item.get("why", "")).strip():
            report.errors.append(f"decisions[{did}].why must not be empty")
        if item.get("scope", "task") not in SCOPE_TYPES:
            report.errors.append(f"decisions[{did}].scope invalid: {item.get('scope')!r}")
        if item.get("status", "active") not in DECISION_STATUSES:
            report.errors.append(f"decisions[{did}].status invalid: {item.get('status')!r}")
        apaths = item.get("affected_paths") or []
        if not isinstance(apaths, list):
            report.errors.append(f"decisions[{did}].affected_paths must be a list")
        else:
            for p in apaths:
                norm = wt.norm_rel(str(p))
                resolved, err = wt.safe_resolve_child(root, norm)
                if err:
                    report.errors.append(f"decisions[{did}].affected_paths invalid: {err}")
                elif resolved is not None and not resolved.exists() and norm not in deleted_set:
                    report.warnings.append(
                        f"decisions[{did}] references missing path: {norm}"
                    )

    # Work
    work_items = _check_id_list("work")
    has_work_verified = False
    for item in work_items:
        wid = item.get("id", "?")
        if not str(item.get("summary", "")).strip():
            report.errors.append(f"work[{wid}].summary must not be empty")
        st = item.get("status")
        if st not in WORK_STATUSES:
            report.errors.append(f"work[{wid}].status invalid: {st!r} (expected {sorted(WORK_STATUSES)})")
        if st == "verified":
            has_work_verified = True
        files = item.get("files") or []
        if not isinstance(files, list):
            report.errors.append(f"work[{wid}].files must be a list")
        else:
            for p in files:
                norm = wt.norm_rel(str(p))
                resolved, err = wt.safe_resolve_child(root, norm)
                if err:
                    report.errors.append(f"work[{wid}].files invalid: {err}")
                elif resolved is not None and not resolved.exists() and norm not in deleted_set:
                    report.errors.append(
                        f"work[{wid}].files references non-existent path: {norm}"
                    )

    # Verifications (Anti-Hallucination & Staleness Gate)
    verifications = _check_id_list("verifications")
    has_valid_verification = False
    transcript_harvested = bool((evidence_cache or {}).get("transcript_harvested"))
    observed_checks = (evidence_cache or {}).get("observed_checks") or []

    for item in verifications:
        vid = item.get("id", "?")
        st = item.get("status", "verified")
        if st not in VERIFICATION_STATUSES:
            report.errors.append(f"verifications[{vid}].status invalid: {st!r}")
            continue
        grounding = item.get("grounding", "self_reported")
        if grounding not in GROUNDING_TYPES:
            report.errors.append(f"verifications[{vid}].grounding invalid: {grounding!r}")
        if not str(item.get("claim", "")).strip():
            report.errors.append(f"verifications[{vid}].claim must not be empty")

        if st == "verified":
            has_valid_verification = True
            cmd = str(item.get("cmd", "")).strip()
            ev = str(item.get("evidence", "")).strip()
            exit_code = item.get("exit_code")
            if not ev or WEAK_EVIDENCE_RE.match(ev):
                report.errors.append(
                    f"verifications[{vid}] status='verified' requires concrete evidence, got {ev!r}"
                )
            if grounding != "external_manual":
                if not cmd and not item.get("inspected_path"):
                    report.errors.append(
                        f"verifications[{vid}] status='verified' requires cmd or inspected_path"
                    )
                if cmd and exit_code != 0:
                    report.errors.append(
                        f"verifications[{vid}] status='verified' cannot have exit_code={exit_code!r} (must be 0)"
                    )
                if item.get("inspected_path"):
                    ip = wt.norm_rel(str(item["inspected_path"]))
                    res, err = wt.safe_resolve_child(root, ip)
                    if err or res is None or not res.exists():
                        report.errors.append(
                            f"verifications[{vid}].inspected_path does not exist: {ip}"
                        )
            else:
                if not item.get("inspected_artifacts"):
                    report.errors.append(
                        f"verifications[{vid}] grounding='external_manual' requires inspected_artifacts list"
                    )

            # Cross-check against transcript evidence cache if harvested
            if transcript_harvested and cmd and grounding not in {"external_manual", "inherited", "live_probe"}:
                if item.get("transcript_contradicted"):
                    report.errors.append(
                        f"verifications[{vid}] HALLUCINATION BLOCKED: transcript shows latest run "
                        f"of {cmd!r} exited with code {item.get('transcript_latest_exit_code')}"
                    )
                elif not item.get("transcript_check_id") and observed_checks:
                    report.errors.append(
                        f"verifications[{vid}] HALLUCINATION BLOCKED: transcript was harvested "
                        f"but command {cmd!r} was never observed with exit_code=0; "
                        "re-run it, mark status='implemented_unverified', or use grounding='external_manual'"
                    )

            freshness, reasons = check_watched_freshness(
                root, item, current_worktree_digest=current_worktree_digest
            )
            if freshness == "stale":
                report.warnings.append(
                    f"verifications[{vid}] is stale ({'; '.join(reasons)})"
                )

    if has_work_verified and not has_valid_verification:
        report.errors.append(
            "work contains status='verified' item(s), but verifications[] has no verified check"
        )

    # Pitfalls
    pitfalls = _check_id_list("pitfalls")
    for item in pitfalls:
        pid = item.get("id", "?")
        for req in ("symptom", "cause", "avoid"):
            if not str(item.get(req, "")).strip():
                report.errors.append(f"pitfalls[{pid}].{req} must not be empty")
        if item.get("scope", "task") not in SCOPE_TYPES:
            report.errors.append(f"pitfalls[{pid}].scope invalid: {item.get('scope')!r}")
        if item.get("enforcement", "irreducible") not in ENFORCEMENT_TYPES:
            report.errors.append(f"pitfalls[{pid}].enforcement invalid: {item.get('enforcement')!r}")
        if item.get("carry_count", 0) >= 2 and item.get("enforcement") in {
            "lint_candidate",
            "test_candidate",
            "type_candidate",
        }:
            report.warnings.append(
                f"pitfalls[{pid}] is a {item.get('enforcement')} surviving {item.get('carry_count')} handoffs; "
                "convert it to code check and resolve it"
            )

    # Open questions
    open_items = _check_id_list("open")
    for item in open_items:
        oid = item.get("id", "?")
        if not str(item.get("question", "")).strip():
            report.errors.append(f"open[{oid}].question must not be empty")
        if not str(item.get("smallest_check", "")).strip():
            report.errors.append(f"open[{oid}].smallest_check must not be empty")

    # Next action & preread referential integrity
    nxt = doc.get("next")
    if isinstance(nxt, dict):
        fa = str(nxt.get("first_action", "")).strip()
        acc = str(nxt.get("acceptance", "")).strip()
        if not fa:
            report.errors.append("next.first_action must not be empty")
        elif RECHECK_FIRST_ACTION_RE.match(fa):
            report.warnings.append(
                "next.first_action starts with repo re-check; resume already checks git/worktree drift"
            )
        if not acc:
            report.errors.append("next.acceptance must not be empty")

        preconds = nxt.get("preconditions") or []
        if not isinstance(preconds, list):
            report.errors.append("next.preconditions must be a list")
        else:
            for idx, p in enumerate(preconds):
                if not isinstance(p, dict):
                    report.errors.append(f"next.preconditions[{idx}] must be an object")
                    continue
                kind = p.get("kind", "manual")
                if kind not in PRECONDITION_KINDS:
                    report.errors.append(
                        f"next.preconditions[{idx}].kind invalid: {kind!r}"
                    )
                if kind != "manual" and not str(p.get("target", "")).strip():
                    report.errors.append(
                        f"next.preconditions[{idx}] kind={kind!r} requires non-empty target"
                    )

        preread = nxt.get("preread") or []
        if not isinstance(preread, list):
            report.errors.append("next.preread must be a list")
        else:
            if len(preread) > MAX_PREREAD_ITEMS:
                report.errors.append(
                    f"next.preread has {len(preread)} items; hard limit is {MAX_PREREAD_ITEMS}"
                )
            for idx, pr in enumerate(preread):
                if not isinstance(pr, dict):
                    report.errors.append(f"next.preread[{idx}] must be an object")
                    continue
                rel = wt.norm_rel(str(pr.get("path", "")))
                if not rel:
                    report.errors.append(f"next.preread[{idx}].path must not be empty")
                    continue
                if not str(pr.get("reason", "")).strip():
                    report.errors.append(f"next.preread[{idx}].reason must not be empty")
                info = wt.read_slice_info(root, rel, pr.get("lines"))
                if info["status"] != "ok":
                    report.errors.append(
                        f"next.preread[{idx}] broken reference: {info.get('error')}"
                    )
    else:
        report.errors.append("next must be an object")

    # Size budget
    byte_len = len(raw_serialized.encode("utf-8"))
    if byte_len > HANDOFF_MAX_BYTES:
        report.errors.append(
            f"handoff.json is {byte_len} bytes (hard limit {HANDOFF_MAX_BYTES} B); compress or graduate items"
        )
    elif byte_len > HANDOFF_WARN_BYTES:
        report.warnings.append(
            f"handoff.json is {byte_len} bytes (target <= {HANDOFF_WARN_BYTES} B)"
        )

    return report


def validate_project_doc(root: Path, doc: dict[str, Any]) -> ValidationReport:
    """Validate .agent-handoff/project-doc.json schema, referential integrity, and size."""
    report = ValidationReport()
    if not isinstance(doc, dict):
        report.errors.append("project-doc must be a JSON object")
        return report

    if doc.get("schema") != PROJECT_DOC_SCHEMA_VERSION:
        report.errors.append(
            f"project-doc.schema must be {PROJECT_DOC_SCHEMA_VERSION}, got {doc.get('schema')!r}"
        )

    raw = serialize_compact(doc)
    for hit in find_secrets(raw):
        report.errors.append(f"secret detected in project-doc: {hit}")

    cmds = doc.get("commands") or []
    if not isinstance(cmds, list):
        report.errors.append("project-doc.commands must be a list")
    elif len(cmds) > MAX_COMMANDS:
        report.errors.append(f"project-doc.commands has {len(cmds)} items (max {MAX_COMMANDS})")
    else:
        for idx, c in enumerate(cmds):
            if not isinstance(c, dict) or not str(c.get("cmd", "")).strip():
                report.errors.append(f"project-doc.commands[{idx}].cmd must not be empty")
            elif c.get("role", "other") not in COMMAND_ROLES:
                report.errors.append(f"project-doc.commands[{idx}].role invalid: {c.get('role')!r}")

    modules = doc.get("modules") or []
    if not isinstance(modules, list):
        report.errors.append("project-doc.modules must be a list")
    elif len(modules) > MAX_MODULES:
        report.errors.append(f"project-doc.modules has {len(modules)} items (max {MAX_MODULES})")
    else:
        for idx, m in enumerate(modules):
            if not isinstance(m, dict):
                report.errors.append(f"project-doc.modules[{idx}] must be an object")
                continue
            rel = wt.norm_rel(str(m.get("path", "")))
            res, err = wt.safe_resolve_child(root, rel)
            if err or res is None:
                report.errors.append(f"project-doc.modules[{idx}].path invalid: {err}")
            elif not res.exists():
                report.warnings.append(f"BROKEN_MODULE_PATH: {rel}")

    invariants = doc.get("invariants") or []
    if not isinstance(invariants, list):
        report.errors.append("project-doc.invariants must be a list")
    else:
        for idx, inv in enumerate(invariants):
            if not isinstance(inv, dict) or not str(inv.get("rule", "")).strip():
                report.errors.append(f"project-doc.invariants[{idx}].rule must not be empty")
                continue
            enforced_by = str(inv.get("enforced_by", "")).strip()
            if enforced_by:
                base_path = enforced_by.split("#", 1)[0].split(":", 1)[0]
                res, err = wt.safe_resolve_child(root, base_path)
                if err or res is None or not res.exists():
                    report.warnings.append(
                        f"BROKEN_ENFORCER: invariants[{inv.get('id', idx)}] -> {enforced_by}"
                    )

    decisions = doc.get("decisions") or []
    if not isinstance(decisions, list):
        report.errors.append("project-doc.decisions must be a list")
    elif len(decisions) > MAX_REPO_DECISIONS:
        report.errors.append(
            f"project-doc.decisions has {len(decisions)} items (max {MAX_REPO_DECISIONS})"
        )
    else:
        for d in decisions:
            if not isinstance(d, dict):
                continue
            apaths = d.get("affected_paths") or []
            if apaths:
                existing = 0
                for p in apaths:
                    res, err = wt.safe_resolve_child(root, str(p))
                    if not err and res is not None and res.exists():
                        existing += 1
                if existing == 0:
                    report.warnings.append(
                        f"OBSOLETE_DECISION: decisions[{d.get('id', '?')}] all affected_paths missing"
                    )

    byte_len = len(raw.encode("utf-8"))
    if byte_len > PROJECT_DOC_MAX_BYTES:
        report.errors.append(
            f"project-doc.json is {byte_len} bytes (hard limit {PROJECT_DOC_MAX_BYTES} B)"
        )
    elif byte_len > PROJECT_DOC_WARN_BYTES:
        report.warnings.append(
            f"project-doc.json is {byte_len} bytes (target <= {PROJECT_DOC_WARN_BYTES} B)"
        )
    return report
