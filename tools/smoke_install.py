#!/usr/bin/env python3
"""Copy the skill to an isolated directory and verify it remains self-contained."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "skills" / "project-handoff"


def _run(command: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=cwd,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="project-handoff-install-") as temporary:
        tmp_path = Path(temporary).resolve()
        installed = tmp_path / "skills" / "project-handoff"
        shutil.copytree(
            SOURCE,
            installed,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )

        skill_text = (installed / "SKILL.md").read_text(encoding="utf-8")
        linked_paths = {
            match.group(1)
            for match in re.finditer(r"\[[^\]]+\]\(([^):]+\.md)\)", skill_text)
        }
        missing_links = sorted(
            relative_path
            for relative_path in linked_paths
            if not (installed / relative_path).is_file()
        )
        if missing_links:
            for relative_path in missing_links:
                print(f"ERROR: missing linked skill resource: {relative_path}")
            return 1

        helper = installed / "scripts" / "manage_handoff.py"
        result = _run([sys.executable, "-B", str(helper), "--help"], str(tmp_path))
        if result.returncode != 0:
            print(result.stderr, end="", file=sys.stderr)
            return result.returncode

        # Create a small isolated project workspace and run harvest -> commit -> validate -> resume -> audit-docs
        project = tmp_path / "sample-project"
        project.mkdir()
        (project / "main.py").write_text("print('ok')\n", encoding="utf-8")

        result = _run([sys.executable, "-B", str(helper), "harvest", "--root", str(project)], str(tmp_path))
        if result.returncode != 0:
            print(result.stdout, end="")
            print(result.stderr, end="", file=sys.stderr)
            return 1
        pack = json.loads(result.stdout)
        if pack.get("has_previous_handoff") is not False:
            print("ERROR: expected has_previous_handoff=false on fresh workspace")
            return 1

        check = _run(
            [sys.executable, "-B", str(helper), "record-check", "--root", str(project),
             "--", sys.executable, "-B", "main.py"], str(tmp_path),
        )
        if check.returncode or "ok" not in check.stderr:
            print("ERROR: local command recording failed", check.stdout, check.stderr)
            return 1
        proof = json.loads(check.stdout)
        delta = {
            "base_revision": proof["base_revision"],
            "evidence_id": proof["evidence_id"],
            "session_scope": "isolated install smoke test",
            "goal": {"objective": "Verify isolated skill install", "phase": "Smoke test"},
            "upsert": {
                "work": [{"id": "W1", "area": "core", "summary": "Created main.py", "files": ["main.py"], "status": "verified"}],
                "verifications": [
                    {
                        "id": "V1",
                        "claim": "main.py runs cleanly",
                        "cmd": proof["cmd"],
                        "exit_code": 0,
                        "evidence": "printed ok",
                        "watched_paths": ["main.py"],
                    }
                ],
            },
            "next": {
                "first_action": "Add tests for main.py",
                "acceptance": "Unit test passes",
                "preconditions": [{"kind": "file_exists", "target": "main.py", "desc": "entrypoint exists"}],
                "preread": [{"path": "main.py", "lines": [1, 1], "reason": "Entrypoint"}],
            },
        }
        delta_file = project / ".agent-handoff" / "delta.json"
        delta_file.parent.mkdir(parents=True, exist_ok=True)
        delta_file.write_text(json.dumps(delta, ensure_ascii=False, indent=2), encoding="utf-8")

        for cmd in (
            [sys.executable, "-B", str(helper), "commit", "--root", str(project)],
            [sys.executable, "-B", str(helper), "validate", "--root", str(project), "--strict"],
            [sys.executable, "-B", str(helper), "resume", "--root", str(project)],
            [sys.executable, "-B", str(helper), "audit-docs", "--root", str(project)],
        ):
            res = _run(cmd, str(tmp_path))
            if res.returncode != 0:
                print(res.stdout, end="")
                print(res.stderr, end="", file=sys.stderr)
                return res.returncode

        result = _run(
            [sys.executable, "-B", "-m", "unittest", "discover", "-s", str(installed / "scripts"), "-p", "test_*.py"],
            str(tmp_path),
        )
        if result.returncode != 0:
            print(result.stdout, end="")
            print(result.stderr, end="", file=sys.stderr)
            return result.returncode

    print("PASS: isolated skill installation")
    return 0


if __name__ == "__main__":
    sys.exit(main())
