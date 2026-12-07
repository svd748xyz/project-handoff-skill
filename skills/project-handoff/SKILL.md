---
name: project-handoff
description: Machine-native, code-enforced session handoff and autonomous AI project-doc maintenance (.agent-handoff/handoff.json + project-doc.json). Use when the context has been compacted, the session is long, the user wants to switch sessions or sync progress ("写交接", "交接一下", "同步", "开新会话", "换个会话继续", "上下文快满了", "存一下进度", "handoff", "维护项目文档"), or when a fresh session resumes from an existing handoff.
metadata:
  version: "4.0.0"
---

# Project Handoff 4.0 (Machine-Native)

Persist **typed JSON state** in `<root>/.agent-handoff/` (`handoff.json`, `project-doc.json`, and script-private `worktree.snapshot.json`) optimized for AI agents, not human prose. All schema, secret, reference, staleness, carry-count, and size gates are enforced by `scripts/manage_handoff.py` (Python 3.10+, stdlib only).

**Boundaries:** never edit `.gitignore`, commit/push Git, or modify `AGENTS.md`/repo linters unasked. Present the human summary in chat only; keep persistent state compact JSON.

## Modes
- **Default / `同步` / Checkpoint**: run Write Flow (`同步` commits immediately without extra confirmation).
- **Preview**: pass `--preview` to `commit` (validates without writing).
- **Resume**: when starting a fresh session from an existing handoff, run [Resume Flow](#resume-flow) only; never rewrite the handoff during resume.
- **Audit**: `audit-docs --root "<root>" [--prune-dead]` checks `project-doc.json` for broken paths, broken enforcers, obsolete decisions, and graduation items.

## Write Flow

### 1. Harvest deterministic ground truth
```text
python -B "<skill-dir>/scripts/manage_handoff.py" harvest --root "<project-root>" [--transcript "<transcript-jsonl>"]
```
Pass `--transcript` whenever the local conversation JSONL path is known (especially after compactions). `harvest` outputs exact per-session dirty-tree deltas (even with 0 commits on a dirty `HEAD`), user directives, observed commands/exit codes, failure-to-fix traces, previous JSON state, and any legacy `项目开发交接.md`.

### 2. Write minimal ID-keyed delta (`<root>/.agent-handoff/delta.json`)
Do NOT restate code/types or copy rules already in `AGENTS.md`. Only emit what changes the next agent's decisions:
- **Preserve & mutate by ID**: existing `constraints`, `decisions`, `pitfalls`, `open`, and unverified `work` carry over automatically (`carry_count += 1`) unless listed in `resolve` or updated in `upsert`.
- **Anti-hallucination**: mark `verifications[].status = "verified"` only for commands observed with `exit_code == 0` (or explicit `grounding: "external_manual"` with `inspected_artifacts`). Unchecked edits are `status: "implemented_unverified"`.
- **Rule graduation**: tag mechanical pitfalls/constraints with `enforcement: "lint_candidate" | "test_candidate" | "type_candidate"` instead of hoarding prose; once converted into code, resolve with `{"id": "...", "graduated_to": "path/to/linter"}`.
- **No live-process claims**: represent pending background artifacts via `next.preconditions` with `kind: "file_mtime_tail"` (supported safe probe kinds: `file_exists`, `path_absent`, `text_contains`, `file_mtime_tail`, `process_absent`, `env_set`, `git_clean_path`, `manual`).
- **Autonomous `project-doc.json`**: verified commands, `scope: "repo"` decisions, graduated invariants, and dead-ref checks sync automatically. Optionally include `"project_doc": {"modules": [{"path": "...", "role": "..."}], "invariants": [...]}` to keep the AI module map current (hard cap `<= 7.5 KB`).

```json
{
  "session_scope": "one-line summary of this session's work",
  "goal": { "objective": "...", "phase": "...", "scope_changes": [] },
  "upsert": {
    "constraints": [{ "id": "C1", "rule": "...", "source": "user", "enforcement": "irreducible" }],
    "decisions": [{ "id": "D1", "choice": "...", "why": "...", "scope": "repo", "affected_paths": ["path/a"] }],
    "work": [{ "id": "W1", "area": "...", "summary": "...", "files": ["path/a"], "status": "verified" }],
    "verifications": [{ "id": "V1", "claim": "...", "cmd": "...", "exit_code": 0, "evidence": "...", "watched_paths": ["path/a"] }],
    "pitfalls": [{ "id": "P1", "symptom": "...", "cause": "...", "avoid": "...", "scope": "repo", "enforcement": "lint_candidate" }],
    "open": [{ "id": "O1", "question": "...", "blocks_next": false, "smallest_check": "..." }]
  },
  "resolve": {
    "open": ["O0"],
    "decisions": ["D0"],
    "pitfalls": [{ "id": "P0", "graduated_to": "tools/lint_repo.py" }]
  },
  "next": {
    "first_action": "single concrete action or user question with options",
    "acceptance": "observable pass condition",
    "preconditions": [{ "kind": "file_exists", "target": "path/a", "desc": "..." }],
    "preread": [{ "path": "path/a", "lines": [1, 80], "reason": "..." }],
    "remaining_steps": ["..."]
  }
}
```

### 3. Commit & validate
```text
python -B "<skill-dir>/scripts/manage_handoff.py" commit --root "<project-root>"
```
Exit `0` saves atomically and deletes `delta.json`. On exit `1`, fix the reported schema/hallucination/reference errors in `delta.json` and re-run.

### 4. Report (in chat)
Give the user a concise summary: saved paths & byte sizes, verified vs unverified items, any `graduation_queue` items ready to convert into lint/test or `AGENTS.md`, and the first action + this resume prompt:
```text
请运行 project-handoff 的 resume 命令读取当前项目的 .agent-handoff/handoff.json 启动包，核对漂移与失效告警后，直接从 next.first_action 继续。
```

## Resume Flow
1. Run **one** command to get the complete, self-contained AI boot packet (live HEAD + dirty-worktree drift & diff preview, verification freshness, preread slice integrity + inline snippets, safe precondition probe results, and `project-doc.json` commands/invariants):
```text
python -B "<skill-dir>/scripts/manage_handoff.py" resume --root "<project-root>"
```
2. Treat the boot packet as authoritative — do **not** redundantly re-read `.agent-handoff/*.json`, run redundant `git status`/`git diff`, or re-read `preread` slices already inlined in `content`.
3. If `alerts` contains `BRANCH_DRIFT`, `HEAD_DRIFT`, `DIRTY_WORKTREE_DRIFT`, `BROKEN_PREREAD`, or `FAILED_PRECONDITIONS` that block `next.first_action`, report the exact anomalies directly from the boot packet and stop before making edits.
4. Never trust `freshness: "stale"` or `status: "implemented_unverified"` items without re-running them.
5. Restate goal, constraints, and `next.first_action` in 3–5 lines, then execute `next.first_action` while obeying `constraints` for the entire session.
