# Project Handoff Skill 4.0.0

`project-handoff` is a **machine-native, code-enforced** session handoff and autonomous AI project-documentation skill. Instead of writing human-oriented Markdown prose and validating it with fragile regexes, v4.0 persists compact, strictly typed JSON state inside `.agent-handoff/` so a fresh coding-agent session can resume in one command with zero drift blind spots, zero hallucinated verifications, and half the cold-start latency.

## Why 4.0 (Code Rules Over Prompt Prose)

Previous versions relied on ~21 KB of prompt rules and regex parsing over a human-readable `项目开发交接.md`. In real multi-compaction, dirty-worktree repositories, prose handoffs still suffered from six structural failures:

1. **Dirty-worktree drift blindness**: when `HEAD` does not move between sessions (dirty tree across multiple turns), Git commit diff alone cannot distinguish this session's edits from historical dirty files or post-handoff external modifications.
2. **Unverified `[已验证]` claims & post-edit staleness**: checking whether a bullet contains backticks or a date cannot catch a failed command claimed as passing, or a passing test invalidated by later file edits.
3. **Broken paths and out-of-bounds line ranges**: deleted or shifted `先读` references silently broke fresh sessions.
4. **Full-file rewrite drift**: rewriting a 4,000-character Markdown document on every checkpoint risked silently dropping early constraints or mis-tagging inherited items.
5. **Zombie carry-over bloat**: recurring pitfalls and rules accumulated in handoffs instead of graduating into linters/tests.
6. **Multi-turn cold-start overhead**: fresh sessions spent 10+ tool calls re-reading handoff docs, `git status`, `git diff`, and `先读` slices before taking the first action.

v4.0 moves all of those invariants out of prompts and into deterministic Python standard-library code.

## What changed in 4.0.0

- **Machine-native two-layer JSON state (`.agent-handoff/`)**:
  - `.agent-handoff/handoff.json` (**schema 6**, hard cap `9.5 KB`): strictly typed hot session state with stable IDs (`C*`, `D*`, `W*`, `V*`, `P*`, `O*`), automatic `carry_count` tracking, and ID-keyed incremental delta merges (`delta.json`) — no more full-file rewrites.
  - `.agent-handoff/project-doc.json` (**schema 1**, hard cap `7.5 KB`): autonomously maintained AI-native project index tracking verified commands, module entrypoints, code-enforced invariants, active repo-scoped decisions, and a `graduation_queue` pushing mechanical rules/pitfalls into linters or tests.
  - `.agent-handoff/worktree.snapshot.json` & `evidence.cache.json`: script-private read-only SHA-256 / fast64 fingerprints and harvested transcript evidence (never read by the LLM, never touches `git stash` or `.gitignore`).
- **Deterministic multi-harness `harvest` (`transcript_harvester.py`)**: mines Antigravity (including background-task `SYSTEM_MESSAGE` exit-code pairing), Claude Code, and Codex JSONL transcripts for user directives, real commands + exit codes, failure-to-fix pitfall traces, and post-check file edits. Gracefully degrades when no transcript is provided.
- **Hard anti-hallucination & staleness gates (`handoff_schema.py`)**:
  - Blocks `status: "verified"` claims contradicted by or unobserved in a harvested transcript, weak evidence strings, non-zero exit codes, secrets, placeholders, ephemeral live-process phrasing (`PID` / `后台运行中`), and broken/out-of-bounds `preread` slices (`> 5` files hard-blocked).
  - Automatically binds `watched_hashes` and flips verification `freshness` to `"stale"` whenever watched files change after `checked_at` or after the transcript check.
  - Warns when a constraint duplicates root `AGENTS.md` / `CLAUDE.md`.
