#!/usr/bin/env python3
"""project-handoff v4 CLI: deterministic harvest, typed delta commit, cold boot resume & doc hygiene."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any

import handoff_schema as schema
import transcript_harvester as harvester
import worktree_tracker as wt


def _load_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = schema.serialize_compact(data).encode("utf-8")
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}"
    try:
        with open(tmp, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    if path.read_bytes() != payload:
        raise RuntimeError(f"read-back mismatch after atomic write: {path}")


def _infer_cmd_role(cmd: str) -> str:
    c = cmd.casefold()
    if "verify" in c:
        return "verify"
    if "lint" in c or "audit" in c:
        return "lint"
    if "test" in c or "pytest" in c or "unittest" in c:
        return "test"
    if "build" in c:
        return "build"
    if "sync" in c:
        return "sync"
    if "package" in c or "pack" in c:
        return "package"
    return "other"


def _cmd_id(cmd: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", harvester.normalize_cmd(cmd))[:36].strip("_")
    return f"cmd_{slug or 'custom'}"


def _build_graduation_queue(handoff: dict[str, Any]) -> list[dict[str, Any]]:
    queue: list[dict[str, Any]] = []
    for item in handoff.get("pitfalls") or []:
        enf = item.get("enforcement", "irreducible")
        cc = int(item.get("carry_count", 0))
        if enf in {"lint_candidate", "test_candidate", "type_candidate"} or cc >= 2:
            queue.append(
                {
                    "from_id": item["id"],
                    "source": "pitfall",
                    "enforcement": enf,
                    "carry_count": cc,
                    "summary": f"{item.get('symptom', '')} -> {item.get('avoid', '')}"[:160],
                }
            )
    for item in handoff.get("constraints") or []:
        enf = item.get("enforcement", "irreducible")
        cc = int(item.get("carry_count", 0))
        if enf in {"lint_candidate", "test_candidate", "type_candidate"} or (
            cc >= 2 and not item.get("long_running")
        ):
            queue.append(
                {
                    "from_id": item["id"],
                    "source": "constraint",
                    "enforcement": enf,
                    "carry_count": cc,
                    "summary": str(item.get("rule", ""))[:160],
                }
            )
    return queue


def _merge_id_items(
    prev_items: list[dict[str, Any]],
    upserts: list[dict[str, Any]],
    resolves: list[Any],
    *,
    carry_mode: str = "all",
    section_defaults: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Deterministically merge ID-keyed items with automatic carry_count tracking."""
    resolve_ids: set[str] = set()
    resolved_records: list[dict[str, Any]] = []
    for r in resolves:
        if isinstance(r, str):
            resolve_ids.add(r)
            resolved_records.append({"id": r})
        elif isinstance(r, dict) and r.get("id"):
            resolve_ids.add(str(r["id"]))
            resolved_records.append(r)

    upsert_map: dict[str, dict[str, Any]] = {}
    upsert_order: list[str] = []
    for u in upserts:
        if isinstance(u, dict) and u.get("id"):
            uid = str(u["id"])
            upsert_map[uid] = dict(u)
            if uid not in upsert_order:
                upsert_order.append(uid)

    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    defaults = section_defaults or {}

    for old in prev_items:
        if not isinstance(old, dict) or not old.get("id"):
            continue
        oid = str(old["id"])
        if oid in resolve_ids:
            for rec in resolved_records:
                if str(rec.get("id")) == oid:
                    rec.setdefault("original_rule", old.get("rule") or old.get("avoid") or old.get("choice") or "")
            continue
        if carry_mode == "unverified_only" and old.get("status") == "verified" and oid not in upsert_map:
            # Completed verified work from previous sessions rolls off automatically
            continue

        if oid in upsert_map:
            new_item = dict(old)
            new_item.update(upsert_map[oid])
            new_item["carry_count"] = int(old.get("carry_count", 0)) + 1
            for dk, dv in defaults.items():
                new_item.setdefault(dk, dv)
            merged.append(new_item)
            seen.add(oid)
        else:
            carried = dict(old)
            carried["carry_count"] = int(old.get("carry_count", 0)) + 1
            merged.append(carried)
            seen.add(oid)

    for uid in upsert_order:
        if uid in seen or uid in resolve_ids:
            continue
        fresh = dict(upsert_map[uid])
        fresh.setdefault("carry_count", 0)
        for dk, dv in defaults.items():
            fresh.setdefault(dk, dv)
        merged.append(fresh)
        seen.add(uid)

    return merged, resolved_records


