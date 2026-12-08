#!/usr/bin/env python3
"""project-handoff v4 CLI: harvest, typed delta commit, cold boot resume, and doc hygiene."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

import handoff_schema as schema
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
    ("work", "unverified_only", {"files": []}),
    ("pitfalls", "all", {"scope": "task", "enforcement": "irreducible"}),
    ("open", "all", {"blocks_next": False}),
)

_PARSER: argparse.ArgumentParser | None = None
_SNAP_CACHE: dict[str, tuple[int, int, int, dict[str, Any]]] = {}


def _load_json(path: Path) -> dict[str, Any] | None:
    try:
        with open(path, "rb") as fh:
            data = json.loads(fh.read())
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def _load_snapshot(path: Path) -> tuple[dict[str, Any] | None, int | None]:
    try:
        st = path.stat()
        key = str(path)
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        cached = _SNAP_CACHE.get(key)
        if cached is not None and cached[:3] == sig:
            return cached[3], st.st_mtime_ns
        t0 = time.time_ns()
        with open(path, "rb") as fh:
            data = json.loads(fh.read())
        if isinstance(data, dict):
            if st.st_mtime_ns < t0 - 50_000_000:
                if len(_SNAP_CACHE) > 16:
                    _SNAP_CACHE.clear()
                _SNAP_CACHE[key] = (*sig, data)
            return data, st.st_mtime_ns
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        pass
    return None, None


def _open_workspace(
    root: Path,
) -> tuple[Path, Path, dict[str, Any] | None, dict[str, Any]]:
    resolved = wt.resolve_root(root)
    sd = wt.state_dir(resolved)
    prev_snap, snap_mtime = _load_snapshot(sd / wt.SNAPSHOT_FILE)
    current = wt.capture_worktree(
        resolved,
        prev_snapshot=prev_snap,
        snapshot_mtime_ns=snap_mtime,
    )
    return resolved, sd, prev_snap, current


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


def _atomic_write_bytes(path: Path, payload: bytes, *, durable: bool = True) -> None:
    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}.{time.perf_counter_ns()}"
    done = False
    try:
        try:
            fh = open(tmp_path, "wb")
        except FileNotFoundError:
            path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(tmp_path, "wb")
        with fh:
            fh.write(payload)
            fh.flush()
            if durable:
                os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        done = True
    finally:
        if not done:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _atomic_write_json(path: Path, data: dict[str, Any], *, durable: bool = True) -> None:
    payload = schema.serialize_compact(data).encode("utf-8")
    _atomic_write_bytes(path, payload, durable=durable)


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
            eligible = enf in _GRADUATION_ENFORCEMENTS or (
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
    ][: schema.MAX_COMMANDS]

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
        "modules": modules[: schema.MAX_MODULES],
        "invariants": invariants,
        "decisions": decisions[: schema.MAX_REPO_DECISIONS],
        "graduation_queue": _build_graduation_queue(handoff),
    }


def cmd_harvest(root: Path, transcript: Path | None) -> int:
    resolved, sd, prev_snap, cwt = _open_workspace(root)
    prev_h = _load_json(sd / wt.HANDOFF_FILE)
    prev_doc = _load_json(sd / wt.PROJECT_DOC_FILE)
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
    cache_file = sd / wt.EVIDENCE_CACHE_FILE
    if transcript is not None:
        harvested = harvester.harvest_transcript(transcript, root=resolved)
        _atomic_write_json(
            cache_file,
            {
                "harvested_at": schema.now_iso(),
                "transcript_harvested": True,
                "transcript_name": harvested["transcript_name"],
                "observed_checks": harvested["all_observed_checks_for_cache"],
                "edited_files_observed": harvested["edited_files_observed"],
            },
            durable=False,
        )
        tr_data = {k: v for k, v in harvested.items() if k != "all_observed_checks_for_cache"}
    elif cache_file.exists():
        try:
            cache_file.unlink()
        except OSError:
            pass

    output = {
        "project_root": str(resolved),
        "root_rules_files": schema.root_rule_files(resolved),
        "has_previous_handoff": prev_h is not None,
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
) -> int:
    resolved, sd, prev_snap, cwt = _open_workspace(root)
    default_delta = sd / wt.DELTA_FILE
    used_default = delta_path is None

    if delta_path == "-":
        raw = sys.stdin.read()
    else:
        src = default_delta if used_default else Path(delta_path).expanduser().resolve()
        if not src.is_file():
            raise ValueError(f"delta file not found: {src}")
        raw = src.read_text(encoding="utf-8")

    try:
        delta = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"delta is not valid JSON: {exc}") from exc
    if not isinstance(delta, dict):
        raise ValueError("delta root must be a JSON object")

    prev_h = _load_json(sd / wt.HANDOFF_FILE)
    prev_doc = _load_json(sd / wt.PROJECT_DOC_FILE)
    ev_cache = _load_json(sd / wt.EVIDENCE_CACHE_FILE)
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
        for field in ("upsert", "resolve")
        if delta.get(field) is not None and not isinstance(delta[field], dict)
    ]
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

    for ver in verifications:
        vid = str(ver.get("id", "")).strip()
        if vid in up_ver_map or vid not in prev_ver_ids:
            fresh_input = up_ver_map.get(vid) or {}
            for key in _SERVER_VERIFICATION_KEYS:
                ver.pop(key, None)
            for key in _RESET_VERIFICATION_KEYS:
                if key not in fresh_input:
                    ver.pop(key, None)

            declared_grounding = fresh_input.get("grounding")
            if declared_grounding in {"inherited", "transcript"}:
                delta_errors.append(
                    f"verifications[{vid}] cannot self-declare grounding={declared_grounding!r}"
                )
            elif (
                tr_harvested
                and declared_grounding == "live_probe"
                and str(ver.get("cmd", "")).strip()
            ):
                delta_errors.append(
                    f"verifications[{vid}] cannot bypass transcript with live_probe"
                )

            ver.setdefault("checked_at", schema.now_iso())
            cmd = str(ver.get("cmd", "")).strip()
            if tr_harvested and cmd and ver.get("grounding") != "external_manual":
                matched = harvester.match_command_in_checks(cmd, obs_checks)
                if matched is not None:
                    matched_ec = matched.get("exit_code")
                    ver["transcript_latest_exit_code"] = matched_ec
                    if type(matched_ec) is int and matched_ec == 0:
                        ver["transcript_check_id"] = matched["check_id"]
                        ver["grounding"] = "transcript"
                        ver["exit_code"] = 0
                        if matched.get("timestamp"):
                            ver["checked_at"] = matched["timestamp"]
                        if matched.get("edited_after_check"):
                            after_files = matched.get("files_edited_after") or []
                            wp = ver.get("watched_paths")
                            if isinstance(wp, list) and wp:
                                watched_norm = {wt.norm_rel(str(p)) for p in wp}
                                overlap = [
                                    f for f in after_files if wt.norm_rel(f) in watched_norm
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
            if has_wp:
                targets = [str(p) for p in wp]
            elif ver.get("inspected_path"):
                targets = [str(ver["inspected_path"])]
            else:
                targets = touched

            watched_hashes: dict[str, str] = {}
            if not has_wp and not ver.get("inspected_path") and cwt.get("is_git"):
                watched_hashes["__worktree__"] = cwt["worktree_digest"]
            for target in targets:
                norm_t = wt.norm_rel(target)
                if norm_t in cur_files:
                    watched_hashes[norm_t] = cur_files[norm_t].get("digest", "missing")
                else:
                    res, err = wt.safe_resolve_child(resolved, target)
                    if res is not None and not err:
                        watched_hashes[norm_t] = wt.file_fingerprint(res).get("digest", "missing")
            ver["watched_hashes"] = watched_hashes
        elif ver.get("grounding") == "self_reported":
            ver["grounding"] = "inherited"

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
    doc_text = schema.serialize_compact(project_doc)
    doc_bytes = doc_text.encode("utf-8")
    doc_report = schema.validate_project_doc(
        resolved,
        project_doc,
        serialized_bytes=len(doc_bytes),
        serialized_text=doc_text,
    )

    errors = delta_errors + handoff_report.errors + doc_report.errors
    warnings = handoff_report.warnings + doc_report.warnings
    for err in errors:
        print(f"ERROR: {err}")
    for warn in warnings:
        print(f"WARNING: {warn}")

    failed = bool(errors) or (strict and bool(warnings))
    if preview or failed:
        label = "FAIL" if failed else "PREVIEW_OK"
        print(
            f"{label}: handoff={len(handoff_bytes)}B project_doc={len(doc_bytes)}B "
            f"errors={len(errors)} warnings={len(warnings)}"
        )
        return 1 if failed else 0

    _atomic_write_bytes(sd / wt.HANDOFF_FILE, handoff_bytes, durable=True)
    doc_changed = prev_doc is None or {
        k: v for k, v in prev_doc.items() if k != "updated_at"
    } != {k: v for k, v in project_doc.items() if k != "updated_at"}
    if doc_changed:
        _atomic_write_bytes(sd / wt.PROJECT_DOC_FILE, doc_bytes, durable=True)

    snap_body = {
        k: cwt[k]
        for k in ("branch", "head_sha", "worktree_digest", "files", "head_tree_sha", "index_mtime_ns")
        if cwt.get(k) is not None
    }
    snap_changed = prev_snap is None or {
        k: v for k, v in prev_snap.items() if k != "captured_at"
    } != snap_body
    if snap_changed:
        _atomic_write_json(
            sd / wt.SNAPSHOT_FILE,
            {"captured_at": composed["meta"]["updated_at"], **snap_body},
            durable=False,
        )

    if used_default and default_delta.is_file():
        try:
            default_delta.unlink()
        except OSError:
            pass

    print(
        json.dumps(
            {
                "status": "SAVED",
                "handoff_path": str(sd / wt.HANDOFF_FILE),
                "handoff_bytes": len(handoff_bytes),
                "project_doc_path": str(sd / wt.PROJECT_DOC_FILE),
                "project_doc_bytes": len(doc_bytes),
                "warnings": warnings,
                "graduation_queue": project_doc.get("graduation_queue") or [],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_resume(root: Path, *, inline_preread: bool = True, run_probes: bool = True) -> int:
    resolved, sd, prev_snap, cwt = _open_workspace(root)
    handoff = _load_json(sd / wt.HANDOFF_FILE)
    project_doc = _load_json(sd / wt.PROJECT_DOC_FILE)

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
        live_vers.append(entry)

    nxt = handoff["next"] if isinstance(handoff.get("next"), dict) else {}
    live_preread: list[dict[str, Any]] = []
    inline_budget = 6_000
    for pr in nxt["preread"] if isinstance(nxt.get("preread"), list) else ():
        if not isinstance(pr, dict):
            continue
        rel = wt.norm_rel(str(pr.get("path", "")))
        info = wt.read_slice_info(resolved, rel, pr.get("lines"), max_inline_chars=1600)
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

    alerts: list[str] = []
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
            resolved, "diff", "--unified=1", "--", *drift["dirty_modified"][:5]
        )
        if proc.returncode == 0 and proc.stdout.strip():
            diff_preview = schema.redact_secrets(proc.stdout.strip())[:1400]

    output = {
        "status": "DRIFT_OR_ALERT" if alerts else "READY",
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
        "work": handoff.get("work"),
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
    handoff = _load_json(sd / wt.HANDOFF_FILE)
    doc = _load_json(sd / wt.PROJECT_DOC_FILE)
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
        _atomic_write_json(sd / wt.PROJECT_DOC_FILE, doc, durable=True)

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
    print(
        json.dumps(
            {
                "status": "OK" if ok else "FAIL",
                "project_doc_bytes": doc_bytes,
                "errors": doc_report.errors + handoff_report.errors,
                "warnings": doc_report.warnings + handoff_report.warnings,
                "graduation_queue": doc.get("graduation_queue") or [],
                "pruned_dead": prune_dead,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if ok else 1


def cmd_validate(root: Path, *, strict: bool = False) -> int:
    resolved = wt.resolve_root(root)
    sd = wt.state_dir(resolved)
    handoff = _load_json(sd / wt.HANDOFF_FILE)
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
    doc = _load_json(sd / wt.PROJECT_DOC_FILE)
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
        ),
        "resume": lambda: cmd_resume(
            args.root,
            inline_preread=not args.no_inline_preread,
            run_probes=not args.no_probes,
        ),
        "audit-docs": lambda: cmd_audit_docs(args.root, prune_dead=args.prune_dead),
        "validate": lambda: cmd_validate(args.root, strict=args.strict),
        "inspect": lambda: cmd_inspect(args.root),
    }
    try:
        return dispatch[args.mode]()
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"FAIL: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
