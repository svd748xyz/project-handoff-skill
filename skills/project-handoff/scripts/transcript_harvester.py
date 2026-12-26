#!/usr/bin/env python3
"""Streaming O(N) multi-harness transcript harvester (Antigravity, Claude Code, Codex)."""

from __future__ import annotations

import functools
import itertools
import json
import os
import re
from collections import deque
from pathlib import Path
from typing import Any

import codex_events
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
BG_TASK_FINISH_RE = re.compile(
    r'Task id\s+"([^"]+)"\s+finished with result:',
    re.IGNORECASE,
)
COUNT_SUMMARY_RE = re.compile(
    r"(\d[\d,]*\s*(?:passed|failed|skipped|errors?|tests?|OK|通过|失败)|"
    r"\b\d+/\d+\s*(?:OK|PASS|passed|通过)\b|\bPASS\b|\bFAIL\b)",
    re.IGNORECASE,
)

_WS_RE = re.compile(r"\s+")
_PY_B_RE = re.compile(r"\bpython3?\s+-B\s+")
_PWSH_RE = re.compile(r"\bpwsh\s+-NoProfile\s+-File\s+", re.IGNORECASE)
_HEADER_RE = re.compile(
    r"(?m)^(?:(?:Created At|Completed At):.*|"
    r"Command exited with code\s+-?\d+\.?\s*|Command output:\s*)$"
)
_RUNNER_PREFIX_RE = re.compile(r"^(?:python3?\s+-m\s+|py\s+-3\s+-m\s+|uv\s+run\s+|npx\s+)")
_PATCH_FILE_RE = re.compile(r"^\*\*\*\s+(?:Update|Add|Delete)\s+File:\s*(.+)$", re.MULTILINE)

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
    "apply_patch",
    "mcp_agy-dart_fast_apply_edits",
}
_NON_TEXT_BLOCK_TYPES = {"tool_result", "tool_use", "function_call", "function_call_output"}
_JSON_DECODE = json.JSONDecoder().decode