def _sync_project_doc(
    root: Path,
    prev_doc: dict[str, Any] | None,
    handoff: dict[str, Any],
    doc_delta: dict[str, Any] | None,
    *,
    resolved_constraints: list[dict[str, Any]],
    resolved_pitfalls: list[dict[str, Any]],
    resolved_decisions: list[dict[str, Any]],
    prune_dead: bool = False,
) -> dict[str, Any]:
    """Autonomously keep .agent-handoff/project-doc.json accurate, fresh, and compact."""
    base = dict(prev_doc) if isinstance(prev_doc, dict) else {}
    root_rules, _ = schema.load_root_rule_lines(root)
    dd = doc_delta if isinstance(doc_delta, dict) else {}

    # 1. Commands (auto-synced from verified checks + explicit delta)
    cmd_map: dict[str, dict[str, Any]] = {}
    for c in base.get("commands") or []:
        if isinstance(c, dict) and c.get("cmd"):
            cmd_map[harvester.normalize_cmd(str(c["cmd"]))] = dict(c)

    for v in handoff.get("verifications") or []:
        if v.get("status") == "verified" and v.get("cmd") and v.get("exit_code") == 0:
            norm = harvester.normalize_cmd(str(v["cmd"]))
            existing = cmd_map.get(norm, {})
            cmd_map[norm] = {
                "id": existing.get("id") or _cmd_id(str(v["cmd"])),
                "role": existing.get("role") or _infer_cmd_role(str(v["cmd"])),
                "cmd": str(v["cmd"]),
                "last_exit_code": 0,
                "last_verified_at": v.get("checked_at") or schema.now_iso(),
                "grounding": v.get("grounding", "self_reported"),
            }

    for c in dd.get("commands") or []:
        if isinstance(c, dict) and c.get("cmd"):
            norm = harvester.normalize_cmd(str(c["cmd"]))
            merged_c = dict(cmd_map.get(norm, {}))
            merged_c.update(c)
            merged_c.setdefault("id", _cmd_id(str(c["cmd"])))
            merged_c.setdefault("role", _infer_cmd_role(str(c["cmd"])))
            cmd_map[norm] = merged_c

    drop_cmds = set(dd.get("drop_commands") or [])
    commands = [
        c for c in cmd_map.values() if c.get("id") not in drop_cmds and c.get("cmd") not in drop_cmds
    ][: schema.MAX_COMMANDS]

    # 2. Modules (explicit delta + live disk validation)
    mod_map: dict[str, dict[str, Any]] = {}
    for m in base.get("modules") or []:
        if isinstance(m, dict) and m.get("path"):
            mod_map[wt.norm_rel(str(m["path"]))] = dict(m)
    for m in dd.get("modules") or []:
        if isinstance(m, dict) and m.get("path"):
            p = wt.norm_rel(str(m["path"]))
            mod_map[p] = {"path": p, "role": str(m.get("role", "")).strip(), "status": "valid"}
    for dp in dd.get("drop_modules") or []:
        mod_map.pop(wt.norm_rel(str(dp)), None)

    modules: list[dict[str, Any]] = []
    for p, m in sorted(mod_map.items()):
        res, err = wt.safe_resolve_child(root, p)
        exists = (not err) and res is not None and res.exists()
        if not exists and prune_dead:
            continue
        m["status"] = "valid" if exists else "missing"
        modules.append(m)
    modules = modules[: schema.MAX_MODULES]

    # 3. Invariants (explicit delta + auto-promoted graduated rules!)
    inv_map: dict[str, dict[str, Any]] = {}
    for inv in base.get("invariants") or []:
        if isinstance(inv, dict) and inv.get("id"):
            inv_map[str(inv["id"])] = dict(inv)
    for inv in dd.get("invariants") or []:
        if isinstance(inv, dict) and inv.get("id"):
            inv_map[str(inv["id"])] = dict(inv)
    for drop_id in dd.get("drop_invariants") or []:
        inv_map.pop(str(drop_id), None)

    for rec in resolved_constraints + resolved_pitfalls:
        grad = str(rec.get("graduated_to", "")).strip()
        if grad:
            iid = f"INV_{rec['id']}"
            inv_map[iid] = {
                "id": iid,
                "rule": str(rec.get("rule") or rec.get("original_rule") or f"Graduated from {rec['id']}"),
                "enforcement": "code",
                "enforced_by": grad,
            }

    invariants: list[dict[str, Any]] = []
    for inv in inv_map.values():
        eb = str(inv.get("enforced_by", "")).strip()
        if eb:
            bp = eb.split("#", 1)[0].split(":", 1)[0]
            res, err = wt.safe_resolve_child(root, bp)
            inv["status"] = "valid" if (not err and res is not None and res.exists()) else "broken_enforcer"
        else:
            inv["status"] = "valid"
        invariants.append(inv)

    # 4. Repo-scoped active decisions (auto-synced from handoff + preserved)
    dec_map: dict[str, dict[str, Any]] = {}
    for d in base.get("decisions") or []:
        if isinstance(d, dict) and d.get("id"):
            dec_map[str(d["id"])] = dict(d)
    for d in handoff.get("decisions") or []:
        if d.get("scope") == "repo":
            if d.get("status", "active") == "active":
                dec_map[str(d["id"])] = {
                    "id": d["id"],
                    "choice": d["choice"],
                    "why": d["why"],
                    "affected_paths": d.get("affected_paths") or [],
                }
            else:
                dec_map.pop(str(d["id"]), None)
    for rd in resolved_decisions:
        if rd.get("id"):
            dec_map.pop(str(rd["id"]), None)
    for drop_id in dd.get("drop_decisions") or []:
        dec_map.pop(str(drop_id), None)

    decisions: list[dict[str, Any]] = []
    for d in dec_map.values():
        apaths = d.get("affected_paths") or []
        if apaths:
            alive = [
                p
                for p in apaths
                if (lambda pair: not pair[1] and pair[0] is not None and pair[0].exists())(
                    wt.safe_resolve_child(root, str(p))
                )
            ]
            if not alive and prune_dead:
                continue
            d["status"] = "valid" if alive else "obsolete_paths_missing"
        else:
            d["status"] = "valid"
        decisions.append(d)
    decisions = decisions[: schema.MAX_REPO_DECISIONS]

    return {
        "schema": schema.PROJECT_DOC_SCHEMA_VERSION,
        "updated_at": schema.now_iso(),
        "root_rules_files": root_rules,
        "commands": commands,
        "modules": modules,
        "invariants": invariants,
        "decisions": decisions,
        "graduation_queue": _build_graduation_queue(handoff),
    }


