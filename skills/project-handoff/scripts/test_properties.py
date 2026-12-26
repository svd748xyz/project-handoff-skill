#!/usr/bin/env python3
"""Zero-dependency property-based & differential test suite for project-handoff.

Covers every bug fixed since v4.0.0 (CE-01..CE-35) and every implicit invariant
across path security, pure-Python Git fast-path parity, racy-stat cache safety,
closed secret redaction, merge purity, anti-hallucination, O(N) transcript
harvesting, inverted-index rule dedup, validator totality, and atomic commits.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import random
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch
from pathlib import Path
from typing import Any, Callable

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import handoff_schema as schema
import manage_handoff as cli
import transcript_harvester as harvester
import worktree_tracker as wt


# ---------------------------------------------------------------------------
# Minimal deterministic property-based testing engine (stdlib only + shrinking)
# ---------------------------------------------------------------------------

def _shrink_value(val: Any) -> list[Any]:
    if isinstance(val, str) and len(val) > 1:
        mid = len(val) // 2
        return [val[:mid], val[mid:], val[:-1], val[1:]]
    if isinstance(val, list) and len(val) > 1:
        mid = len(val) // 2
        return [val[:mid], val[mid:], val[:-1], val[1:]]
    if isinstance(val, dict) and len(val) > 1:
        ks = list(val)
        return [{k: val[k] for k in ks[: len(ks) // 2]}, {k: val[k] for k in ks[1:]}]
    return []


def forall(
    name: str,
    trials: int,
    gen: Callable[[random.Random], Any],
    prop: Callable[[Any], None],
    *,
    seed: int = 20261208,
) -> None:
    rng = random.Random(seed)
    for i in range(trials):
        sample = gen(rng)
        try:
            prop(sample)
        except AssertionError as exc:
            best, best_exc = sample, exc
            for _ in range(32):
                improved = False
                for cand in _shrink_value(best):
                    try:
                        prop(cand)
                    except AssertionError as exc2:
                        best, best_exc, improved = cand, exc2, True
                        break
                if not improved:
                    break
            raise AssertionError(
                f"Property {name!r} failed on trial {i} (seed={seed}). "
                f"Shrunk counterexample: {best!r}\nCause: {best_exc}"
            ) from best_exc


def _rmtree_ro(path: Path) -> None:
    def _onexc(func: Any, p: str, _exc: Any) -> None:
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass
    if path.exists():
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=_onexc)
        else:
            shutil.rmtree(path, onerror=_onexc)


def _run_cli(*args: str) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli.main(list(args))
    return code, buf.getvalue()


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "core.quotepath=false", "-C", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
    )


def _init_git(root: Path) -> None:
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "prop@example.com")
    _git(root, "config", "user.name", "Prop")


def _rand_str(rng: random.Random, alphabet: str, lo: int = 0, hi: int = 18) -> str:
    return "".join(rng.choice(alphabet) for _ in range(rng.randint(lo, hi)))


def _rand_json(rng: random.Random, depth: int = 0) -> Any:
    if depth >= 3:
        return rng.choice([None, True, False, 0, -1, 42, 3.14, "", "ok", "x/y.py", "TODO", "pid: 9"])
    k = rng.randrange(7)
    if k == 0: return rng.choice([None, True, False])
    if k == 1: return rng.choice([-5, 0, 1, 99, 2.5])
    if k == 2: return _rand_str(rng, "abcXYZ012_-/:.\\ \t\n<>\"'中文", 0, 20)
    if k == 3: return [_rand_json(rng, depth + 1) for _ in range(rng.randint(0, 4))]
    keys = ["id", "schema", "meta", "goal", "constraints", "decisions", "work", "verifications",
            "pitfalls", "open", "next", "files", "affected_paths", "preread", "preconditions",
            "carry_count", "exit_code", "status", "grounding", "cmd", "evidence", "rule",
            "path", "lines", "enforced_by", "modules", "commands", "invariants", "pattern"]
    return {rng.choice(keys): _rand_json(rng, depth + 1) for _ in range(rng.randint(0, 5))}


def _valid_base_handoff(root: Path) -> dict[str, Any]:
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    return {
        "meta": {
            "schema": schema.HANDOFF_SCHEMA_VERSION,
            "updated_at": "2026-12-08T00:00:00+00:00",
            "session_scope": "prop test",
            "branch": "main",
            "head_sha": "a" * 40,
            "scope_path": "",
            "working_tree_state": "clean",
            "worktree_digest": "sha256:" + "0" * 64,
        },
        "goal": {"objective": "Verify invariants", "phase": "Test"},
        "constraints": [],
        "decisions": [],
        "work": [{"id": "W1", "area": "core", "summary": "edit a", "files": ["a.py"], "status": "verified"}],
        "verifications": [{
            "id": "V1", "claim": "tests pass", "cmd": "pytest -q",
            "status": "verified", "grounding": "self_reported",
            "exit_code": 0, "evidence": "12 passed in 0.2s",
            "watched_hashes": {},
        }],
        "pitfalls": [],
        "open": [],
        "next": {
            "first_action": "Implement next feature",
            "acceptance": "All tests pass",
            "preconditions": [],
            "preread": [{"path": "a.py", "lines": [1, 1], "reason": "entry"}],
        },
    }


# ---------------------------------------------------------------------------
# Property Test Suite (P01 .. P22 covering CE-01 .. CE-35 + all invariants)
# ---------------------------------------------------------------------------

class ProjectHandoffPropertyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="handoff_prop_")).resolve()

    def tearDown(self) -> None:
        _rmtree_ro(self.tmp)

    # P01 (CE-01): NUL-byte rejection & universal path containment
    def test_prop_01_safe_resolve_nul_and_containment(self) -> None:
        root = self.tmp
        def gen_nul(rng: random.Random) -> str:
            return _rand_str(rng, "abc/._\\", 0, 8) + "\x00" + _rand_str(rng, "abc/._\\", 0, 8)
        def prop_nul(s: str) -> None:
            res, err = wt.safe_resolve_child(root, s)
            self.assertIsNone(res)
            self.assertIsNotNone(err)
        forall("P01a_nul_rejection", 300, gen_nul, prop_nul, seed=101)

        parts_pool = ["a", "b", "sub", ".", "..", "中文", "f.py", " ", "", "x\\y", "C:foo", "D:/bar"]
        def gen_any(rng: random.Random) -> str:
            sep = rng.choice(["/", "\\", "//"])
            return sep.join(rng.choice(parts_pool) for _ in range(rng.randint(1, 6)))
        def prop_contain(s: str) -> None:
            res, err = wt.safe_resolve_child(root, s)
            if err is None:
                self.assertIsNotNone(res)
                try:
                    res.resolve(strict=False).relative_to(root.resolve(strict=False))
                except ValueError as e:
                    raise AssertionError(f"escaped root for {s!r}: {res}") from e
        forall("P01b_path_containment", 500, gen_any, prop_contain, seed=102)

    # P02 (CE-02): Drive-relative, drive-absolute, UNC & POSIX absolute rejected
    def test_prop_02_safe_resolve_rejects_drive_and_absolute(self) -> None:
        root = self.tmp
        def gen_abs(rng: random.Random) -> str:
            ws = rng.choice(["", " ", "\t"])
            drv = rng.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz")
            tail = _rand_str(rng, "abc123._/-\\", 1, 10)
            return ws + rng.choice([f"{drv}:{tail}", f"{drv}:/{tail}", f"{drv}:\\{tail}", f"/{tail}", f"//{tail}", f"\\{tail}", f"./ /{tail}", f"./ {drv}:{tail}"])
        def prop_abs(s: str) -> None:
            res, err = wt.safe_resolve_child(root, s)
            self.assertIsNone(res)
            self.assertIsNotNone(err)
            self.assertIn("absolute", err.lower())
        forall("P02_reject_drive_and_absolute", 300, gen_abs, prop_abs, seed=201)

    # P03 (CE-03): Pure root slashes rejected as absolute, NOT "empty path"
    def test_prop_03_root_slashes_rejected_as_absolute(self) -> None:
        root = self.tmp
        def gen_slashes(rng: random.Random) -> str:
            return rng.choice(["", " ", "\t"]) + "".join(rng.choice("/\\") for _ in range(rng.randint(1, 6))) + rng.choice(["", " "])
        def prop_slashes(s: str) -> None:
            res, err = wt.safe_resolve_child(root, s)
            self.assertIsNone(res)
            self.assertIsNotNone(err)
            self.assertIn("absolute", err.lower())
        forall("P03_root_slashes_absolute_err", 150, gen_slashes, prop_slashes, seed=301)

    # P04 (CE-04): norm_rel idempotence & canonical form
    def test_prop_04_norm_rel_idempotent_and_canonical(self) -> None:
        toks = ["./", ".\\", "../", " ", "  ", "/", "//", "\\", "a", "b", "foo", "中文", ".", ""]
        def gen_p(rng: random.Random) -> str:
            return "".join(rng.choice(toks) for _ in range(rng.randint(0, 8)))
        def prop_idem(s: str) -> None:
            n1 = wt.norm_rel(s)
            n2 = wt.norm_rel(n1)
            self.assertEqual(n1, n2, f"not idempotent: norm_rel({s!r})={n1!r} -> {n2!r}")
            self.assertNotIn("\\", n1)
            self.assertNotIn("//", n1)
            self.assertFalse(n1.startswith("./"), f"leading ./ in {n1!r}")
        forall("P04_norm_rel_idempotent", 600, gen_p, prop_idem, seed=401)

    # P05 (CE-05): is_handoff_internal canonical & case invariance
    def test_prop_05_is_handoff_internal_canonical_invariant(self) -> None:
        bases = [wt.STATE_DIR, f"{wt.STATE_DIR}/handoff.json", f"{wt.STATE_DIR}/sub/x", wt.LEGACY_HANDOFF_NAME, f"{wt.LEGACY_HANDOFF_NAME}.candidate"]
        def gen_int(rng: random.Random) -> str:
            b = rng.choice(bases)
            if os.name == "nt" and rng.random() < 0.5:
                b = "".join(c.upper() if rng.random() < 0.5 else c.lower() for c in b)
            prefix = rng.choice(["", "./", "  ./", "\x0b", "\x0c", "\u3000", "foo/../", "a/b/../../", ".\\x\\..\\"])
            s = prefix + b
            if rng.random() < 0.5:
                s = s.replace("/", "\\")
            return s
        forall("P05a_internal_always_detected", 300, gen_int, lambda s: self.assertTrue(wt.is_handoff_internal(s)), seed=501)

        def gen_ext(rng: random.Random) -> str:
            head = rng.choice(["src", "docs", ".agent-handoff-extra", "pkg", "tests"])
            return f"{head}/{_rand_str(rng, 'abc123_.', 1, 8)}"
        forall("P05b_external_never_flagged", 300, gen_ext, lambda s: self.assertFalse(wt.is_handoff_internal(s)), seed=502)

    # P06 (CE-06): _parse_porcelain_z preserves leading spaces & skips rename source
    def test_prop_06_porcelain_z_preserves_spaces_and_renames(self) -> None:
        xys = ["??", " M", "M ", "MM", "A ", " D", "D ", "R ", "C "]
        def gen_stream(rng: random.Random) -> tuple[bytes, dict[str, str]]:
            chunks, expected = [], {}
            for i in range(rng.randint(1, 10)):
                xy = rng.choice(xys)
                lead = " " * rng.randint(0, 3)
                name = rng.choice([f"{lead}file_{i}.py", f"sub/{lead}中文_{i}.txt", f".agent-handoff/f_{i}.json"])
                chunks.append(f"{xy} {name}".encode("utf-8"))
                if "R" in xy or "C" in xy:
                    chunks.append(f"old_src_{i}.py".encode("utf-8"))
                if not wt.is_handoff_internal(name):
                    expected[name] = xy
            return b"\x00".join(chunks) + b"\x00", expected
        def prop_pz(sample: tuple[bytes, dict[str, str]]) -> None:
            raw, expected = sample
            self.assertEqual(wt._parse_porcelain_z(raw), expected)
        forall("P06_porcelain_z_exact", 250, gen_stream, prop_pz, seed=601)

    # P07 (CE-07): Monorepo diff_worktree committed_files_since_prev is strictly scope-relative
    def test_prop_07_monorepo_diff_scope_relative(self) -> None:
        for i, scope_parts in enumerate((("pkg", "sub"), ("apps", "中文模块", "core"))):
            repo = self.tmp / f"mono_{i}"
            repo.mkdir()
            _init_git(repo)
            sub = repo.joinpath(*scope_parts)
            sub.mkdir(parents=True)
            (sub / "a.py").write_text("v = 1\n", encoding="utf-8")
            (repo / "outside.txt").write_text("out1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "c1")
            snap1 = wt.capture_worktree(sub)
            (sub / "a.py").write_text("v = 2\n", encoding="utf-8")
            (sub / "nested").mkdir()
            (sub / "nested" / "b.py").write_text("b = 1\n", encoding="utf-8")
            (repo / "outside.txt").write_text("out2\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "c2")
            snap2 = wt.capture_worktree(sub)
            diff = wt.diff_worktree(sub, snap2, snap1, prev_head=snap1["head_sha"], prev_branch=snap1["branch"], prev_scope=snap1["scope_path"])
            self.assertEqual(sorted(diff["committed_files_since_prev"]), ["a.py", "nested/b.py"])
            for p in diff["committed_files_since_prev"]:
                self.assertFalse(p.startswith(scope_parts[0] + "/"))
                self.assertTrue((sub / p).exists())

    # P08 (CE-08): diff_worktree partition disjointness & conservation laws
    def test_prop_08_diff_worktree_partition_disjointness_and_conservation(self) -> None:
        all_xy = ["??", " M", "M ", "MM", "A ", "AM", "AD", " D", "D ", "MD", "R ", "UU", "DD"]
        def gen_snaps(rng: random.Random) -> tuple[dict[str, Any], dict[str, Any] | None]:
            paths = [f"f_{i}.py" for i in range(rng.randint(0, 12))]
            cur_files = {}
            for p in paths:
                if rng.random() < 0.7:
                    xy = rng.choice(all_xy)
                    kind = "missing" if ("D" in xy and rng.random() < 0.5) else "file"
                    cur_files[p] = {"xy": xy, "kind": kind, "digest": f"sha256:{rng.randrange(5)}"}
            cur = {"is_git": True, "branch": "main", "head_sha": "a" * 40, "scope_path": "", "files": cur_files}
            if rng.random() < 0.35:
                return cur, None
            prev_files = {}
            for p in paths:
                if rng.random() < 0.7:
                    prev_files[p] = {"xy": rng.choice(all_xy), "kind": "file", "digest": f"sha256:{rng.randrange(5)}"}
            return cur, {"files": prev_files}
        def prop_part(sample: tuple[dict[str, Any], dict[str, Any] | None]) -> None:
            cur, prev = sample
            d = wt.diff_worktree(self.tmp, cur, prev, prev_head=cur["head_sha"], prev_branch=cur["branch"], prev_scope="")
            sets = [set(d["dirty_added"]), set(d["dirty_modified"]), set(d["dirty_deleted"]), set(d["dirty_removed"])]
            # Pairwise disjoint
            for i in range(len(sets)):
                for j in range(i + 1, len(sets)):
                    self.assertFalse(sets[i] & sets[j], f"overlap between bucket {i} and {j}: {sets[i] & sets[j]}")
            # Exact conservation law
            self.assertEqual(
                len(d["dirty_added"]) + len(d["dirty_modified"]) + len(d["dirty_deleted"]) + d["unchanged_preexisting_dirty_count"],
                len(cur["files"]),
            )
            self.assertEqual(d["total_dirty_count"], len(cur["files"]))
            if prev is not None:
                self.assertEqual(set(d["dirty_removed"]), set(prev["files"]) - set(cur["files"]))
                self.assertEqual(d["dirty_drift"], bool(d["dirty_added"] or d["dirty_modified"] or d["dirty_deleted"] or d["dirty_removed"]))
            else:
                self.assertFalse(d["dirty_drift"])
                self.assertEqual(d["dirty_removed"], [])
        forall("P08_diff_partition_conservation", 400, gen_snaps, prop_part, seed=801)

    # P09 (CE-09): Directory fingerprint rename sensitivity under identical mtime
    def test_prop_09_dir_fingerprint_rename_sensitivity(self) -> None:
        rng = random.Random(901)
        for i in range(30):
            d = self.tmp / f"dir_{i}"
            d.mkdir()
            n1 = f"a_{rng.randrange(1000)}.txt"
            n2 = f"b_{rng.randrange(1000)}.txt"
            if n1 == n2: n2 += "_2"
            f1 = d / n1
            f1.write_bytes(b"same")
            fixed_ns = 1_700_000_000_000_000_000
            os.utime(f1, ns=(fixed_ns, fixed_ns))
            os.utime(d, ns=(fixed_ns, fixed_ns))
            fp1 = wt.file_fingerprint(d)
            fp1_again = wt.file_fingerprint(d)
            self.assertEqual(fp1["digest"], fp1_again["digest"])
            f2 = d / n2
            f1.rename(f2)
            os.utime(f2, ns=(fixed_ns, fixed_ns))
            os.utime(d, ns=(fixed_ns, fixed_ns))
            fp2 = wt.file_fingerprint(d)
            self.assertNotEqual(fp1["digest"], fp2["digest"])

    # P10 (CE-10): read_slice_info bool rejection + fast/general equivalence + truncation invariance
    def test_prop_10_read_slice_info_bool_and_oracle_equivalence(self) -> None:
        f = self.tmp / "s.txt"
        f.write_text("a\nb\nc\n", encoding="utf-8")
        for bad in ([True, True], [False, 1], [1, True], [0, 1], [2, 1], [1], [1, 2, 3], "1-2", [1.0, 2.0]):
            res = wt.read_slice_info(self.tmp, "s.txt", bad)  # type: ignore[arg-type]
            self.assertEqual(res["status"], "invalid_lines", f"accepted bad lines={bad!r}")

        # Differential test against naive reference oracle across small, >64KB ASCII LF, CRLF, exotic NL, Unicode
        rng = random.Random(1001)
        cases = [
            b"",
            b"single",
            b"a\nb\nc\n",
            b"a\r\nb\r\nc",
            b"a\x0bb\x0cc\n",
            "中文1\n中文2\n中文3\n".encode("utf-8"),
            b"".join(f"line_{i:05d} padding content\n".encode("ascii") for i in range(3000)),  # > 64KB with trailing LF
            b"".join(f"line_{i:05d} padding content\n".encode("ascii") for i in range(3000))[:-1],  # > 64KB without trailing LF
        ]
        for idx, raw in enumerate(cases):
            p = self.tmp / f"case_{idx}.txt"
            p.write_bytes(raw)
            oracle_lines = raw.decode("utf-8", "replace").splitlines()
            total = len(oracle_lines)
            queries: list[list[int] | None] = [None, [1, 1], [1, max(1, total)], [max(1, total), max(1, total)], [total + 1, total + 1]]
            for _ in range(5):
                if total > 0:
                    s0 = rng.randint(1, total)
                    e0 = rng.randint(s0, min(total, s0 + 50))
                    queries.append([s0, e0])
            for q in queries:
                got = wt.read_slice_info(self.tmp, p.name, q, max_inline_chars=1800)
                got_short = wt.read_slice_info(self.tmp, p.name, q, max_inline_chars=20)
                if q is not None and (total == 0 or q[0] > total or q[1] > total):
                    self.assertEqual(got["status"], "out_of_bounds")
                else:
                    self.assertEqual(got["status"], "ok")
                    self.assertEqual(got["total_lines"], total)
                    sl = oracle_lines[q[0] - 1 : q[1]] if q is not None else oracle_lines[: min(total, 120)]
                    exp_sha = "sha256:" + hashlib.sha256("\n".join(sl).encode("utf-8")).hexdigest()
                    self.assertEqual(got["slice_sha256"], exp_sha)
                    self.assertEqual(got["slice_sha256"], got_short["slice_sha256"])

    # P11 (CE-11..CE-14): Closed, idempotent secret engine (quotes, PEMs, markers, pre-filter)
    def test_prop_11_secret_closure_idempotence_quotes_and_pem(self) -> None:
        keys = ["api_key", "api-key", "access_token", "auth_token", "token", "password", "passwd", "cookie", "client_secret", "secret", "private_key"]
        seps = ["=", ": ", "：", " = "]
        quotes = ["", '"', "'", "`"]
        pems = ["PRIVATE KEY", "RSA PRIVATE KEY", "EC PRIVATE KEY", "ENCRYPTED PRIVATE KEY", "OPENSSH PRIVATE KEY", "DSA PRIVATE KEY", "PGP PRIVATE KEY"]

        def gen_secret_text(rng: random.Random) -> str:
            kind = rng.randrange(11)
            pfx, sfx = rng.choice(["", "cfg ", "{", "note: "]), rng.choice(["", " end", "}", "\nnext=1"])
            if kind == 0:
                q = rng.choice(quotes)
                val = _rand_str(rng, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-", 8, 20)
                return f"{pfx}{rng.choice(keys)}{rng.choice(seps)}{q}{val}{q}{sfx}"
            if kind == 1:
                return f"{pfx}-----BEGIN {rng.choice(pems)}-----\nMIIE...{sfx}"
            if kind == 2:
                return f"{pfx}{rng.choice(keys)}{rng.choice(seps)}-----BEGIN {rng.choice(pems)}-----{sfx}"
            if kind == 3:
                q = rng.choice(quotes)
                tok = _rand_str(rng, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-", 10, 24)
                return f"{pfx}Authorization: Bearer {q}{tok}{q}{sfx}"
            if kind == 4:
                return f"{pfx}{rng.choice(['AKIA', 'ASIA'])}{_rand_str(rng, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789', 16, 16)}{sfx}"
            if kind == 5:
                t = rng.choice([
                    "sk-" + _rand_str(rng, "aAbBcCdD0123_-", 22, 30),
                    "sk-proj-" + _rand_str(rng, "aAbBcCdD0123_-", 22, 30),
                    "ghp_" + _rand_str(rng, "aAbBcCdD0123", 32, 38),
                    "github_pat_" + _rand_str(rng, "aAbBcCdD0123_", 32, 38),
                    "xoxb-" + _rand_str(rng, "aAbBcCdD0123-", 14, 22),
                    "AIza" + _rand_str(rng, "aAbBcCdD0123_-", 35, 35),
                ])
                return f"{pfx}{t}{sfx}"
            if kind == 6:
                return f"{pfx}{rng.choice(keys)}=sk-{_rand_str(rng, 'aAbBcC0123_-', 24, 28)}{sfx}"
            if kind == 7:
                # CE-41: mixed quotes & escaped quotes inside quoted secret or bearer
                inner = _rand_str(rng, "abcXYZ123", 4, 8)
                variant = rng.choice([
                    f'{rng.choice(keys)}="{inner}\'{inner}99"',
                    f"{rng.choice(keys)}='{inner}\"{inner}99'",
                    f'{rng.choice(keys)}="{inner}\\"{inner}99"',
                    f'Authorization: Bearer "{inner}\'{inner}99"',
                ])
                return f"{pfx}{variant}{sfx}"
            if kind == 8:
                # CE-41: unclosed quote or bracketed value or marker-prefix concatenation
                v = _rand_str(rng, "abcXYZ123", 6, 12)
                variant = rng.choice([
                    f'{rng.choice(keys)}="{v}',
                    f"{rng.choice(keys)}='{v}",
                    f"{rng.choice(keys)}=abc]{v}",
                    f"{rng.choice(keys)}=[redacted]{v}",
                ])
                return f"{pfx}{variant}"
            # CE-60: safe-ref prefix followed by & or / and a real secret
            if kind == 9:
                v = _rand_str(rng, "abcXYZ123", 8, 12)
                return rng.choice([
                    f"https://api.example.com?token=$TOK&password={v}",
                    f"api_key=$ENV_VAR/password={v}",
                    f"token=***&api_key={v}",
                    f"token=<placeholder>&secret={v}",
                ])
            # CE-40: all 4 Unicode (?i)[a-z] code points
            return rng.choice([
                "cook\u0131e=myValue12345",
                "cook\u0130e=myValue12345",
                "\u017fecret=myValue12345",
                "api_\u212aey=myValue12345",
            ])

        def prop_secret(s: str) -> None:
            hits = schema.find_secrets(s)
            self.assertTrue(len(hits) >= 1, f"missed secret in {s!r}")
            r1 = schema.redact_secrets(s)
            self.assertNotEqual(r1, s, f"failed to redact {s!r}")
            self.assertEqual(schema.find_secrets(r1), [], f"closure violated: {s!r} -> {r1!r}")
            r2 = schema.redact_secrets(r1)
            self.assertEqual(r2, r1, f"idempotence violated: {r1!r} -> {r2!r}")

        forall("P11a_secret_closure_and_idempotence", 1000, gen_secret_text, prop_secret, seed=1101)

        # Redaction markers themselves (including trailing !/?/: CE-63) must never be flagged or mutated
        for k in keys:
            for mk in ("[redacted]", "[redacted-private-key]", '"[redacted]"', "'[redacted]'", "[redacted]!", "[redacted]?", "[redacted]:", "[redacted-private-key]!"):
                s = f"{k}={mk}"
                self.assertEqual(schema.find_secrets(s), [], f"false positive on marker {s!r}")
                self.assertEqual(schema.redact_secrets(s), s)

        # Unicode casefold pre-filter check (all 4 non-ASCII (?i)[a-z] code points)
        for u in ("cook\u0131e=superSecret99", "cook\u0130e=superSecret99", "\u017fecret=superSecret99", "api_\u212aey=superSecret99"):
            self.assertTrue(schema._has_hint(u, schema._SEC_HINTS))
            self.assertTrue(len(schema.find_secrets(u)) >= 1)

    # P12 (CE-15..CE-19): _merge_id_items purity, monotonicity, uniqueness & malformed rejection
    def test_prop_12_merge_id_items_purity_and_error_rejection(self) -> None:
        def gen_merge(rng: random.Random) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[Any], str]:
            prev = []
            for i in range(rng.randint(0, 8)):
                cc = rng.choice([0, 1, 2, None, "bad", True, -1])
                prev.append({"id": f"I{i}", "rule": f"rule {i}", "status": rng.choice(["verified", "pending"]), "carry_count": cc})
            ups = []
            used_u = set()
            for _ in range(rng.randint(0, 6)):
                uid = f"I{rng.randint(0, 10)}"
                if uid in used_u: continue
                used_u.add(uid)
                ups.append({"id": uid, "rule": f"updated {uid}", "status": rng.choice(["verified", "pending"])})
            ress: list[Any] = []
            for _ in range(rng.randint(0, 4)):
                rid = f"I{rng.randint(0, 10)}"
                ress.append(rid if rng.random() < 0.5 else {"id": rid, "graduated_to": "lint.py"})
            return prev, ups, ress, rng.choice(["all", "unverified_only"])

        def prop_merge(sample: tuple[list[dict[str, Any]], list[dict[str, Any]], list[Any], str]) -> None:
            prev, ups, ress, cm = sample
            snap_prev, snap_ups, snap_ress = copy.deepcopy(prev), copy.deepcopy(ups), copy.deepcopy(ress)
            errs: list[str] = []
            out, _ = cli._merge_id_items(prev, ups, ress, carry_mode=cm, errors=errs, section="constraints")
            self.assertEqual(errs, [])
            # Purity: callers' inputs untouched
            self.assertEqual(prev, snap_prev)
            self.assertEqual(ups, snap_ups)
            self.assertEqual(ress, snap_ress)
            # ID uniqueness
            ids = [x["id"] for x in out]
            self.assertEqual(len(ids), len(set(ids)))
            # Resolved IDs absent
            rids = {r if isinstance(r, str) else r["id"] for r in ress}
            self.assertFalse(set(ids) & rids)
            # Carry count monotonicity for surviving old items
            old_by_id = {x["id"]: x for x in prev}
            for item in out:
                if item["id"] in old_by_id:
                    self.assertEqual(item["carry_count"], schema.safe_int(old_by_id[item["id"]].get("carry_count", 0)) + 1)
                else:
                    self.assertEqual(item["carry_count"], 0)

        forall("P12a_merge_purity_monotonicity", 350, gen_merge, prop_merge, seed=1201)

        # Malformed inputs (CE-16 missing id, CE-17 string resolves, CE-18 duplicate upsert IDs)
        bad_cases: list[tuple[Any, Any]] = [
            ([{"rule": "no id"}], []),
            ([{"id": "   ", "rule": "blank"}], []),
            (["not-a-dict"], []),
            ("not-a-list", []),
            ([], "O1"),
            ([], [{}]),
            ([{"id": "A", "rule": "1"}, {"id": "A", "rule": "2"}], []),
        ]
        for ups, ress in bad_cases:
            errs: list[str] = []
            cli._merge_id_items([], ups, ress, errors=errs, section="open")
            self.assertTrue(len(errs) >= 1, f"failed to reject malformed ups={ups!r} ress={ress!r}")
            with self.assertRaises(ValueError):
                cli._merge_id_items([], ups, ress, section="open")

    # P13 (CE-20..CE-25): Anti-hallucination gates & asymmetric command matching
    def test_prop_13_anti_hallucination_and_command_matching(self) -> None:
        # CE-20: non-zero / bool / None / string exit_code rejected
        base = _valid_base_handoff(self.tmp)
        for bad_ec in (False, True, None, "0", 1, -1, 0.0):
            doc = copy.deepcopy(base)
            doc["verifications"][0]["exit_code"] = bad_ec
            rep = schema.validate_handoff(self.tmp, doc)
            self.assertFalse(rep.ok, f"accepted bad exit_code={bad_ec!r}")

        # CE-24: asymmetric command matching (A && B vs || vs unrelated)
        cmds = ["pytest -q", "python test.py", "npm test", "cargo test", "mypy src", "ruff check .", "echo ok", "make build"]
        def gen_pair(rng: random.Random) -> tuple[str, str]:
            a = rng.choice(cmds)
            b = rng.choice([c for c in cmds if c != a])
            return a, b
        def prop_cmd(pair: tuple[str, str]) -> None:
            a, b = pair
            obs_b = [{"check_id": "CHK1", "normalized_cmd": harvester.normalize_cmd(b), "exit_code": 0}]
            self.assertIsNone(harvester.match_command_in_checks(f"{a} && {b}", obs_b))
            obs_or = [{"check_id": "CHK1", "normalized_cmd": harvester.normalize_cmd(f"{a} || {b}"), "exit_code": 0}]
            self.assertIsNone(harvester.match_command_in_checks(a, obs_or))
            # CE-57 & CE-61: ; / | / & / newline / # comment / quoted && must never match
            for bypass in (
                f"{a} && {b}; true", f"{a} | cat", f"{a} & true", f"{a}\ntrue",
                f"{b} # && {a}", f"echo 'hello && {a} && bye'", f'git commit -m "fix && {a} && done"',
            ):
                obs_byp = [{"check_id": "CHK1", "normalized_cmd": harvester.normalize_cmd(bypass), "exit_code": 0}]
                self.assertIsNone(harvester.match_command_in_checks(a, obs_byp))
            obs_and = [{"check_id": "CHK1", "normalized_cmd": harvester.normalize_cmd(f"{a} && {b}"), "exit_code": 0}]
            self.assertIsNotNone(harvester.match_command_in_checks(a, obs_and))
            self.assertIsNotNone(harvester.match_command_in_checks(b, obs_and))
        forall("P13_cmd_matching_asymmetry", 200, gen_pair, prop_cmd, seed=1301)

        # CE-21 (empty observed_checks), CE-22 (exit_code=None), CE-23 (spoofed grounding), CE-25 (re-upsert reset)
        ws = self.tmp / "anti_halluc"
        ws.mkdir()
        (ws / "a.py").write_text("x = 1\n", encoding="utf-8")
        sd = ws / wt.STATE_DIR
        sd.mkdir()
        def write_delta(ver: dict[str, Any]) -> None:
            (sd / wt.DELTA_FILE).write_text(json.dumps({
                "session_scope": "test",
                "goal": {"objective": "obj", "phase": "p"},
                "upsert": {
                    "work": [{"id": "W1", "area": "a", "summary": "s", "files": ["a.py"], "status": "verified"}],
                    "verifications": [ver],
                },
                "next": {"first_action": "do next", "acceptance": "ok", "preread": [{"path": "a.py", "lines": [1, 1], "reason": "r"}]},
            }), encoding="utf-8")

        # CE-21: transcript_harvested=True with empty observed_checks -> MUST BLOCK
        (sd / wt.EVIDENCE_CACHE_FILE).write_text(json.dumps({"transcript_harvested": True, "observed_checks": []}), encoding="utf-8")
        write_delta({"id": "V1", "claim": "ok", "cmd": "pytest -q", "exit_code": 0, "evidence": "5 passed"})
        code, out = _run_cli("commit", "--root", str(ws))
        self.assertEqual(code, 1, out)

        # CE-22: matched check with exit_code=None -> MUST BLOCK
        (sd / wt.EVIDENCE_CACHE_FILE).write_text(json.dumps({
            "transcript_harvested": True,
            "observed_checks": [{"check_id": "CHK1", "cmd": "pytest -q", "normalized_cmd": "pytest -q", "exit_code": None, "timestamp": "2026-12-08T00:00:00Z"}],
        }), encoding="utf-8")
        write_delta({"id": "V1", "claim": "ok", "cmd": "pytest -q", "exit_code": 0, "evidence": "5 passed"})
        code, out = _run_cli("commit", "--root", str(ws))
        self.assertEqual(code, 1, out)

        # CE-23 & CE-38 (P0): spoofed grounding or spoofed transcript_check_id -> MUST BLOCK
        for spoof in ("inherited", "live_probe", "transcript"):
            write_delta({"id": "V1", "claim": "ok", "cmd": "pytest -q", "grounding": spoof, "exit_code": 0, "evidence": "5 passed"})
            code, out = _run_cli("commit", "--root", str(ws))
            self.assertEqual(code, 1, out)
        (sd / wt.EVIDENCE_CACHE_FILE).write_text(json.dumps({
            "transcript_harvested": True,
            "observed_checks": [{"check_id": "CHK1", "cmd": "echo hi", "normalized_cmd": "echo hi", "exit_code": 0, "timestamp": "2026-12-08T00:00:00Z"}],
        }), encoding="utf-8")
        write_delta({"id": "V1", "claim": "ok", "cmd": "pytest --never-ran", "exit_code": 0, "evidence": "99 passed", "transcript_check_id": "CHK_SPOOFED"})
        code, out = _run_cli("commit", "--root", str(ws))
        self.assertEqual(code, 1, f"P0 spoofed transcript_check_id bypassed gate: {out}")

        # CE-62: whitespace-padded ID (" V1 ") must normalize cleanly for both valid & spoofed grounding
        (sd / wt.EVIDENCE_CACHE_FILE).unlink()
        write_delta({"id": " V1 ", "claim": "spoof", "cmd": "pytest -q", "grounding": "inherited", "exit_code": 0, "evidence": "5 passed"})
        code, out = _run_cli("commit", "--root", str(ws))
        self.assertEqual(code, 1, f"CE-62 padded ID bypassed inherited block: {out}")
        write_delta({"id": " V1 ", "claim": "manual", "grounding": "external_manual", "inspected_artifacts": ["a.py"], "evidence": "checked manually"})
        code, out = _run_cli("commit", "--root", str(ws))
        self.assertEqual(code, 0, f"CE-62 padded ID broke valid external_manual: {out}")
        self.assertEqual(json.loads((sd / wt.HANDOFF_FILE).read_text(encoding="utf-8"))["verifications"][0]["id"], "V1")

        # CE-25: commit with transcript (with edited_after_check), then re-upsert WITHOUT transcript -> stale fields cleared
        (sd / wt.EVIDENCE_CACHE_FILE).write_text(json.dumps({
            "transcript_harvested": True,
            "observed_checks": [{"check_id": "CHK1", "cmd": "pytest -q", "normalized_cmd": "pytest -q", "exit_code": 0, "timestamp": "2026-12-08T00:00:00Z", "edited_after_check": True, "files_edited_after": ["a.py"]}],
        }), encoding="utf-8")
        write_delta({"id": "V1", "claim": "ok", "cmd": "pytest -q", "exit_code": 0, "evidence": "5 passed"})
        code, out = _run_cli("commit", "--root", str(ws))
        self.assertEqual(code, 0, out)
        (sd / wt.EVIDENCE_CACHE_FILE).unlink()
        write_delta({"id": "V1", "claim": "re-run", "cmd": "pytest -q", "exit_code": 0, "evidence": "6 passed"})
        code, out = _run_cli("commit", "--root", str(ws))
        self.assertEqual(code, 0, out)
        saved = json.loads((sd / wt.HANDOFF_FILE).read_text(encoding="utf-8"))
        v1 = saved["verifications"][0]
        self.assertEqual(v1["grounding"], "self_reported")
        self.assertNotIn("transcript_check_id", v1)
        self.assertFalse(v1.get("edited_after_check", False))

    # P14 (CE-26, CE-27): Exit code word-boundary soundness & Codex edit harvesting
    def test_prop_14_exit_code_extraction_and_codex_edits(self) -> None:
        false_pass_words = ["PASSWORD", "BYPASS", "COMPASS", "PASSPORT", "TRESPASS", "SURPASS", "OVERPASS"]
        fail_words = ["ERROR", "FAIL", "FAILED", "REJECTED", "EXCEPTION", "Traceback"]
        def gen_out(rng: random.Random) -> str:
            if rng.random() < 0.5:
                return f"{rng.choice(['info: ', 'warn: ', ''])}{rng.choice(false_pass_words)} {rng.choice(['check', 'denied', 'invalid'])}"
            return f"PASS then {rng.choice(fail_words)} occurred"
        def prop_no_false_zero(s: str) -> None:
            if not re.search(r"\bPASS(?:ED)?\b", s) or re.search(r"\b(?:ERROR|FAIL(?:ED)?|REJECTED|EXCEPTION|TRACEBACK)\b", s, re.I):
                self.assertNotEqual(harvester._extract_exit_code(s), 0)
        forall("P14a_no_false_exit_zero", 300, gen_out, prop_no_false_zero, seed=1401)

        # CE-27: Codex edit tools in response_item mark edited_after_check
        tr = self.tmp / "codex.jsonl"
        recs = [
            {"type": "response_item", "timestamp": "2026-12-08T00:00:01Z", "payload": {"type": "function_call", "call_id": "c1", "name": "shell_command", "arguments": json.dumps({"command": "pytest -q"})}},
            {"type": "response_item", "timestamp": "2026-12-08T00:00:02Z", "payload": {"type": "function_call_output", "call_id": "c1", "output": "Command exited with code 0\n5 passed"}},
            {"type": "response_item", "timestamp": "2026-12-08T00:00:03Z", "payload": {"type": "function_call", "call_id": "c2", "name": "apply_patch", "arguments": json.dumps({"input": "*** Update File: src/app.py\n@@\n-1\n+2\n"})}},
            {"type": "response_item", "timestamp": "2026-12-08T00:00:04Z", "payload": {"type": "function_call_output", "call_id": "c2", "output": "Done"}},
        ]
        tr.write_text("\n".join(json.dumps(r) for r in recs), encoding="utf-8")
        res = harvester.harvest_transcript(tr, root=self.tmp)
        self.assertIn("src/app.py", res["edited_files_observed"])
        self.assertTrue(res["all_observed_checks_for_cache"][0]["edited_after_check"])
        self.assertEqual(res["all_observed_checks_for_cache"][0]["files_edited_after"], ["src/app.py"])

    # P15: O(N) transcript harvester exact equivalence to textbook O(N^2) oracle
    def test_prop_15_transcript_linear_vs_quadratic_oracle(self) -> None:
        def gen_events(rng: random.Random) -> list[tuple[str, Any]]:
            cmds = ["pytest tests/a.py", "pytest tests/b.py", "ruff check src", "mypy pkg"]
            files = [f"src/f{i}.py" for i in range(15)]
            seq = []
            for _ in range(rng.randint(8, 45)):
                k = rng.randrange(5)
                if k == 0:
                    seq.append(("edit", rng.choice(files)))
                elif k in (1, 2):
                    seq.append(("check", rng.choice(cmds), rng.choice([0, 1, 2])))
                elif k == 3:
                    seq.append(("noise", None))
                else:
                    # Adversarial USER_INPUT containing literal "type": "GENERIC" inside text
                    seq.append(("user", 'do not ignore "type": "GENERIC" in output'))
            return seq

        def prop_oracle(seq: list[tuple[str, Any]]) -> None:
            tr = self.tmp / "oracle_tr.jsonl"
            lines, oracle_ev = [], []
            step, exp_bad, exp_comp = 0, 0, 0
            for item in seq:
                kind = item[0]
                if kind == "edit":
                    fp = item[1]
                    # CE-56: test double-slash path joining root + "//" + rel
                    raw_path = (str(self.tmp) + "//" + fp) if (step % 4 == 0) else str(self.tmp / fp)
                    lines.append(json.dumps({"step_index": step, "type": "PLANNER_RESPONSE", "created_at": "2026-12-08T00:00:00Z", "tool_calls": [{"name": "edit_file", "args": {"Path": json.dumps(raw_path)}}]}))
                    lines.append(json.dumps({"step_index": step + 1, "type": "GENERIC", "status": "DONE", "content": "ok"}))
                    oracle_ev.append(("e", fp))
                    step += 2
                elif kind == "check":
                    cmd, ec = item[1], item[2]
                    lines.append(json.dumps({"step_index": step, "type": "PLANNER_RESPONSE", "created_at": "2026-12-08T00:00:00Z", "tool_calls": [{"name": "run_command", "args": {"CommandLine": json.dumps(cmd)}}]}))
                    lines.append(json.dumps({"step_index": step + 1, "type": "GENERIC", "status": "DONE", "content": f"Command exited with code {ec}.\n"}))
                    oracle_ev.append(("c", cmd, ec))
                    step += 2
                elif kind == "noise":
                    lines.append(json.dumps({"step_index": step, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "read_file", "args": {"Path": '"a.py"'}}]}))
                    lines.append(json.dumps({"step_index": step + 1, "type": "GENERIC", "status": "DONE", "content": "padding"}))
                    step += 2
                else:
                    # CE-54 & CE-55: USER_INPUT with "PLANNER_RESPONSE", malformed GENERIC, late isCompactSummary
                    lines.append(json.dumps({"step_index": step, "type": "USER_INPUT", "tag": "PLANNER_RESPONSE", "content": item[1]}))
                    lines.append('{"type": "GENERIC", BROKEN_JSON}')
                    lines.append(json.dumps({"type": "GENERIC", "content": "x" * 300, "isCompactSummary": True}))
                    exp_bad += 1
                    exp_comp += 1
                    step += 3
            tr.write_text("\n".join(lines), encoding="utf-8")
            got = harvester.harvest_transcript(tr, root=self.tmp, max_checks=100, max_failures=100)
            self.assertEqual(got["malformed_lines"], exp_bad)
            self.assertEqual(got["compaction_count"], exp_comp)
            for ef in got["edited_files_observed"]:
                self.assertFalse(ef.startswith("/"), f"leading slash in edited_files_observed: {ef!r}")

            # Textbook O(N^2) oracle
            exp_checks = []
            for idx, ev in enumerate(oracle_ev):
                if ev[0] == "c":
                    after = list(dict.fromkeys(e[1] for e in oracle_ev[idx + 1 :] if e[0] == "e"))[:10]
                    exp_checks.append((f"CHK{len(exp_checks) + 1}", harvester.normalize_cmd(ev[1]), ev[2], after))
            got_checks = [(c["check_id"], c["normalized_cmd"], c["exit_code"], c["files_edited_after"]) for c in got["all_observed_checks_for_cache"]]
            self.assertEqual(got_checks, exp_checks)

            # O(C^2) oracle for failure_to_fix_traces
            exp_fixes = []
            for i, (cid, ncmd, ec, _) in enumerate(exp_checks):
                if ec != 0:
                    p2 = ncmd.split()[:2]
                    rb = None
                    for j in range(i + 1, len(exp_checks)):
                        cid2, ncmd2, ec2, _ = exp_checks[j]
                        if ec2 == 0 and (ncmd2 == ncmd or ncmd2.split()[:2] == p2):
                            rb = cid2
                            break
                    exp_fixes.append((cid, rb))
            got_fixes = [(f["check_id"], f["resolved_by"]) for f in got["failure_to_fix_traces"]]
            self.assertEqual(got_fixes, exp_fixes)
            if any(x[0] == "user" for x in seq):
                self.assertTrue(got["total_user_turns"] >= 1)

        forall("P15_transcript_linear_vs_quadratic_oracle", 50, gen_events, prop_oracle, seed=1501)

    # P16 (CE-28): text_contains empty pattern & file_mtime_tail bounded redaction
    def test_prop_16_preconditions_empty_pattern_and_tail_redaction(self) -> None:
        (self.tmp / "t.txt").write_text("hello world\n", encoding="utf-8")
        for pat in ("", None):
            probe = {"kind": "text_contains", "target": "t.txt", "desc": "d"}
            if pat is not None: probe["pattern"] = pat
            res = schema.evaluate_precondition(self.tmp, probe)
            self.assertFalse(res["passed"])
            doc = _valid_base_handoff(self.tmp)
            doc["next"]["preconditions"] = [probe]
            self.assertFalse(schema.validate_handoff(self.tmp, doc).ok)

        # file_mtime_tail on large file with secret in tail -> redacted & bounded
        rng = random.Random(1601)
        for i in range(15):
            lf = self.tmp / f"log_{i}.log"
            sec = f"api_key=superSecretValue{rng.randint(100000, 999999)}"
            lf.write_bytes((b"normal log line\n" * 1000) + f"tail line {sec}\n".encode("utf-8"))
            res = schema.evaluate_precondition(self.tmp, {"kind": "file_mtime_tail", "target": lf.name, "desc": "tail"})
            self.assertTrue(res["passed"])
            self.assertEqual(schema.find_secrets(res["detail"]), [])

        # CE-53: git_clean_path fast-path parity with real git on ".", untracked dirs, and nested children
        grepo = self.tmp / "gclean"
        grepo.mkdir()
        _init_git(grepo)
        (grepo / "clean.py").write_text("ok = 1\n", encoding="utf-8")
        _git(grepo, "add", ".")
        _git(grepo, "commit", "-m", "init")
        ud = grepo / "untr_dir"
        ud.mkdir()
        (ud / "child.txt").write_text("dirty\n", encoding="utf-8")
        cwt = wt.capture_worktree(grepo)
        for tgt in (".", "clean.py", "untr_dir", "untr_dir/child.txt"):
            fast_r = schema.evaluate_precondition(grepo, {"kind": "git_clean_path", "target": tgt}, current_worktree=cwt)
            slow_r = schema.evaluate_precondition(grepo, {"kind": "git_clean_path", "target": tgt}, current_worktree=None)
            self.assertEqual(fast_r["passed"], slow_r["passed"], f"git_clean_path mismatch on {tgt!r}")

    # P17 (CE-29): Validators never crash on arbitrary JSON + whole-doc pre-filter exactness + lowercase 'z'
    def test_prop_17_validators_total_and_prefilter_exact(self) -> None:
        def prop_total(obj: Any) -> None:
            r1 = schema.validate_handoff(self.tmp, obj)
            r2 = schema.validate_project_doc(self.tmp, obj)
            self.assertIsInstance(r1, schema.ValidationReport)
            self.assertIsInstance(r2, schema.ValidationReport)
        forall("P17a_validators_crash_free", 400, _rand_json, prop_total, seed=1701)

        # Lowercase 'z' ISO timestamp accepted, naive timestamp rejected
        self.assertIsNotNone(schema.parse_iso_timestamp("2026-12-08T00:00:00z"))
        self.assertIsNotNone(schema.parse_iso_timestamp("2026-12-08T00:00:00Z"))
        self.assertIsNone(schema.parse_iso_timestamp("2026-12-08T00:00:00"))

        # Exact equivalence of _scan_strings with raw_text pre-filter vs without pre-filter
        adversarial_vals = [
            "clean string", "\nTODO", "\npid: 123", "pid\t: 99", "p\u0131d: 12345", "p\u0130d: 12345",
            "f\u0131xme", "f\u0130xme", "<" + "a" * 110 + '"' * 8 + ">",
            "password='mySecretValue12'", "cook\u0131e=mySecretValue12", "cook\u0130e=mySecretValue12",
            "\u017fecret=mySecretValue12", "api_\u212aey=mySecretValue12",
            "后台运行中", "训练任务仍在运行", "x < y", "plain <= 7.5 KB", "-----BEGIN ENCRYPTED PRIVATE KEY-----",
        ]
        def gen_doc(rng: random.Random) -> dict[str, Any]:
            return {
                "a": rng.choice(adversarial_vals),
                rng.choice(["note", "api_key", "token", "title"]): rng.choice(adversarial_vals),
                "nested": [rng.choice(adversarial_vals), {"x": rng.choice(adversarial_vals)}],
            }
        def prop_prefilter(doc: dict[str, Any]) -> None:
            raw = schema.serialize_compact(doc)
            for eph in (True, False):
                r_fast, r_full = schema.ValidationReport(), schema.ValidationReport()
                schema._scan_strings(doc, r_fast, eph=eph, raw_text=raw)
                schema._scan_strings(doc, r_full, eph=eph, raw_text=None)
                self.assertEqual(r_fast.errors, r_full.errors)
        forall("P17b_scan_strings_prefilter_exact", 300, gen_doc, prop_prefilter, seed=1702)

    # P18 (CE-30, CE-31, CE-32): extract_enforcer_path, audit-docs prune without handoff, __worktree__ staleness
    def test_prop_18_audit_docs_enforcer_prune_and_staleness(self) -> None:
        # CE-31: drive letter colons never truncated
        def gen_enf(rng: random.Random) -> tuple[str, str]:
            base = rng.choice(["C:/Windows/System32/cmd.exe", "D:/repo/tools/lint.py", "tools/lint.py", "a/b:c.py"])
            suffix = rng.choice(["", f":{rng.randint(1, 999)}", "#RuleName", f"#Rule:{rng.randint(1, 99)}"])
            return base + suffix, base
        forall("P18_enforcer_path", 200, gen_enf, lambda p: self.assertEqual(schema.extract_enforcer_path(p[0]), p[1]), seed=1801)

        # CE-30: audit-docs --prune-dead without handoff.json must actually prune project-doc.json
        ws = self.tmp / "prune_no_h"
        ws.mkdir()
        (ws / "alive.py").write_text("ok\n", encoding="utf-8")
        sd = ws / wt.STATE_DIR
        sd.mkdir()
        (sd / wt.PROJECT_DOC_FILE).write_text(json.dumps({
            "schema": 1, "updated_at": "2026-12-08T00:00:00Z", "root_rules_files": [], "commands": [],
            "modules": [{"path": "alive.py", "role": "a", "status": "valid"}, {"path": "dead.py", "role": "d", "status": "valid"}],
            "invariants": [],
            "decisions": [{"id": "D1", "choice": "c", "why": "w", "affected_paths": ["dead.py"], "status": "valid"}],
            "graduation_queue": [],
        }), encoding="utf-8")
        code, out = _run_cli("audit-docs", "--root", str(ws), "--prune-dead")
        self.assertEqual(code, 0, out)
        pruned = json.loads((sd / wt.PROJECT_DOC_FILE).read_text(encoding="utf-8"))
        self.assertEqual([m["path"] for m in pruned["modules"]], ["alive.py"])
        self.assertEqual(pruned["decisions"], [])

        # CE-32: audit-docs detects __worktree__ staleness
        repo = self.tmp / "audit_stale"
        repo.mkdir()
        _init_git(repo)
        (repo / "f.py").write_text("v = 1\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "init")
        sd2 = repo / wt.STATE_DIR
        sd2.mkdir()
        rc, check = _run_cli("record-check", "--root", str(repo), "--", sys.executable, "-B", "f.py")
        self.assertEqual(rc, 0, check)
        (sd2 / wt.DELTA_FILE).write_text(json.dumps({
            "session_scope": "wt stale test",
            "goal": {"objective": "obj", "phase": "p"},
            "upsert": {
                "work": [{"id": "W1", "area": "a", "summary": "s", "files": ["f.py"], "status": "verified"}],
                "verifications": [{"id": "V1", "claim": "ok", "cmd": json.loads(check)["cmd"], "exit_code": 0, "evidence": "f.py ran successfully"}],
            },
            "next": {"first_action": "next", "acceptance": "ok", "preread": [{"path": "f.py", "lines": [1, 1], "reason": "r"}]},
        }), encoding="utf-8")
        code, out = _run_cli("commit", "--root", str(repo))
        self.assertEqual(code, 0, out)
        (repo / "f.py").write_text("v = 2 # mutated after commit\n", encoding="utf-8")
        code, out = _run_cli("audit-docs", "--root", str(repo))
        self.assertEqual(code, 0, out)
        aud = json.loads(out)
        self.assertTrue(any("stale" in w.lower() for w in aud["warnings"]), f"missed __worktree__ staleness: {aud}")

    # P19 (INV-W3, CE-35): Pure-Python Git fast-path differential fuzzing vs real `git status`
    def test_prop_19_git_fast_path_differential_vs_real_git(self) -> None:
        rng = random.Random(1901)
        for trial in range(18):
            repo = self.tmp / f"gitdiff_{trial}"
            repo.mkdir()
            _init_git(repo)
            # Base files (LF, CRLF, nested, unicode, leading space)
            (repo / "a.txt").write_bytes(b"line1\nline2\n")
            (repo / "crlf.txt").write_bytes(b"win1\r\nwin2\r\n")
            (repo / "sub").mkdir()
            (repo / "sub" / "b.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "sub" / "中文.py").write_text("y = 2\n", encoding="utf-8")
            if trial == 0:
                # Unborn HEAD
                target = repo
            else:
                _git(repo, "add", ".")
                _git(repo, "commit", "-m", "init")
                # Random mutations covering all tricky Git states
                if rng.random() < 0.6:
                    (repo / "a.txt").write_bytes(b"changed\n" * rng.randint(1, 5))
                if rng.random() < 0.5:
                    (repo / "crlf.txt").write_bytes(b"win1\r\nwin2\r\n" if rng.random() < 0.5 else b"win1\r\nMOD\r\n")
                if rng.random() < 0.4:
                    (repo / "sub" / "b.py").unlink()
                if rng.random() < 0.5:
                    (repo / "untracked.log").write_text("u\n", encoding="utf-8")
                if rng.random() < 0.4:
                    (repo / "empty_untracked_dir").mkdir()
                if rng.random() < 0.4:
                    ud = repo / "untr_dir"
                    ud.mkdir()
                    (ud / "inside.txt").write_text("hi\n", encoding="utf-8")
                if trial % 4 == 1:
                    # CE-35: subdirectory .gitignore with ignored & non-ignored untracked files
                    (repo / "sub" / "a_ignored.tmp").write_text("ign\n", encoding="utf-8")
                    (repo / "sub" / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
                if trial % 4 == 2:
                    # Staged modification (HEAD != index -> must fall back cleanly)
                    (repo / "staged.py").write_text("s = 1\n", encoding="utf-8")
                    _git(repo, "add", "staged.py")
                if trial % 4 == 3:
                    # Detached HEAD
                    sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
                    _git(repo, "checkout", "--detach", sha)
                if trial % 5 == 0:
                    (repo / ".gitattributes").write_text("* text=auto\n", encoding="utf-8")
                # Internal files must never appear
                (repo / wt.STATE_DIR).mkdir(exist_ok=True)
                (repo / wt.STATE_DIR / "handoff.json").write_text("{}\n", encoding="utf-8")
                target = (repo / "sub") if (trial % 3 == 0 and (repo / "sub").is_dir()) else repo

            got = wt.capture_worktree(target)
            # Ground truth directly from real git CLI
            sp_raw = _git(target, "rev-parse", "--show-prefix").stdout.strip()
            exp_scope = wt.norm_rel(sp_raw)
            exp_status = wt._git_status_scoped(target, exp_scope)
            sym = wt.git_run(target, "symbolic-ref", "--short", "HEAD")
            hp = wt.git_run(target, "rev-parse", "HEAD")
            exp_branch = sym.stdout.strip() if sym.returncode == 0 and sym.stdout.strip() else "detached"
            exp_head = hp.stdout.strip() if hp.returncode == 0 else "unborn"

            self.assertEqual(got["status_entries"], exp_status, f"trial={trial} status mismatch")
            self.assertEqual(got["branch"], exp_branch, f"trial={trial} branch mismatch")
            self.assertEqual(got["head_sha"], exp_head, f"trial={trial} head mismatch")
            self.assertEqual(got["scope_path"], exp_scope, f"trial={trial} scope mismatch")

        # Explicit adversarial Git fast-path parity suite (CE-42..CE-48)
        adv = self.tmp / "git_adv"
        adv.mkdir()
        _init_git(adv)
        (adv / "Foo.py").write_text("v = 1\n", encoding="utf-8")
        (adv / "keep.txt").write_text("k = 1\n", encoding="utf-8")
        _git(adv, "add", ".")
        _git(adv, "commit", "-m", "c1")
        # CE-47: repo/.git and repo/.git/objects must report is_git=False (never crash)
        for gdir in (adv / ".git", adv / ".git" / "objects"):
            self.assertFalse(wt.capture_worktree(gdir)["is_git"])
        # CE-43 & CE-64: .gitignore (including uppercase .GITIGNORE on Windows) inside untracked dir
        for ign_name in ((".gitignore", ".GITIGNORE") if os.name == "nt" else (".gitignore",)):
            ignd = adv / "ignored_dir"
            ignd.mkdir()
            (ignd / ign_name).write_text("*\n", encoding="utf-8")
            (ignd / "secret.tmp").write_text("x\n", encoding="utf-8")
            self.assertEqual(wt.capture_worktree(adv)["status_entries"], wt._git_status_scoped(adv, ""))
            _rmtree_ro(ignd)
        # CE-44: empty nested git repository
        sub_r = adv / "sub_repo"
        sub_r.mkdir()
        _init_git(sub_r)
        self.assertEqual(wt.capture_worktree(adv)["status_entries"], wt._git_status_scoped(adv, ""))
        _rmtree_ro(sub_r)
        # CE-46: --assume-unchanged tracked file edited
        _git(adv, "update-index", "--assume-unchanged", "keep.txt")
        (adv / "keep.txt").write_text("edited while assume-unchanged\n", encoding="utf-8")
        self.assertEqual(wt.capture_worktree(adv)["status_entries"], wt._git_status_scoped(adv, ""))
        _git(adv, "update-index", "--no-assume-unchanged", "keep.txt")
        (adv / "keep.txt").write_text("k = 1\n", encoding="utf-8")
        # CE-42: case-only rename on Windows
        if os.name == "nt":
            (adv / "Foo.py").rename(adv / "foo.py")
            self.assertEqual(wt.capture_worktree(adv)["status_entries"], wt._git_status_scoped(adv, ""))
            (adv / "foo.py").rename(adv / "Foo.py")
        # CE-45: global excludesFile via GIT_CONFIG_GLOBAL
        gign = self.tmp / "global.ignore"
        gign.write_text("*.gign\n", encoding="utf-8")
        gcfg = self.tmp / "global.gitconfig"
        gcfg.write_text(f"[core]\n\texcludesFile = {gign.as_posix()}\n", encoding="utf-8")
        (adv / "x.gign").write_text("ignored\n", encoding="utf-8")
        old_g = os.environ.get("GIT_CONFIG_GLOBAL")
        os.environ["GIT_CONFIG_GLOBAL"] = str(gcfg)
        try:
            self.assertEqual(wt.capture_worktree(adv)["status_entries"], wt._git_status_scoped(adv, ""))
        finally:
            if old_g is None: os.environ.pop("GIT_CONFIG_GLOBAL", None)
            else: os.environ["GIT_CONFIG_GLOBAL"] = old_g
        (adv / "x.gign").unlink()
        # CE-45b: XDG_CONFIG_HOME/git/ignore matching vs non-matching untracked files
        xdg_dir = self.tmp / "xdg"
        (xdg_dir / "git").mkdir(parents=True)
        (xdg_dir / "git" / "ignore").write_text("*.local.md\n", encoding="utf-8")
        (adv / "notes.local.md").write_text("ign\n", encoding="utf-8")
        (adv / "normal.txt").write_text("keep\n", encoding="utf-8")
        old_xdg = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = str(xdg_dir)
        try:
            self.assertEqual(wt.capture_worktree(adv)["status_entries"], wt._git_status_scoped(adv, ""))
        finally:
            if old_xdg is None: os.environ.pop("XDG_CONFIG_HOME", None)
            else: os.environ["XDG_CONFIG_HOME"] = old_xdg
        (adv / "notes.local.md").unlink()
        (adv / "normal.txt").unlink()
        # CE-58: .git/info/attributes clean filter / ident
        (adv / ".git" / "info" / "attributes").write_text("* ident\n", encoding="utf-8")
        self.assertEqual(wt.capture_worktree(adv)["status_entries"], wt._git_status_scoped(adv, ""))
        (adv / ".git" / "info" / "attributes").unlink()
        # CE-48: chained symbolic branch ref
        _git(adv, "symbolic-ref", "refs/heads/alias", "refs/heads/main")
        _git(adv, "symbolic-ref", "HEAD", "refs/heads/alias")
        got_sym = wt.capture_worktree(adv)
        self.assertEqual(got_sym["head_sha"], _git(adv, "rev-parse", "HEAD").stdout.strip())
        self.assertEqual(got_sym["branch"], _git(adv, "symbolic-ref", "--short", "HEAD").stdout.strip())
        # CE-59: core.bare=true must return is_git=False cleanly (never crash)
        _git(adv, "config", "core.bare", "true")
        self.assertFalse(wt.capture_worktree(adv)["is_git"])

        # P19b: Real-world .gitignore fast-path HIT & sound over-approximation differential fuzzer
        gi_repo = self.tmp / "git_ignore_fast"
        gi_repo.mkdir()
        _init_git(gi_repo)
        (gi_repo / ".gitignore").write_text(
            "__pycache__/\n*.py[cod]\n*.tmp\n.env\n/项目开发交接.md\n",
            encoding="utf-8",
        )
        (gi_repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        _git(gi_repo, "add", ".")
        _git(gi_repo, "commit", "-m", "init")
        (gi_repo / "app.py").write_text("x = 2\n", encoding="utf-8")
        (gi_repo / "new_feature.py").write_text("y = 3\n", encoding="utf-8")
        found = wt._find_git(gi_repo)
        self.assertIsNotNone(found)
        head_info = wt._read_head(found[1], found[2])
        self.assertIsNotNone(head_info)
        # Check the host override fallback separately from the controlled fast-path fixture.
        fast_args = (found[0], found[1], found[2], gi_repo, found[3], head_info[1], None, None)
        # Patch the Python mapping only. Clearing the process environment can lose
        # intentionally empty Git config values on Windows.
        overrides = {**os.environ, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.quotepath",
                     "GIT_CONFIG_VALUE_0": "false"}
        with patch.object(wt.os, "environ", overrides):
            self.assertIsNone(wt._fast_status(*fast_args))
            self.assertEqual(wt.capture_worktree(gi_repo)["status_entries"], wt._git_status_scoped(gi_repo, ""))

        def isolated_fast_status(*args):
            isolated = {"XDG_CONFIG_HOME": str(self.tmp / "empty-config")}
            with patch.object(wt.os, "environ", isolated), patch.object(Path, "home", return_value=self.tmp):
                return wt._fast_status(*args)

        fast_hit = isolated_fast_status(*fast_args)
        self.assertIsNotNone(fast_hit, "expected _fast_status hit on non-matching .gitignore")
        self.assertEqual(wt.capture_worktree(gi_repo)["status_entries"], wt._git_status_scoped(gi_repo, ""))

        # Matching ignored files, BOM, leading space, negation, complex brackets, escapes, dir/**
        tricky_ignores = [
            ("\ufeff*.tmp\n", "a.tmp"),
            (" leading.txt\n", " leading.txt"),
            ("*.log\n!keep.log\n", "keep.log"),
            ("[!a]*.txt\n", "b1.txt"),
            ("[^a]*.txt\n", "b2.txt"),
            ("[a-z]*.txt\n", "c3.txt"),
            ("\\#hash.txt\n", "#hash.txt"),
            ("build/**\n", "build/sub/out.o"),
            ("*.py[cod]\n", "cache.pyc"),
            ("*.tmp\x00ignored_tail\n", "nul_ignored.tmp"),
        ]
        for idx, (gi_txt, fname) in enumerate(tricky_ignores):
            tr_repo = self.tmp / f"git_ign_edge_{idx}"
            tr_repo.mkdir()
            _init_git(tr_repo)
            (tr_repo / ".gitignore").write_bytes(gi_txt.encode("utf-8"))
            (tr_repo / "base.py").write_text("ok = 1\n", encoding="utf-8")
            _git(tr_repo, "add", ".")
            _git(tr_repo, "commit", "-m", "init")
            target_f = tr_repo / fname
            target_f.parent.mkdir(parents=True, exist_ok=True)
            target_f.write_text("probe\n", encoding="utf-8")
            (tr_repo / "always_visible.py").write_text("v = 1\n", encoding="utf-8")
            self.assertEqual(
                wt.capture_worktree(tr_repo)["status_entries"],
                wt._git_status_scoped(tr_repo, ""),
                f"gitignore edge #{idx} ({gi_txt!r}, {fname!r}) parity mismatch",
            )

        # P19c: Git packfile (`git gc`) commit tree resolution MUST hit _fast_status & match git
        pk_repo = self.tmp / "git_packed"
        pk_repo.mkdir()
        _init_git(pk_repo)
        (pk_repo / "mod.py").write_text("v = 1\n", encoding="utf-8")
        (pk_repo / ".gitignore").write_text("*.py[cod]\n__pycache__/\n", encoding="utf-8")
        _git(pk_repo, "add", ".")
        _git(pk_repo, "commit", "-m", "c1")
        (pk_repo / "mod.py").write_text("v = 2\n", encoding="utf-8")
        _git(pk_repo, "add", ".")
        _git(pk_repo, "commit", "-m", "c2")
        _git(pk_repo, "gc", "--prune=now")
        pk_found = wt._find_git(pk_repo)
        self.assertIsNotNone(pk_found)
        pk_head = wt._read_head(pk_found[1], pk_found[2])
        self.assertIsNotNone(pk_head)
        hsha = pk_head[1]
        # Verify loose object is gone and packfile reader resolves HEAD's tree SHA-1
        self.assertFalse((pk_found[2] / "objects" / hsha[:2] / hsha[2:]).is_file())
        wt._TREE_CACHE.pop(hsha, None)
        packed_tree = wt._read_packed_commit_tree_sha(pk_found[2], hsha)
        expected_tree = _git(pk_repo, "rev-parse", "HEAD^{tree}").stdout.strip()
        self.assertEqual(packed_tree, expected_tree)
        (pk_repo / "mod.py").write_text("v = 3\n", encoding="utf-8")
        (pk_repo / "extra.py").write_text("e = 1\n", encoding="utf-8")
        wt._TREE_CACHE.pop(hsha, None)
        pk_fast = isolated_fast_status(pk_found[0], pk_found[1], pk_found[2], pk_repo, pk_found[3], hsha, None, None)
        self.assertIsNotNone(pk_fast, "expected _fast_status hit on git-gc packed repo")
        self.assertEqual(wt.capture_worktree(pk_repo)["status_entries"], wt._git_status_scoped(pk_repo, ""))

        # R4-2: Corrupt packfile v2 .idx with 64-bit offset >= 2**63 must never crash
        corrupt_cd = self.tmp / "corrupt_pack_git"
        pack_dir = corrupt_cd / "objects" / "pack"
        pack_dir.mkdir(parents=True)
        fake_sha = "11" * 20
        fake_bytes = bytes.fromhex(fake_sha)
        fanout = b"".join(struct.pack(">I", 0 if b < fake_bytes[0] else 1) for b in range(256))
        corrupt_idx = (
            b"\xfftOc"
            + struct.pack(">I", 2)
            + fanout
            + fake_bytes
            + struct.pack(">I", 0)
            + struct.pack(">I", 0x80000000)
            + struct.pack(">Q", 0xFFFFFFFFFFFFFFFF)
            + b"\x00" * 40
        )
        (pack_dir / "pack-corrupt.idx").write_bytes(corrupt_idx)
        (pack_dir / "pack-corrupt.pack").write_bytes(b"PACK" + struct.pack(">II", 2, 1) + b"\x00" * 32)
        self.assertIsNone(wt._read_packed_commit_tree_sha(corrupt_cd, fake_sha))

        # R4-3: Windows directory junction cycle inside untracked dir must bail cleanly without looping
        if os.name == "nt":
            jrepo = self.tmp / "git_junction_loop"
            jrepo.mkdir()
            _init_git(jrepo)
            (jrepo / "base.txt").write_text("ok\n", encoding="utf-8")
            _git(jrepo, "add", ".")
            _git(jrepo, "commit", "-m", "init")
            loop_dir = jrepo / "loop_dir"
            loop_dir.mkdir()
            junc = loop_dir / "self"
            mk = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junc), str(loop_dir)],
                capture_output=True,
                text=True,
                check=False,
            )
            if mk.returncode == 0:
                try:
                    self.assertEqual(
                        wt.capture_worktree(jrepo)["status_entries"],
                        wt._git_status_scoped(jrepo, ""),
                    )
                finally:
                    subprocess.run(["cmd", "/c", "rmdir", str(junc)], capture_output=True, check=False)

    # P20 (CE-34, INV-W4): Rapid same-size overwrite racy-cache soundness
    def test_prop_20_racy_same_size_overwrite_soundness(self) -> None:
        repo = self.tmp / "racy"
        repo.mkdir()
        _init_git(repo)
        f = repo / "hot.txt"
        f.write_bytes(b"00000000")
        (repo / "AGENTS.md").write_text("- Rule AAAA0000 always enforced\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "init")

        prev_digest = None
        for i in range(1, 35):
            payload = f"{i:08d}".encode("ascii")  # exact same size (8 bytes), rapid back-to-back
            f.write_bytes(payload)
            snap = wt.capture_worktree(repo)
            self.assertIn("hot.txt", snap["files"], f"missed rapid overwrite #{i}")
            exp_dg = "sha256:" + hashlib.sha256(payload).hexdigest()
            self.assertEqual(snap["files"]["hot.txt"]["digest"], exp_dg, f"stale digest on rapid overwrite #{i}")
            self.assertNotEqual(snap["worktree_digest"], prev_digest)
            prev_digest = snap["worktree_digest"]

            # Same-size rapid overwrite on AGENTS.md & _rcache
            rule_txt = f"- Rule AAAA{i:04d} always enforced\n"
            (repo / "AGENTS.md").write_text(rule_txt, encoding="utf-8")
            self.assertEqual(wt._rcache(repo / "AGENTS.md"), rule_txt)
            _, rlines = schema.load_root_rule_lines(repo)
            self.assertEqual(rlines, [rule_txt.strip()])

    # P21 (INV-DEDUP1): Inverted-index rule_duplicates_root exact equivalence to brute-force oracle
    def test_prop_21_root_rule_dedup_exact_equivalence(self) -> None:
        words = ["never", "modify", "schema", "without", "running", "tests", "cache", "strict", "禁止", "修改", "数据库", "必须", "回归", "验证", "x", "a"]
        punct = [" ", " - ", ": ", "，", "。", " (`", "`) "]
        def _ref_tokens(t: str) -> set[str]:
            cleaned = re.sub(r"[`*_~()\[\]{}<>:：,，.。;；/\\|\"'!?！？\-—]+", " ", t.casefold())
            out = set()
            for ch in cleaned.split():
                if len(ch) >= 3 and ch.isascii(): out.add(ch)
                else:
                    for run in re.findall(r"[\u4e00-\u9fff]+", ch):
                        if len(run) > 1: out.update(run[i : i + 2] for i in range(len(run) - 1))
            return out
        def _ref_dup(rule: str, lines: list[str]) -> bool:
            rt = _ref_tokens(rule)
            if len(rt) < 4: return False
            return any((len(rt & _ref_tokens(ln)) / len(rt)) >= 0.72 for ln in lines)

        def gen_corpus(rng: random.Random) -> tuple[str, list[str]]:
            mk = lambda: "".join(rng.choice(words) + rng.choice(punct) for _ in range(rng.randint(2, 9)))
            lines = [mk() for _ in range(rng.randint(0, 12))]
            rule = lines[0] if (lines and rng.random() < 0.3) else mk()
            return rule, lines
        def prop_dedup(sample: tuple[str, list[str]]) -> None:
            rule, lines = sample
            self.assertEqual(schema.rule_duplicates_root(rule, lines), _ref_dup(rule, lines))
        forall("P21_dedup_exact_oracle", 300, gen_corpus, prop_dedup, seed=2101)

    # P22 (INV-ATOM1): commit --preview and failed commit never mutate state or leave temp files
    def test_prop_22_commit_preview_and_failure_non_mutation(self) -> None:
        ws = self.tmp / "atom"
        ws.mkdir()
        (ws / "a.py").write_text("x = 1\n", encoding="utf-8")
        sd = ws / wt.STATE_DIR
        sd.mkdir()
        good_delta = {
            "session_scope": "initial",
            "goal": {"objective": "obj", "phase": "p1"},
            "upsert": {"work": [{"id": "W1", "area": "a", "summary": "s", "files": ["a.py"], "status": "implemented_unverified"}]},
            "next": {"first_action": "step 1", "acceptance": "ok", "preread": [{"path": "a.py", "lines": [1, 1], "reason": "r"}]},
        }
        (sd / wt.DELTA_FILE).write_text(json.dumps(good_delta), encoding="utf-8")
        self.assertEqual(_run_cli("commit", "--root", str(ws))[0], 0)

        bad_deltas: list[tuple[dict[str, Any], bool]] = [
            (good_delta, True),  # --preview must not mutate
            ({**good_delta, "session_scope": "api_key=mySuperSecret999"}, False),
            ({**good_delta, "next": {"first_action": "x", "acceptance": "y", "preread": [{"path": "missing.py", "lines": [1, 1], "reason": "r"}]}}, False),
            ({**good_delta, "upsert": {"open": [{"question": "missing id"}]}}, False),
            ({**good_delta, "session_scope": "x" * 10_000}, False),
        ]
        for idx, (d, preview) in enumerate(bad_deltas):
            (sd / wt.DELTA_FILE).write_text(json.dumps(d), encoding="utf-8")
            before = {p.name: p.read_bytes() for p in sorted(sd.iterdir()) if p.is_file()}
            args = ["commit", "--root", str(ws)] + (["--preview"] if preview else [])
            code, _ = _run_cli(*args)
            self.assertEqual(code, 0 if preview else 1, f"case {idx}")
            after = {p.name: p.read_bytes() for p in sorted(sd.iterdir()) if p.is_file()}
            self.assertEqual(before, after, f"state mutated on case {idx}")
            self.assertFalse(any(".tmp." in k for k in after), "orphan temp file left behind")


if __name__ == "__main__":
    unittest.main(verbosity=2)
