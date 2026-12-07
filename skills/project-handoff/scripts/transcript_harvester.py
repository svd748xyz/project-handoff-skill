#!/usr/bin/env python3
"""Multi-harness deterministic transcript harvester (Antigravity, Claude Code, Codex)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import handoff_schema as schema
import worktree_tracker as wt

USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
SKIP_USER_TURN_PREFIXES = (
    "<SYSTEM_MESSAGE>",
    "<environment_context>",
    "<permissions",
    "<INSTRUCTIONS>",
    "# AGENTS.md instructions",
    "<turn_aborted>",
)
DIRECTIVE_HINT_RE = re.compile(
    r"(?:不要|禁止|严禁|必须|永远|改用|别碰|只用|拍板|锁死|锁定|切记|一律|不得|"
    r"\b(?:never|must|forbid|do not|don't|always|strictly|only use|do not touch)\b)",
    re.IGNORECASE,
)
EXIT_CODE_RE = re.compile(
    r"(?:Command exited with code|exit(?:ed with)?\s+code|returncode)\s*[:=]?\s*(-?\d+)",
    re.IGNORECASE,
)
BG_TASK_START_RE = re.compile(r"background task with task id:\s*([^\s]+)")
BG_TASK_FINISH_RE = re.compile(r'Task id\s+"([^"]+)"\s+finished with result:', re.IGNORECASE)
COUNT_SUMMARY_RE = re.compile(
    r"(\d[\d,]*\s*(?:passed|failed|skipped|errors?|tests?|OK|通过|失败)"
    r"|\b\d+/\d+\s*(?:OK|PASS|passed|通过)\b"
    r"|\bPASS\b|\bFAIL\b)",
    re.IGNORECASE,
)
SHELL_TOOL_NAMES = {
    "run_command",
    "Bash",
    "bash",
    "shell_command",
    "exec_command",
    "mcp_agy-dart_fast_run_checks",
}
EDIT_TOOL_NAMES = {
    "edit_file",
    "write_file",
    "Edit",
    "Write",
    "MultiEdit",
    "mcp_agy-dart_fast_apply_edits",
}


def _unquote_arg(val: Any) -> Any:
    """Antigravity transcripts sometimes store arg values as JSON-encoded strings."""
    if not isinstance(val, str):
        return val
    s = val.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "{" and s[-1] == "}") or (s[0] == "[" and s[-1] == "]")):
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            return val
    return val


def _text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                kind = str(item.get("type", "")).lower()
                if kind in {"tool_result", "tool_use", "function_call", "function_call_output"}:
                    continue
                for key in ("text", "input_text", "content", "message"):
                    val = item.get(key)
                    if isinstance(val, str) and val.strip():
                        parts.append(val)
                        break
        return "\n".join(parts)
    if isinstance(content, dict):
        return _text_from_content(content.get("text") or content.get("content") or "")
    return ""


def _shorten(text: str, limit: int) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    compact = schema.redact_secrets(compact)
    if len(compact) <= limit:
        return compact
    if limit < 24:
        return compact[:limit]
    head = int(limit * 0.65)
    tail = limit - head - 3
    return compact[:head].rstrip() + " … " + compact[-tail:].lstrip()


def normalize_cmd(cmd: str) -> str:
    s = re.sub(r"\s+", " ", cmd.strip())
    # Strip outer quotes and minor flags noise for reliable matching
    s = re.sub(r"\bpython3?\s+-B\s+", "python ", s)
    s = re.sub(r"\bpwsh\s+-NoProfile\s+-File\s+", "pwsh ", s, flags=re.IGNORECASE)
    return s.casefold()


def _extract_exit_code(output_text: str, status: str = "", is_error: bool = False) -> int | None:
    m = EXIT_CODE_RE.search(output_text)
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            pass
    if status.upper() == "ERROR" or is_error:
        return 1
    if "PASS" in output_text and "FAIL" not in output_text:
        return 0
    return None


def _summarize_output(output_text: str) -> str:
    cleaned = output_text
    # Strip Antigravity header timestamps
    cleaned = re.sub(r"(?m)^(?:Created At|Completed At):.*$", "", cleaned)
    cleaned = re.sub(r"(?m)^Command exited with code\s+-?\d+\.?\s*$", "", cleaned)
    cleaned = re.sub(r"(?m)^Command output:\s*$", "", cleaned)
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if not lines:
        return ""
    interesting = [ln for ln in lines if COUNT_SUMMARY_RE.search(ln)]
    picked = interesting[-2:] if interesting else lines[-2:]
    return _shorten(" | ".join(picked), 240)


def _extract_edit_paths(tool_name: str, args: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    if tool_name in {"edit_file", "write_file"}:
        p = _unquote_arg(args.get("Path") or args.get("path"))
        if isinstance(p, str) and p.strip():
            paths.append(p.strip())
    elif tool_name in {"Edit", "Write", "MultiEdit"}:
        p = args.get("file_path") or args.get("path")
        if isinstance(p, str) and p.strip():
            paths.append(p.strip())
    elif tool_name == "mcp_agy-dart_fast_apply_edits":
        edits = _unquote_arg(args.get("edits"))
        if isinstance(edits, list):
            for e in edits:
                if isinstance(e, dict) and isinstance(e.get("path"), str):
                    paths.append(e["path"].strip())
    return paths


def _extract_commands(tool_name: str, args: dict[str, Any]) -> list[str]:
    cmds: list[str] = []
    if tool_name == "run_command":
        c = _unquote_arg(args.get("CommandLine"))
        if isinstance(c, str) and c.strip():
            cmds.append(c.strip())
    elif tool_name in {"Bash", "bash", "shell_command", "exec_command"}:
        c = args.get("command") or args.get("cmd")
        if isinstance(c, str) and c.strip():
            cmds.append(c.strip())
    elif tool_name == "mcp_agy-dart_fast_run_checks":
        items = _unquote_arg(args.get("commands"))
        if isinstance(items, list):
            for it in items:
                if isinstance(it, dict) and isinstance(it.get("command"), str):
                    cmds.append(it["command"].strip())
    elif tool_name == "mcp_agy-dart_fast_apply_edits":
        v = _unquote_arg(args.get("verify"))
        if isinstance(v, str) and v.strip():
            cmds.append(v.strip())
    return cmds


def _normalize_edit_path(raw_path: str, root: Path | None) -> str:
    p = raw_path.strip().strip('"').strip("'")
    if root is not None:
        try:
            rp = Path(p).resolve(strict=False)
            return wt.norm_rel(str(rp.relative_to(root)))
        except (ValueError, OSError):
            pass
    return wt.norm_rel(p)


def _extract_user_turn(record: dict[str, Any]) -> str | None:
    rec_type = str(record.get("type", ""))
    raw = ""
    if rec_type == "USER_INPUT":
        raw = _text_from_content(record.get("content"))
    elif rec_type == "user":
        if record.get("isMeta") or record.get("isCompactSummary"):
            return None
        message = record.get("message")
        raw = _text_from_content(
            message.get("content") if isinstance(message, dict) else record.get("content")
        )
    elif rec_type == "event_msg" and isinstance(record.get("payload"), dict):
        payload = record["payload"]
        if payload.get("type") == "user_message":
            raw = _text_from_content(payload.get("message"))
    elif rec_type == "response_item" and isinstance(record.get("payload"), dict):
        payload = record["payload"]
        if payload.get("type") == "message" and payload.get("role") == "user":
            raw = _text_from_content(payload.get("content"))
    elif record.get("role") == "user":
        raw = _text_from_content(record.get("content"))

    raw = raw.strip()
    if not raw:
        return None
    wrapped = USER_REQUEST_RE.search(raw)
    if wrapped:
        raw = wrapped.group(1).strip()
    if not raw or any(raw.startswith(prefix) for prefix in SKIP_USER_TURN_PREFIXES):
        return None
    return raw


def harvest_transcript(
    transcript_path: Path,
    *,
    root: Path | None = None,
    max_user_turns: int = 30,
    max_checks: int = 30,
    max_failures: int = 12,
) -> dict[str, Any]:
    """Deterministically mine user directives, verified commands, failures, and edits."""
    path = transcript_path.expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError(f"transcript must be an existing file: {path}")

    records: list[dict[str, Any]] = []
    malformed = 0
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
                if isinstance(rec, dict):
                    records.append(rec)
            except json.JSONDecodeError:
                malformed += 1

    user_turns: list[dict[str, Any]] = []
    compaction_count = 0
    events: list[dict[str, Any]] = []  # chronological tool events (check | edit)

    # Pending tool calls for Claude Code / Codex ID-paired formats & Antigravity bg tasks
    pending_by_id: dict[str, dict[str, Any]] = {}
    pending_bg_tasks: dict[str, list[dict[str, Any]]] = {}

    for idx, rec in enumerate(records):
        rec_type = str(rec.get("type", ""))
        ts = str(rec.get("created_at") or rec.get("timestamp") or "")

        if rec_type == "CHECKPOINT" or rec.get("isCompactSummary"):
            compaction_count += 1

        # Antigravity background task completion notification in SYSTEM_MESSAGE
        if rec_type == "SYSTEM_MESSAGE":
            scontent = str(rec.get("content", ""))
            bm = BG_TASK_FINISH_RE.search(scontent)
            if bm:
                tid = bm.group(1)
                linked = pending_bg_tasks.pop(tid, [])
                if linked:
                    ec = _extract_exit_code(scontent)
                    summ = _summarize_output(scontent)
                    for ev in linked:
                        ev["exit_code"] = ec
                        ev["summary"] = summ
                        if ts:
                            ev["ts"] = ts

        turn_text = _extract_user_turn(rec)
        if turn_text:
            short = _shorten(turn_text, 280)
            if not user_turns or user_turns[-1]["text"] != short:
                user_turns.append(
                    {
                        "turn": len(user_turns) + 1,
                        "is_directive": bool(DIRECTIVE_HINT_RE.search(turn_text)),
                        "text": short,
                    }
                )

        # 1. Antigravity PLANNER_RESPONSE -> next N GENERIC records
        if rec_type == "PLANNER_RESPONSE" and isinstance(rec.get("tool_calls"), list):
            tcs = rec["tool_calls"]
            for tc_i, tc in enumerate(tcs):
                if not isinstance(tc, dict):
                    continue
                tname = str(tc.get("name", ""))
                args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                res_idx = idx + 1 + tc_i
                res_rec = (
                    records[res_idx]
                    if res_idx < len(records) and records[res_idx].get("type") == "GENERIC"
                    else {}
                )
                res_status = str(res_rec.get("status", ""))
                res_text = str(res_rec.get("content") or res_rec.get("error") or "")
                res_ts = str(res_rec.get("created_at") or ts)

                if tname in EDIT_TOOL_NAMES and res_status != "ERROR":
                    for ep in _extract_edit_paths(tname, args):
                        norm_ep = _normalize_edit_path(ep, root)
                        if not wt.is_handoff_internal(norm_ep):
                            events.append({"kind": "edit", "path": norm_ep, "ts": res_ts})

                if tname in SHELL_TOOL_NAMES or (
                    tname == "mcp_agy-dart_fast_apply_edits" and _extract_commands(tname, args)
                ):
                    bg_match = BG_TASK_START_RE.search(res_text)
                    bg_tid = bg_match.group(1) if bg_match else None
                    for cmd in _extract_commands(tname, args):
                        ec = _extract_exit_code(res_text, status=res_status)
                        ev = {
                            "kind": "check",
                            "cmd": _shorten(cmd, 260),
                            "raw_cmd": schema.redact_secrets(cmd),
                            "exit_code": ec,
                            "ts": res_ts,
                            "summary": _summarize_output(res_text),
                        }
                        events.append(ev)
                        if bg_tid:
                            pending_bg_tasks.setdefault(bg_tid, []).append(ev)

        # 2. Claude Code assistant tool_use / user tool_result
        if rec_type == "assistant" and isinstance(rec.get("message"), dict):
            content = rec["message"].get("content")
            if isinstance(content, list):
                for blk in content:
                    if isinstance(blk, dict) and blk.get("type") == "tool_use":
                        tid = str(blk.get("id", ""))
                        tname = str(blk.get("name", ""))
                        inp = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                        if tid:
                            pending_by_id[tid] = {"name": tname, "args": inp, "ts": ts}

        if rec_type == "user" and isinstance(rec.get("message"), dict):
            content = rec["message"].get("content")
            if isinstance(content, list):
                for blk in content:
                    if isinstance(blk, dict) and blk.get("type") == "tool_result":
                        tid = str(blk.get("tool_use_id", ""))
                        call = pending_by_id.pop(tid, None)
                        if not call:
                            continue
                        tname = call["name"]
                        args = call["args"]
                        is_err = bool(blk.get("is_error"))
                        out_txt = _text_from_content(blk.get("content"))
                        if tname in EDIT_TOOL_NAMES and not is_err:
                            for ep in _extract_edit_paths(tname, args):
                                norm_ep = _normalize_edit_path(ep, root)
                                if not wt.is_handoff_internal(norm_ep):
                                    events.append({"kind": "edit", "path": norm_ep, "ts": ts})
                        if tname in SHELL_TOOL_NAMES:
                            for cmd in _extract_commands(tname, args):
                                ec = _extract_exit_code(out_txt, is_error=is_err)
                                if ec is None:
                                    ec = 1 if is_err else 0
                                events.append(
                                    {
                                        "kind": "check",
                                        "cmd": _shorten(cmd, 260),
                                        "raw_cmd": schema.redact_secrets(cmd),
                                        "exit_code": ec,
                                        "ts": ts,
                                        "summary": _summarize_output(out_txt),
                                    }
                                )

        # 3. Codex rollout function_call / function_call_output
        if rec_type == "response_item" and isinstance(rec.get("payload"), dict):
            pl = rec["payload"]
            ptype = pl.get("type")
            if ptype == "function_call":
                cid = str(pl.get("call_id", ""))
                tname = str(pl.get("name", ""))
                raw_args = pl.get("arguments", "{}")
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except json.JSONDecodeError:
                    args = {}
                if cid:
                    pending_by_id[cid] = {"name": tname, "args": args, "ts": ts}
            elif ptype == "function_call_output":
                cid = str(pl.get("call_id", ""))
                call = pending_by_id.pop(cid, None)
                if call:
                    tname = call["name"]
                    args = call["args"]
                    out_txt = str(pl.get("output", ""))
                    if tname in SHELL_TOOL_NAMES:
                        for cmd in _extract_commands(tname, args):
                            ec = _extract_exit_code(out_txt)
                            events.append(
                                {
                                    "kind": "check",
                                    "cmd": _shorten(cmd, 260),
                                    "raw_cmd": schema.redact_secrets(cmd),
                                    "exit_code": ec,
                                    "ts": ts,
                                    "summary": _summarize_output(out_txt),
                                }
                            )

    # Annotate each check with whether file edits occurred AFTER it!
    observed_checks: list[dict[str, Any]] = []
    edited_files_set: list[str] = []
    seen_edits: set[str] = set()

    for ev_idx, ev in enumerate(events):
        if ev["kind"] == "edit":
            if ev["path"] not in seen_edits:
                seen_edits.add(ev["path"])
                edited_files_set.append(ev["path"])
            continue

        # Collect distinct edits occurring strictly after this check
        after_edits: list[str] = []
        for later in events[ev_idx + 1 :]:
            if later["kind"] == "edit" and later["path"] not in after_edits:
                after_edits.append(later["path"])

        chk_id = f"CHK{len(observed_checks) + 1}"
        observed_checks.append(
            {
                "check_id": chk_id,
                "cmd": ev["cmd"],
                "normalized_cmd": normalize_cmd(ev["raw_cmd"]),
                "exit_code": ev["exit_code"],
                "timestamp": ev["ts"],
                "summary": ev["summary"],
                "edited_after_check": bool(after_edits),
                "files_edited_after": after_edits[:10],
            }
        )

    # Pair failures with later fixes (candidate pitfalls!)
    failures: list[dict[str, Any]] = []
    for i, chk in enumerate(observed_checks):
        ec = chk.get("exit_code")
        if ec is not None and ec != 0:
            resolved_by = None
            for later in observed_checks[i + 1 :]:
                if later.get("exit_code") == 0 and (
                    later["normalized_cmd"] == chk["normalized_cmd"]
                    or later["normalized_cmd"].split()[:2] == chk["normalized_cmd"].split()[:2]
                ):
                    resolved_by = later["check_id"]
                    break
            failures.append(
                {
                    "check_id": chk["check_id"],
                    "cmd": chk["cmd"],
                    "exit_code": ec,
                    "error_excerpt": chk["summary"],
                    "resolved_by": resolved_by,
                    "timestamp": chk["timestamp"],
                }
            )

    # Select user turns prioritizing founding + directives + recent within max_user_turns
    selected_turns = user_turns
    if len(user_turns) > max_user_turns:
        head_n = max(4, int(max_user_turns * 0.3))
        tail_n = max(6, int(max_user_turns * 0.4))
        head = user_turns[:head_n]
        tail = user_turns[-tail_n:]
        mid = user_turns[head_n : len(user_turns) - tail_n]
        mid_directives = [t for t in mid if t["is_directive"]]
        remain = max(0, max_user_turns - len(head) - len(tail))
        selected_turns = head + mid_directives[:remain] + tail

    return {
        "transcript_harvested": True,
        "transcript_name": path.name,
        "compaction_count": compaction_count,
        "malformed_lines": malformed,
        "total_user_turns": len(user_turns),
        "user_directives": selected_turns,
        "edited_files_observed": edited_files_set,
        "total_checks_observed": len(observed_checks),
        "observed_checks": observed_checks[-max_checks:],
        "all_observed_checks_for_cache": observed_checks,
        "failure_to_fix_traces": failures[-max_failures:],
    }


def match_command_in_checks(
    cmd: str, observed_checks: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Match a claimed verification command against the LATEST matching transcript check."""
    target = normalize_cmd(cmd)
    if not target:
        return None

    # Exact normalized match first (latest wins), then substring match (latest wins)
    for chk in reversed(observed_checks):
        if chk.get("normalized_cmd") == target:
            return chk
    for chk in reversed(observed_checks):
        obs = str(chk.get("normalized_cmd", ""))
        if obs and (target in obs or obs in target):
            return chk
    return None