def cmd_harvest(root: Path, transcript: Path | None) -> int:
    """Gather deterministic ground truth from workspace, previous state, and optional transcript."""
    root = wt.resolve_root(root)
    sdir = wt.state_dir(root)
    prev_handoff = _load_json(sdir / wt.HANDOFF_FILE)
    prev_doc = _load_json(sdir / wt.PROJECT_DOC_FILE)
    prev_snap = _load_json(sdir / wt.SNAPSHOT_FILE)
    legacy = (
        wt.parse_legacy_markdown(root / wt.LEGACY_HANDOFF_NAME)
        if prev_handoff is None
        else None
    )

    current_wt = wt.capture_worktree(root)
    prev_meta = (prev_handoff or {}).get("meta") or {}
    drift = wt.diff_worktree(
        root,
        current_wt,
        prev_snap,
        prev_head=prev_meta.get("head_sha") or (legacy or {}).get("meta", {}).get("source-revision"),
        prev_branch=prev_meta.get("branch") or (legacy or {}).get("meta", {}).get("branch"),
        prev_scope=prev_meta.get("scope_path") if prev_handoff else None,
    )

    transcript_data: dict[str, Any] = {
        "transcript_harvested": False,
        "observed_checks": [],
        "failure_to_fix_traces": [],
        "user_directives": [],
        "edited_files_observed": [],
    }
    if transcript is not None:
        raw_t = harvester.harvest_transcript(transcript, root=root)
        # Persist full observed_checks into private evidence cache so `commit` can cross-check!
        cache_payload = {
            "harvested_at": schema.now_iso(),
            "transcript_harvested": True,
            "transcript_name": raw_t["transcript_name"],
            "observed_checks": raw_t["all_observed_checks_for_cache"],
            "edited_files_observed": raw_t["edited_files_observed"],
        }
        _atomic_write_json(sdir / wt.EVIDENCE_CACHE_FILE, cache_payload)
        transcript_data = {k: v for k, v in raw_t.items() if k != "all_observed_checks_for_cache"}
    else:
        # Refresh cache as non-transcript so stale caches from old sessions don't pollute
        cache_file = sdir / wt.EVIDENCE_CACHE_FILE
        if cache_file.exists():
            try:
                cache_file.unlink()
            except OSError:
                pass

    root_rules, _ = schema.load_root_rule_lines(root)
    pack: dict[str, Any] = {
        "project_root": str(root),
        "root_rules_files": root_rules,
        "has_previous_handoff": prev_handoff is not None,
        "previous_handoff": prev_handoff,
        "previous_project_doc": prev_doc,
        "legacy_markdown_handoff": legacy,
        "workspace": {
            "branch": current_wt["branch"],
            "head_sha": current_wt["head_sha"],
            "scope_path": current_wt["scope_path"],
            "working_tree_state": current_wt["working_tree_state"],
            "worktree_digest": current_wt["worktree_digest"],
            "delta_since_previous": drift,
        },
        "transcript": transcript_data,
    }
    print(json.dumps(pack, ensure_ascii=False, indent=2))
    return 0