- **Single-command AI boot packet (`resume`)**: returns a self-contained JSON packet with live `HEAD` + dirty-worktree drift (`+added`, `~modified` with `dirty_diff_preview`, `-deleted`), verification freshness, `preread` slice integrity + bounded inline code slices, safe shell-free precondition probes (`file_exists`, `path_absent`, `text_contains`, `file_mtime_tail`, `process_absent`, `env_set`, `git_clean_path`, `manual`), and `project-doc.json` summary.
- **Autonomous doc-hygiene auditor (`audit-docs`)**: flags `BROKEN_MODULE_PATH`, `BROKEN_ENFORCER`, `OBSOLETE_DECISION`, and `graduation_queue` items, with `--prune-dead` self-healing.
- **Prompt shrunk by 68%**: `SKILL.md` reduced to ~6.7 KB; legacy `references/*.md` and regex `validate_handoff.py` replaced by executable code and automated unit tests.
- **Seamless legacy read**: if `.agent-handoff/handoff.json` does not exist yet, `harvest` and `resume` automatically read legacy `项目开发交接.md` for smooth migration.

### Measured v3.2.0 vs v4.0.0 Benchmark

Evaluated on an identical 6-trap deterministic gate suite and 3×2 independent cold-resume agent replicates with 4 post-handoff traps injected on an unchanged dirty `HEAD`:

| Metric | v3.2.0 | v4.0.0 | Delta |
|---|---|---|---|
| Skill prompt size (`SKILL.md` + `references/`) | 20,937 B | **6,662 B** | **-68.2%** |
| Deterministic trap gate suite (6 writer/reader traps) | 0 / 6 (0%) | **6 / 6 (100%)** | **+100%** |
| Cold-resume planner turns (median, 3 reps) | 8 turns | **4 turns** | **-50.0%** |
| Cold-resume tool calls (median, 3 reps) | 12 calls | **4 calls** | **-66.7%** |
| Cold-resume wall-clock latency (median, 3 reps) | 55.0 s | **27.0 s** | **-50.9% (2.04× faster)** |
| Total context processed (`input + cache_read`, median) | 233,283 tok | **103,392 tok** | **-55.7%** |
| Output tokens (median) | 6,585 tok | **4,267 tok** | **-35.2%** |

## Download and install

The repository is public and requires **Python 3.10+** (standard library only, zero network calls). Licensed under [MIT](LICENSE).

