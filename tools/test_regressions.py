#!/usr/bin/env python3
"""Cross-platform repository regression suite for project-handoff v4.0."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "project-handoff" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import manage_handoff as cli
import test_handoff as skill_tests


def _run_cli(*args: str) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli.main(list(args))
    return code, buf.getvalue()


class CrossPlatformRegressionTests(unittest.TestCase):
    def test_monorepo_subdirectory_scope_and_non_ascii_paths(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="handoff_mono_")).resolve()
        try:
            subprocess.run(["git", "init", "-b", "main"], cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=tmp, check=True)
            subprocess.run(["git", "config", "user.name", "CI"], cwd=tmp, check=True)

            sub = tmp / "packages" / "中文模块"
            sub.mkdir(parents=True)
            (sub / "核心.py").write_text("VALUE = 1\n", encoding="utf-8")
            (tmp / "root_only.txt").write_text("outside scope\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=tmp, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=tmp, check=True, capture_output=True)

            # Edit only a file outside sub -> sub must report clean!
            (tmp / "root_only.txt").write_text("changed outside\n", encoding="utf-8")
            code, out = _run_cli("harvest", "--root", str(sub))
            self.assertEqual(code, 0, out)
            pack = json.loads(out)
            self.assertEqual(pack["workspace"]["working_tree_state"], "clean")
            self.assertEqual(pack["workspace"]["scope_path"], "packages/中文模块")

            # Edit file inside sub -> sub reports dirty with relative path 核心.py
            (sub / "核心.py").write_text("VALUE = 2\n", encoding="utf-8")
            delta = {
                "session_scope": "更新中文子目录模块",
                "goal": {"objective": "验证 monorepo 子目录与中文路径", "phase": "回归测试"},
                "upsert": {
                    "work": [{"id": "W1", "area": "sub", "summary": "更新核心常量", "files": ["核心.py"], "status": "implemented_unverified"}]
                },
                "next": {
                    "first_action": "补充单测",
                    "acceptance": "测试通过",
                    "preread": [{"path": "核心.py", "lines": [1, 1], "reason": "常量定义"}],
                },
            }
            dp = sub / ".agent-handoff" / "delta.json"
            dp.parent.mkdir(parents=True, exist_ok=True)
            dp.write_text(json.dumps(delta, ensure_ascii=False, indent=2), encoding="utf-8")
            code, out = _run_cli("commit", "--root", str(sub))
            self.assertEqual(code, 0, out)

            code, out = _run_cli("resume", "--root", str(sub))
            self.assertEqual(code, 0, out)
            boot = json.loads(out)
            self.assertEqual(boot["status"], "READY")
            self.assertIn("VALUE = 2", boot["next"]["preread"][0]["content"])
        finally:
            skill_tests._rmtree_readonly(tmp)

    def test_preview_mode_does_not_write_files(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="handoff_prev_")).resolve()
        try:
            (tmp / "a.py").write_text("x = 1\n", encoding="utf-8")
            delta = {
                "session_scope": "preview check",
                "goal": {"objective": "Check preview", "phase": "Init"},
                "upsert": {},
                "next": {
                    "first_action": "Do step 1",
                    "acceptance": "Step 1 done",
                    "preread": [{"path": "a.py", "lines": [1, 1], "reason": "a"}],
                },
            }
            dp = tmp / ".agent-handoff" / "delta.json"
            dp.parent.mkdir(parents=True, exist_ok=True)
            dp.write_text(json.dumps(delta), encoding="utf-8")
            code, out = _run_cli("commit", "--root", str(tmp), "--preview")
            self.assertEqual(code, 0, out)
            self.assertIn("PREVIEW_OK", out)
            self.assertFalse((tmp / ".agent-handoff" / "handoff.json").exists())
            self.assertTrue(dp.exists())
        finally:
            skill_tests._rmtree_readonly(tmp)


def main() -> int:
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    suite.addTests(loader.loadTestsFromModule(skill_tests))
    suite.addTests(loader.loadTestsFromTestCase(CrossPlatformRegressionTests))
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
