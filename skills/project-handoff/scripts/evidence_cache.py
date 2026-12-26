"""Bind local command observations to a checkpoint, without replaying transcript text."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import checkpoint_store as store
import handoff_schema as schema
import transcript_harvester as harvester
import worktree_tracker as wt


def load(sd: Path, revision: str) -> dict[str, Any] | None:
    cache = store.read_object(sd / wt.EVIDENCE_CACHE_FILE)
    if cache is None or cache.get("base_revision", revision) != revision:
        return None
    checks = cache.get("observed_checks")
    if (cache.get("transcript_harvested") is not True or not isinstance(checks, list)
            or not all(isinstance(c, dict) and isinstance(c.get("normalized_cmd"), str)
                       and isinstance(c.get("check_id"), str)
                       and isinstance(c.get("watched_hashes", {}), dict)
                       and all(isinstance(v, str) for v in c.get("watched_hashes", {}).values())
                       and isinstance(c.get("files_edited_after", []), list)
                       and all(isinstance(v, str) for v in c.get("files_edited_after", []))
                       for c in checks)):
        raise store.StateError("STATE_CORRUPT: invalid evidence.cache.json. Re-harvest the transcript.")
    return cache


def _sort_time(check: dict[str, Any]) -> float:
    ts = schema.parse_iso_timestamp(str(check.get("timestamp", "")))
    return ts.timestamp() if ts is not None else 0.0


def combine(revision: str, previous: dict[str, Any] | None,
            transcript: dict[str, Any] | None = None,
            recorded: dict[str, Any] | None = None) -> dict[str, Any]:
    cache = dict(previous or {})
    checks = list(cache.get("observed_checks", []))
    if transcript is not None:
        kept = [c for c in checks if c.get("recorded")]
        checks = list(transcript["all_observed_checks_for_cache"])
        if kept:
            checks = sorted(checks + kept, key=_sort_time)
        cache["transcript_name"] = schema.redact_secrets(transcript["transcript_name"])
        cache["edited_files_observed"] = transcript["edited_files_observed"]
    if recorded is not None:
        checks.append(recorded)
    cache.update({
        "base_revision": revision,
        "evidence_id": uuid.uuid4().hex,
        "harvested_at": schema.now_iso(),
        "transcript_harvested": True,
        "observed_checks": checks,
    })
    return cache


def save(sd: Path, revision: str, *, transcript: dict[str, Any] | None = None,
         recorded: dict[str, Any] | None = None) -> dict[str, Any]:
    with store.writer(sd, revision):
        try:
            previous = load(sd, revision)
        except store.StateError:
            if transcript is None:
                raise
            previous = None
        cache = combine(revision, previous, transcript, recorded)
        store.atomic_write_bytes(sd / wt.EVIDENCE_CACHE_FILE,
                                 schema.serialize_compact(cache).encode())
        return cache


def record(root: Path, argv: list[str], watches: list[str]) -> tuple[int, dict[str, Any]]:
    """Execute only the argv explicitly provided to this subcommand by the caller."""
    if not argv or argv[0] != "--" or len(argv) == 1:
        raise ValueError("record-check needs -- followed by the authorized command and arguments")
    argv = argv[1:]
    sd = wt.state_dir(root)
    revision = store.load(sd).revision
    command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    if schema.find_secrets(command):
        raise ValueError("Use an environment variable instead of secret command arguments")
    targets: dict[str, Path] = {}
    for raw in watches:
        path, error = wt.safe_resolve_child(root, raw)
        if error or path is None or wt.is_handoff_internal(raw) or not path.exists():
            raise ValueError(f"invalid --watch path: {raw!r}")
        targets[wt.norm_rel(raw)] = path
    # Keep program output out of state and the CLI's JSON channel.
    proc = subprocess.run(argv, cwd=root, shell=False, stdout=sys.stderr, check=False)
    check = {
        "check_id": "RUN-" + uuid.uuid4().hex[:12],
        "cmd": command,
        "normalized_cmd": harvester.normalize_cmd(command),
        "exit_code": proc.returncode,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "recorded": True,
    }
    if targets:
        check["watched_hashes"] = {key: wt.file_fingerprint(path)["digest"]
                                   for key, path in targets.items()}
    cache = save(sd, revision, recorded=check)
    return proc.returncode, {
        "status": "RECORDED", "base_revision": revision, "evidence_id": cache["evidence_id"],
        "cmd": command, "exit_code": proc.returncode, "check_id": check["check_id"],
        "watched_paths": list(targets),
    }
