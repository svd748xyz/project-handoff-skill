"""Local, versioned checkpoint publication and recovery. Readers never take a write lock."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

import worktree_tracker as wt

MANIFEST = "checkpoint.json"
JOURNAL = ".checkpoint.pending"
LOCK = ".writer.lock"
FILES = (wt.HANDOFF_FILE, wt.PROJECT_DOC_FILE, wt.SNAPSHOT_FILE)
GROUP = (*FILES, MANIFEST)


class StateError(ValueError):
    """State exists but cannot safely be used."""


def _regular(path: Path, *, directory: bool = False) -> None:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return
    if wt._is_link_or_reparse(st) or not (stat.S_ISDIR if directory else stat.S_ISREG)(st.st_mode):
        raise StateError(f"UNSAFE_STATE_PATH: {path.name}")


def read_bytes(path: Path) -> bytes | None:
    _regular(path.parent, directory=True)
    _regular(path)
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StateError(f"STATE_UNREADABLE: {path.name}") from exc


def _object(data: bytes, name: str) -> dict[str, Any]:
    try:
        obj = json.loads(data)
    except (ValueError, RecursionError) as exc:
        raise StateError(f"STATE_CORRUPT: {name} is not valid JSON") from exc
    if not isinstance(obj, dict):
        raise StateError(f"STATE_CORRUPT: {name} must be an object")
    return obj


def read_object(path: Path) -> dict[str, Any] | None:
    data = read_bytes(path)
    return _object(data, path.name) if data is not None else None


def _encoded(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def _hashes(raw: dict[str, bytes]) -> dict[str, str]:
    return {k: hashlib.sha256(raw[k]).hexdigest() for k in GROUP if k in raw}


def _revision(raw: dict[str, bytes]) -> str:
    return hashlib.sha256(_encoded(_hashes(raw))).hexdigest() if raw else "initial"


@dataclass
class Checkpoint:
    revision: str
    handoff: dict[str, Any] | None
    doc: dict[str, Any] | None
    snapshot: dict[str, Any] | None
    snapshot_mtime: int | None


def _files(sd: Path) -> dict[str, bytes]:
    return {name: b for name in GROUP if (b := read_bytes(sd / name)) is not None}


def _validate(raw: dict[str, bytes]) -> tuple[dict | None, dict | None, dict | None]:
    objs = {name: _object(data, name) for name, data in raw.items()}
    h, doc, snap = (objs.get(name) for name in FILES)
    if h is not None:
        meta = h.get("meta")
        if (not isinstance(meta, dict) or meta.get("schema") != 6
                or not all(isinstance(h.get(k), dict) for k in ("goal", "next"))
                or not all(isinstance(h.get(k), list) and all(isinstance(x, dict) and x.get("id")
                           for x in h[k]) for k in ("work", "constraints", "decisions",
                                                     "pitfalls", "open", "verifications"))):
            raise StateError("STATE_CORRUPT: unsupported or incomplete handoff.json")
        if snap is None and meta.get("head_sha") not in (None, wt.NO_GIT):
            raise StateError("SNAPSHOT_MISSING: restore worktree.snapshot.json before continuing")
        if snap is not None and any(meta.get(k) != snap.get(k)
                                    for k in ("head_sha", "branch", "worktree_digest")):
            raise StateError("SNAPSHOT_MISMATCH: checkpoint and baseline differ")
        if meta.get("checkpoint_version") and MANIFEST not in raw:
            raise StateError("MANIFEST_MISSING: restore checkpoint.json")
    elif snap is not None:
        raise StateError("HANDOFF_MISSING: orphaned worktree snapshot")
    if snap is not None and (not isinstance(snap.get("files"), dict)
                             or not all(isinstance(v, dict) and isinstance(v.get("digest"), str)
                                        for v in snap["files"].values())):
        raise StateError("STATE_CORRUPT: invalid worktree.snapshot.json")
    if doc is not None and (doc.get("schema") != 1 or any(
        not isinstance(doc.get(k, []), list) or not all(isinstance(v, dict) for v in doc.get(k, []))
        for k in ("commands", "modules", "decisions", "invariants", "graduation_queue")
    )):
        raise StateError("STATE_CORRUPT: invalid project-doc.json")
    if MANIFEST in raw:
        m = objs[MANIFEST]
        if (m.get("schema") != 1 or not all(k in raw for k in FILES)
                or m.get("files") != _hashes({k: raw[k] for k in FILES})):
            raise StateError("CHECKPOINT_MISMATCH: checkpoint files changed independently")
    return h, doc, snap


def _check_pending(sd: Path) -> None:
    if (sd / JOURNAL).exists():
        raise StateError("RECOVERY_REQUIRED: interrupted or active save. Retry or run recover.")


def load(sd: Path) -> Checkpoint:
    _regular(sd, directory=True)
    _check_pending(sd)
    raw = _files(sd)
    h, doc, snap = _validate(raw)
    stamp = (sd / wt.SNAPSHOT_FILE).stat().st_mtime_ns if snap is not None else None
    _check_pending(sd)
    return Checkpoint(_revision(raw), h, doc, snap, stamp)


def atomic_write_bytes(path: Path, payload: bytes, *, durable: bool = True) -> None:
    tmp = path.with_name(f".{path.name}.tmp.{uuid.uuid4().hex}")
    try:
        with tmp.open("xb") as fh:
            fh.write(payload)
            if durable:
                fh.flush()
                os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def writer(sd: Path, revision: str | None = None) -> Iterator[dict[str, bytes]]:
    """OS releases the advisory lock even after a crash. Never unlink a shared lock."""
    _regular(sd, directory=True)
    sd.mkdir(parents=True, exist_ok=True)
    lock = sd / LOCK
    _regular(lock)
    with lock.open("a+b") as fh:
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise StateError("WRITE_CONFLICT: another writer is saving. Retry after harvest.") from exc
        old = _files(sd)
        if revision is not None:
            _check_pending(sd)
            if _revision(old) != revision:
                raise StateError("REVISION_CONFLICT: state changed. Harvest again and rebase the delta.")
        yield old


def _restore(sd: Path, old: dict[str, bytes], current: dict[str, bytes]) -> None:
    for name in GROUP:
        if old.get(name) != current.get(name):
            if name in old:
                atomic_write_bytes(sd / name, old[name])
            else:
                (sd / name).unlink(missing_ok=True)


def publish(sd: Path, old: dict[str, bytes], changes: dict[str, bytes],
            write: Callable[..., None] = atomic_write_bytes) -> str:
    """Call under writer(). Keep the prior generation until the new manifest is durable."""
    new = {**old, **changes}
    if all(k in new for k in FILES):
        new[MANIFEST] = _encoded({"schema": 1, "generation": uuid.uuid4().hex,
                                  "files": _hashes({k: new[k] for k in FILES})})
    _validate(new)
    pending = sd / JOURNAL
    atomic_write_bytes(pending, _encoded({
        "before": {k: base64.b64encode(v).decode("ascii") for k, v in old.items()},
        "after": _hashes(new),
    }))
    try:
        for name in GROUP:
            if name in new and old.get(name) != new[name]:
                write(sd / name, new[name], durable=True)
    except Exception:
        _restore(sd, old, _files(sd))
        pending.unlink()
        raise
    pending.unlink()
    return _revision(new)


def recover(sd: Path, apply: bool) -> str:
    """Only restore known filenames, and only when all bytes match one of the two generations."""
    def plan(current: dict[str, bytes]) -> tuple[str, dict[str, bytes]]:
        journal = read_object(sd / JOURNAL)
        if journal is None:
            return "NO_PENDING_SAVE", {}
        before, after = journal.get("before"), journal.get("after")
        if (not isinstance(before, dict) or not isinstance(after, dict)
                or (set(before) | set(after)) - set(GROUP)
                or not all(isinstance(v, str) for v in before.values())):
            raise StateError("STATE_CORRUPT: invalid recovery record")
        old = {k: base64.b64decode(v, validate=True) for k, v in before.items()}
        _validate(old)
        now, prior = _hashes(current), _hashes(old)
        if any(now.get(k) not in (prior.get(k), after.get(k)) for k in GROUP):
            raise StateError("RECOVERY_CONFLICT: files changed since interruption")
        if now == after:
            _validate(current)
            return "FINALIZE", current
        return "ROLLBACK", old

    if not apply or not (sd / JOURNAL).exists():
        return plan(_files(sd))[0]
    with writer(sd) as current:
        action, target = plan(current)
        if action != "NO_PENDING_SAVE":
            _restore(sd, target, current)
            (sd / JOURNAL).unlink()
        return action
