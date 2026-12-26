#!/usr/bin/env python3
"""Safely install project-handoff for a supported Agent Skills directory."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import uuid
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "skills" / "project-handoff"
AGENTS = ("codex", "claude", "copilot", "agents")
INVOCATIONS = {
    "codex": "$project-handoff",
    "claude": "/project-handoff",
    "copilot": "Ask the coding agent to use project-handoff explicitly.",
    "agents": "Invoke project-handoff using the target agent's skill syntax.",
}


def default_destination(
    agent: str,
    scope: str,
    *,
    project_root: Path,
    home: Path,
) -> Path:
    if scope == "project":
        containers = {
            "codex": project_root / ".agents" / "skills",
            "claude": project_root / ".claude" / "skills",
            "copilot": project_root / ".github" / "skills",
            "agents": project_root / ".agents" / "skills",
        }
    else:
        codex_home = os.environ.get("CODEX_HOME")
        existing_codex_skills = home / ".codex" / "skills"
        if codex_home:
            codex_container = Path(codex_home).expanduser() / "skills"
        elif existing_codex_skills.is_dir():
            codex_container = existing_codex_skills
        else:
            codex_container = home / ".agents" / "skills"
        containers = {
            "codex": codex_container,
            "claude": home / ".claude" / "skills",
            "copilot": home / ".copilot" / "skills",
            "agents": home / ".agents" / "skills",
        }
    return containers[agent] / "project-handoff"


def diagnose_installs(home: Path, project_root: Path, extra: Path | None = None) -> dict:
    """Inventory copies and aliases without importing code from installation paths."""
    candidates = [
        home / ".codex" / "skills" / SOURCE.name,
        *(default_destination(agent, scope, project_root=project_root, home=home)
          for agent in AGENTS for scope in ("user", "project")),
    ]
    if extra is not None:
        candidates.append(extra.expanduser())
    expected = [Path("SKILL.md"), *(p.relative_to(SOURCE) for p in sorted((SOURCE / "scripts").glob("*.py")))]
    metadata = Path("agents/openai.yaml")
    copies: list[dict] = []
    locations: set[Path] = set()
    for path in dict.fromkeys(candidates):
        if not path.is_dir():
            continue
        target = path.resolve()
        changed, missing = [], []
        for rel in expected + [metadata]:
            local = path / rel
            if not local.is_file():
                if rel != metadata:
                    missing.append(rel.as_posix())
            elif local.read_bytes().replace(b"\r\n", b"\n") != (SOURCE / rel).read_bytes().replace(b"\r\n", b"\n"):
                changed.append(rel.as_posix())
        copies.append({
            "path": str(path), "target": str(target), "alias": target != path.absolute(),
            "changed": changed, "missing": missing, "openai_yaml": (path / metadata).is_file(),
        })
        locations.add(target)
    return {"distinct_installations": len(locations), "copies": copies}


def add_claude_explicit_only(skill_file: Path) -> None:
    text = skill_file.read_text(encoding="utf-8")
    if "disable-model-invocation:" in text:
        return
    lines = text.splitlines()
    try:
        closing = lines.index("---", 1)
    except ValueError as exc:
        raise ValueError("SKILL.md frontmatter is malformed") from exc
    lines.insert(closing, "disable-model-invocation: true")
    skill_file.write_text("\n".join(lines) + "\n", encoding="utf-8")


def install_skill(
    *,
    agent: str,
    destination: Path,
    claude_explicit_only: bool,
) -> Path:
    if agent not in AGENTS:
        raise ValueError(f"unsupported agent: {agent}")
    if claude_explicit_only and agent != "claude":
        raise ValueError("--explicit-only is supported only for Claude Code")
    if not (SOURCE / "SKILL.md").is_file():
        raise FileNotFoundError(f"source skill is incomplete: {SOURCE}")

    destination = destination.expanduser().resolve()
    if destination.exists():
        raise FileExistsError(
            f"destination already exists; no files were changed: {destination}"
        )

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.parent / f".project-handoff-install-{uuid.uuid4().hex}"
    try:
        shutil.copytree(
            SOURCE,
            temporary,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
        if agent != "codex":
            openai_metadata = temporary / "agents"
            if openai_metadata.exists():
                shutil.rmtree(openai_metadata)
        if claude_explicit_only:
            add_claude_explicit_only(temporary / "SKILL.md")
        temporary.replace(destination)
    except Exception:
        if temporary.exists():
            shutil.rmtree(temporary)
        raise
    return destination


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Install project-handoff without overwriting an existing skill."
    )
    parser.add_argument("--agent", choices=AGENTS)
    parser.add_argument("--diagnose", action="store_true",
                        help="Read-only JSON inventory of user and project installations.")
    parser.add_argument("--scope", choices=("user", "project"), default="user")
    parser.add_argument(
        "--project-root",
        type=Path,
        default=Path.cwd(),
        help="Project root used for project-scoped installation; defaults to cwd.",
    )
    parser.add_argument(
        "--dest",
        type=Path,
        help="Exact destination skill directory; overrides --scope and --project-root.",
    )
    parser.add_argument(
        "--explicit-only",
        action="store_true",
        help="Add Claude Code's user-only invocation field to the installed copy.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Perform the installation. Without this flag, print a dry-run plan.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.diagnose:
        if args.apply:
            print("ERROR: --diagnose cannot be combined with --apply", file=sys.stderr)
            return 2
        report = diagnose_installs(Path.home(), args.project_root.resolve(), args.dest)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if not args.agent:
        print("ERROR: --agent is required for installation", file=sys.stderr)
        return 2
    if args.explicit_only and args.agent != "claude":
        print("ERROR: --explicit-only is supported only for Claude Code", file=sys.stderr)
        return 2

    destination = args.dest or default_destination(
        args.agent,
        args.scope,
        project_root=args.project_root.resolve(),
        home=Path.home(),
    )
    destination = destination.expanduser().resolve()

    if not args.apply:
        print("DRY RUN: no files changed")
        print(f"agent: {args.agent}")
        print(f"source: {SOURCE}")
        print(f"destination: {destination}")
        print(f"claude-explicit-only: {str(args.explicit_only).lower()}")
        if destination.exists():
            print("Destination exists. Use --diagnose to compare local copies before upgrading.")
        else:
            print("Run again with --apply to install.")
        return 0

    try:
        installed = install_skill(
            agent=args.agent,
            destination=destination,
            claude_explicit_only=args.explicit_only,
        )
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"INSTALLED: {installed}")
    print(f"INVOKE: {INVOCATIONS[args.agent]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
