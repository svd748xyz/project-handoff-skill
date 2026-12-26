#!/usr/bin/env python3
"""project-handoff v4 CLI: harvest, typed delta commit, cold boot resume, and doc hygiene."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any

import checkpoint_store as store
import evidence_cache as evidence
import handoff_schema as schema
from checkpoint_store import atomic_write_bytes as _atomic_write_bytes
import transcript_harvester as harvester
import worktree_tracker as wt

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_SERVER_VERIFICATION_KEYS = (
    "transcript_check_id",
    "transcript_latest_exit_code",
    "transcript_contradicted",
    "stale_reasons",
)
_RESET_VERIFICATION_KEYS = (
    "checked_at",
    "edited_after_check",
    "files_edited_after",
    "grounding",
)
_GRADUATION_ENFORCEMENTS = {"lint_candidate", "test_candidate", "type_candidate"}
_MERGE_SPECS = (
    ("constraints", "all", {"source": "user", "enforcement": "irreducible"}),
    ("decisions", "all", {"scope": "task", "status": "active", "affected_paths": []}),
    ("work", "all", {"files": []}),
    ("pitfalls", "all", {"scope": "task", "enforcement": "irreducible"}),
    ("open", "all", {"blocks_next": False}),
)

_PARSER: argparse.ArgumentParser | None = None


def _open_workspace(root: Path) -> tuple[Path, Path, store.Checkpoint, dict[str, Any]]:
    resolved = wt.resolve_root(root)
    sd = wt.state_dir(resolved)
    state = store.load(sd)
    current = wt.capture_worktree(
        resolved, prev_snapshot=state.snapshot, snapshot_mtime_ns=state.snapshot_mtime,
    )
    return resolved, sd, state, current


def _remove_consumed_delta(path: Path, original: bytes, identity: tuple[int, int]) -> str | None:
    """Move before unlinking so a concurrent replacement is never blindly deleted."""
    moved = path.with_name(f".delta.{uuid.uuid4().hex}.json")
    try:
        if store.read_bytes(path) != original:
            return "DRAFT_CHANGED: a different delta was left untouched"
        os.replace(path, moved)
        st = moved.stat()
        if (st.st_ino, st.st_mtime_ns) == identity and moved.read_bytes() == original:
            moved.unlink()
            return None
        # Restore without clobbering another writer's even newer draft.
        os.link(moved, path)
        moved.unlink()
        return "DRAFT_CHANGED: retained the newer delta"
    except (OSError, store.StateError):
        retained = moved.name if moved.exists() else path.name
        return f"DRAFT_RETAINED: check {retained} before retrying"


def _needs_worktree(handoff: dict[str, Any] | None) -> bool:
    if not isinstance(handoff, dict):
        return False
    vers = handoff.get("verifications")
    if not isinstance(vers, list):
        return False
    for item in vers:
        if (
            isinstance(item, dict)
            and item.get("status") == "verified"
            and isinstance(item.get("watched_hashes"), dict)
            and "__worktree__" in item["watched_hashes"]
        ):
            return True
    return False


def _infer_role(cmd: str) -> str:
    lowered = cmd.casefold()
    role_keywords = (
        ("verify", ("verify",)),
        ("lint", ("lint", "audit")),
        ("test", ("test", "pytest", "unittest")),
        ("build", ("build",)),
        ("sync", ("sync",)),
        ("package", ("package", "pack")),
    )
    for role, keywords in role_keywords:
        if any(kw in lowered for kw in keywords):
            return role
    return "other"


def _cmd_id(cmd: str) -> str:
    slug = _SLUG_RE.sub("_", harvester.normalize_cmd(cmd))[:36].strip("_") or "custom"
    return f"cmd_{slug}"


def _build_graduation_queue(handoff: dict[str, Any]) -> list[dict[str, Any]]:
    queue: list[dict[str, Any]] = []
    for section, source in (("pitfalls", "pitfall"), ("constraints", "constraint")):
        for item in handoff.get(section) or ():
            if not isinstance(item, dict) or not item.get("id"):
                continue
            enf = item.get("enforcement", "irreducible")
            cc = schema.safe_int(item.get("carry_count", 0))
            eligible = (isinstance(enf, str) and enf in _GRADUATION_ENFORCEMENTS) or (
                cc >= 2 and (source == "pitfall" or not item.get("long_running"))
            )
            if eligible:
                if source == "pitfall":
                    summary = f"{item.get('symptom', '')} -> {item.get('avoid', '')}"
                else:
                    summary = str(item.get("rule", ""))
                queue.append(
                    {
                        "from_id": item["id"],
                        "source": source,
                        "enforcement": enf,
                        "carry_count": cc,
                        "summary": summary[:160],
                    }
                )
    return queue


def _merge_id_items(
    prev: list[dict[str, Any]],
    ups: Any,
    ress: Any,
    *,
    carry_mode: str = "all",
    section_defaults: dict[str, Any] | None = None,
    errors: list[str] | None = None,
    section: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    local_errors: list[str] = []
    sink = errors if errors is not None else local_errors
    sec = section or "items"

    if ress is not None and not isinstance(ress, list):
        sink.append(f"resolve.{sec} must be a list")
        ress = []
    if ups is not None and not isinstance(ups, list):
        sink.append(f"upsert.{sec} must be a list")
        ups = []

    resolved_ids: set[str] = set()
    resolved_records: list[dict[str, Any]] = []
    for idx, rec in enumerate(ress or ()):
        if isinstance(rec, str) and rec.strip():
            rid = rec.strip()
            resolved_ids.add(rid)
            resolved_records.append({"id": rid})
        elif isinstance(rec, dict) and str(rec.get("id", "")).strip():
            rid = str(rec["id"]).strip()
            resolved_ids.add(rid)
            resolved_records.append(dict(rec))
        else:
            sink.append(f"resolve.{sec}[{idx}] missing id")

    upsert_map: dict[str, dict[str, Any]] = {}
    upsert_order: list[str] = []
    for idx, upd in enumerate(ups or ()):
        if not isinstance(upd, dict):
            sink.append(f"upsert.{sec}[{idx}] must be an object")
            continue
        uid = str(upd.get("id", "")).strip()
        if not uid:
            sink.append(f"upsert.{sec}[{idx}].id empty")
            continue
        if uid in upsert_map:
            sink.append(f"duplicate ID {uid!r} in upsert.{sec}")
            continue
        upsert_map[uid] = {**upd, "id": uid}
        upsert_order.append(uid)

    if errors is None and local_errors:
        raise ValueError("; ".join(local_errors))

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    defaults = section_defaults or {}

    for old in prev if isinstance(prev, list) else ():
        if not isinstance(old, dict) or not str(old.get("id", "")).strip():
            continue
        oid = str(old["id"]).strip()
        if oid in resolved_ids:
            orig_text = old.get("rule") or old.get("avoid") or old.get("choice") or ""
            for rec in resolved_records:
                if str(rec.get("id")) == oid:
                    rec.setdefault("original_rule", orig_text)
            continue
        if carry_mode == "unverified_only" and old.get("status") == "verified" and oid not in upsert_map:
            continue
        merged = {**defaults, **old, **upsert_map[oid]} if oid in upsert_map else dict(old)
        merged["carry_count"] = schema.safe_int(old.get("carry_count", 0)) + 1
        out.append(merged)
        seen.add(oid)

    for uid in upsert_order:
        if uid not in seen and uid not in resolved_ids:
            fresh = {**defaults, **upsert_map[uid]}
            fresh.setdefault("carry_count", 0)
            out.append(fresh)
            seen.add(uid)

    return out, resolved_records


def _list_field(obj: dict[str, Any], key: str) -> list[Any]:
    val = obj.get(key)
    return val if isinstance(val, list) else []


def _sync_project_doc(
    root: Path,
    prev: dict[str, Any] | None,
    handoff: dict[str, Any],
    doc_delta_in: dict[str, Any] | None,
    *,
    resolved_constraints: list[dict[str, Any]],
    resolved_pitfalls: list[dict[str, Any]],
    resolved_decisions: list[dict[str, Any]],
    prune_dead: bool = False,
    root_rules: list[str] | None = None,
) -> dict[str, Any]:
    base = dict(prev) if isinstance(prev, dict) else {}
    doc_delta = doc_delta_in if isinstance(doc_delta_in, dict) else {}
    rules = root_rules if root_rules is not None else schema.root_rule_files(root)

    cmd_map: dict[str, dict[str, Any]] = {}
    for cmd_item in _list_field(base, "commands"):
        if isinstance(cmd_item, dict) and cmd_item.get("cmd"):
            cmd_map[harvester.normalize_cmd(str(cmd_item["cmd"]))] = dict(cmd_item)

    for ver in _list_field(handoff, "verifications"):
        if (
            isinstance(ver, dict)
            and ver.get("status") == "verified"
            and ver.get("freshness") == "valid"
            and ver.get("grounding") in ("recorded", "transcript")
            and ver.get("cmd")
            and type(ver.get("exit_code")) is int
            and ver["exit_code"] == 0
        ):
            cmd_str = str(ver["cmd"])
            norm = harvester.normalize_cmd(cmd_str)
            existing = cmd_map.get(norm, {})
            cmd_map[norm] = {
                "id": existing.get("id") or _cmd_id(cmd_str),
                "role": existing.get("role") or _infer_role(cmd_str),
                "cmd": cmd_str,
                "last_exit_code": 0,
                "last_verified_at": ver.get("checked_at") or schema.now_iso(),
                "grounding": ver.get("grounding", "self_reported"),
            }

    for cmd_item in _list_field(doc_delta, "commands"):
        if isinstance(cmd_item, dict) and cmd_item.get("cmd"):
            cmd_str = str(cmd_item["cmd"])
            norm = harvester.normalize_cmd(cmd_str)
            merged_cmd = {**cmd_map.get(norm, {}), **cmd_item}
            merged_cmd.setdefault("id", _cmd_id(cmd_str))
            merged_cmd.setdefault("role", _infer_role(cmd_str))
            cmd_map[norm] = merged_cmd

    dropped_cmds = set(_list_field(doc_delta, "drop_commands"))
    commands = [
        c
        for c in cmd_map.values()
        if c.get("id") not in dropped_cmds and c.get("cmd") not in dropped_cmds
    ]

    mod_map: dict[str, dict[str, Any]] = {}
    for mod in _list_field(base, "modules"):
        if isinstance(mod, dict) and mod.get("path"):
            mod_map[wt.norm_rel(str(mod["path"]))] = dict(mod)
    for mod in _list_field(doc_delta, "modules"):
        if isinstance(mod, dict) and mod.get("path"):
            norm_p = wt.norm_rel(str(mod["path"]))
            mod_map[norm_p] = {
                "path": norm_p,
                "role": str(mod.get("role", "")).strip(),
                "status": "valid",
            }
    for drop_p in _list_field(doc_delta, "drop_modules"):
        mod_map.pop(wt.norm_rel(str(drop_p)), None)

    modules: list[dict[str, Any]] = []
    for norm_p, mod in sorted(mod_map.items()):
        res, err = wt.safe_resolve_child(root, norm_p)
        exists = res is not None and not err and res.exists()
        if exists or not prune_dead:
            modules.append({**mod, "status": "valid" if exists else "missing"})

    inv_map: dict[str, dict[str, Any]] = {}
    for src_list in (_list_field(base, "invariants"), _list_field(doc_delta, "invariants")):
        for inv in src_list:
            if isinstance(inv, dict) and inv.get("id"):
                inv_map[str(inv["id"])] = dict(inv)
    for drop_id in _list_field(doc_delta, "drop_invariants"):
        inv_map.pop(str(drop_id), None)

    for rec in resolved_constraints + resolved_pitfalls:
        grad_to = str(rec.get("graduated_to", "")).strip()
        if grad_to:
            iid = f"INV_{rec['id']}"
            inv_map[iid] = {
                "id": iid,
                "rule": str(
                    rec.get("rule") or rec.get("original_rule") or f"Graduated from {rec['id']}"
                ),
                "enforcement": "code",
                "enforced_by": grad_to,
            }

    invariants: list[dict[str, Any]] = []
    for inv in inv_map.values():
        enforced_by = str(inv.get("enforced_by", "")).strip()
        if not enforced_by:
            inv_ok = True
        else:
            res, err = wt.safe_resolve_child(root, schema.extract_enforcer_path(enforced_by))
            inv_ok = res is not None and not err and res.exists()
        invariants.append({**inv, "status": "valid" if inv_ok else "broken_enforcer"})

    dec_map: dict[str, dict[str, Any]] = {}
    for dec in _list_field(base, "decisions"):
        if isinstance(dec, dict) and dec.get("id"):
            dec_map[str(dec["id"])] = dict(dec)
    for dec in _list_field(handoff, "decisions"):
        if isinstance(dec, dict) and dec.get("scope") == "repo" and dec.get("id"):
            did = str(dec["id"])
            if dec.get("status", "active") == "active":
                dec_map[did] = {
                    "id": dec["id"],
                    "choice": dec.get("choice", ""),
                    "why": dec.get("why", ""),
                    "affected_paths": dec.get("affected_paths") or [],
                }
            else:
                dec_map.pop(did, None)

    drop_dec_ids = [rd.get("id") for rd in resolved_decisions if rd.get("id")] + _list_field(
        doc_delta, "drop_decisions"
    )
    for drop_id in drop_dec_ids:
        dec_map.pop(str(drop_id), None)

    decisions: list[dict[str, Any]] = []
    for dec in dec_map.values():
        affected = _list_field(dec, "affected_paths")
        if not affected:
            alive = True
        else:
            alive = any(
                (pr := wt.safe_resolve_child(root, str(p)))[0] is not None
                and not pr[1]
                and pr[0].exists()
                for p in affected
            )
        if alive or not prune_dead:
            decisions.append({**dec, "status": "valid" if alive else "obsolete_paths_missing"})

    return {
        "schema": schema.PROJECT_DOC_SCHEMA_VERSION,
        "updated_at": schema.now_iso(),
        "root_rules_files": rules,
        "commands": commands,
        "modules": modules,
        "invariants": invariants,
        "decisions": decisions,
        "graduation_queue": _build_graduation_queue(handoff),
    }


def _storage_notices(root: Path, workspace: dict[str, Any]) -> list[str]:
    if not workspace.get("is_git"):
        return []
    paths = [f"{wt.STATE_DIR}/{name}" for name in (
        *store.GROUP, wt.EVIDENCE_CACHE_FILE, wt.DELTA_FILE, store.LOCK, store.JOURNAL,
    )]
    result = wt.git_run(root, "check-ignore", "--", *paths)
    if result.returncode not in {0, 1}:
        return ["GIT_VISIBILITY_UNKNOWN: check whether local handoff state can be staged"]
    if set(paths).difference(result.stdout.splitlines()):
        return ["GIT_VISIBLE_STATE: some .agent-handoff files may be staged. "
                "Consider a local .git/info/exclude entry if the state should stay private."]
    return []


def cmd_harvest(root: Path, transcript: Path | None) -> int:
    resolved, sd, state, cwt = _open_workspace(root)
    prev_h, prev_doc, prev_snap = state.handoff, state.doc, state.snapshot
    legacy = wt.parse_legacy_markdown(resolved / wt.LEGACY_HANDOFF_NAME) if prev_h is None else None
    prev_meta = (prev_h or {}).get("meta") or {}

    drift = wt.diff_worktree(
        resolved,
        cwt,
        prev_snap,
        prev_head=prev_meta.get("head_sha") or (legacy or {}).get("meta", {}).get("source-revision"),
        prev_branch=prev_meta.get("branch") or (legacy or {}).get("meta", {}).get("branch"),
        prev_scope=prev_meta.get("scope_path") if prev_h else None,
    )

    tr_data: dict[str, Any] = {
        "transcript_harvested": False,
        "observed_checks": [],
        "failure_to_fix_traces": [],
        "user_directives": [],
        "edited_files_observed": [],
    }
    cache = evidence.load(sd, state.revision) if transcript is None else None
    if transcript is not None:
        harvested = harvester.harvest_transcript(transcript, root=resolved)
        cache = evidence.save(sd, state.revision, transcript=harvested)
        tr_data = {k: v for k, v in harvested.items() if k != "all_observed_checks_for_cache"}
        if harvested["unparsed_wrappers"] or harvested["checks_without_exit_code"]:
            tr_data["coverage_note"] = (
                "Some calls could not be paired with an exit code. Use record-check for "
                "authorized reruns or leave the work implemented_unverified."
            )
    if cache is not None:
        tr_data["cached_checks"] = len(cache["observed_checks"])
        tr_data["recorded_checks"] = [
            {k: c.get(k) for k in ("check_id", "cmd", "exit_code", "timestamp")}
            for c in cache["observed_checks"] if c.get("recorded")
        ][-12:]

    output = {
        "base_revision": state.revision,
        "evidence_id": (cache or {}).get("evidence_id"),
        "project_root": str(resolved),
        "root_rules_files": schema.root_rule_files(resolved),
        "has_previous_handoff": prev_h is not None,
        "notices": _storage_notices(resolved, cwt) if prev_h is None else [],
        "previous_handoff": prev_h,
        "previous_project_doc": prev_doc,
        "legacy_markdown_handoff": legacy,
        "workspace": {
            "branch": cwt["branch"],
            "head_sha": cwt["head_sha"],
            "scope_path": cwt["scope_path"],
            "working_tree_state": cwt["working_tree_state"],
            "worktree_digest": cwt["worktree_digest"],
            "delta_since_previous": drift,
        },
        "transcript": tr_data,
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def cmd_commit(
    root: Path,
    delta_path: str | None,
    *,
    preview: bool = False,
    strict: bool = False,
    prune_dead: bool = False,
    as_json: bool = False,
) -> int:
    resolved, sd, state, cwt = _open_workspace(root)
    prev_h, prev_doc, prev_snap = state.handoff, state.doc, state.snapshot
    default_delta = sd / wt.DELTA_FILE
    used_default = delta_path is None

    draft_identity = None
    draft_bytes = b""
    if delta_path == "-":
        raw = (sys.stdin.buffer.read().decode("utf-8-sig") if hasattr(sys.stdin, "buffer")
               else sys.stdin.read())
    else:
        src = default_delta if used_default else Path(delta_path).expanduser().resolve()
        if not src.is_file():
            raise ValueError(f"delta file not found: {src}")
        if used_default:
            stat = src.stat()
            draft_identity = (stat.st_ino, stat.st_mtime_ns)
            draft_bytes = store.read_bytes(src) or b""
        else:
            draft_bytes = src.read_bytes()
        raw = draft_bytes.decode("utf-8-sig")

    try:
        delta = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"delta is not valid JSON: {exc}") from exc
    if not isinstance(delta, dict):
        raise ValueError("delta root must be a JSON object")

    if delta.get("base_revision", state.revision) != state.revision:
        raise store.StateError("REVISION_CONFLICT: harvest again and rebase the delta")
    ev_cache = evidence.load(sd, state.revision)
    evidence_id = (ev_cache or {}).get("evidence_id")
    if delta.get("evidence_id", evidence_id) != evidence_id:
        raise store.StateError("EVIDENCE_CONFLICT: command observations changed. Inspect again.")
    prev_meta = (prev_h or {}).get("meta") or {}

    drift = wt.diff_worktree(
        resolved,
        cwt,
        prev_snap,
        prev_head=prev_meta.get("head_sha"),
        prev_branch=prev_meta.get("branch"),
        prev_scope=prev_meta.get("scope_path") if prev_h else None,
    )

    delta_errors = [
        f"delta.{field} must be an object"
        for field in ("upsert", "resolve", "goal", "next", "project_doc")
        if delta.get(field) is not None and not isinstance(delta[field], dict)
    ]
    doc_delta = delta.get("project_doc")
    if isinstance(doc_delta, dict):
        for field in ("drop_commands", "drop_modules", "drop_invariants", "drop_decisions"):
            items = doc_delta.get(field, [])
            if not isinstance(items, list) or not all(isinstance(v, str) and v.strip() for v in items):
                raise ValueError(f"project_doc.{field} requires a list of strings")
        for field, key in (("commands", "cmd"), ("modules", "path"), ("invariants", "id")):
            items = doc_delta.get(field, [])
            if not isinstance(items, list) or not all(isinstance(v, dict) and
                isinstance(v.get(key), str) and v[key].strip() for v in items):
                raise ValueError(f"project_doc.{field} requires objects with a {key}")
    upsert = delta["upsert"] if isinstance(delta.get("upsert"), dict) else {}
    resolve = delta["resolve"] if isinstance(delta.get("resolve"), dict) else {}
    prev_obj = prev_h or {}

    merged: dict[str, list[dict[str, Any]]] = {}
    resolved_recs: dict[str, list[dict[str, Any]]] = {}
    for sec, carry_mode, defaults in _MERGE_SPECS:
        merged[sec], resolved_recs[sec] = _merge_id_items(
            prev_obj.get(sec) or [],
            upsert.get(sec),
            resolve.get(sec),
            carry_mode=carry_mode,
            section_defaults=defaults,
            errors=delta_errors,
            section=sec,
        )

    raw_prev_vers = prev_obj.get("verifications") or []
    raw_up_vers = upsert.get("verifications")
    up_ver_map = {
        str(item["id"]).strip(): item
        for item in (raw_up_vers if isinstance(raw_up_vers, list) else ())
        if isinstance(item, dict) and str(item.get("id", "")).strip()
    }
    prev_ver_ids = {
        str(item["id"]).strip()
        for item in raw_prev_vers
        if isinstance(item, dict) and str(item.get("id", "")).strip()
    }
    verifications, _ = _merge_id_items(
        raw_prev_vers,
        raw_up_vers,
        resolve.get("verifications"),
        section_defaults={"status": "verified"},
        errors=delta_errors,
        section="verifications",
    )

    obs_checks = (ev_cache or {}).get("observed_checks") or []
    tr_harvested = bool((ev_cache or {}).get("transcript_harvested"))
    touched = sorted(
        set(drift["dirty_added"])
        | set(drift["dirty_modified"])
        | set(drift["committed_files_since_prev"])
    )[:10]
    freshness_map: dict[str, tuple[str, list[str]]] = {}
    cur_files = cwt.get("files") or {}

    extra_warnings: list[str] = []
    for ver in verifications:
        vid = str(ver.get("id", "")).strip()
        if vid in up_ver_map or vid not in prev_ver_ids:
            fresh_input = up_ver_map.get(vid) or {}
            for key in _SERVER_VERIFICATION_KEYS:
                ver.pop(key, None)
            for key in _RESET_VERIFICATION_KEYS:
                if key not in fresh_input:
                    ver.pop(key, None)

            if "cmd" in fresh_input and "status" not in fresh_input:
                ver["status"] = "verified"
            recorded_hashes: dict[str, str] = {}
            declared_grounding = fresh_input.get("grounding")
            if declared_grounding in ("inherited", "transcript", "recorded", "live_probe"):
                delta_errors.append(
                    f"verifications[{vid}] cannot self-declare grounding={declared_grounding!r}"
                )

            ver.setdefault("checked_at", schema.now_iso())
            cmd = str(ver.get("cmd", "")).strip()
            if ver.get("grounding") == "external_manual" and cmd:
                delta_errors.append(f"verifications[{vid}] manual evidence cannot attest a command")
            if tr_harvested and cmd and ver.get("grounding") != "external_manual":
                matched = harvester.match_command_in_checks(cmd, obs_checks)
                if matched is not None:
                    matched_ec = matched.get("exit_code")
                    ver["transcript_latest_exit_code"] = matched_ec
                    if type(matched_ec) is int and matched_ec == 0:
                        ver["transcript_check_id"] = matched["check_id"]
                        ver["grounding"] = "recorded" if matched.get("recorded") else "transcript"
                        ver["exit_code"] = 0
                        if matched.get("recorded") and matched.get("watched_hashes"):
                            recorded_hashes = matched["watched_hashes"]
                            requested = fresh_input.get("watched_paths")
                            if isinstance(requested, list) and {
                                wt.norm_rel(str(p)) for p in requested
                            } != set(recorded_hashes):
                                delta_errors.append(f"verifications[{vid}] differs from recorded --watch paths")
                            ver["watched_paths"] = list(recorded_hashes)
                        if matched.get("timestamp"):
                            ver["checked_at"] = matched["timestamp"]
                        if matched.get("edited_after_check"):
                            after_files = matched.get("files_edited_after") or []
                            wp = ver.get("watched_paths")
                            if isinstance(wp, list) and wp:
                                watched_norm = {wt.norm_rel(str(p)) for p in wp}
                                overlap = [
                                    f for f in after_files if any(
                                        p == "." or wt.norm_rel(f) == p or wt.norm_rel(f).startswith(p + "/")
                                        for p in watched_norm
                                    )
                                ]
                                if overlap:
                                    ver["edited_after_check"] = True
                                    ver["files_edited_after"] = overlap
                            else:
                                ver["edited_after_check"] = True
                                ver["files_edited_after"] = after_files
                    else:
                        ver["transcript_contradicted"] = True
            else:
                ver.setdefault("grounding", "self_reported")

            wp = ver.get("watched_paths")
            has_wp = isinstance(wp, list) and bool(wp)
            if wp is not None and (not isinstance(wp, list) or not all(
                    isinstance(p, str) and p.strip() for p in wp)):
                delta_errors.append(f"verifications[{vid}].watched_paths must be a list of paths")
            if has_wp:
                targets = [str(p) for p in wp]
            elif ver.get("inspected_path"):
                targets = [str(ver["inspected_path"])]
            elif ver.get("grounding") == "external_manual":
                targets = []
                for path in _list_field(ver, "inspected_artifacts"):
                    if not isinstance(path, str):
                        continue
                    local, err = wt.safe_resolve_child(resolved, path)
                    if local is not None and not err and local.is_file():
                        targets.append(path)
            else:
                targets = touched

            watched_hashes: dict[str, str] = {}
            if not has_wp and not ver.get("inspected_path") and cwt.get("is_git"):
                watched_hashes["__worktree__"] = cwt["worktree_digest"]
            for target in targets:
                norm_t = wt.norm_rel(target)
                if norm_t in cur_files and not has_wp and not ver.get("inspected_path"):
                    watched_hashes[norm_t] = cur_files[norm_t].get("digest", "missing")
                else:
                    res, err = wt.safe_resolve_child(resolved, target)
                    if res is not None and not err:
                        fp = wt.file_fingerprint(res)
                        if fp["kind"] == "error" or (has_wp and fp["kind"] == "missing" and norm_t not in cur_files):
                            delta_errors.append(f"verifications[{vid}] cannot watch {target!r}")
                        watched_hashes[norm_t] = fp["digest"]
                    else:
                        delta_errors.append(f"verifications[{vid}] invalid watch: {err}")
            # Preserve what actually passed, even if the file changed before this commit.
            ver["watched_hashes"] = recorded_hashes or watched_hashes
        elif tr_harvested and ver.get("cmd"):
            latest = harvester.match_command_in_checks(str(ver["cmd"]), obs_checks)
            if latest is not None and latest.get("exit_code") != 0:
                ver["transcript_contradicted"] = True
                ver["transcript_latest_exit_code"] = latest.get("exit_code")
                ver["status"] = "stale"
                extra_warnings.append(f"STALE_CHECK: {vid} was contradicted by a later result")

        if (ver.get("status") == "verified" and ver.get("cmd")
                and ver.get("grounding") in ("self_reported", "inherited")
                and type(ver.get("exit_code")) is int and ver["exit_code"] == 0
                and str(ver.get("evidence", "")).strip()
                and not schema.WEAK_EVIDENCE_RE.match(str(ver["evidence"]).strip())
                and not (tr_harvested and vid in up_ver_map)):
            ver["status"] = "implemented_unverified"
            extra_warnings.append(f"UNOBSERVED_CHECK: {vid} needs a transcript or record-check")

        freshness, reasons = schema.check_watched_freshness(
            resolved,
            ver,
            current_worktree_digest=cwt.get("worktree_digest"),
            current_files=cur_files,
        )
        freshness_map[vid] = (freshness, reasons)
        ver["freshness"] = freshness
        if freshness == "stale":
            ver["stale_reasons"] = reasons
        else:
            ver.pop("stale_reasons", None)

    for work in merged["work"]:
        ids = work.get("verification_ids")
        if ids is not None and (not isinstance(ids, list)
                                or not all(isinstance(i, str) and i for i in ids)):
            delta_errors.append(f"work[{work['id']}].verification_ids must be a list of IDs")
    extra_warnings.extend(schema.reconcile_work(merged["work"], verifications))
    updated_work = {str(w.get("id", "")).strip() for w in _list_field(upsert, "work")
                    if isinstance(w, dict)}
    merged["work"] = [w for w in merged["work"]
                      if w.get("status") != "verified" or w["id"] in updated_work]

    goal = {
        "scope_changes": [],
        **(prev_obj.get("goal") or {}),
        **(delta["goal"] if isinstance(delta.get("goal"), dict) else {}),
    }
    nxt = {
        "preconditions": [],
        "preread": [],
        "remaining_steps": [],
        **(prev_obj.get("next") or {}),
        **(delta["next"] if isinstance(delta.get("next"), dict) else {}),
    }

    preread_infos: dict[int, dict[str, Any]] = {}
    if isinstance(nxt.get("preread"), list):
        enriched: list[Any] = []
        for idx, pr in enumerate(nxt["preread"]):
            if not isinstance(pr, dict):
                enriched.append(pr)
                continue
            item = dict(pr)
            raw_path = str(pr.get("path", ""))
            info = wt.read_slice_info(resolved, raw_path, item.get("lines"))
            preread_infos[idx] = info
            item["path"] = wt.norm_rel(raw_path)
            if info["status"] == "ok":
                item["slice_sha256"] = info["slice_sha256"]
                item["total_lines"] = info["total_lines"]
            enriched.append(item)
        nxt["preread"] = enriched

    session_delta: dict[str, Any] = {
        "commits": drift["commits_since_prev"][:10],
        "added": drift["dirty_added"][:15],
        "modified": drift["dirty_modified"][:15],
        "deleted": drift["dirty_deleted"][:15],
        "cleared": drift["dirty_removed"][:15],
        "unchanged_preexisting_dirty": drift["unchanged_preexisting_dirty_count"],
    }
    if len(drift["dirty_added"]) > 15:
        session_delta["added_more"] = len(drift["dirty_added"]) - 15
    if len(drift["dirty_modified"]) > 15:
        session_delta["modified_more"] = len(drift["dirty_modified"]) - 15

    composed = {
        "meta": {
            "schema": schema.HANDOFF_SCHEMA_VERSION,
            "checkpoint_version": 1,
            "updated_at": schema.now_iso(),
            "session_scope": str(
                delta.get("session_scope") or prev_meta.get("session_scope") or ""
            ).strip(),
            "branch": cwt["branch"],
            "head_sha": cwt["head_sha"],
            "scope_path": cwt["scope_path"],
            "working_tree_state": cwt["working_tree_state"],
            "worktree_digest": cwt["worktree_digest"],
            "session_delta": session_delta,
        },
        "goal": goal,
        **merged,
        "verifications": verifications,
        "next": nxt,
    }

    deleted_paths = (
        set(drift["dirty_deleted"])
        | set(drift["dirty_removed"])
        | {k for k, fp in cur_files.items() if "D" in str(fp.get("xy", ""))}
    )
    root_rules, root_lines = schema.load_root_rule_lines(resolved)
    handoff_text = schema.serialize_compact(composed)
    handoff_bytes = handoff_text.encode("utf-8")
    handoff_report = schema.validate_handoff(
        resolved,
        composed,
        evidence_cache=ev_cache,
        deleted_paths=deleted_paths,
        current_worktree_digest=cwt.get("worktree_digest"),
        current_files=cur_files,
        serialized_bytes=len(handoff_bytes),
        serialized_text=handoff_text,
        preread_infos=preread_infos,
        freshness_map=freshness_map,
        root_lines=root_lines,
    )

    project_doc = _sync_project_doc(
        resolved,
        prev_doc,
        composed,
        delta.get("project_doc"),
        resolved_constraints=resolved_recs["constraints"],
        resolved_pitfalls=resolved_recs["pitfalls"],
        resolved_decisions=resolved_recs["decisions"],
        prune_dead=prune_dead,
        root_rules=root_rules,
    )
    if prev_doc and {k: v for k, v in prev_doc.items() if k != "updated_at"} == {
        k: v for k, v in project_doc.items() if k != "updated_at"
    }:
        project_doc = prev_doc
    doc_text = schema.serialize_compact(project_doc)
    doc_bytes = doc_text.encode("utf-8")
    doc_report = schema.validate_project_doc(
        resolved,
        project_doc,
        serialized_bytes=len(doc_bytes),
        serialized_text=doc_text,
    )

    errors = delta_errors + handoff_report.errors + doc_report.errors
    warnings = extra_warnings + handoff_report.warnings + doc_report.warnings
    notices = _storage_notices(resolved, cwt) if prev_h is None else []
    errors = [schema.redact_secrets(message) for message in errors]
    warnings = [schema.redact_secrets(message) for message in warnings]
    failed = bool(errors) or (strict and bool(warnings))
    sizes = {
        "handoff_bytes": len(handoff_bytes),
        "project_doc_bytes": len(doc_bytes),
        "handoff_remaining": schema.HANDOFF_MAX_BYTES - len(handoff_bytes),
        "project_doc_remaining": schema.PROJECT_DOC_MAX_BYTES - len(doc_bytes),
    }
    if preview or failed:
        label = "FAIL" if failed else "PREVIEW_OK"
        if as_json:
            print(json.dumps({"status": label, **sizes, "errors": errors, "warnings": warnings,
                              "notices": notices},
                             ensure_ascii=False))
        else:
            for err in errors:
                print(f"ERROR: {err}")
            for warn in warnings:
                print(f"WARNING: {warn}")
            print(f"{label}: handoff={len(handoff_bytes)}B project_doc={len(doc_bytes)}B "
                  f"errors={len(errors)} warnings={len(warnings)}")
        return 1 if failed else 0

    snap_body = {
        k: cwt[k]
        for k in ("branch", "head_sha", "worktree_digest", "files", "head_tree_sha", "index_mtime_ns")
        if cwt.get(k) is not None
    }
    if prev_snap is not None and {
        k: v for k, v in prev_snap.items() if k != "captured_at"
    } == snap_body:
        snapshot = prev_snap
    else:
        snapshot = {"captured_at": composed["meta"]["updated_at"], **snap_body}

    with store.writer(sd, state.revision) as prior:
        if evidence.load(sd, state.revision) != ev_cache:
            raise store.StateError("EVIDENCE_CONFLICT: observations changed during validation")
        if used_default and store.read_bytes(default_delta) != draft_bytes:
            raise store.StateError("DRAFT_CHANGED: re-read the draft before committing")
        revision = store.publish(sd, prior, {
            wt.HANDOFF_FILE: handoff_bytes,
            wt.PROJECT_DOC_FILE: doc_bytes,
            wt.SNAPSHOT_FILE: schema.serialize_compact(snapshot).encode(),
        }, write=_atomic_write_bytes)
        if draft_identity is not None:
            warning = _remove_consumed_delta(default_delta, draft_bytes, draft_identity)
            if warning:
                warnings.append(warning)

    print(json.dumps({
        "status": "SAVED",
        "revision": revision,
        "notices": notices,
        "handoff_path": str(sd / wt.HANDOFF_FILE),
        "project_doc_path": str(sd / wt.PROJECT_DOC_FILE),
        **sizes,
        "warnings": warnings,
        "graduation_queue": project_doc.get("graduation_queue") or [],
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_resume(root: Path, *, inline_preread: bool = True, run_probes: bool = True) -> int:
    resolved, sd, state, cwt = _open_workspace(root)
    handoff, project_doc, prev_snap = state.handoff, state.doc, state.snapshot

    if handoff is None:
        legacy = wt.parse_legacy_markdown(resolved / wt.LEGACY_HANDOFF_NAME)
        if legacy is not None:
            print(
                json.dumps(
                    {
                        "status": "LEGACY_MARKDOWN_FOUND",
                        "message": "Legacy 项目开发交接.md loaded.",
                        "legacy": legacy,
                        "current_workspace": {
                            "branch": cwt["branch"],
                            "head_sha": cwt["head_sha"],
                            "working_tree_state": cwt["working_tree_state"],
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        print(json.dumps({"status": "NO_HANDOFF", "root": str(resolved)}, ensure_ascii=False))
        return 1

    meta = handoff["meta"] if isinstance(handoff.get("meta"), dict) else {}
    cur_files = cwt.get("files") or {}
    drift = wt.diff_worktree(
        resolved,
        cwt,
        prev_snap,
        prev_head=meta.get("head_sha"),
        prev_branch=meta.get("branch"),
        prev_scope=meta.get("scope_path"),
    )

    live_vers: list[dict[str, Any]] = []
    linkage_checks: list[dict[str, Any]] = []
    stale_count = 0
    for ver in handoff["verifications"] if isinstance(handoff.get("verifications"), list) else ():
        if not isinstance(ver, dict):
            continue
        freshness, reasons = schema.check_watched_freshness(
            resolved,
            ver,
            current_worktree_digest=cwt.get("worktree_digest"),
            current_files=cur_files,
        )
        if freshness == "stale":
            stale_count += 1
        entry: dict[str, Any] = {
            "id": ver.get("id"),
            "claim": ver.get("claim"),
            "cmd": ver.get("cmd"),
            "status": ver.get("status"),
            "grounding": ver.get("grounding"),
            "evidence": ver.get("evidence"),
            "checked_at": ver.get("checked_at"),
            "freshness": freshness,
        }
        if reasons:
            entry["stale_reasons"] = reasons
        if (ver.get("status") == "verified" and ver.get("cmd")
                and ver.get("grounding") in (None, "self_reported", "inherited", "live_probe")):
            entry["status"] = "implemented_unverified"
            entry["freshness"] = "implemented_unverified"
        linkage_checks.append({**ver, **entry})
        live_vers.append(entry)

    nxt = handoff["next"] if isinstance(handoff.get("next"), dict) else {}
    live_preread: list[dict[str, Any]] = []
    inline_budget = 6_000
    for pr in nxt["preread"] if isinstance(nxt.get("preread"), list) else ():
        if not isinstance(pr, dict):
            continue
        rel = wt.norm_rel(str(pr.get("path", "")))
        info = wt.read_slice_info(resolved, rel, pr.get("lines"), max_inline_chars=1600,
                                  redact=schema.redact_secrets)
        entry = {"path": rel, "lines": pr.get("lines"), "reason": pr.get("reason")}
        if info["status"] != "ok":
            entry["integrity"] = info["status"].upper()
            entry["error"] = info.get("error")
        else:
            changed = bool(pr.get("slice_sha256") and info["slice_sha256"] != pr["slice_sha256"])
            entry["integrity"] = "MODIFIED_SINCE_HANDOFF" if changed else "VALID"
            entry["total_lines"] = info["total_lines"]
            if inline_preread and inline_budget > 0:
                snippet = info["text"][:inline_budget]
                entry["content"] = snippet
                inline_budget -= len(snippet)
        live_preread.append(entry)

    preconditions = nxt["preconditions"] if isinstance(nxt.get("preconditions"), list) else []
    needs_proc = run_probes and any(
        isinstance(p, dict) and p.get("kind") == "process_absent" for p in preconditions
    )
    proc_snapshot = schema._list_running_processes() if needs_proc else None
    live_probes = [
        schema.evaluate_precondition(
            resolved, p, current_worktree=cwt, process_snapshot=proc_snapshot
        )
        if run_probes
        else p
        for p in preconditions
    ]

    live_work = [dict(w) for w in handoff["work"]]
    alerts = schema.reconcile_work(live_work, linkage_checks)
    if meta.get("head_sha") != wt.NO_GIT and not cwt.get("is_git"):
        alerts.append("GIT_BASELINE_UNAVAILABLE: cannot compare the saved Git workspace")
    elif meta.get("head_sha") == wt.NO_GIT and cwt.get("is_git"):
        alerts.append("GIT_BASELINE_UNAVAILABLE: the previous handoff was outside Git")
    elif meta.get("head_sha") != cwt["head_sha"] and "unborn" in (meta.get("head_sha"), cwt["head_sha"]):
        alerts.append("HEAD_DRIFT: changed to or from an unborn branch")
    if any(fp.get("kind") == "error" for fp in cur_files.values()):
        alerts.append("INCOMPLETE_WORKTREE: unreadable dirty paths")
    if drift["scope_changed"]:
        alerts.append(f"SCOPE_DRIFT: {drift['scope_change']}")
    if drift["branch_changed"]:
        alerts.append(f"BRANCH_DRIFT: {drift.get('branch_change')}")
    if drift["head_changed"]:
        alert = f"HEAD_DRIFT: {len(drift['commits_since_prev'])} commit(s)"
        if drift["history_rewritten"]:
            alert += " [HISTORY_REWRITTEN]"
        if drift["baseline_missing"]:
            alert += " [BASELINE_MISSING]"
        alerts.append(alert)
    if drift["dirty_drift"]:
        parts = [
            f"{sym}{len(drift[key])} {label} ({', '.join(drift[key][:3])})"
            for sym, key, label in (
                ("+", "dirty_added", "added"),
                ("~", "dirty_modified", "modified"),
                ("-", "dirty_deleted", "deleted"),
            )
            if drift[key]
        ]
        if drift["dirty_removed"]:
            parts.append(f"{len(drift['dirty_removed'])} cleared")
        alerts.append("DIRTY_WORKTREE_DRIFT: " + ", ".join(parts))
    if stale_count:
        alerts.append(f"STALE_VERIFICATIONS: {stale_count}")
    broken_pr = [
        p["path"]
        for p in live_preread
        if p.get("integrity") not in {"VALID", "MODIFIED_SINCE_HANDOFF"}
    ]
    changed_pr = [p["path"] for p in live_preread if p["integrity"] == "MODIFIED_SINCE_HANDOFF"]
    if changed_pr:
        alerts.append(f"MODIFIED_PREREAD: {', '.join(changed_pr)}")
    if broken_pr:
        alerts.append(f"BROKEN_PREREAD: {', '.join(broken_pr)}")
    failed_probes = [
        p for p in live_probes if isinstance(p, dict) and p.get("passed") is False
    ]
    if failed_probes:
        alerts.append(
            "FAILED_PRECONDITIONS: "
            + ", ".join(
                f"{p.get('kind')}({p.get('target')}): {p.get('detail')}" for p in failed_probes
            )
        )

    diff_preview = ""
    if cwt.get("is_git") and drift["dirty_modified"]:
        proc = wt.git_run(
            resolved, "diff", "--no-ext-diff", "--unified=1", "--", *drift["dirty_modified"][:5]
        )
        if proc.returncode == 0 and proc.stdout.strip():
            diff_preview = schema.redact_secrets(proc.stdout.strip())[:1400]

    output = {
        "status": "DRIFT_OR_ALERT" if alerts else "READY",
        "base_revision": state.revision,
        "alerts": alerts,
        "workspace_drift": {
            "branch": cwt["branch"],
            "head_sha": cwt["head_sha"],
            "working_tree_state": cwt["working_tree_state"],
            "has_drift": drift["has_drift"],
            "commits_since_handoff": drift["commits_since_prev"],
            "dirty_added_since_handoff": drift["dirty_added"][:15],
            "dirty_modified_since_handoff": drift["dirty_modified"][:15],
            "dirty_deleted_since_handoff": drift["dirty_deleted"][:15],
            "dirty_cleared_since_handoff": drift["dirty_removed"][:15],
            "dirty_diff_preview": diff_preview,
        },
        "goal": handoff.get("goal"),
        "constraints": handoff.get("constraints"),
        "decisions": handoff.get("decisions"),
        "work": live_work,
        "pitfalls": handoff.get("pitfalls"),
        "open": handoff.get("open"),
        "verifications": live_vers,
        "next": {
            "first_action": nxt.get("first_action"),
            "acceptance": nxt.get("acceptance"),
            "preconditions": live_probes,
            "preread": live_preread,
            "remaining_steps": nxt.get("remaining_steps"),
        },
        "project_doc_summary": (
            {k: project_doc.get(k, []) for k in ("commands", "invariants", "graduation_queue")}
            if project_doc
            else None
        ),
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def cmd_audit_docs(root: Path, *, prune_dead: bool = False) -> int:
    resolved = wt.resolve_root(root)
    sd = wt.state_dir(resolved)
    state = store.load(sd)
    handoff, doc = state.handoff, state.doc
    if doc is None:
        print(json.dumps({"status": "NO_PROJECT_DOC", "path": str(sd / wt.PROJECT_DOC_FILE)}))
        return 0

    if prune_dead:
        doc = _sync_project_doc(
            resolved,
            doc,
            handoff or {},
            None,
            resolved_constraints=[],
            resolved_pitfalls=[],
            resolved_decisions=[],
            prune_dead=True,
        )

    doc_text = schema.serialize_compact(doc)
    doc_bytes = len(doc_text.encode("utf-8"))
    doc_report = schema.validate_project_doc(
        resolved, doc, serialized_bytes=doc_bytes, serialized_text=doc_text
    )

    if handoff is not None:
        cwt = _open_workspace(resolved)[3] if _needs_worktree(handoff) else {}
        handoff_report = schema.validate_handoff(
            resolved,
            handoff,
            current_worktree_digest=cwt.get("worktree_digest"),
            current_files=cwt.get("files"),
        )
    else:
        handoff_report = schema.ValidationReport()

    ok = doc_report.ok and handoff_report.ok
    if ok and prune_dead:
        with store.writer(sd, state.revision) as prior:
            store.publish(sd, prior, {wt.PROJECT_DOC_FILE: doc_text.encode()},
                          write=_atomic_write_bytes)
    print(
        json.dumps(
            {
                "status": "OK" if ok else "FAIL",
                "project_doc_bytes": doc_bytes,
                "errors": doc_report.errors + handoff_report.errors,
                "warnings": doc_report.warnings + handoff_report.warnings,
                "graduation_queue": doc.get("graduation_queue") or [],
                "pruned_dead": ok and prune_dead,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if ok else 1


def cmd_validate(root: Path, *, strict: bool = False) -> int:
    resolved = wt.resolve_root(root)
    sd = wt.state_dir(resolved)
    state = store.load(sd)
    handoff = state.handoff
    if handoff is None:
        print(f"FAIL: missing {sd / wt.HANDOFF_FILE}")
        return 1

    cwt = _open_workspace(resolved)[3] if _needs_worktree(handoff) else {}
    handoff_report = schema.validate_handoff(
        resolved,
        handoff,
        current_worktree_digest=cwt.get("worktree_digest"),
        current_files=cwt.get("files"),
    )
    doc = state.doc
    doc_report = (
        schema.validate_project_doc(resolved, doc) if doc is not None else schema.ValidationReport()
    )

    for err in handoff_report.errors + doc_report.errors:
        print(f"ERROR: {err}")
    for warn in handoff_report.warnings + doc_report.warnings:
        print(f"WARNING: {warn}")

    code = 1 if (handoff_report.exit_code(strict=strict) or doc_report.exit_code(strict=strict)) else 0
    print(f"{'PASS' if code == 0 else 'FAIL'}: {sd / wt.HANDOFF_FILE}")
    return code


def cmd_record(root: Path, command: list[str], watches: list[str]) -> int:
    rc, data = evidence.record(wt.resolve_root(root), command, watches)
    print(json.dumps(data, ensure_ascii=False))
    return rc


def cmd_recover(root: Path, apply: bool) -> int:
    action = store.recover(wt.state_dir(wt.resolve_root(root)), apply)
    print(json.dumps({"status": action, "applied": apply and action != "NO_PENDING_SAVE"}))
    return 0


def cmd_inspect(root: Path) -> int:
    return cmd_harvest(root, None)


def _get_parser() -> argparse.ArgumentParser:
    global _PARSER
    if _PARSER is None:
        parser = argparse.ArgumentParser(description=__doc__)
        sub = parser.add_subparsers(dest="mode", required=True)
        subcommands = (
            ("harvest", (("--transcript", {"type": Path, "default": None}),)),
            (
                "commit",
                (
                    ("--delta", {"type": str, "default": None}),
                    ("--preview", {"action": "store_true"}),
                    ("--json", {"action": "store_true"}),
                    ("--strict", {"action": "store_true"}),
                    ("--prune-dead", {"action": "store_true"}),
                ),
            ),
            (
                "resume",
                (
                    ("--no-inline-preread", {"action": "store_true"}),
                    ("--no-probes", {"action": "store_true"}),
                ),
            ),
            ("audit-docs", (("--prune-dead", {"action": "store_true"}),)),
            ("validate", (("--strict", {"action": "store_true"}),)),
            ("inspect", ()),
            ("record-check", (
                ("--watch", {"action": "append", "default": [], "metavar": "PATH"}),
                ("command", {"nargs": argparse.REMAINDER}),
            )),
            ("recover", (("--apply", {"action": "store_true"}),)),
        )
        for name, opts in subcommands:
            sp = sub.add_parser(name)
            sp.add_argument("--root", type=Path, default=Path("."))
            for flag, kwargs in opts:
                sp.add_argument(flag, **kwargs)
        _PARSER = parser
    return _PARSER


def main(argv: list[str] | None = None) -> int:
    schema.use_utf8_output()
    args = _get_parser().parse_args(argv)
    dispatch = {
        "harvest": lambda: cmd_harvest(args.root, args.transcript),
        "commit": lambda: cmd_commit(
            args.root,
            args.delta,
            preview=args.preview,
            strict=args.strict,
            prune_dead=args.prune_dead,
            as_json=args.json,
        ),
        "resume": lambda: cmd_resume(
            args.root,
            inline_preread=not args.no_inline_preread,
            run_probes=not args.no_probes,
        ),
        "audit-docs": lambda: cmd_audit_docs(args.root, prune_dead=args.prune_dead),
        "validate": lambda: cmd_validate(args.root, strict=args.strict),
        "inspect": lambda: cmd_inspect(args.root),
        "recover": lambda: cmd_recover(args.root, args.apply),
        "record-check": lambda: cmd_record(args.root, args.command, args.watch),
    }
    try:
        return dispatch[args.mode]()
    except (OSError, ValueError, RuntimeError) as exc:
        message = schema.redact_secrets(str(exc))
        if args.mode == "resume" and isinstance(exc, store.StateError):
            print(json.dumps({"status": "DRIFT_OR_ALERT", "alerts": [message],
                              "workspace_drift": {"has_drift": None}, "next": None,
                              "verifications": [], "work": []}, ensure_ascii=False))
            return 0
        if getattr(args, "json", False) or args.mode in {"harvest", "inspect", "recover", "record-check"}:
            print(json.dumps({"status": "FAIL", "errors": [message]}, ensure_ascii=False))
        else:
            print(f"FAIL: {message}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