def _unquote(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if len(stripped) < 2:
        return value
    if stripped[0] == '"' and stripped[-1] == '"' and "\\" not in stripped:
        return stripped[1:-1]
    if stripped[0] + stripped[-1] in ('""', "{}", "[]"):
        try:
            return _JSON_DECODE(stripped)
        except json.JSONDecodeError:
            return value
    return value


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if str(item.get("type", "")).lower() in _NON_TEXT_BLOCK_TYPES:
                    continue
                for key in ("text", "input_text", "content", "message"):
                    val = item.get(key)
                    if isinstance(val, str) and val.strip():
                        parts.append(val)
                        break
        return "\n".join(parts)
    if isinstance(content, dict):
        return _extract_text(content.get("text") or content.get("content") or "")
    return ""


def _shorten(text: str, limit: int) -> str:
    cleaned = schema.redact_secrets(_WS_RE.sub(" ", text).strip())
    if len(cleaned) <= limit:
        return cleaned
    if limit < 24:
        return cleaned[:limit]
    head = int(limit * 0.65)
    tail = limit - head - 3
    return cleaned[:head].rstrip() + " … " + cleaned[-tail:].lstrip()


@functools.lru_cache(maxsize=512)
def normalize_cmd(cmd: str) -> str:
    collapsed = _WS_RE.sub(" ", cmd.strip())
    collapsed = _PY_B_RE.sub("python ", collapsed)
    collapsed = _PWSH_RE.sub("pwsh ", collapsed)
    return collapsed


def _extract_exit_code(output: str, status: str = "", is_error: bool = False) -> int | None:
    if status.upper() == "ERROR" or is_error:
        return 1
    match = EXIT_CODE_RE.search(output)
    if match:
        try:
            return int(match.group(1))
        except ValueError:
            pass
    return None


def _summarize_output(output: str) -> str:
    if "Created At:" in output or "Completed At:" in output or "Command " in output:
        cleaned = _HEADER_RE.sub("", output)
    else:
        cleaned = output
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    if not lines:
        return ""
    highlights = [line for line in lines if COUNT_SUMMARY_RE.search(line)]
    chosen = highlights[-2:] if highlights else lines[-2:]
    return _shorten(" | ".join(chosen), 240)


def _extract_edit_paths(tool_name: str, args: dict[str, Any]) -> list[str]:
    if tool_name in {"edit_file", "write_file"}:
        path = _unquote(args.get("Path") or args.get("path"))
        return [path.strip()] if isinstance(path, str) and path.strip() else []
    if tool_name in {"Edit", "Write", "MultiEdit"}:
        path = args.get("file_path") or args.get("path")
        return [path.strip()] if isinstance(path, str) and path.strip() else []
    if tool_name == "apply_patch":
        patch = args.get("input") or args.get("patch") or ""
        if not isinstance(patch, str):
            return []
        return [m.group(1).strip() for m in _PATCH_FILE_RE.finditer(patch)]
    if tool_name == "mcp_agy-dart_fast_apply_edits":
        edits = _unquote(args.get("edits"))
        if not isinstance(edits, list):
            return []
        return [
            e["path"].strip()
            for e in edits
            if isinstance(e, dict) and isinstance(e.get("path"), str)
        ]
    return []


def _extract_cmds(tool_name: str, args: dict[str, Any]) -> list[str]:
    if tool_name == "run_command":
        cmd = _unquote(args.get("CommandLine"))
        return [cmd.strip()] if isinstance(cmd, str) and cmd.strip() else []
    if tool_name in {"Bash", "bash", "shell_command", "exec_command"}:
        cmd = args.get("command") or args.get("cmd")
        return [cmd.strip()] if isinstance(cmd, str) and cmd.strip() else []
    if tool_name == "mcp_agy-dart_fast_run_checks":
        items = _unquote(args.get("commands"))
        if not isinstance(items, list):
            return []
        return [
            item["command"].strip()
            for item in items
            if isinstance(item, dict) and isinstance(item.get("command"), str)
        ]
    if tool_name == "mcp_agy-dart_fast_apply_edits":
        cmd = _unquote(args.get("verify"))
        return [cmd.strip()] if isinstance(cmd, str) and cmd.strip() else []
    return []


def _extract_user_turn(rec: dict[str, Any], rec_type: str) -> str | None:
    raw = ""
    if rec_type == "USER_INPUT":
        raw = _extract_text(rec.get("content"))
    elif rec_type == "user":
        if rec.get("isMeta") or rec.get("isCompactSummary"):
            return None
        msg = rec.get("message")
        raw = _extract_text(msg.get("content") if isinstance(msg, dict) else rec.get("content"))
    elif rec_type in {"event_msg", "response_item"}:
        payload = rec.get("payload")
        if isinstance(payload, dict):
            if rec_type == "event_msg" and payload.get("type") == "user_message":
                raw = _extract_text(payload.get("message"))
            elif (
                rec_type == "response_item"
                and payload.get("type") == "message"
                and payload.get("role") == "user"
            ):
                raw = _extract_text(payload.get("content"))
    elif rec.get("role") == "user":
        raw = _extract_text(rec.get("content"))

    raw = raw.strip()
    if raw:
        req_match = USER_REQUEST_RE.search(raw)
        if req_match:
            raw = req_match.group(1).strip()
    if not raw or raw.startswith(SKIP_USER_TURN_PREFIXES):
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
    """Harvest user turns, file edits, checks, and failure-to-fix traces in O(N)."""
    path = transcript_path.expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError(f"transcript must be an existing file: {path}")

    root_prefix = (str(root).replace("\\", "/").rstrip("/") + "/") if root is not None else None
    root_prefix_ci = (
        root_prefix.casefold() if (root_prefix is not None and os.name == "nt") else root_prefix
    )
    path_cache: dict[str, str] = {}
    cmd_cache: dict[str, tuple[str, str]] = {}
    output_cache: dict[tuple[str, str, bool, bool], tuple[int | None, str, str | None]] = {}

    def _norm_edit_path(raw_path: str) -> str:
        cached = path_cache.get(raw_path)
        if cached is not None:
            return cached
        cleaned = raw_path.strip().strip('"').strip("'")
        rel: str | None = None
        if root is not None and root_prefix is not None:
            fwd = cleaned.replace("\\", "/")
            cmp_fwd = fwd.casefold() if os.name == "nt" else fwd
            if cmp_fwd.startswith(root_prefix_ci or "") and ".." not in fwd:
                rel = wt.norm_rel(fwd[len(root_prefix) :].lstrip("/"))
            else:
                try:
                    rel = wt.norm_rel(str(Path(cleaned).resolve(strict=False).relative_to(root)))
                except (ValueError, OSError):
                    pass
        result = rel if rel is not None else wt.norm_rel(cleaned)
        path_cache[raw_path] = result
        return result

    turns: list[dict[str, Any]] = []
    events: list[tuple[str, Any]] = []
    compactions = 0
    malformed = 0

    pending_calls: dict[str, tuple[str, dict[str, Any], str]] = {}
    codex_calls: dict[str, tuple[str, dict[str, Any], str, bool]] = {}
    running: dict[str, tuple[str, dict[str, Any], str, bool]] = {}
    wrapped_count = unparsed_count = 0
    pending_bg_tasks: dict[str, list[dict[str, Any]]] = {}
    ag_queue: deque[tuple[str, dict[str, Any], str] | None] = deque()

    def _record_tool(
        tool_name: str,
        args: dict[str, Any],
        output_text: str,
        timestamp: str,
        *,
        status: str = "",
        is_error: bool = False,
        default_ok: bool = False,
        codex_exit: tuple[int | None] | None = None,
    ) -> None:
        if tool_name in EDIT_TOOL_NAMES and status != "ERROR" and not is_error:
            for edit_path in _extract_edit_paths(tool_name, args):
                norm_ep = _norm_edit_path(edit_path)
                if norm_ep and not wt.is_handoff_internal(norm_ep):
                    events.append(("e", norm_ep))

        is_shell = tool_name in SHELL_TOOL_NAMES or tool_name == "mcp_agy-dart_fast_apply_edits"
        cmds = _extract_cmds(tool_name, args) if is_shell else []
        if not cmds:
            return

        out_key = (output_text, status, is_error, default_ok)
        cached_out = output_cache.get(out_key)
        if cached_out is None:
            bg_match = (
                BG_TASK_START_RE.search(output_text) if "background task" in output_text else None
            )
            exit_code = _extract_exit_code(output_text, status=status, is_error=is_error)
            if exit_code is None and default_ok:
                exit_code = 1 if is_error else 0
            cached_out = (
                exit_code,
                _summarize_output(output_text),
                bg_match.group(1) if bg_match else None,
            )
            if len(output_cache) < 256:
                output_cache[out_key] = cached_out

        exit_code, summary, bg_task_id = cached_out
        if codex_exit is not None:
            exit_code, bg_task_id = codex_exit[0], None
        workdir = args.get("workdir") or args.get("cwd")
        if root is not None and isinstance(workdir, str) and workdir:
            try:
                same_root = (root / workdir).resolve() == root
            except (OSError, ValueError):
                same_root = False
            if not same_root:
                exit_code, bg_task_id = None, None
                summary = "Different working directory, verify separately"
        for cmd in cmds:
            cached_cmd = cmd_cache.get(cmd)
            if cached_cmd is None:
                redacted = schema.redact_secrets(cmd)
                cached_cmd = (_shorten(redacted, 260), normalize_cmd(redacted))
                if len(cmd_cache) < 512:
                    cmd_cache[cmd] = cached_cmd
            ev = {
                "cmd": cached_cmd[0],
                "norm": cached_cmd[1],
                "ec": exit_code,
                "ts": timestamp,
                "sum": summary,
            }
            events.append(("c", ev))
            if bg_task_id:
                pending_bg_tasks.setdefault(bg_task_id, []).append(ev)

    def _flush_ag_queue() -> None:
        while ag_queue:
            slot = ag_queue.popleft()
            if slot is not None:
                _record_tool(slot[0], slot[1], "", slot[2])

    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                rec = _JSON_DECODE(stripped)
            except json.JSONDecodeError:
                malformed += 1
                continue
            if not isinstance(rec, dict):
                continue

            rec_type = str(rec.get("type", ""))
            timestamp = str(rec.get("created_at") or rec.get("timestamp") or "")

            if ag_queue:
                if rec_type == "GENERIC":
                    slot = ag_queue.popleft()
                    if slot is not None:
                        _record_tool(
                            slot[0],
                            slot[1],
                            str(rec.get("content") or rec.get("error") or ""),
                            str(rec.get("created_at") or slot[2]),
                            status=str(rec.get("status", "")),
                        )
                    continue
                _flush_ag_queue()

            if rec_type == "CHECKPOINT" or rec.get("isCompactSummary"):
                compactions += 1

            if rec_type == "SYSTEM_MESSAGE":
                sys_content = str(rec.get("content", ""))
                bg_done = BG_TASK_FINISH_RE.search(sys_content)
                if bg_done:
                    linked = pending_bg_tasks.pop(bg_done.group(1), [])
                    if linked:
                        bg_ec = _extract_exit_code(sys_content)
                        bg_sum = _summarize_output(sys_content)
                        for ev in linked:
                            ev["ec"] = bg_ec
                            ev["sum"] = bg_sum
                            if timestamp:
                                ev["ts"] = timestamp

            turn_text = _extract_user_turn(rec, rec_type)
            if turn_text:
                short_turn = _shorten(turn_text, 280)
                if not turns or turns[-1]["text"] != short_turn:
                    turns.append(
                        {
                            "turn": len(turns) + 1,
                            "is_directive": bool(DIRECTIVE_HINT_RE.search(turn_text)),
                            "text": short_turn,
                        }
                    )

            if rec_type == "PLANNER_RESPONSE" and isinstance(rec.get("tool_calls"), list):
                for tc in rec["tool_calls"]:
                    tool_name = str(tc.get("name", "")) if isinstance(tc, dict) else ""
                    if tool_name in EDIT_TOOL_NAMES or tool_name in SHELL_TOOL_NAMES:
                        tc_args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                        ag_queue.append((tool_name, tc_args, timestamp))
                    else:
                        ag_queue.append(None)
            elif (
                rec_type in {"assistant", "user"}
                and isinstance(rec.get("message"), dict)
                and isinstance(rec["message"].get("content"), list)
            ):
                for block in rec["message"]["content"]:
                    if not isinstance(block, dict):
                        continue
                    block_type = block.get("type")
                    if rec_type == "assistant" and block_type == "tool_use":
                        tool_id = str(block.get("id", ""))
                        if tool_id:
                            inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                            pending_calls[tool_id] = (str(block.get("name", "")), inp, timestamp)
                    elif rec_type == "user" and block_type == "tool_result":
                        call = pending_calls.pop(str(block.get("tool_use_id", "")), None)
                        if call is not None:
                            _record_tool(
                                call[0],
                                call[1],
                                _extract_text(block.get("content")),
                                timestamp,
                                is_error=bool(block.get("is_error")),
                                default_ok=True,
                            )
            elif rec_type == "response_item" and isinstance(rec.get("payload"), dict):
                payload = rec["payload"]
                payload_type = payload.get("type")
                if payload_type in {"function_call", "custom_tool_call"}:
                    call_id = str(payload.get("call_id") or "")
                    name = str(payload.get("name") or "")
                    custom = payload_type == "custom_tool_call"
                    if not call_id:
                        continue
                    if custom and name in {"exec", "functions.exec"}:
                        wrapped_count += 1
                        parsed = codex_events.literal_call(payload.get("input"))
                        if parsed is None:
                            unparsed_count += 1
                            continue
                        name, args = parsed
                    elif custom and name == "apply_patch":
                        args = {"input": payload.get("input")}
                    else:
                        raw_args = payload.get("arguments", {})
                        try:
                            args = _JSON_DECODE(raw_args) if isinstance(raw_args, str) else raw_args
                        except (ValueError, RecursionError):
                            continue
                        if not isinstance(args, dict):
                            continue
                    if name in {"wait", "write_stdin"}:
                        key = ("cell:" + str(args.get("cell_id")) if name == "wait"
                               else "session:" + str(args.get("session_id")))
                        previous = running.pop(key, None)
                        if previous is not None:
                            codex_calls[call_id] = (*previous[:3], custom or name == "wait")
                        continue
                    if name in SHELL_TOOL_NAMES or name in EDIT_TOOL_NAMES:
                        codex_calls[call_id] = (name, args, timestamp, custom)
                elif payload_type in {"function_call_output", "custom_tool_call_output"}:
                    call = codex_calls.pop(str(payload.get("call_id", "")), None)
                    if call is None:
                        continue
                    name, args, started, wrapped = call
                    output = payload.get("output", "")
                    body, handle, ec = codex_events.result(output, wrapped=wrapped)
                    if handle:
                        running[handle] = call
                        continue
                    if name in EDIT_TOOL_NAMES:
                        if payload.get("status") not in {"failed", "error"}:
                            _record_tool(name, args, body, timestamp or started)
                    else:
                        # Use only the outer process result, never a "PASS" or exit code
                        # printed by a child process inside an unstructured output.
                        _record_tool(name, args, body, timestamp or started, codex_exit=(ec,))

    # An unfinished retry cannot silently fall back to an earlier successful check.
    for name, args, started, _ in (*codex_calls.values(), *running.values()):
        if name in SHELL_TOOL_NAMES:
            _record_tool(name, args, "", started, codex_exit=(None,))

    _flush_ag_queue()

    edited_files = list(dict.fromkeys(val for kind, val in events if kind == "e"))

    # O(E + C) reverse pass to attribute post-check file edits in earliest-first order.
    later_edits_rev: dict[str, None] = {}
    checks_rev: list[tuple[dict[str, Any], list[str]]] = []
    for kind, val in reversed(events):
        if kind == "e":
            later_edits_rev.pop(val, None)
            later_edits_rev[val] = None
        else:
            after_edits = list(itertools.islice(reversed(later_edits_rev), 10))
            checks_rev.append((val, after_edits))

    observed: list[dict[str, Any]] = []
    for num, (ev, after_edits) in enumerate(reversed(checks_rev), 1):
        observed.append(
            {
                "check_id": f"CHK{num}",
                "cmd": ev["cmd"],
                "normalized_cmd": ev["norm"],
                "exit_code": ev["ec"],
                "timestamp": ev["ts"],
                "summary": ev["sum"],
                "edited_after_check": bool(after_edits),
                "files_edited_after": after_edits,
            }
        )

    # O(C) reverse pass to pair each failing check with its earliest subsequent passing fix.
    next_pass_exact: dict[str, tuple[int, str]] = {}
    next_pass_prefix2: dict[tuple[str, ...], tuple[int, str]] = {}
    failures_rev: list[dict[str, Any]] = []
    for idx in range(len(observed) - 1, -1, -1):
        chk = observed[idx]
        norm = chk["normalized_cmd"]
        ec = chk["exit_code"]
        prefix2 = tuple(norm.split()[:2])
        if ec == 0:
            next_pass_exact[norm] = (idx, chk["check_id"])
            if prefix2:
                next_pass_prefix2[prefix2] = (idx, chk["check_id"])
        elif ec is not None:
            candidates = [
                cand
                for cand in (
                    next_pass_exact.get(norm),
                    next_pass_prefix2.get(prefix2) if prefix2 else None,
                )
                if cand is not None
            ]
            best = min(candidates) if candidates else None
            failures_rev.append(
                {
                    "check_id": chk["check_id"],
                    "cmd": chk["cmd"],
                    "exit_code": ec,
                    "error_excerpt": chk["summary"],
                    "resolved_by": best[1] if best is not None else None,
                    "timestamp": chk["timestamp"],
                }
            )

    selected_turns = turns
    if len(turns) > max_user_turns:
        head_n = max(4, int(max_user_turns * 0.3))
        tail_n = max(6, int(max_user_turns * 0.4))
        middle_directives = [
            t for t in turns[head_n : len(turns) - tail_n] if t["is_directive"]
        ][: max(0, max_user_turns - head_n - tail_n)]
        selected_turns = turns[:head_n] + middle_directives + turns[-tail_n:]

    return {
        "transcript_harvested": True,
        "transcript_name": path.name,
        "compaction_count": compactions,
        "malformed_lines": malformed,
        "codex_wrappers": wrapped_count,
        "unparsed_wrappers": unparsed_count,
        "checks_without_exit_code": sum(c["exit_code"] is None for c in observed),
        "total_user_turns": len(turns),
        "user_directives": selected_turns,
        "edited_files_observed": edited_files,
        "total_checks_observed": len(observed),
        "observed_checks": observed[-max_checks:],
        "all_observed_checks_for_cache": observed,
        "failure_to_fix_traces": failures_rev[::-1][-max_failures:],
    }


def _split_and_cmds(cmd: str) -> list[str] | None:
    """Split a pure `&&` chain, rejecting pipes, semicolons, background `&`, and unclosed quotes."""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    idx = 0
    length = len(cmd)

    while idx < length:
        ch = cmd[idx]
        if quote is not None:
            if ch == "\\" and quote == '"' and idx + 1 < length:
                buf.append(cmd[idx : idx + 2])
                idx += 2
                continue
            if ch == quote:
                quote = None
            buf.append(ch)
            idx += 1
            continue

        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            idx += 1
            continue
        if ch == "#" and (idx == 0 or cmd[idx - 1].isspace()):
            break
        if ch in ("|", ";", "\n", "\r"):
            return None
        if ch == "&":
            if idx + 1 < length and cmd[idx + 1] == "&":
                segments.append("".join(buf).strip())
                buf.clear()
                idx += 2
                continue
            return None

        buf.append(ch)
        idx += 1

    if quote is not None:
        return None
    segments.append("".join(buf).strip())
    return segments


def _cmd_matches_observed(target: str, observed: str) -> bool:
    if not target or not observed:
        return False
    if target == observed:
        return True
    target_core = _RUNNER_PREFIX_RE.sub("", target)
    if len(target_core) >= 4 and _RUNNER_PREFIX_RE.sub("", observed) == target_core:
        return True
    segments = _split_and_cmds(observed)
    if segments is None:
        return False
    return any(
        seg == target or (len(target_core) >= 4 and _RUNNER_PREFIX_RE.sub("", seg) == target_core)
        for seg in segments
    )


def match_command_in_checks(
    cmd: str,
    observed_checks: list[dict[str, Any]],
) -> dict[str, Any] | None:
    target = normalize_cmd(cmd)
    if not target:
        return None
    for chk in reversed(observed_checks):
        if _cmd_matches_observed(target, str(chk.get("normalized_cmd", ""))):
            return chk
    return None
