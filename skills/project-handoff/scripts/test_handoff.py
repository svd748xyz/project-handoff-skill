#!/usr/bin/env python3
"""Comprehensive unit, trap-rejection, and consumer-contract tests for project-handoff v4."""

from __future__ import annotations

import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import manage_handoff as cli
import transcript_harvester as harvester
import worktree_tracker as wt


def _rmtree_readonly(path: Path) -> None:
    def _handle(func, p, _exc):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass

    if path.exists():
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=_handle)
        else:
            shutil.rmtree(path, onerror=_handle)


def _init_git_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
    (root / "app.py").write_text("def add(a, b):\n    return a + b\n\nprint(add(1, 2))\n", encoding="utf-8")
    (root / "helper.py").write_text("VALUE = 42\n", encoding="utf-8")
    (root / "tools").mkdir()
    (root / "tools" / "lint.py").write_text("# linter\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)


def _run_cli(*args: str) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli.main(list(args))
    return code, buf.getvalue()


def _base_delta(root: Path, **overrides) -> dict:
    d = {
        "session_scope": "Implement feature X and verify unit tests",
        "goal": {"objective": "Deliver feature X", "phase": "Implementation", "scope_changes": []},
        "upsert": {
            "constraints": [
                {"id": "C1", "rule": "Never push to remote without explicit user sign-off", "source": "user", "enforcement": "irreducible"}
            ],
            "decisions": [
                {"id": "D1", "choice": "Use stdlib JSON", "why": "Zero external deps", "scope": "repo", "affected_paths": ["app.py"]}
            ],
            "work": [
                {"id": "W1", "area": "core", "summary": "Updated add() in app.py", "files": ["app.py"], "status": "verified"}
            ],
            "verifications": [
                {
                    "id": "V1",
                    "claim": "Unit test suite passes",
                    "cmd": "python -m pytest -q",
                    "exit_code": 0,
                    "evidence": "12 passed, 0 failed",
                    "watched_paths": ["app.py"],
                }
            ],
            "pitfalls": [
                {
                    "id": "P1",
                    "symptom": "Button aspect ratio > 6:1 stretches texture",
                    "cause": "Unbounded width/height",
                    "avoid": "Enforce button aspect <= 6:1",
                    "scope": "repo",
                    "enforcement": "lint_candidate",
                }
            ],
            "open": [
                {"id": "O1", "question": "Should we expose CLI flag --json?", "blocks_next": False, "smallest_check": "Ask user"}
            ],
        },
        "next": {
            "first_action": "Add edge-case test for negative inputs in app.py",
            "acceptance": "python -m pytest -q passes with 13 passed",
            "preconditions": [
                {"kind": "file_exists", "target": "app.py", "desc": "app.py present"}
            ],
            "preread": [
                {"path": "app.py", "lines": [1, 4], "reason": "Core add function"}
            ],
            "remaining_steps": ["Run full lint", "Prepare release notes"],
        },
        "project_doc": {
            "modules": [{"path": "app.py", "role": "Main arithmetic entrypoint"}]
        },
    }
    d.update(overrides)
    return d


class ProjectHandoffV4Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="handoff_v4_test_")).resolve()
        _init_git_repo(self.tmp)

    def tearDown(self) -> None:
        _rmtree_readonly(self.tmp)

    def _write_delta(self, delta: dict) -> Path:
        p = self.tmp / wt.STATE_DIR / wt.DELTA_FILE
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(delta, ensure_ascii=False, indent=2), encoding="utf-8")
        return p

    def _verified_delta(self) -> dict:
        # Exercise the full proof path using a real local check, without a pytest dependency.
        code, out = _run_cli(
            "record-check", "--root", str(self.tmp), "--", sys.executable, "-B", "-c",
            "import unittest; from app import add; unittest.TestCase().assertEqual(add(2, 3), 5)",
        )
        self.assertEqual(code, 0, out)
        d = _base_delta(self.tmp)
        d["upsert"]["verifications"][0].update(cmd=json.loads(out)["cmd"], evidence="add(2,3) == 5")
        return d

    def test_01_full_lifecycle_harvest_commit_validate_resume(self) -> None:
        code, out = _run_cli("harvest", "--root", str(self.tmp))
        self.assertEqual(code, 0, out)
        pack = json.loads(out)
        self.assertFalse(pack["has_previous_handoff"])
        self.assertEqual(pack["workspace"]["branch"], "main")

        self._write_delta(self._verified_delta())
        code, out = _run_cli("commit", "--root", str(self.tmp))
        self.assertEqual(code, 0, out)
        saved = json.loads(out)
        self.assertEqual(saved["status"], "SAVED")
        self.assertFalse((self.tmp / wt.STATE_DIR / wt.DELTA_FILE).exists())

        code, out = _run_cli("validate", "--root", str(self.tmp), "--strict")
        self.assertEqual(code, 0, out)

        code, out = _run_cli("resume", "--root", str(self.tmp))
        self.assertEqual(code, 0, out)
        boot = json.loads(out)
        self.assertEqual(boot["status"], "READY")
        self.assertEqual(boot["alerts"], [])
        self.assertEqual(boot["verifications"][0]["freshness"], "valid")
        self.assertEqual(boot["next"]["preread"][0]["integrity"], "VALID")
        self.assertIn("def add(a, b):", boot["next"]["preread"][0]["content"])
        self.assertTrue(boot["next"]["preconditions"][0]["passed"])
        # project-doc.json auto-synced commands, modules, repo decisions, graduation_queue
        pdoc = boot["project_doc_summary"]
        self.assertEqual(len(pdoc["commands"]), 1)
        self.assertEqual(pdoc["commands"][0]["role"], "test")
        self.assertEqual(len(pdoc["graduation_queue"]), 1)
        self.assertEqual(pdoc["graduation_queue"][0]["from_id"], "P1")

    def test_02_dirty_worktree_delta_and_external_drift_on_unchanged_head(self) -> None:
        # Pre-existing dirty files before session 1 (0 commits!)
        (self.tmp / "old1.txt").write_text("v1\n", encoding="utf-8")
        (self.tmp / "old2.txt").write_text("v1\n", encoding="utf-8")
        (self.tmp / "old3.txt").write_text("v1\n", encoding="utf-8")

        self._write_delta(_base_delta(self.tmp))
        code, out = _run_cli("commit", "--root", str(self.tmp))
        self.assertEqual(code, 0, out)

        # Session 2 edits ONLY old2.txt and adds new_s2.txt (HEAD never moves!)
        (self.tmp / "old2.txt").write_text("v2 modified in session 2\n", encoding="utf-8")
        (self.tmp / "new_s2.txt").write_text("brand new\n", encoding="utf-8")

        code, out = _run_cli("harvest", "--root", str(self.tmp))
        self.assertEqual(code, 0, out)
        delta_info = json.loads(out)["workspace"]["delta_since_previous"]
        self.assertEqual(delta_info["dirty_modified"], ["old2.txt"])
        self.assertEqual(delta_info["dirty_added"], ["new_s2.txt"])
        self.assertEqual(delta_info["unchanged_preexisting_dirty_count"], 2)
        self.assertTrue(delta_info["dirty_drift"])

        # Commit session 2 snapshot
        self._write_delta({"session_scope": "Session 2 delta"})
        code, out = _run_cli("commit", "--root", str(self.tmp))
        self.assertEqual(code, 0, out)

        # External actor modifies old1.txt AND deletes tracked helper.py AFTER handoff (HEAD still identical!)
        (self.tmp / "old1.txt").write_text("external drift!\n", encoding="utf-8")
        (self.tmp / "helper.py").unlink()
        code, out = _run_cli("resume", "--root", str(self.tmp))
        self.assertEqual(code, 0, out)
        boot = json.loads(out)
        self.assertEqual(boot["status"], "DRIFT_OR_ALERT")
        self.assertTrue(any("DIRTY_WORKTREE_DRIFT" in a for a in boot["alerts"]))
        self.assertEqual(boot["workspace_drift"]["dirty_modified_since_handoff"], ["old1.txt"])
        self.assertEqual(boot["workspace_drift"]["dirty_deleted_since_handoff"], ["helper.py"])

    def test_03_anti_hallucination_blocks_failed_and_unrun_transcript_claims(self) -> None:
        tr = self.tmp / "transcript.jsonl"
        records = [
            {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-07T10:00:00Z", "content": "<USER_REQUEST>不要自动提交</USER_REQUEST>"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-07T10:01:00Z",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"python -m pytest -q"'}}],
            },
            {
                "step_index": 2,
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-07T10:01:02Z",
                "content": "Command exited with code 1.\n\nCommand output:\n1 failed, 11 passed",
            },
        ]
        tr.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")

        code, out = _run_cli("harvest", "--root", str(self.tmp), "--transcript", str(tr))
        self.assertEqual(code, 0, out)
        pack = json.loads(out)
        self.assertTrue(pack["transcript"]["transcript_harvested"])
        self.assertEqual(len(pack["transcript"]["failure_to_fix_traces"]), 1)

        # Claiming pytest passed when transcript shows exit_code=1 MUST FAIL!
        self._write_delta(_base_delta(self.tmp))
        code, out = _run_cli("commit", "--root", str(self.tmp))
        self.assertEqual(code, 1)
        self.assertIn("HALLUCINATION BLOCKED", out)
        self.assertIn("exited with code 1", out)

        # Claiming a totally different command that never ran MUST ALSO FAIL!
        d2 = _base_delta(self.tmp)
        d2["upsert"]["verifications"][0]["cmd"] = "dotnet test --nologo"
        self._write_delta(d2)
        code, out = _run_cli("commit", "--root", str(self.tmp))
        self.assertEqual(code, 1)
        self.assertIn("HALLUCINATION BLOCKED", out)
        self.assertIn("never observed", out)

    def test_04_staleness_detection_transcript_and_post_commit_disk_edit(self) -> None:
        tr = self.tmp / "transcript.jsonl"
        records = [
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-07T10:01:00Z",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"python -m pytest -q"'}}],
            },
            {
                "step_index": 2,
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-07T10:01:02Z",
                "content": "Command exited with code 0.\n\nCommand output:\n12 passed",
            },
            {
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-07T10:02:00Z",
                "tool_calls": [{"name": "edit_file", "args": {"Path": json.dumps(str(self.tmp / "app.py"))}}],
            },
            {"step_index": 4, "type": "GENERIC", "status": "DONE", "created_at": "2026-12-07T10:02:01Z", "content": "Applied"},
        ]
        tr.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")

        _run_cli("harvest", "--root", str(self.tmp), "--transcript", str(tr))
        self._write_delta(_base_delta(self.tmp))
        code, out = _run_cli("commit", "--root", str(self.tmp))
        self.assertEqual(code, 0, out)
        self.assertIn("stale", out.lower())

        # Now verify non-overlapping watched_paths does NOT cause false stale warning!
        d_helper = _base_delta(self.tmp)
        d_helper["upsert"]["verifications"][0]["watched_paths"] = ["helper.py"]
        # Ensure helper.py mtime is older than transcript check timestamp
        old_ts = 1765000000
        os.utime(self.tmp / "helper.py", (old_ts, old_ts))
        # A successful checkpoint scopes the old evidence to the previous revision.
        self.assertEqual(_run_cli("harvest", "--root", str(self.tmp), "--transcript", str(tr))[0], 0)
        self._write_delta(d_helper)
        code, out = _run_cli("commit", "--root", str(self.tmp))
        self.assertEqual(code, 0, out)
        boot_before = json.loads(_run_cli("resume", "--root", str(self.tmp))[1])
        self.assertEqual(boot_before["verifications"][0]["freshness"], "valid")

        # Now edit helper.py on disk AFTER commit -> resume MUST catch STALE_VERIFICATIONS!
        (self.tmp / "helper.py").write_text("VALUE = 99\n", encoding="utf-8")
        boot_after = json.loads(_run_cli("resume", "--root", str(self.tmp))[1])
        self.assertEqual(boot_after["verifications"][0]["freshness"], "stale")
        self.assertTrue(any("STALE_VERIFICATIONS" in a for a in boot_after["alerts"]))

    def test_05_referential_integrity_blocks_dead_paths_bad_lines_and_overflow(self) -> None:
        # Missing preread file
        d = _base_delta(self.tmp)
        d["next"]["preread"] = [{"path": "does_not_exist.py", "lines": [1, 10], "reason": "missing"}]
        self._write_delta(d)
        code, out = _run_cli("commit", "--root", str(self.tmp))
        self.assertEqual(code, 1)
        self.assertIn("broken reference", out)

        # Out of bounds line range
        d = _base_delta(self.tmp)
        d["next"]["preread"] = [{"path": "app.py", "lines": [1, 500], "reason": "too far"}]
        self._write_delta(d)
        code, out = _run_cli("commit", "--root", str(self.tmp))
        self.assertEqual(code, 1)
        self.assertIn("exceeds EOF", out)

        # Path traversal blocked
        d = _base_delta(self.tmp)
        d["next"]["preread"] = [{"path": "../outside.txt", "reason": "escape"}]
        self._write_delta(d)
        code, out = _run_cli("commit", "--root", str(self.tmp))
        self.assertEqual(code, 1)
        self.assertIn("escapes project root", out)

        # > 5 preread files blocked
        d = _base_delta(self.tmp)
        d["next"]["preread"] = [{"path": "app.py", "reason": f"r{i}"} for i in range(6)]
        self._write_delta(d)
        code, out = _run_cli("commit", "--root", str(self.tmp))
        self.assertEqual(code, 1)
        self.assertIn("hard limit is 5", out)

        # Missing work file blocked
        d = _base_delta(self.tmp)
        d["upsert"]["work"][0]["files"] = ["ghost.py"]
        self._write_delta(d)
        code, out = _run_cli("commit", "--root", str(self.tmp))
        self.assertEqual(code, 1)
        self.assertIn("non-existent path", out)

    def test_06_incremental_delta_carry_count_graduation_and_doc_pruning(self) -> None:
        # Commit 1: W1 verified, W2 implemented_unverified, P1 lint_candidate, D1 repo decision
        d1 = self._verified_delta()
        d1["upsert"]["work"].append(
            {"id": "W2", "area": "ui", "summary": "Drafted button", "files": ["helper.py"], "status": "implemented_unverified"}
        )
        self._write_delta(d1)
        code, out = _run_cli("commit", "--root", str(self.tmp))
        self.assertEqual(code, 0, out)

        # Commit 2: tiny delta resolving O1 only
        self._write_delta({"session_scope": "Resolve O1", "resolve": {"open": ["O1"]}})
        code, out = _run_cli("commit", "--root", str(self.tmp))
        self.assertEqual(code, 0, out)

        h = json.loads((self.tmp / wt.STATE_DIR / wt.HANDOFF_FILE).read_text(encoding="utf-8"))
        self.assertEqual(h["open"], [])
        self.assertEqual(h["constraints"][0]["carry_count"], 1)
        # Verified W1 rolled off automatically; unverified W2 carried over!
        work_ids = [w["id"] for w in h["work"]]
        self.assertEqual(work_ids, ["W2"])

        # Commit 3: Graduate P1 into tools/lint.py and resolve D1
        self._write_delta(
            {
                "session_scope": "Graduate P1 to tools/lint.py and supersede D1",
                "resolve": {
                    "pitfalls": [{"id": "P1", "graduated_to": "tools/lint.py#check_aspect"}],
                    "decisions": [{"id": "D1", "superseded_by": "D2"}],
                },
            }
        )
        code, out = _run_cli("commit", "--root", str(self.tmp))
        self.assertEqual(code, 0, out)

        pdoc = json.loads((self.tmp / wt.STATE_DIR / wt.PROJECT_DOC_FILE).read_text(encoding="utf-8"))
        grad_ids = [g["from_id"] for g in pdoc["graduation_queue"]]
        self.assertNotIn("P1", grad_ids)
        # C1 survived 2 handoffs -> automatically enters graduation_queue!
        self.assertIn("C1", grad_ids)
        self.assertEqual(pdoc["decisions"], [])
        inv = [x for x in pdoc["invariants"] if x["id"] == "INV_P1"]
        self.assertEqual(len(inv), 1)
        self.assertEqual(inv[0]["enforced_by"], "tools/lint.py#check_aspect")
        self.assertIn("aspect <= 6:1", inv[0]["rule"])

        # Delete app.py & tools/lint.py -> audit-docs catches BROKEN_MODULE_PATH & BROKEN_ENFORCER!
        (self.tmp / "tools" / "lint.py").unlink()
        (self.tmp / "helper.py").unlink()
        # Add helper.py as module first? Let's test existing module app.py deletion after removing from preread
        self._write_delta(
            {
                "session_scope": "Update preread",
                "resolve": {"work": ["W2"]},
                "next": {
                    "first_action": "Audit docs",
                    "acceptance": "Clean audit",
                    "preread": [],
                },
                "project_doc": {"modules": [{"path": "app.py", "role": "Main"}]},
            }
        )
        _run_cli("commit", "--root", str(self.tmp))
        (self.tmp / "app.py").unlink()
        code, out = _run_cli("audit-docs", "--root", str(self.tmp))
        self.assertIn("BROKEN_MODULE_PATH", out)
        self.assertIn("BROKEN_ENFORCER", out)

        code, out = _run_cli("audit-docs", "--root", str(self.tmp), "--prune-dead")
        pdoc_after = json.loads((self.tmp / wt.STATE_DIR / wt.PROJECT_DOC_FILE).read_text(encoding="utf-8"))
        self.assertEqual(pdoc_after["modules"], [])

    def test_07_secrets_placeholders_ephemeral_and_weak_evidence_blocked(self) -> None:
        # Secret
        d = _base_delta(self.tmp)
        d["upsert"]["constraints"][0]["rule"] = "Use OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz123456"
        self._write_delta(d)
        code, out = _run_cli("commit", "--root", str(self.tmp))
        self.assertEqual(code, 1)
        self.assertIn("secret detected", out)

        # Ephemeral live-process phrasing
        d = _base_delta(self.tmp)
        d["upsert"]["work"][0]["summary"] = "训练脚本后台运行中 PID: 12345"
        self._write_delta(d)
        code, out = _run_cli("commit", "--root", str(self.tmp))
        self.assertEqual(code, 1)
        self.assertIn("ephemeral live-process", out)

        # Weak evidence
        d = _base_delta(self.tmp)
        d["upsert"]["verifications"][0]["evidence"] = "没问题"
        self._write_delta(d)
        code, out = _run_cli("commit", "--root", str(self.tmp))
        self.assertEqual(code, 1)
        self.assertIn("concrete evidence", out)

        # Placeholder
        d = _base_delta(self.tmp)
        d["next"]["first_action"] = "<fill first action here>"
        self._write_delta(d)
        code, out = _run_cli("commit", "--root", str(self.tmp))
        self.assertEqual(code, 1)
        self.assertIn("placeholder", out)

    def test_08_safe_precondition_probes_and_root_dedup_warning(self) -> None:
        (self.tmp / "AGENTS.md").write_text(
            "# Rules\n- Never push to remote without explicit user sign-off\n",
            encoding="utf-8",
        )
        (self.tmp / "train.log").write_text("epoch 1 ok\nepoch 2 loss=0.12\n", encoding="utf-8")
        os.environ["HANDOFF_TEST_ENV_OK"] = "1"
        try:
            d = _base_delta(self.tmp)
            d["next"]["preconditions"] = [
                {"kind": "file_mtime_tail", "target": "train.log", "desc": "Check training artifact"},
                {"kind": "env_set", "target": "HANDOFF_TEST_ENV_OK", "desc": "Env ready"},
                {"kind": "text_contains", "target": "app.py", "pattern": "def add", "desc": "Symbol exists"},
                {"kind": "path_absent", "target": "lock.pid", "desc": "No lock file"},
                {"kind": "process_absent", "target": "definitely_no_such_proc_xyz", "desc": "App closed"},
            ]
            self._write_delta(d)
            code, out = _run_cli("commit", "--root", str(self.tmp))
            self.assertEqual(code, 0, out)
            self.assertIn("duplicates root AGENTS.md", out)

            boot = json.loads(_run_cli("resume", "--root", str(self.tmp))[1])
            self.assertEqual(boot["status"], "READY")
            for p in boot["next"]["preconditions"]:
                self.assertTrue(p["passed"], f"probe failed: {p}")
            self.assertIn("epoch 2 loss=0.12", boot["next"]["preconditions"][0]["detail"])
        finally:
            os.environ.pop("HANDOFF_TEST_ENV_OK", None)

    def test_09_claude_and_codex_transcript_harvesting(self) -> None:
        claude_tr = self.tmp / "claude.jsonl"
        claude_lines = [
            {"type": "user", "message": {"content": "Must never touch legacy/ folder"}},
            {
                "type": "assistant",
                "timestamp": "2026-12-07T11:00:00Z",
                "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest -q"}}]},
            },
            {
                "type": "user",
                "timestamp": "2026-12-07T11:00:05Z",
                "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "1 failed"}]},
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-07T11:01:00Z",
                "message": {"content": [{"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "pytest -q"}}]},
            },
            {
                "type": "user",
                "timestamp": "2026-12-07T11:01:05Z",
                "message": {"content": [{"type": "tool_result", "tool_use_id": "t2", "is_error": False, "content": "5 passed"}]},
            },
        ]
        claude_tr.write_text("\n".join(json.dumps(x) for x in claude_lines), encoding="utf-8")
        res = harvester.harvest_transcript(claude_tr, root=self.tmp)
        self.assertEqual(len(res["observed_checks"]), 2)
        self.assertEqual(res["failure_to_fix_traces"][0]["resolved_by"], "CHK2")
        self.assertTrue(res["user_directives"][0]["is_directive"])

        codex_tr = self.tmp / "codex.jsonl"
        codex_lines = [
            {"type": "event_msg", "payload": {"type": "user_message", "message": "Only use stdlib"}},
            {
                "type": "response_item",
                "timestamp": "2026-12-07T11:05:00Z",
                "payload": {"type": "function_call", "call_id": "c1", "name": "shell_command", "arguments": json.dumps({"command": "python -m unittest"})},
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-07T11:05:03Z",
                "payload": {"type": "function_call_output", "call_id": "c1", "output": "exit code: 0\nOK"},
            },
        ]
        codex_tr.write_text("\n".join(json.dumps(x) for x in codex_lines), encoding="utf-8")
        res2 = harvester.harvest_transcript(codex_tr, root=self.tmp)
        self.assertEqual(len(res2["observed_checks"]), 1)
        self.assertEqual(res2["observed_checks"][0]["exit_code"], 0)

    def test_10_legacy_markdown_and_non_git_support(self) -> None:
        nongit = Path(tempfile.mkdtemp(prefix="handoff_nongit_")).resolve()
        try:
            (nongit / "notes.txt").write_text("hello\nworld\n", encoding="utf-8")
            (nongit / wt.LEGACY_HANDOFF_NAME).write_text(
                "<!-- project-handoff-meta\nformat-version: 5\nupdated-at: 2026-12-07T10:00:00+08:00\n"
                "session-scope: Legacy test\nsource-revision: not-a-git-repository\n"
                "working-tree-state: not-a-git-repository\n-->\n# 项目开发交接\n<!-- section: goal -->\n## 目标与进度\n- 旧目标\n",
                encoding="utf-8",
            )
            code, out = _run_cli("resume", "--root", str(nongit))
            self.assertEqual(code, 0, out)
            data = json.loads(out)
            self.assertEqual(data["status"], "LEGACY_MARKDOWN_FOUND")
            self.assertIn("旧目标", data["legacy"]["sections"]["goal"])

            # Commit directly in non-git dir
            delta = {
                "session_scope": "Non-git commit",
                "goal": {"objective": "Track notes", "phase": "Draft"},
                "upsert": {},
                "next": {
                    "first_action": "Edit notes.txt",
                    "acceptance": "Line 3 added",
                    "preread": [{"path": "notes.txt", "lines": [1, 2], "reason": "Current notes"}],
                },
            }
            dp = nongit / wt.STATE_DIR / wt.DELTA_FILE
            dp.parent.mkdir(parents=True, exist_ok=True)
            dp.write_text(json.dumps(delta), encoding="utf-8")
            code, out = _run_cli("commit", "--root", str(nongit))
            self.assertEqual(code, 0, out)
        finally:
            _rmtree_readonly(nongit)

    def test_11_size_hard_limit_and_broken_preread_alert_on_resume(self) -> None:
        # Commit valid first
        self._write_delta(_base_delta(self.tmp))
        self.assertEqual(_run_cli("commit", "--root", str(self.tmp))[0], 0)

        # Modify preread file -> resume flags MODIFIED_SINCE_HANDOFF; delete -> BROKEN_PREREAD
        (self.tmp / "app.py").write_text("def add(a, b):\n    return a + b + 1\n\nprint(add(1, 2))\n", encoding="utf-8")
        boot1 = json.loads(_run_cli("resume", "--root", str(self.tmp))[1])
        self.assertEqual(boot1["next"]["preread"][0]["integrity"], "MODIFIED_SINCE_HANDOFF")

        (self.tmp / "app.py").unlink()
        boot2 = json.loads(_run_cli("resume", "--root", str(self.tmp))[1])
        self.assertEqual(boot2["next"]["preread"][0]["integrity"], "DELETED")
        self.assertTrue(any("BROKEN_PREREAD" in a for a in boot2["alerts"]))

        # Oversized handoff rejected
        (self.tmp / "app.py").write_text("x = 1\n", encoding="utf-8")
        big = _base_delta(self.tmp)
        big["upsert"]["constraints"] = [
            {"id": f"C{i}", "rule": "R" * 400, "source": "user", "enforcement": "irreducible"}
            for i in range(30)
        ]
        big["next"]["preread"] = [{"path": "app.py", "lines": [1, 1], "reason": "x"}]
        self._write_delta(big)
        code, out = _run_cli("commit", "--root", str(self.tmp))
        self.assertEqual(code, 1)
        self.assertIn("hard limit", out)

    def test_12_antigravity_background_task_result_pairing(self) -> None:
        tr = self.tmp / "bg.jsonl"
        records = [
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-07T13:00:00Z",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"dotnet test Sanguo.sln"'}}],
            },
            {
                "step_index": 2,
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-07T13:00:02Z",
                "content": "Tool is running as a background task with task id: conv-1/task-99\nLog output: running...",
            },
            {
                "step_index": 3,
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-12-07T13:00:25Z",
                "content": 'Task id "conv-1/task-99" finished with result:\nCommand exited with code 0.\n\nCommand output:\n13,697 passed, 0 failed',
            },
        ]
        tr.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
        res = harvester.harvest_transcript(tr, root=self.tmp)
        self.assertEqual(len(res["observed_checks"]), 1)
        self.assertEqual(res["observed_checks"][0]["exit_code"], 0)
        self.assertIn("13,697 passed", res["observed_checks"][0]["summary"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