- [Latest source](https://github.com/svd748xyz/project-handoff-skill): follows `main`.
- [Releases](https://github.com/svd748xyz/project-handoff-skill/releases): pick a fixed version.
- [4.0.0 notes](CHANGELOG.md): full changelog.

From a cloned or extracted repository:

```bash
python -B tools/install.py --agent codex --scope user
python -B tools/install.py --agent codex --scope user --apply
```

On macOS/Linux use `python3` if `python` is unavailable; on Windows `py -3` also works. For Claude Code, add `--agent claude --explicit-only`.

**Upgrading from 3.x:** preview the destination with the first command, move the old `project-handoff` directory to a backup outside the skill discovery path, then run with `--apply`. The installer never overwrites an existing directory. Existing projects with a legacy `项目开发交接.md` are automatically detected on the first `harvest` or `resume` and migrated into `.agent-handoff/handoff.json` on the next `commit`.

## Repository layout

```text
project-handoff-skill/
├── .github/workflows/ci.yml
├── README.md
├── CHANGELOG.md
├── LICENSE
├── tools/
│   ├── install.py
│   ├── test_installer.py
│   ├── test_regressions.py
│   ├── smoke_install.py
│   └── check_release.py
└── skills/project-handoff/
    ├── SKILL.md
    ├── agents/openai.yaml
    └── scripts/
        ├── manage_handoff.py
        ├── handoff_schema.py
        ├── worktree_tracker.py
        ├── transcript_harvester.py
        └── test_handoff.py
```

## Safe multi-agent installer

The installer defaults to a dry run and never overwrites an existing destination.

| Agent | User scope | Project scope |
|---|---|---|
| Codex | `$CODEX_HOME/skills` when set; otherwise existing `~/.codex/skills`, then `~/.agents/skills` | `<project>/.agents/skills` |
| Claude Code | `~/.claude/skills` | `<project>/.claude/skills` |
| GitHub Copilot | `~/.copilot/skills` | `<project>/.github/skills` |
| Generic Agent Skills | `~/.agents/skills` | `<project>/.agents/skills` |

Use `--dest /exact/skill/directory` to override the default (final `project-handoff` folder, not its parent).

## CLI workflow

### 1. Harvest deterministic ground truth

```bash
python -B skills/project-handoff/scripts/manage_handoff.py harvest --root /path/to/project [--transcript /path/to/transcript.jsonl]
```

### 2. Commit an ID-keyed delta (and auto-sync `project-doc.json`)

Write `.agent-handoff/delta.json` containing only new, updated, or resolved IDs, then run:

```bash
python -B skills/project-handoff/scripts/manage_handoff.py commit --root /path/to/project
```

Add `--preview` to validate without writing, `--strict` to treat warnings as errors, or `--prune-dead` to prune missing module/decision paths from `project-doc.json`.

### 3. Single-command cold resume

```bash
python -B skills/project-handoff/scripts/manage_handoff.py resume --root /path/to/project
```

Returns a compact JSON boot packet with `alerts`, `workspace_drift` (including `dirty_diff_preview`), live `verifications[].freshness`, `next.preread` slice integrity + inline content, evaluated read-only `next.preconditions`, and `project_doc_summary`.

### 4. Audit autonomous project docs & validate state

```bash
python -B skills/project-handoff/scripts/manage_handoff.py audit-docs --root /path/to/project [--prune-dead]
python -B skills/project-handoff/scripts/manage_handoff.py validate --root /path/to/project [--strict]
```

## Security and privacy

- All scripts are local, stdlib-only, and make zero network requests.
- `worktree_tracker.py` is strictly read-only on Git (`git status --porcelain -z`, `git log`, `git diff`); it never runs `git stash`, `git checkout`, or `git commit`, and excludes `.agent-handoff/` from dirty-state calculations.
- `handoff_schema.py` rejects AWS keys, private keys, common API tokens (`sk-`, `ghp_`, `github_pat_`, `xox?-`, `AIza`), bearer tokens, and secret assignments, and redacts secrets in harvested transcripts and precondition snippets.
- Safe precondition probes execute without shell interpolation (`subprocess.run(..., shell=False)` or pure Python checks).

## 中文说明

`project-handoff` 4.0 彻底放弃“面向人看的长篇 Markdown 散文 + 正则猜语义”，改为**以代码规范代替 Prompt 规范**的机器原生方案：

- **面向 AI 的两层强类型 JSON**：所有持久化状态集中在项目目录 `.agent-handoff/` 下——`handoff.json` 存会话热状态（带稳定短 ID、自动累加 `carry_count`，支持增量 `delta.json` 合并而非全文重写）；`project-doc.json` 由脚本自主维护项目级 AI 知识索引（实测命令入口、模块路径、已升格代码门禁不变量、活跃仓库决策、待转代码的 `graduation_queue`）。给人看的汇报只在对话里输出简短中文摘要。
- **6 道硬代码门禁，根治交接幻觉与漂移**：
  1. **只读脏树指纹**：即使连续多轮不 `git commit`（`HEAD` 不变、一直 `dirty`），也能精确算出本会话增删改了哪几个文件，并在冷启动时捕获交接后的外部暗改。
  2. **多宿主 Transcript 证据挖掘**：兼容 Antigravity（含后台任务退出码回传）、Claude Code 与 Codex 的 JSONL 日志，自动抽出用户禁令、真实命令退出码与失败→修复踩坑轨迹。
  3. **反幻觉与改动即失效**：编造未跑过或已失败命令的 `verified` 直接拦截；测试通过后又改过关联文件时自动标为 `stale`。
  4. **引用完整性锁死**：`preread` 与 `work.files` 路径不存在、行号越界、越权路径遍历、超过 5 个文件全部在保存期直接报错。
  5. **无 Shell 注入的前置探针**：支持 `file_exists`、`path_absent`、`text_contains`、`file_mtime_tail`、`process_absent`、`env_set`、`git_clean_path` 等结构化安全探针。
  6. **规则转代码升格闭环**：重复出现的踩坑与约束自动进入 `graduation_queue`，推动转化为 lint/test 后从文档删除，严控文档体积上限，绝不养出臃肿的僵尸文档。
- **单命令冷启动**：新会话只需执行一条 `resume` 命令即可拿到包含实时漂移、diff 预览、过期告警、内联代码切片与探针结果的完整 JSON 启动包，实测将冷启动工具调用减少 **66.7%**、耗时缩短 **50.9%**、上下文处理量降低 **55.7%**。

## License

MIT
