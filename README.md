# Project Handoff Skill 4.0.1

Save a small project checkpoint for the next coding session. One `resume` command compares the current workspace with the saved baseline and returns the goal, constraints, pending work, evidence, prerequisites, and the next action.

Python 3.10+ · standard library · Windows, macOS, Linux · [MIT](LICENSE)

**中文简介**　明确要求保存时才写交接。接手时先检查工作区变化、验证是否过期、先读文件是否有效。仅询问进度或说“同步”不会触发保存。[中文用法](#中文用法)

## Install or upgrade

Choose [main](https://github.com/svd748xyz/project-handoff-skill) for the current source or [Releases](https://github.com/svd748xyz/project-handoff-skill/releases) for a tagged snapshot. See [changes since 4.0.0](CHANGELOG.md).

Run the following from the repository root.

```sh
python -B tools/install.py --diagnose
python -B tools/install.py --agent codex --scope user
python -B tools/install.py --agent codex --scope user --apply
```

Use `python3` or `py -3` where appropriate. The first command inventories installed copies, resolved paths, local differences and UI metadata. The second previews the destination. Only `--apply` installs. Existing destinations are never overwritten. To upgrade, back up local edits outside skill discovery paths, move the old copy aside, then install and rerun the inventory. Check aliases before moving any directory.

| Agent | User scope | Project scope |
|---|---|---|
| Codex | `$CODEX_HOME/skills` if set, otherwise existing `~/.codex/skills`, then `~/.agents/skills` | `.agents/skills` |
| Claude Code | `~/.claude/skills` | `.claude/skills` |
| GitHub Copilot | `~/.copilot/skills` | `.github/skills` |
| Generic Agent Skills | `~/.agents/skills` | `.agents/skills` |

Use `--dest` for the exact final skill directory. Claude supports `--explicit-only`. Codex can discover the skill from natural-language requests. Saving requires a clear request to persist a handoff. A review, a long conversation or a Git sync request does not authorize a checkpoint.

## Quick start

Use the installed `scripts/manage_handoff.py` in place of the source path below. Set `--root` to the directory to hand off, including a subdirectory in a monorepo.

```sh
python -B skills/project-handoff/scripts/manage_handoff.py inspect --root .
python -B skills/project-handoff/scripts/manage_handoff.py resume --root .
```

A new project has no checkpoint yet. Use `inspect` for read-only facts or `harvest --root . --transcript /path/to/current.jsonl` to collect evidence. Copy the returned `base_revision` and `evidence_id` into a delta. A minimal first save with no transcript or recorded checks can use the following delta.

```json
{
  "base_revision": "initial",
  "evidence_id": null,
  "session_scope": "Planned the import checks",
  "goal": {"objective": "Handle malformed input", "phase": "Testing"},
  "next": {
    "first_action": "Add a test for an empty file",
    "acceptance": "The importer reports the empty input without crashing"
  }
}
```

Use `--delta -` to supply JSON on stdin, or pass the path to your own draft. The following commands use a file named `my-delta.json` outside the project.

```sh
python -B skills/project-handoff/scripts/manage_handoff.py commit --root . --delta ../my-delta.json --preview --json
python -B skills/project-handoff/scripts/manage_handoff.py commit --root . --delta ../my-delta.json --json
python -B skills/project-handoff/scripts/manage_handoff.py resume --root .
```

`commit` here publishes a local handoff. It does not create a Git commit. Exit code 0 and `SAVED` confirm publication. Preview checks the same inputs without writing. Use `--strict` to reject warnings. Successful writes always emit a single JSON object, including warnings. `--json` extends JSON output to previews and validation errors.

## Verified work

A check belongs to the checkpoint revision on which it was collected. Choose a collection method before saving.

- `harvest --root . --transcript /path/to/current.jsonl` pairs recognized Antigravity, Claude Code and Codex calls with their results. Codex support includes direct function calls, literal `tools.exec_command` wrappers, paired wait results, and custom patch calls. Coverage counters distinguish unrecognized wrappers and checks with missing exit codes. Dynamic JavaScript is never evaluated. Keep the transcript scoped to the correct project.
- `record-check --root . --watch parser.py -- python -B -m unittest` **runs a real program** using the caller's argv in the selected project. Use only authorized commands. Program output goes to stderr and is not persisted by the recorder. The JSON result includes the command, exit status, revision and evidence ID. The CLI returns the program's exit code. A nonzero result also counts as evidence. Repeat `--watch` for each dependency to capture its content at check completion, so later edits before saving invalidate that result.

Use the exact returned command and current IDs. For example, include the following inside the delta when that test passed and covers `parser.py`.

```json
{
  "upsert": {
    "work": [{
      "id": "W1", "summary": "Added an empty-file check", "files": ["parser.py"],
      "status": "verified", "verification_ids": ["V1"]
    }],
    "verifications": [{
      "id": "V1", "claim": "Empty-file case passes", "cmd": "python -B -m unittest",
      "exit_code": 0, "evidence": "12 tests passed, including empty input",
      "watched_paths": ["parser.py"]
    }]
  }
}
```

An observed failure or a command missing from a supplied transcript blocks a new verified claim. Without command evidence, self-reported success is saved as `implemented_unverified` with a warning or rejected in strict mode. Unrelated or stale results cannot certify work. Commit and resume check file coverage, which cannot prove the semantic scope of a test. Use accurate watched paths and keep meaningful evidence. For genuine manual review, use `grounding: "external_manual"` with `inspected_artifacts` and no command.

## State and recovery

The skill stores local JSON under `.agent-handoff/`.

| File | Purpose |
|---|---|
| `handoff.json` | Schema 6, up to 9,500 UTF-8 bytes. ID-keyed task state and next steps. |
| `project-doc.json` | Schema 1, up to 7,500 bytes. Module roles, commands, invariants, repository decisions and rule candidates. |
| `worktree.snapshot.json` | Baseline for Git and dirty-file comparisons. |
| `checkpoint.json` | Manifest published after the three files above. Keep the group together. |
| `evidence.cache.json` | Revision-scoped observations. Only transcript collection and explicit command recording refresh it. |
| `.writer.lock`, `.checkpoint.pending` | OS-managed writer lock and a temporary recovery record. An idle lock file is normal. |

- **Two windows.** Use independent drafts and pass both IDs. A conflict means another window saved or refreshed evidence. Inspect again and merge the intended changes. For compatibility, omitted IDs check for conflicts only during the command itself. The default `delta.json` is removed only if it is still the consumed draft. Explicit paths are retained.
- **Interrupted write.** If a save is still running, let it finish. Run `recover --root .` to preview rollback or finalization. Once authorized, use `recover --root . --apply`. Recovery refuses unexpected external edits. Missing or inconsistent files without a recovery record require a consistent backup. An alert with `next: null` blocks automatic continuation.
- **Capacity.** Preview reports remaining bytes. Limits are enforced before writing. Use explicit `project_doc.drop_commands`, `drop_modules`, `drop_invariants`, or `drop_decisions` to remove entries by ID, command or module path as appropriate. See [SKILL.md](skills/project-handoff/SKILL.md) for delta fields.
- **Migration.** Existing v4 schema 6 records can be read without rewriting them. The next successful save writes compact JSON and the new manifest. If only a v3 `项目开发交接.md` exists, harvest and resume expose it for review. Transfer the needed facts into a delta before saving. Avoid writing the same project with older skill versions after upgrading.

## Reading the packet

`resume` returns `READY`, `DRIFT_OR_ALERT`, `LEGACY_MARKDOWN_FOUND` or `NO_HANDOFF`. Check the status and alerts even on exit 0. Review branch, HEAD, scope, dirty paths, stale checks, prerequisites and modified prereads before acting. Use `--no-probes` and `--no-inline-preread` to omit those operations.

Git status covers tracked and non-ignored untracked files under the selected root, excluding handoff state. Large dirty files are hashed in full using bounded reads. Metadata caches can miss changes that preserve file identity, length and timestamps. Explicit watched paths are rechecked. Non-Git projects rely on explicit watches and preread integrity. A Git diff preview compares against the index, not a stored copy of the old dirty content.

Use `validate --root . [--strict]` to check saved state and `audit-docs --root .` for broken paths, obsolete decisions or missing enforcers. Add `--prune-dead` only when intentionally updating the index.

## Privacy and limitations

Collection, storage and checks run locally. A program explicitly invoked via `record-check` has its own permissions and behavior. Use trusted projects and inputs. Never pass secrets as arguments. Pattern-based redaction cannot identify every private value. Review snippets before sharing. State may include commands, paths and project details. The skill never edits ignore rules. To keep files local, consider adding `.agent-handoff/` to your own Git exclude file.

## Testing

Run `python -B tools/check_release.py`, `python -B tools/test_installer.py`, `python -B tools/test_regressions.py`, `python -B tools/smoke_install.py`, and `python -B -m unittest discover -s skills/project-handoff/scripts -p "test_*.py" -v`. Tests use temporary projects. [CI](.github/workflows/ci.yml) covers Python 3.10, 3.12 and the current 3.x on Ubuntu, Windows and macOS. The [4.0.0 benchmarks](CHANGELOG.md#400--2026-12-07) describe historical samples only.

## 中文用法

- **保存**　说“写交接，保存本轮项目进度”。脚本采集事实，按 ID 合并变化。已有项目会在下一次明确保存时升级为紧凑格式。
- **接手**　说“读取交接，核对变化后继续”。只想查看时可说“查看项目交接，只汇报，不修改”。遇到缺失快照、记录损坏或失效验证时，先处理对应问题。
- **多窗口**　各自使用独立草稿，带上采集时返回的两个标识。收到冲突提示后重新读取并合并。请勿删除其他窗口的草稿或正在使用的锁文件。
- **验证**　动态工具包装无法还原时，保留未验证状态。确需复验时，使用 `record-check` 直接运行已获授权的命令。可用 `tools/install.py --diagnose` 检查本机重复安装与文件差异。