def cmd_commit(
    root: Path,
    delta_path: str | None,
    *,
    preview: bool = False,
    strict: bool = False,
    prune_dead: bool = False,
) -> int:
    """Apply ID-keyed delta, run hard code gates, sync project-doc.json, and atomically save."""
    root = wt.resolve_root(root)
    sdir = wt.state_dir(root)
    default_delta = sdir / wt.DELTA_FILE
    used_default_delta = delta_path is None

    if delta_path == "-":
        raw_delta_text = sys.stdin.read()
    else:
        src = default_delta if delta_path is None else Path(delta_path).expanduser().resolve()
        if not src.is_file():
            raise ValueError(f"delta file not found: {src}")
        raw_delta_text = src.read_text(encoding="utf-8")

    try:
        delta = json.loads(raw_delta_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"delta is not valid JSON: {exc}") from exc
    if not isinstance(delta, dict):
        raise ValueError("delta root must be a JSON object")

    prev_handoff = _load_json(sdir / wt.HANDOFF_FILE)
    prev_doc = _load_json(sdir / wt.PROJECT_DOC_FILE)
    prev_snap = _load_json(sdir / wt.SNAPSHOT_FILE)
    ev_cache = _load_json(sdir / wt.EVIDENCE_CACHE_FILE)

    current_wt = wt.capture_worktree(root)
    prev_meta = (prev_handoff or {}).get("meta") or {}
    drift = wt.diff_worktree(
        root,
        current_wt,
        prev_snap,
        prev_head=prev_meta.get("head_sha"),
        prev_branch=prev_meta.get("branch"),
        prev_scope=prev_meta.get("scope_path") if prev_handoff else None,
    )

    upsert = delta.get("upsert") if isinstance(delta.get("upsert"), dict) else {}
    resolve = delta.get("resolve") if isinstance(delta.get("resolve"), dict) else {}

    # Merge each ID-keyed section deterministically
    constraints, res_constraints = _merge_id_items(
        (prev_handoff or {}).get("constraints") or [],
        upsert.get("constraints") or [],
        resolve.get("constraints") or [],
        section_defaults={"source": "user", "enforcement": "irreducible"},
    )
    decisions, res_decisions = _merge_id_items(
        (prev_handoff or {}).get("decisions") or [],
        upsert.get("decisions") or [],
        resolve.get("decisions") or [],
        section_defaults={"scope": "task", "status": "active", "affected_paths": []},
    )

    work_items, _ = _merge_id_items(
        (prev_handoff or {}).get("work") or [],
        upsert.get("work") or [],
        resolve.get("work") or [],
        carry_mode="unverified_only",
        section_defaults={"files": []},
    )
    pitfalls, res_pitfalls = _merge_id_items(
        (prev_handoff or {}).get("pitfalls") or [],
        upsert.get("pitfalls") or [],
        resolve.get("pitfalls") or [],
        section_defaults={"scope": "task", "enforcement": "irreducible"},
    )
    open_items, _ = _merge_id_items(
        (prev_handoff or {}).get("open") or [],
        upsert.get("open") or [],
        resolve.get("open") or [],
        section_defaults={"blocks_next": False},
    )

    # Merge verifications + enrich with transcript grounding & watched_hashes
    raw_prev_v = (prev_handoff or {}).get("verifications") or []
    upsert_v = upsert.get("verifications") or []
    resolve_v = resolve.get("verifications") or []
    prev_v_ids = {str(x.get("id")) for x in raw_prev_v if isinstance(x, dict) and x.get("id")}
    upsert_v_ids = {str(x.get("id")) for x in upsert_v if isinstance(x, dict) and x.get("id")}
    verifications, _ = _merge_id_items(
        raw_prev_v,
        upsert_v,
        resolve_v,
        section_defaults={"status": "verified"},
    )

    observed_checks = (ev_cache or {}).get("observed_checks") or []
    transcript_harvested = bool((ev_cache or {}).get("transcript_harvested"))
    session_touched_files = sorted(
        set(drift.get("dirty_added") or [])
        | set(drift.get("dirty_modified") or [])
        | set(drift.get("committed_files_since_prev") or [])
    )[:20]

    for v in verifications:
        vid = str(v.get("id", ""))
        is_new_or_updated = vid in upsert_v_ids or vid not in prev_v_ids
        if is_new_or_updated:
            v.setdefault("checked_at", schema.now_iso())
            cmd = str(v.get("cmd", "")).strip()
            # Grounding against harvested transcript
            if transcript_harvested and cmd and v.get("grounding") not in {"external_manual", "live_probe"}:
                matched = harvester.match_command_in_checks(cmd, observed_checks)
                if matched is not None:
                    v["transcript_check_id"] = matched["check_id"]
                    v["transcript_latest_exit_code"] = matched.get("exit_code")
                    if matched.get("exit_code") == 0:
                        v["grounding"] = "transcript"
                        v["exit_code"] = 0
                        if matched.get("timestamp"):
                            v["checked_at"] = matched["timestamp"]
                        if matched.get("edited_after_check"):
                            after_files = matched.get("files_edited_after") or []
                            explicit_watched = v.get("watched_paths")
                            if isinstance(explicit_watched, list) and explicit_watched:
                                norm_watched = {wt.norm_rel(str(p)) for p in explicit_watched}
                                overlap = [f for f in after_files if wt.norm_rel(f) in norm_watched]
                                if overlap:
                                    v["edited_after_check"] = True
                                    v["files_edited_after"] = overlap
                                else:
                                    v.pop("edited_after_check", None)
                                    v.pop("files_edited_after", None)
                            else:
                                v["edited_after_check"] = True
                                v["files_edited_after"] = after_files
                        else:
                            v.pop("edited_after_check", None)
                            v.pop("files_edited_after", None)
                        v.pop("transcript_contradicted", None)
                    elif matched.get("exit_code") is not None:
                        v["transcript_contradicted"] = True
                else:
                    v.pop("transcript_check_id", None)
                    v.pop("transcript_contradicted", None)
            else:
                v.setdefault("grounding", "self_reported")

            # Auto-compute watched_hashes so future edits automatically invalidate freshness!
            wpaths = v.get("watched_paths")
            whashes: dict[str, str] = {}
            if isinstance(wpaths, list) and wpaths:
                for wp in wpaths:
                    rel = wt.norm_rel(str(wp))
                    res, err = wt.safe_resolve_child(root, rel)
                    if not err and res is not None:
                        whashes[rel] = wt.file_fingerprint(res).get("digest", "missing")
            elif v.get("inspected_path"):
                rel = wt.norm_rel(str(v["inspected_path"]))
                res, err = wt.safe_resolve_child(root, rel)
                if not err and res is not None:
                    whashes[rel] = wt.file_fingerprint(res).get("digest", "missing")
            else:
                # Default: bind to worktree digest + session touched files
                if current_wt.get("is_git"):
                    whashes["__worktree__"] = current_wt["worktree_digest"]
                for rel in session_touched_files[:10]:
                    res, err = wt.safe_resolve_child(root, rel)
                    if not err and res is not None:
                        whashes[rel] = wt.file_fingerprint(res).get("digest", "missing")
            v["watched_hashes"] = whashes
        else:
            if v.get("grounding") == "self_reported":
                v["grounding"] = "inherited"

        # Compute live freshness
        freshness, reasons = schema.check_watched_freshness(
            root, v, current_worktree_digest=current_wt.get("worktree_digest")
        )
        v["freshness"] = freshness
        if freshness == "stale":
            v["stale_reasons"] = reasons
        else:
            v.pop("stale_reasons", None)

    # Goal & Next
    prev_goal = (prev_handoff or {}).get("goal") or {}
    goal = dict(prev_goal)
    if isinstance(delta.get("goal"), dict):
        goal.update(delta["goal"])
    goal.setdefault("scope_changes", [])

    prev_next = (prev_handoff or {}).get("next") or {}
    nxt = dict(prev_next)
    if isinstance(delta.get("next"), dict):
        nxt.update(delta["next"])
    nxt.setdefault("preconditions", [])
    nxt.setdefault("preread", [])
    nxt.setdefault("remaining_steps", [])

    # Enrich preread items with slice_sha256 deterministically
    enriched_preread: list[dict[str, Any]] = []
    for pr in nxt.get("preread") or []:
        if not isinstance(pr, dict):
            enriched_preread.append(pr)
            continue
        item = dict(pr)
        rel = wt.norm_rel(str(item.get("path", "")))
        item["path"] = rel
        info = wt.read_slice_info(root, rel, item.get("lines"))
        if info["status"] == "ok":
            item["slice_sha256"] = info["slice_sha256"]
            item["total_lines"] = info["total_lines"]
        enriched_preread.append(item)
    nxt["preread"] = enriched_preread

    session_scope = str(
        delta.get("session_scope") or prev_meta.get("session_scope") or ""
    ).strip()

    session_delta_summary: dict[str, Any] = {
        "commits": drift["commits_since_prev"][:10],
        "added": drift["dirty_added"][:15],
        "modified": drift["dirty_modified"][:15],
        "deleted": drift["dirty_deleted"][:15],
        "cleared": drift["dirty_removed"][:15],
        "unchanged_preexisting_dirty": drift["unchanged_preexisting_dirty_count"],
    }
    if len(drift["dirty_added"]) > 15:
        session_delta_summary["added_more"] = len(drift["dirty_added"]) - 15
    if len(drift["dirty_modified"]) > 15:
        session_delta_summary["modified_more"] = len(drift["dirty_modified"]) - 15

    composed: dict[str, Any] = {
        "meta": {
            "schema": schema.HANDOFF_SCHEMA_VERSION,
            "updated_at": schema.now_iso(),
            "session_scope": session_scope,
            "branch": current_wt["branch"],
            "head_sha": current_wt["head_sha"],
            "scope_path": current_wt["scope_path"],
            "working_tree_state": current_wt["working_tree_state"],
            "worktree_digest": current_wt["worktree_digest"],
            "session_delta": session_delta_summary,
        },
        "goal": goal,
        "constraints": constraints,
        "decisions": decisions,
        "work": work_items,
        "verifications": verifications,
        "pitfalls": pitfalls,
        "open": open_items,
        "next": nxt,
    }

    deleted_paths = set(drift.get("dirty_deleted") or []) | set(drift.get("dirty_removed") or [])
    for rel, fp in current_wt.get("files", {}).items():
        if "D" in str(fp.get("xy", "")):
            deleted_paths.add(rel)

    h_report = schema.validate_handoff(
        root,
        composed,
        evidence_cache=ev_cache,
        deleted_paths=deleted_paths,
        current_worktree_digest=current_wt.get("worktree_digest"),
    )

    project_doc = _sync_project_doc(
        root,
        prev_doc,
        composed,
        delta.get("project_doc"),
        resolved_constraints=res_constraints,
        resolved_pitfalls=res_pitfalls,
        resolved_decisions=res_decisions,
        prune_dead=prune_dead,
    )
    d_report = schema.validate_project_doc(root, project_doc)

    all_errors = h_report.errors + d_report.errors
    all_warnings = h_report.warnings + d_report.warnings
    handoff_bytes = len(schema.serialize_compact(composed).encode("utf-8"))
    doc_bytes = len(schema.serialize_compact(project_doc).encode("utf-8"))

    for err in all_errors:
        print(f"ERROR: {err}")
    for warn in all_warnings:
        print(f"WARNING: {warn}")

    failed = bool(all_errors) or (strict and bool(all_warnings))
    if preview or failed:
        status_word = "FAIL" if failed else "PREVIEW_OK"
        print(
            f"{status_word}: handoff={handoff_bytes}B project_doc={doc_bytes}B "
            f"errors={len(all_errors)} warnings={len(all_warnings)}"
        )
        return 1 if failed else 0

    # Atomic writes + snapshot update
    _atomic_write_json(sdir / wt.HANDOFF_FILE, composed)
    _atomic_write_json(sdir / wt.PROJECT_DOC_FILE, project_doc)
    _atomic_write_json(
        sdir / wt.SNAPSHOT_FILE,
        {
            "captured_at": composed["meta"]["updated_at"],
            "branch": current_wt["branch"],
            "head_sha": current_wt["head_sha"],
            "worktree_digest": current_wt["worktree_digest"],
            "files": current_wt["files"],
        },
    )

    # Clean up default delta file on success
    if used_default_delta and default_delta.is_file():
        try:
            default_delta.unlink()
        except OSError:
            pass

    grad = project_doc.get("graduation_queue") or []
    print(
        json.dumps(
            {
                "status": "SAVED",
                "handoff_path": str(sdir / wt.HANDOFF_FILE),
                "handoff_bytes": handoff_bytes,
                "project_doc_path": str(sdir / wt.PROJECT_DOC_FILE),
                "project_doc_bytes": doc_bytes,
                "warnings": all_warnings,
                "graduation_queue": grad,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_resume(
    root: Path,
    *,
    inline_preread: bool = True,
    run_probes: bool = True,
) -> int:
    """Single-command AI cold-start boot packet with drift, staleness, slice hashes & safe probes."""
    root = wt.resolve_root(root)
    sdir = wt.state_dir(root)
    handoff = _load_json(sdir / wt.HANDOFF_FILE)
    project_doc = _load_json(sdir / wt.PROJECT_DOC_FILE)
    prev_snap = _load_json(sdir / wt.SNAPSHOT_FILE)
    current_wt = wt.capture_worktree(root)

    if handoff is None:
        legacy = wt.parse_legacy_markdown(root / wt.LEGACY_HANDOFF_NAME)
        if legacy:
            print(
                json.dumps(
                    {
                        "status": "LEGACY_MARKDOWN_FOUND",
                        "message": "No .agent-handoff/handoff.json found; legacy 项目开发交接.md loaded.",
                        "legacy": legacy,
                        "current_workspace": {
                            "branch": current_wt["branch"],
                            "head_sha": current_wt["head_sha"],
                            "working_tree_state": current_wt["working_tree_state"],
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        print(json.dumps({"status": "NO_HANDOFF", "root": str(root)}, ensure_ascii=False))
        return 1

    meta = handoff.get("meta") or {}
    drift = wt.diff_worktree(
        root,
        current_wt,
        prev_snap,
        prev_head=meta.get("head_sha"),
        prev_branch=meta.get("branch"),
        prev_scope=meta.get("scope_path"),
    )

    # Live freshness check for every verification
    live_verifications: list[dict[str, Any]] = []
    stale_count = 0
    for v in handoff.get("verifications") or []:
        freshness, reasons = schema.check_watched_freshness(
            root, v, current_worktree_digest=current_wt.get("worktree_digest")
        )
        if freshness == "stale":
            stale_count += 1
        item = {
            "id": v.get("id"),
            "claim": v.get("claim"),
            "cmd": v.get("cmd"),
            "status": v.get("status"),
            "grounding": v.get("grounding"),
            "freshness": freshness,
            "evidence": v.get("evidence"),
            "checked_at": v.get("checked_at"),
        }
        if reasons:
            item["stale_reasons"] = reasons
        live_verifications.append(item)

    # Live preread integrity check + bounded inline slices
    live_preread: list[dict[str, Any]] = []
    preread_budget = 6_000
    for pr in (handoff.get("next") or {}).get("preread") or []:
        rel = wt.norm_rel(str(pr.get("path", "")))
        info = wt.read_slice_info(root, rel, pr.get("lines"), max_inline_chars=1600)
        entry: dict[str, Any] = {
            "path": rel,
            "lines": pr.get("lines"),
            "reason": pr.get("reason"),
        }
        if info["status"] != "ok":
            entry["integrity"] = info["status"].upper()
            entry["error"] = info.get("error")
        else:
            expected = pr.get("slice_sha256")
            if expected and info["slice_sha256"] != expected:
                entry["integrity"] = "MODIFIED_SINCE_HANDOFF"
            else:
                entry["integrity"] = "VALID"
            entry["total_lines"] = info["total_lines"]
            if inline_preread and preread_budget > 0:
                txt = info["text"][:preread_budget]
                entry["content"] = txt
                preread_budget -= len(txt)
        live_preread.append(entry)

    # Live safe precondition probes
    live_probes: list[dict[str, Any]] = []
    for p in (handoff.get("next") or {}).get("preconditions") or []:
        if run_probes:
            live_probes.append(schema.evaluate_precondition(root, p))
        else:
            live_probes.append(p)

    # Alert banner for high-priority anomalies
    alerts: list[str] = []
    if drift["branch_changed"]:
        alerts.append(f"BRANCH_DRIFT: {drift.get('branch_change')}")
    if drift["head_changed"]:
        alerts.append(
            f"HEAD_DRIFT: {len(drift['commits_since_prev'])} commit(s) since handoff"
            + (" [HISTORY_REWRITTEN]" if drift["history_rewritten"] else "")
            + (" [BASELINE_MISSING]" if drift["baseline_missing"] else "")
        )
    if drift["dirty_drift"]:
        parts = []
        if drift["dirty_added"]:
            parts.append(f"+{len(drift['dirty_added'])} added ({', '.join(drift['dirty_added'][:3])})")
        if drift["dirty_modified"]:
            parts.append(f"~{len(drift['dirty_modified'])} modified ({', '.join(drift['dirty_modified'][:3])})")
        if drift["dirty_deleted"]:
            parts.append(f"-{len(drift['dirty_deleted'])} deleted ({', '.join(drift['dirty_deleted'][:3])})")
        if drift["dirty_removed"]:
            parts.append(f"{len(drift['dirty_removed'])} cleared")
        alerts.append("DIRTY_WORKTREE_DRIFT: " + ", ".join(parts) + " since handoff")
    if stale_count:
        alerts.append(f"STALE_VERIFICATIONS: {stale_count} verification(s) invalidated by later edits")
    broken_pr = [p["path"] for p in live_preread if p.get("integrity") not in {"VALID", "MODIFIED_SINCE_HANDOFF"}]
    if broken_pr:
        alerts.append(f"BROKEN_PREREAD: {', '.join(broken_pr)}")
    failed_probes = [p for p in live_probes if p.get("passed") is False]
    if failed_probes:
        alerts.append(
            "FAILED_PRECONDITIONS: "
            + ", ".join(f"{p.get('kind')}({p.get('target')}): {p.get('detail')}" for p in failed_probes)
        )

    dirty_diff_preview = ""
    if current_wt.get("is_git") and drift["dirty_modified"]:
        diff_proc = wt.git_run(
            root, "diff", "--unified=1", "--", *drift["dirty_modified"][:5]
        )
        if diff_proc.returncode == 0 and diff_proc.stdout.strip():
            dirty_diff_preview = schema.redact_secrets(diff_proc.stdout.strip())[:1400]

    boot_packet: dict[str, Any] = {
        "status": "DRIFT_OR_ALERT" if alerts else "READY",
        "alerts": alerts,
        "workspace_drift": {
            "branch": current_wt["branch"],
            "head_sha": current_wt["head_sha"],
            "working_tree_state": current_wt["working_tree_state"],
            "has_drift": drift["has_drift"],
            "commits_since_handoff": drift["commits_since_prev"],
            "dirty_added_since_handoff": drift["dirty_added"][:15],
            "dirty_modified_since_handoff": drift["dirty_modified"][:15],
            "dirty_deleted_since_handoff": drift["dirty_deleted"][:15],
            "dirty_cleared_since_handoff": drift["dirty_removed"][:15],
            "dirty_diff_preview": dirty_diff_preview,
        },
        "goal": handoff.get("goal"),
        "constraints": handoff.get("constraints"),
        "decisions": handoff.get("decisions"),
        "work": handoff.get("work"),
        "verifications": live_verifications,
        "pitfalls": handoff.get("pitfalls"),
        "open": handoff.get("open"),
        "next": {
            "first_action": (handoff.get("next") or {}).get("first_action"),
            "acceptance": (handoff.get("next") or {}).get("acceptance"),
            "preconditions": live_probes,
            "preread": live_preread,
            "remaining_steps": (handoff.get("next") or {}).get("remaining_steps"),
        },
        "project_doc_summary": {
            "commands": (project_doc or {}).get("commands", []),
            "invariants": (project_doc or {}).get("invariants", []),
            "graduation_queue": (project_doc or {}).get("graduation_queue", []),
        }
        if project_doc
        else None,
    }
    print(json.dumps(boot_packet, ensure_ascii=False, indent=2))
    return 0


def cmd_audit_docs(root: Path, *, prune_dead: bool = False) -> int:
    """Audit .agent-handoff/project-doc.json & handoff.json for dead refs, bloat, and graduation."""
    root = wt.resolve_root(root)
    sdir = wt.state_dir(root)
    handoff = _load_json(sdir / wt.HANDOFF_FILE)
    doc = _load_json(sdir / wt.PROJECT_DOC_FILE)

    if doc is None:
        print(json.dumps({"status": "NO_PROJECT_DOC", "path": str(sdir / wt.PROJECT_DOC_FILE)}))
        return 0

    if prune_dead and handoff is not None:
        doc = _sync_project_doc(
            root,
            doc,
            handoff,
            None,
            resolved_constraints=[],
            resolved_pitfalls=[],
            resolved_decisions=[],
            prune_dead=True,
        )
        _atomic_write_json(sdir / wt.PROJECT_DOC_FILE, doc)

    d_report = schema.validate_project_doc(root, doc)
    h_report = (
        schema.validate_handoff(root, handoff)
        if handoff is not None
        else schema.ValidationReport()
    )
    out = {
        "status": "OK" if (d_report.ok and h_report.ok) else "FAIL",
        "project_doc_bytes": len(schema.serialize_compact(doc).encode("utf-8")),
        "errors": d_report.errors + h_report.errors,
        "warnings": d_report.warnings + h_report.warnings,
        "graduation_queue": doc.get("graduation_queue") or [],
        "pruned_dead": prune_dead,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if (d_report.ok and h_report.ok) else 1


def cmd_validate(root: Path, *, strict: bool = False) -> int:
    root = wt.resolve_root(root)
    sdir = wt.state_dir(root)
    handoff = _load_json(sdir / wt.HANDOFF_FILE)
    if handoff is None:
        print(f"FAIL: missing {sdir / wt.HANDOFF_FILE}")
        return 1
    current_wt = wt.capture_worktree(root)
    h_rep = schema.validate_handoff(
        root, handoff, current_worktree_digest=current_wt.get("worktree_digest")
    )
    doc = _load_json(sdir / wt.PROJECT_DOC_FILE)
    d_rep = schema.validate_project_doc(root, doc) if doc is not None else schema.ValidationReport()
    for e in h_rep.errors + d_rep.errors:
        print(f"ERROR: {e}")
    for w in h_rep.warnings + d_rep.warnings:
        print(f"WARNING: {w}")
    code = 1 if (h_rep.exit_code(strict=strict) or d_rep.exit_code(strict=strict)) else 0
    print(f"{'PASS' if code == 0 else 'FAIL'}: {sdir / wt.HANDOFF_FILE}")
    return code


def cmd_inspect(root: Path) -> int:
    """Backwards-compatible lightweight read-only inspect summary."""
    return cmd_harvest(root, None)


def main(argv: list[str] | None = None) -> int:
    schema.use_utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)

    p_harvest = sub.add_parser("harvest", help="Harvest deterministic workspace + transcript facts")
    p_harvest.add_argument("--root", type=Path, default=Path("."))
    p_harvest.add_argument("--transcript", type=Path, default=None)

    p_commit = sub.add_parser("commit", help="Merge typed delta, run hard gates, save atomically")
    p_commit.add_argument("--root", type=Path, default=Path("."))
    p_commit.add_argument("--delta", type=str, default=None)
    p_commit.add_argument("--preview", action="store_true")
    p_commit.add_argument("--strict", action="store_true")
    p_commit.add_argument("--prune-dead", action="store_true")

    p_resume = sub.add_parser("resume", help="Emit single-command AI cold-start boot packet")
    p_resume.add_argument("--root", type=Path, default=Path("."))
    p_resume.add_argument("--no-inline-preread", action="store_true")
    p_resume.add_argument("--no-probes", action="store_true")

    p_audit = sub.add_parser("audit-docs", help="Audit AI project-doc.json and graduation queue")
    p_audit.add_argument("--root", type=Path, default=Path("."))
    p_audit.add_argument("--prune-dead", action="store_true")

    p_val = sub.add_parser("validate", help="Validate saved handoff.json and project-doc.json")
    p_val.add_argument("--root", type=Path, default=Path("."))
    p_val.add_argument("--strict", action="store_true")

    p_insp = sub.add_parser("inspect", help="Read-only alias for harvest without transcript")
    p_insp.add_argument("--root", type=Path, default=Path("."))

    args = parser.parse_args(argv)
    try:
        if args.mode == "harvest":
            return cmd_harvest(args.root, args.transcript)
        if args.mode == "commit":
            return cmd_commit(
                args.root,
                args.delta,
                preview=args.preview,
                strict=args.strict,
                prune_dead=args.prune_dead,
            )
        if args.mode == "resume":
            return cmd_resume(
                args.root,
                inline_preread=not args.no_inline_preread,
                run_probes=not args.no_probes,
            )
        if args.mode == "audit-docs":
            return cmd_audit_docs(args.root, prune_dead=args.prune_dead)
        if args.mode == "validate":
            return cmd_validate(args.root, strict=args.strict)
        return cmd_inspect(args.root)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"FAIL: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
