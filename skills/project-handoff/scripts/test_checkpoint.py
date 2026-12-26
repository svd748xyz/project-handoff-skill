#!/usr/bin/env python3
"""Behavioral checks for evidence, publication, recovery, and legacy state."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import checkpoint_store as store
import manage_handoff as cli
import transcript_harvester as harvester
import worktree_tracker as wt
from test_handoff import _init_git_repo, _rmtree_readonly, _run_cli


def delta(**upsert) -> dict:
    return {
        "session_scope": "Test synchronization",
        "goal": {"objective": "Verify the CLI", "phase": "initial"},
        "next": {"first_action": "Add a new test", "acceptance": "All tests pass"},
        "upsert": upsert,
    }


def proof(cmd: str = "pytest -q", path: str = "app.py") -> dict:
    return {"id": "V1", "cmd": cmd, "claim": "Smoke tests pass", "exit_code": 0,
            "evidence": "4 tests passed", "watched_paths": [path]}


def work(**fields) -> dict:
    return {"id": "W1", "summary": "Tested entrypoint", "status": "verified",
            "files": ["app.py"], **fields}


def wrapper(cmd: str) -> str:
    return "text(await tools.exec_command(" + json.dumps({"cmd": cmd}) + "))"


def event(ident: str, source: str, output, *, name: str = "exec") -> list[dict]:
    return [
        {"type": "response_item", "payload": {
            "type": "custom_tool_call", "call_id": ident, "name": name, "input": source,
        }},
        {"type": "response_item", "payload": {
            "type": "custom_tool_call_output", "call_id": ident, "output": output,
        }},
    ]


class CheckpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="checkpoint_")).resolve()
        self.addCleanup(_rmtree_readonly, self.root)
        self.sd = self.root / wt.STATE_DIR
        self.app = self.root / "app.py"
        self.app.write_bytes(b"value = 1\n")

    def state(self) -> dict[str, bytes]:
        return {p.name: p.read_bytes() for p in self.sd.glob("*") if p.is_file()}

    def command(self, action, *opts, rc=0):
        code, text = _run_cli(action, "--root", str(self.root), *opts)
        self.assertEqual(code, rc, text)
        return json.loads(text)

    def commit(self, d, *opts, rc=0):
        with patch.object(sys, "stdin", io.StringIO(json.dumps(d))):
            return self.command("commit", "--delta", "-", "--json", *opts, rc=rc)

    def harvest(self, records):
        path = self.root / "events.jsonl"
        path.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
        return self.command("harvest", "--transcript", str(path))

    def test_inspect_preserves_failure_and_cache(self):
        self.harvest(event("one", wrapper("pytest -q"), '{"exit_code":1,"output":"PASS"}'))
        before = self.state()
        d = delta(verifications=[proof()])
        for op in ("inspect", "harvest"):
            self.command(op)
            r = self.commit(d, "--strict", "--preview", rc=1)
            self.assertIn("exited with code 1", str(r["errors"]))
            self.assertEqual(self.state(), before)

    def test_latest_result_beats_earlier_exact_match(self):
        self.harvest(event("a", wrapper("pytest -q"), '{"exit_code":0}') +
                     event("b", wrapper("python -m pytest -q"), '{"exit_code":1}'))
        r = self.commit(delta(verifications=[proof()]), rc=1)
        self.assertIn("exited with code 1", str(r["errors"]))
        self.assertIsNone(harvester.match_command_in_checks(
            "pytest -k Test", [{"normalized_cmd": "pytest -k test"}]))

    def test_unobserved_checks_downgrade_and_strict_refuses(self):
        d = delta(work=[work()], verifications=[proof()])
        self.commit(d, "--strict", rc=1)
        self.assertFalse(self.sd.exists())
        saved = self.commit(d)
        self.assertIn("UNOBSERVED_CHECK", str(saved["warnings"]))
        packet = self.command("resume")
        for section in ("work", "verifications"):
            self.assertEqual(packet[section][0]["status"], "implemented_unverified")
        self.assertEqual(packet["project_doc_summary"]["commands"], [])

    def test_work_coverage_and_staleness(self):
        (self.root / "docs.py").write_text("content", encoding="utf-8")
        self.harvest(event("t", wrapper("pytest -q"), '{"exit_code":0}'))
        d = delta(work=[work()], verifications=[proof(path="docs.py")])
        self.commit(d, "--strict", rc=1)
        d["upsert"]["verifications"].append({**proof(), "id": "V2"})
        self.commit(d, "--strict")
        self.assertEqual(self.command("resume")["work"][0]["verification_ids"], ["V2"])
        self.app.write_bytes(b"value = 2\n")
        self.assertEqual(self.command("resume")["work"][0]["status"], "implemented_unverified")
        self.commit({"session_scope": "Edited after validation"})
        again = self.command("resume")
        self.assertEqual(again["work"][0]["status"], "implemented_unverified")
        self.assertEqual(again["verifications"][1]["freshness"], "stale")

    def test_recorded_success_failure_and_previous_revision(self):
        cmd = ["--", sys.executable, "-B", "app.py"]
        r = self.command("record-check", *cmd)
        self.assertEqual(r["exit_code"], 0)
        d = delta(work=[work()], verifications=[proof(r["cmd"])])
        self.commit(d, "--strict")
        v = self.command("resume")["verifications"][0]
        self.assertEqual(v["grounding"], "recorded")
        self.commit(d, "--strict", rc=1)  # a new checkpoint cannot replay this proof
        self.app.write_bytes(b"raise SystemExit(7)\n")
        self.assertEqual(self.command("record-check", *cmd, rc=7)["exit_code"], 7)
        self.assertIn("exited with code 7", str(self.commit(d, rc=1)["errors"]))
        self.command("record-check", rc=1)

    def test_recorded_watch_detects_rapid_edits_before_commit(self):
        r = self.command("record-check", "--watch", "app.py", "--", sys.executable, "-B", "app.py")
        self.assertEqual(r["watched_paths"], ["app.py"])
        stamp = self.app.stat()
        self.app.write_bytes(b"value = 2\n")
        os.utime(self.app, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        d = delta(work=[work()], verifications=[proof(r["cmd"])])
        strict = self.commit(d, "--strict", rc=1)
        self.assertIn("stale", str(strict["warnings"]))
        self.commit(d)
        current = self.command("resume")
        self.assertEqual(current["work"][0]["status"], "implemented_unverified")
        self.assertEqual(current["verifications"][0]["freshness"], "stale")
        self.command("record-check", "--watch", "app.py", "--", sys.executable, "-B", "app.py")
        self.commit(d, "--strict")
        self.assertEqual(self.command("resume")["work"][0]["status"], "verified")

    def test_codex_list_results_sessions_and_custom_edits(self):
        records = event("x", "text(await tools.exec_command({cmd:'pytest -q'}))",
                        '{"session_id":56,"output":"PASS"}')
        records += event("y", 'text(await tools.write_stdin({session_id:56,chars:""}))', [
            {"type": "input_text", "text": "Script completed\nWall time: 1 seconds\nOutput:\n"},
            {"type": "input_text", "text": '{"exit_code":0,"output":"4 passed"}'},
        ])
        records += event("z", "*** Update File: app.py\n@@\n-1\n+2", "Done", name="apply_patch")
        tr = self.harvest(records)["transcript"]
        self.assertEqual(tr["total_checks_observed"], 1)
        check = tr["observed_checks"][0]
        self.assertEqual((check["exit_code"], check["files_edited_after"]), (0, ["app.py"]))

    def test_codex_opaque_and_unfinished_results(self):
        bad = 'text(await tools.exec_command({cmd:load("code")}))'
        records = event("a", bad, '{"exit_code":0}')
        records += event("b", wrapper("pytest -q"), '{"exit_code":true,"output":"exit code: 0"}')
        records += event("c", wrapper("pytest -q"), '{"session_id":5,"output":"PASS"}')
        records += event("d", wrapper("pytest -q"), '{"exit_code":0}')[:1]
        records += event("e", 'text(await tools.exec_command({cmd:"pytest -q",workdir:"sub"}))',
                         '{"exit_code":0}')
        report = self.harvest(records)["transcript"]
        self.assertEqual(report["unparsed_wrappers"], 1)
        self.assertEqual(report["checks_without_exit_code"], 4)
        self.assertIn("coverage_note", report)
        self.commit(delta(verifications=[proof()]), rc=1)

    def test_codex_cell_completion(self):
        records = event("a", wrapper("pytest -q"), "Script running with cell ID g8:42\nOutput:\n")
        records += [
            {"type": "response_item", "payload": {"type": "function_call", "name": "wait",
             "arguments": '{"cell_id":"g8:42"}', "call_id": "b"}},
            {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "b",
             "output": '{"exit_code":2,"output":"PASS"}'}},
        ]
        checks = self.harvest(records)["transcript"]["observed_checks"]
        self.assertEqual([c["exit_code"] for c in checks], [2])

    def test_no_silent_truncation_and_budget(self):
        d = delta()
        d["project_doc"] = {"commands": [{"cmd": f"check {n}"} for n in range(12)]}
        self.commit(d)
        before = self.state()
        more = {"project_doc": {"commands": [{"cmd": "latest"}]}}
        info = self.commit(more, rc=1)
        self.assertIn("drop_commands", str(info["errors"]))
        self.assertEqual(self.state(), before)
        more["project_doc"]["drop_commands"] = ["check 0"]
        saved = self.commit(more, "--strict")
        self.assertEqual(saved["project_doc_remaining"], 7500 - len(self.state()[wt.PROJECT_DOC_FILE]))
        self.assertIn("latest", [c["cmd"] for c in store.load(self.sd).doc["commands"]])

    def test_compact_roundtrip_warning_json_and_preview(self):
        d = delta(constraints=[{"id": "C1", "rule": "中文" * 1000}])
        preview = self.commit(d, "--preview")
        self.assertEqual(preview["status"], "PREVIEW_OK")
        self.assertFalse(self.sd.exists())
        saved = self.commit(d)
        self.assertTrue(saved["warnings"])
        data = self.state()[wt.HANDOFF_FILE]
        self.assertEqual(saved["handoff_bytes"], len(data))
        self.assertEqual(data.count(b"\n"), 1)
        self.assertEqual(json.loads(data)["constraints"][0]["rule"], "中文" * 1000)

    def test_identity_and_evidence_conflicts(self):
        a = self.command("inspect")
        self.assertFalse(self.sd.exists())
        b = self.harvest(event("x", wrapper("pytest -q"), '{"exit_code":0}'))
        self.harvest(event("y", wrapper("pytest -q"), '{"exit_code":1}'))
        self.assertIn("EVIDENCE_CONFLICT", str(self.commit({**delta(), "evidence_id": b["evidence_id"]}, rc=1)))
        self.commit(delta())
        before = self.state()
        result = self.commit({**delta(), "base_revision": a["base_revision"]}, rc=1)
        self.assertIn("REVISION_CONFLICT", str(result))
        self.assertEqual(before, self.state())

    def test_writer_exclusion_across_processes(self):
        self.commit(delta())
        before = self.state()
        with store.writer(self.sd):
            run = subprocess.run([sys.executable, "-B", str(Path(cli.__file__)), "commit",
                                  "--root", str(self.root), "--json", "--delta", "-"],
                                 input=json.dumps(delta()), text=True, capture_output=True, timeout=20)
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertIn("WRITE_CONFLICT", run.stdout)
        self.assertEqual(before, self.state())

    def test_concurrent_default_draft_survives(self):
        self.sd.mkdir()
        path = self.sd / wt.DELTA_FILE
        path.write_text(json.dumps(delta()), encoding="utf-8")
        orig = cli._atomic_write_bytes
        newer = b'{"session_scope":"second writer"}'

        def interleave(p, payload, **opts):
            orig(p, payload, **opts)
            if p.name == wt.HANDOFF_FILE:
                path.write_bytes(newer)

        with patch.object(cli, "_atomic_write_bytes", interleave):
            result = self.command("commit")
        self.assertIn("DRAFT_CHANGED", str(result["warnings"]))
        self.assertEqual(path.read_bytes(), newer)

    def test_rollback_and_crash_recovery(self):
        self.commit(delta())
        before = self.state()
        orig = cli._atomic_write_bytes
        second = {"goal": {"phase": "second"}, "project_doc": {"commands": [{"cmd": "new"}]}}

        def interrupted(p, payload, **opts):
            if p.name == wt.PROJECT_DOC_FILE:
                raise exc
            orig(p, payload, **opts)

        exc = OSError("injected write failure")
        with patch.object(cli, "_atomic_write_bytes", interrupted):
            self.commit(second, rc=1)
        self.assertEqual(self.state(), before)

        exc = KeyboardInterrupt()
        with patch.object(cli, "_atomic_write_bytes", interrupted), self.assertRaises(KeyboardInterrupt):
            self.commit(second)
        interrupted_state = self.state()
        self.assertIn("RECOVERY_REQUIRED", str(self.command("resume")["alerts"]))
        self.assertEqual(self.command("recover")["status"], "ROLLBACK")
        self.assertEqual(self.state(), interrupted_state)
        self.assertEqual(self.command("recover", "--apply")["status"], "ROLLBACK")
        self.assertEqual(self.state(), before)

    def test_recovery_preserves_external_edits(self):
        self.commit(delta())
        with patch.object(cli, "_atomic_write_bytes", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.commit({"session_scope": "crash"})
        (self.sd / wt.PROJECT_DOC_FILE).write_bytes(b'{"unrelated":1}')
        before = self.state()
        failed = self.command("recover", "--apply", rc=1)
        self.assertIn("RECOVERY_CONFLICT", str(failed))
        self.assertEqual(self.state(), before)

    def test_missing_or_corrupt_state_is_never_a_blank_slate(self):
        self.commit(delta())
        for name in store.GROUP:
            p = self.sd / name
            original = p.read_bytes()
            for mutation in (None, b"{", b"{}", b"[]"):
                if mutation is None:
                    p.unlink()
                else:
                    p.write_bytes(mutation)
                before = self.state()
                packet = self.command("resume")
                self.assertEqual(packet["status"], "DRIFT_OR_ALERT")
                self.assertIsNone(packet["next"])
                self.commit(delta(), rc=1)
                self.assertEqual(self.state(), before)
                p.write_bytes(original)

    def test_legacy_schema_6_read_only_until_first_explicit_save(self):
        self.commit(delta())
        (self.sd / store.MANIFEST).unlink()
        p = self.sd / wt.HANDOFF_FILE
        legacy = json.loads(p.read_bytes())
        del legacy["meta"]["checkpoint_version"]
        p.write_text(json.dumps(legacy, indent=2), encoding="utf-8")
        before = self.state()
        self.assertEqual(self.command("resume")["status"], "READY")
        self.commit(delta(), "--preview")
        self.assertEqual(self.state(), before)
        self.commit({"goal": {"phase": "next"}})
        self.assertIn(store.MANIFEST, self.state())
        self.assertEqual(self.command("resume")["goal"]["phase"], "next")

    def test_preread_redaction_before_truncation_and_integrity(self):
        secret = "DUMMY_EXAMPLE_ONLY_" + "x" * 500
        self.app.write_text(" " * 1450 + "api_key=" + secret, encoding="utf-8")
        d = delta()
        d["next"]["preread"] = [{"path": "app.py", "lines": [1, 1], "reason": "entry"}]
        self.commit(d)
        packet = self.command("resume")
        self.assertNotIn("DUMMY_EXAMPLE", str(packet))
        self.assertIn("[redacted]", str(packet))
        self.app.write_text(" " * 1450 + "api_key=" + secret + "y", encoding="utf-8")
        packet = self.command("resume", "--no-inline-preread")
        self.assertNotIn("content", packet["next"]["preread"][0])
        self.assertIn("MODIFIED_PREREAD", str(packet["alerts"]))

    def test_nested_untracked_and_middle_of_large_file(self):
        _init_git_repo(self.root)
        nested = self.root / "new" / "sub" / "app.py"
        nested.parent.mkdir(parents=True)
        nested.write_bytes(b"first\n")
        big = self.root / "map.bin"
        big.write_bytes(b"A" * (3 * 1024 * 1024))
        result = self.commit(delta())
        self.assertIn("GIT_VISIBLE_STATE", str(result["notices"]))
        self.assertFalse((self.root / ".gitignore").exists())
        nested.write_bytes(b"second\n")
        stamp = big.stat()
        with big.open("r+b") as fh:
            fh.seek(1024 * 1024)
            fh.write(b"change")
        os.utime(big, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        packet = self.command("resume")
        self.assertEqual(packet["status"], "DRIFT_OR_ALERT")
        self.assertCountEqual(packet["workspace_drift"]["dirty_modified_since_handoff"],
                              ["map.bin", "new/sub/app.py"])

    def test_invalid_inputs_preserve_state(self):
        self.commit(delta())
        before = self.state()
        for d in ({"project_doc": {"drop_commands": [{}]}}, {"project_doc": {"modules": [1]}},
                  delta(verifications=[{**proof(), "grounding": []}]),
                  delta(work=[work(verification_ids="V1")]),
                  delta(verifications=[{**proof(), "watched_paths": ["../outside"]}])):
            self.commit(d, rc=1)
            self.assertEqual(self.state(), before)


if __name__ == "__main__":
    unittest.main()
