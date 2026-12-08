#!/usr/bin/env python3
"""
diff.py

Compare two directory trees and optionally synchronize them.

The tool compares relative paths under two roots. It can copy files that exist
only on one side, detect files that exist on both sides but differ by metadata,
optionally hash equal-sized files to verify their contents, and resolve conflicts
according to a selected policy.

Default behavior is safe: synchronization runs in dry-run mode unless --apply is
provided. Optional SSH scanning/hashing and persistent hash cache; progress is
reported to stderr. Hash cache is enabled by default when hashing; use --no-hash-cache to disable.
Both roots always denote their CONTENTS, regardless of a trailing slash.
"""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import tempfile
import fnmatch
import hashlib
import inspect
import json
import shlex
import sqlite3
import stat
import subprocess
import threading
import time
from contextlib import ExitStack
import os
import shutil
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple


@dataclass
class Entry:
    rel: str
    kind: str
    size: Optional[int]
    mtime_ns: Optional[int]
    signature: Optional[Tuple[int, ...]] = None


@dataclass
class FileConflict:
    rel: str
    left: Entry
    right: Entry
    proposal: Optional[str]
    reason: str


@dataclass
class EqualHashMtimeDiff:
    rel: str
    left: Entry
    right: Entry
    hash_value: str
    hash_alg: str


@dataclass
class Counters:
    copied: int = 0
    updated: int = 0
    deleted: int = 0
    touched: int = 0
    skipped: int = 0
    errors: int = 0


def eprint(*args, **kwargs) -> None:
    print(*args, file=sys.stderr, **kwargs)


def out(quiet: bool, *args, **kwargs) -> None:
    if not quiet:
        print(*args, **kwargs)


def should_ignore(rel: str, patterns: List[str]) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(name, p) for p in patterns)


def stat_signature(st):
    return (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_dev, st.st_ino)


def iter_scan(root, ignore, max_depth, follow_symlinks, on_path):
    """One DirEntry.stat per entry; depth-first traversal without Python recursion."""
    root_st = os.stat(root)
    if not stat.S_ISDIR(root_st.st_mode):
        raise NotADirectoryError(os.fspath(root))
    if max_depth == 0:
        return
    seen = {(root_st.st_dev, root_st.st_ino)} if follow_symlinks else set()
    on_path(".")
    stack = [(os.scandir(root), "", 0)]
    try:
        while stack:
            entries, prefix, depth = stack[-1]
            item = next(entries, None)
            if item is None:
                entries.close()
                stack.pop()
                continue
            rel = prefix + "/" + item.name if prefix else item.name
            if should_ignore(rel, ignore):
                continue
            on_path(rel)
            try:
                st = item.stat(follow_symlinks=follow_symlinks)
            except FileNotFoundError:
                # Preserve dangling links when following; do not silently ignore
                # disappearing ordinary entries and plan false copies/deletions.
                if follow_symlinks and item.is_symlink():
                    yield (rel, "other", None, None, None)
                    continue
                raise
            mode = st.st_mode
            if stat.S_ISLNK(mode):
                kind = "link"
            elif stat.S_ISDIR(mode):
                kind = "dir"
            elif stat.S_ISREG(mode):
                kind = "file"
            else:
                kind = "other"
            yield (rel, kind, st.st_size if kind == "file" else None,
                   st.st_mtime_ns, stat_signature(st) if kind == "file" else None)
            if kind == "dir" and (max_depth is None or depth + 1 < max_depth):
                if follow_symlinks:
                    ident = (st.st_dev, st.st_ino)
                    if ident in seen:
                        continue
                    seen.add(ident)
                stack.append((os.scandir(item.path), rel, depth + 1))
    finally:
        for entries, _, _ in stack:
            entries.close()


def human_bytes(n):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if abs(n) < 1024 or unit == "PiB":
            return f"{n:.1f} {unit}"
        n /= 1024


class Progress:
    """Periodic stderr heartbeat, also while an I/O call is blocked."""
    def __init__(self, interval, quiet):
        self.enabled = not quiet and interval > 0
        self.interval = interval
        self.stop_event = threading.Event()
        self.started = self.phase_started = time.monotonic()
        self.phase = "Startup"
        self.current = ""
        self.count = 0
        self.total = None
        self.hash_stats = None
        self.thread = None

    def __enter__(self):
        if self.enabled:
            self.thread = threading.Thread(target=self._heartbeat, daemon=True)
            self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop_event.set()
        if self.thread:
            self.thread.join()

    def _heartbeat(self):
        while not self.stop_event.wait(self.interval):
            self.report()

    def report(self, extra=""):
        if not self.enabled:
            return
        elapsed = max(time.monotonic() - self.phase_started, 0.001)
        count, total = self.count, self.total
        msg = f"[+{time.monotonic()-self.started:.1f}s] {self.phase}: {count:,}"
        if total is not None:
            msg += f"/{total:,}" + (f" ({count/total:.1%})" if total else "")
        msg += f" | {elapsed:.1f}s | {count/elapsed:.1f} items/s"
        hash_stats = self.hash_stats
        if hash_stats is not None:
            read, cached, planned, hits, left_read, right_read = hash_stats
            msg += (f" | read {human_bytes(read)} | cache {hits:,} hits / {human_bytes(cached)}"
                    f" | covered {human_bytes(read+cached)} / {human_bytes(planned)}"
                    f" | read rate {human_bytes(read/elapsed)}/s"
                    f" | LEFT {human_bytes(left_read/elapsed)}/s | RIGHT {human_bytes(right_read/elapsed)}/s")
            if read + cached and read + cached < planned:
                msg += f" | ETA ~{(planned-read-cached)*elapsed/(read+cached):.0f}s"
        if self.current:
            msg += " | " + repr(self.current)
        if extra:
            msg += " | " + extra
        print(msg, file=sys.stderr, flush=True)

    def begin(self, phase, total=None):
        self.phase, self.total = phase, total
        self.count, self.current, self.hash_stats = 0, "", None
        self.phase_started = time.monotonic()
        self.report("START")

    def finish(self):
        self.report("DONE")

    def items(self, iterable):
        for item in iterable:
            self.current = getattr(item, "rel", "")
            yield item
            self.count += 1


def scan_tree(root, ignore, max_depth, follow_symlinks, progress, remote=None):
    result = {}
    def on_path(path):
        progress.current = path
    if remote:
        rows = remote.scan(ignore, max_depth, follow_symlinks, on_path)
    else:
        rows = iter_scan(root, ignore, max_depth, follow_symlinks, on_path)
    for rel, kind, size, mtime_ns, signature in rows:
        if not rel or rel.startswith("/") or any(p in ("", ".", "..") for p in rel.split("/")):
            raise OSError(f"Invalid relative path: {rel!r}")
        result[rel] = Entry(rel, kind, size, mtime_ns,
                            tuple(signature) if signature is not None else None)
        progress.count += 1
        progress.current = rel
    return result


def fmt_mtime(mtime_ns: Optional[int]) -> str:
    if mtime_ns is None:
        return "n/a"

    return datetime.fromtimestamp(mtime_ns / 1_000_000_000).strftime("%Y-%m-%d %H:%M:%S")


def fmt_size(size: Optional[int]) -> str:
    if size is None:
        return "n/a"

    return str(size)


def same_file_metadata(left: Entry, right: Entry, tolerance_seconds: float) -> bool:
    """Return True when two files have matching size and close-enough mtime."""
    if left.size != right.size:
        return False

    if left.mtime_ns is None or right.mtime_ns is None:
        return left.mtime_ns == right.mtime_ns

    tolerance_ns = int(tolerance_seconds * 1_000_000_000)
    return abs(left.mtime_ns - right.mtime_ns) <= tolerance_ns


def hash_file(path, algorithm, expected, on_bytes, chunk_size=1024*1024):
    """Check snapshot metadata before/after hashing to detect concurrent changes."""
    h = hashlib.new(algorithm)
    with open(path, "rb") as f:
        before = stat_signature(os.fstat(f.fileno()))
        if expected is not None and before != tuple(expected):
            raise OSError(f"File changed since scan: {path!r}")
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
            on_bytes(len(chunk))
        if stat_signature(os.fstat(f.fileno())) != before:
            raise OSError(f"File changed during hashing: {path!r}")
    return h.hexdigest()


def remote_worker():
    """Executed on the SSH server; JSON-lines protocol, no writes to the NAS."""
    def emit(*values):
        print(json.dumps(values, ensure_ascii=True), flush=True)
    for line in sys.stdin:
        try:
            request = json.loads(line)
            op, root = request[:2]
            if op == "scan":
                ignore, depth, follow = request[2:]
                last = [0.0]
                batch = []
                def flush_batch():
                    if batch:
                        emit("entries", batch)
                        batch.clear()
                def on_path(path):
                    now = time.monotonic()
                    if now - last[0] >= 1:
                        flush_batch()
                        emit("path", path)
                        last[0] = now
                for row in iter_scan(root, ignore, depth, follow, on_path):
                    batch.append(row)
                    if len(batch) >= 256:
                        flush_batch()
                flush_batch()
                emit("done")
            elif op == "hash":
                rel, alg, expected = request[2:]
                if any(p in ("", ".", "..") for p in rel.split("/")):
                    raise ValueError("Invalid relative path")
                pending = [0]
                last = [time.monotonic()]
                def on_bytes(n):
                    pending[0] += n
                    now = time.monotonic()
                    if now - last[0] >= 1:
                        emit("bytes", pending[0])
                        pending[0] = 0
                        last[0] = now
                digest = hash_file(os.path.join(root, rel), alg, expected, on_bytes)
                if pending[0]:
                    emit("bytes", pending[0])
                emit("digest", digest)
            else:
                raise ValueError("Unknown operation")
        except Exception as exc:
            emit("error", str(exc))


class Remote:
    def __init__(self, host, root, python):
        self.host, self.root = host, root
        self.lock = threading.Lock()
        code = "import os, sys, json, time, stat, fnmatch, hashlib\nfrom typing import List\n"
        code += "\n".join(inspect.getsource(f) for f in
                          (should_ignore, stat_signature, iter_scan, hash_file, remote_worker))
        code += "\nremote_worker()\n"
        command = shlex.join([python, "-u", "-c", code])
        self.proc = subprocess.Popen(
            ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
             "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
             "--", host, command], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, encoding="ascii", bufsize=1)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.proc.stdin:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        if self.proc.stdout:
            self.proc.stdout.close()

    def request(self, *args):
        try:
            self.proc.stdin.write(json.dumps(args, ensure_ascii=True) + "\n")
            self.proc.stdin.flush()
        except OSError as exc:
            raise OSError(f"SSH {self.host}: {exc}") from exc
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise OSError(f"SSH {self.host}: connection closed unexpectedly")
            try:
                msg = json.loads(line)
            except ValueError as exc:
                raise OSError(f"SSH {self.host}: invalid protocol response") from exc
            if msg[0] == "error":
                raise OSError(f"SSH {self.host}: {msg[1]}")
            yield msg
            if msg[0] in ("done", "digest"):
                return

    def scan(self, ignore, depth, follow, on_path):
        for msg in self.request("scan", self.root, ignore, depth, follow):
            if msg[0] == "entries":
                yield from msg[1]
            elif msg[0] == "path":
                on_path(msg[1])
            elif msg[0] != "done":
                raise OSError("Unexpected SSH scan response")

    def hash(self, entry, alg, on_bytes):
        with self.lock:
            return self._hash(entry, alg, on_bytes)

    def _hash(self, entry, alg, on_bytes):
        for msg in self.request("hash", self.root, entry.rel, alg, entry.signature):
            if msg[0] == "bytes":
                on_bytes(msg[1])
            elif msg[0] == "digest":
                return msg[1]
            else:
                raise OSError("Unexpected SSH hash response")
        raise OSError("No SSH digest received")


class HashCache:
    """Explicitly enabled SQLite cache; keyed by path and full stat signature."""
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self.lock = threading.Lock()
        self.db.execute("CREATE TABLE IF NOT EXISTS hashes_v1 ("
                        "identity TEXT NOT NULL, rel TEXT NOT NULL, alg TEXT NOT NULL, "
                        "signature TEXT NOT NULL, digest TEXT NOT NULL, "
                        "PRIMARY KEY(identity, rel, alg))")
        self.db.commit()
        self.pending = 0
        self.last_commit = time.monotonic()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        try:
            self.db.commit()
        finally:
            self.db.close()

    def get(self, identity, entry, alg):
        with self.lock:
            return self._get(identity, entry, alg)

    def _get(self, identity, entry, alg):
        row = self.db.execute("SELECT digest FROM hashes_v1 WHERE identity=? AND rel=? "
                              "AND alg=? AND signature=?",
                              (identity, json.dumps(entry.rel), alg, json.dumps(entry.signature))).fetchone()
        return row[0] if row else None

    def put(self, identity, entry, alg, digest):
        with self.lock:
            self._put(identity, entry, alg, digest)

    def _put(self, identity, entry, alg, digest):
        self.db.execute("INSERT OR REPLACE INTO hashes_v1 VALUES (?,?,?,?,?)",
                        (identity, json.dumps(entry.rel), alg, json.dumps(entry.signature), digest))
        self.pending += 1
        if self.pending >= 100 or time.monotonic() - self.last_commit >= 5:
            self.db.commit()
            self.pending = 0
            self.last_commit = time.monotonic()


def propose_bigger_newer(left: Entry, right: Entry, tolerance_seconds: float) -> Tuple[Optional[str], str]:
    """Propose an overwrite only when one file is both larger and newer."""
    tolerance_ns = int(tolerance_seconds * 1_000_000_000)

    if left.size is None or right.size is None or left.mtime_ns is None or right.mtime_ns is None:
        return None, "metadata is not sufficient to make a safe decision"

    left_newer = left.mtime_ns > right.mtime_ns + tolerance_ns
    right_newer = right.mtime_ns > left.mtime_ns + tolerance_ns
    left_larger = left.size > right.size
    right_larger = right.size > left.size

    if left_larger and left_newer:
        return "left-to-right", "left file is larger and newer"

    if right_larger and right_newer:
        return "right-to-left", "right file is larger and newer"

    return None, "neither side is both larger and newer"


def decide_by_policy(conflict: FileConflict, policy: str, tolerance_seconds: float) -> str:
    """
    Decide how to resolve a file conflict.

    Return values:
    - left-to-right: overwrite right with left
    - right-to-left: overwrite left with right
    - skip: do nothing
    - ask: prompt the user interactively
    """
    if policy == "skip":
        return "skip"

    if policy == "left":
        return "left-to-right"

    if policy == "right":
        return "right-to-left"

    if policy == "bigger-newer":
        return conflict.proposal or "skip"

    if policy == "larger":
        if conflict.left.size is None or conflict.right.size is None:
            return "skip"
        if conflict.left.size > conflict.right.size:
            return "left-to-right"
        if conflict.right.size > conflict.left.size:
            return "right-to-left"
        return "skip"

    if policy == "newer":
        if conflict.left.mtime_ns is None or conflict.right.mtime_ns is None:
            return "skip"

        tolerance_ns = int(tolerance_seconds * 1_000_000_000)

        if conflict.left.mtime_ns > conflict.right.mtime_ns + tolerance_ns:
            return "left-to-right"

        if conflict.right.mtime_ns > conflict.left.mtime_ns + tolerance_ns:
            return "right-to-left"

        return "skip"

    return "ask"


def analyze_common_files(left_root, right_root, left_entries, right_entries,
                         args, progress, cache=None, left_remote=None, right_remote=None):
    conflicts, equal_hash_mtime_diff, candidates = [], [], []
    tolerance_seconds, hash_alg = args.mtime_tolerance, args.hash_alg
    days = Counter()
    deltas = Counter()
    common = sorted(left_entries.keys() & right_entries.keys())
    progress.begin("Compare metadata", len(common))
    for rel in common:
        progress.current = rel
        progress.count += 1
        left, right = left_entries[rel], right_entries[rel]
        if left.kind != "file" or right.kind != "file":
            continue
        if same_file_metadata(left, right, tolerance_seconds):
            continue
        if left.size is not None and left.size == right.size:
            if left.mtime_ns is not None and right.mtime_ns is not None:
                ld = datetime.fromtimestamp(left.mtime_ns / 1e9).date().isoformat()
                rd = datetime.fromtimestamp(right.mtime_ns / 1e9).date().isoformat()
                days["LEFT", ld] += 1
                days["RIGHT", rd] += 1
                delta = (right.mtime_ns-left.mtime_ns)/1e9
                magnitude = abs(delta)
                bucket = ("<=2h" if magnitude <= 7200 else "<=1d" if magnitude <= 86400
                          else "<=30d" if magnitude <= 30*86400 else ">30d")
                deltas["RIGHT newer" if delta > 0 else "LEFT newer", bucket] += 1
            if args.compare == "size-only":
                continue
            if args.hash_on_conflict:
                candidates.append((rel, left, right))
                continue
        proposal, reason = propose_bigger_newer(left, right, tolerance_seconds)
        conflicts.append(FileConflict(rel, left, right, proposal, reason))
    progress.finish()
    if days and not args.quiet:
        eprint("Mtime diagnostics (same size, outside tolerance; dates in client timezone):")
        for side in ("LEFT", "RIGHT"):
            top = [(day, n) for (which, day), n in days.most_common() if which == side]
            eprint(f"  {side} top dates: " + ", ".join(f"{day}: {n:,}" for day, n in top[:8]))
            total = sum(n for _, n in top)
            if top and top[0][1] >= 10 and top[0][1]/total >= .5:
                eprint(f"  WARNING: {side} {top[0][1]:,}/{total:,} timestamps on {top[0][0]}; possible bulk copy")
        eprint("  Delta histogram: " + ", ".join(f"{side} {bucket}: {n:,}" for (side,bucket),n in sorted(deltas.items())))
    planned = sum(2 * left.size for _, left, _ in candidates)
    if args.hash_on_conflict and not args.quiet:
        eprint(f"Hash candidates: {len(candidates):,} pairs; up to {human_bytes(planned)} total reads "
               f"({human_bytes(planned//2)} per side, before cache hits). Workers: {args.hash_workers}", flush=True)
    if args.confirm_hash_over is not None and planned > args.confirm_hash_over * 1024**3:
        if args.no_prompt or not sys.stdin.isatty():
            raise ValueError("Hash budget exceeds --confirm-hash-over; cannot confirm non-interactively")
        eprint("Proceed with hash verification? [y/N] ", end="", flush=True)
        if input().strip().lower() not in ("y", "yes"):
            raise ValueError("Hash verification cancelled; no sync writes performed")
    progress.begin("Hash verification", len(candidates))
    stats = [0, 0, planned, 0, 0, 0]  # read, cached, planned, hits, left read, right read
    progress.hash_stats = tuple(stats)
    lock = threading.Lock()
    cancelled = threading.Event()
    def digest(root, entry, remote, side):
        if cancelled.is_set():
            raise OSError("Hash verification cancelled")
        with lock:
            progress.current = f"{side}: {entry.rel}"
        identity = json.dumps(["ssh", remote.host, remote.root] if remote else ["local", str(root)])
        if cache is not None and entry.signature is not None:
            value = cache.get(identity, entry, hash_alg)
            if value is not None:
                with lock:
                    stats[1] += entry.size
                    stats[3] += 1
                    progress.hash_stats = tuple(stats)
                return value
        def on_bytes(n):
            if cancelled.is_set() and not remote:
                raise OSError("Hash verification cancelled")
            with lock:
                stats[0] += n
                stats[4 if side == "LEFT" else 5] += n
                progress.hash_stats = tuple(stats)
        value = (remote.hash(entry, hash_alg, on_bytes) if remote else
                 hash_file(root / entry.rel, hash_alg, entry.signature, on_bytes))
        if cache is not None and entry.signature is not None and not cancelled.is_set():
            cache.put(identity, entry, hash_alg, value)
        return value
    def verify(pair):
        rel, left, right = pair
        return (pair, digest(left_root, left, left_remote, "LEFT"),
                digest(right_root, right, right_remote, "RIGHT"))
    # Bounded batches prevent a very large pending queue and allow cancellation.
    pool = ThreadPoolExecutor(max_workers=args.hash_workers)
    try:
        for start in range(0, len(candidates), args.hash_workers * 4):
            for (rel,left,right), lh,rh in pool.map(verify, candidates[start:start+args.hash_workers*4]):
                if lh == rh:
                    equal_hash_mtime_diff.append(EqualHashMtimeDiff(rel,left,right,lh,hash_alg))
                    if args.verbose and not args.quiet:
                        print(f"HASH OK {rel}: same content, different modification time", flush=True)
                else:
                    proposal, _ = propose_bigger_newer(left,right,tolerance_seconds)
                    conflicts.append(FileConflict(rel,left,right,proposal,f"same size but different {hash_alg} hash"))
                    if args.verbose and not args.quiet:
                        print(f"HASH DIFFERENT {rel}", flush=True)
                progress.count += 1
    except BaseException:
        cancelled.set()
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    progress.finish()
    conflicts.sort(key=lambda c: c.rel)
    return conflicts, equal_hash_mtime_diff


def print_section(title: str, items: List[Entry], show_size: bool, show_mtime: bool) -> None:
    print()
    print(title)
    print("-" * len(title))

    if not items:
        print("(no differences)")
        return

    for item in items:
        parts = [f"{item.kind:5}"]

        if show_size:
            parts.append(f"{fmt_size(item.size):>12}")

        if show_mtime:
            parts.append(fmt_mtime(item.mtime_ns))

        parts.append(item.rel)
        print("  ".join(parts))


def print_file_conflicts(conflicts: List[FileConflict]) -> None:
    print()
    print("Files present on both sides but different")
    print("-----------------------------------------")

    if not conflicts:
        print("(no differences)")
        return

    for c in conflicts:
        print(f"file   {c.rel}")
        print(f"       LEFT  size={fmt_size(c.left.size)} mtime={fmt_mtime(c.left.mtime_ns)}")
        print(f"       RIGHT size={fmt_size(c.right.size)} mtime={fmt_mtime(c.right.mtime_ns)}")

        if c.proposal == "left-to-right":
            print(f"       proposal: overwrite RIGHT with LEFT ({c.reason})")
        elif c.proposal == "right-to-left":
            print(f"       proposal: overwrite LEFT with RIGHT ({c.reason})")
        else:
            print(f"       proposal: ask what to do ({c.reason})")


def print_equal_hash_mtime_diff(items: List[EqualHashMtimeDiff]) -> None:
    print()
    print("Files with same content but different modification time")
    print("-------------------------------------------------------")

    if not items:
        print("(no differences)")
        return

    for item in items:
        print(f"file   {item.rel}")
        print(f"       LEFT  size={fmt_size(item.left.size)} mtime={fmt_mtime(item.left.mtime_ns)}")
        print(f"       RIGHT size={fmt_size(item.right.size)} mtime={fmt_mtime(item.right.mtime_ns)}")
        print(f"       {item.hash_alg}={item.hash_value}")


# Operations are planned in relative-path space; roots are never copied as entries.
@dataclass
class Operation:
    action: str
    rel: str
    src_side: Optional[str] = None
    dst_side: Optional[str] = None
    src: Optional[Entry] = None
    dst: Optional[Entry] = None
    reason: str = ""


def sort_for_copy(items):
    return sorted(items, key=lambda e: (e.rel.count("/"), e.kind != "dir", e.rel))


def sort_for_delete(items):
    return sorted(items, key=lambda e: (e.rel.count("/"), e.rel), reverse=True)


def ask_conflict_decision(conflict, no_prompt):
    if no_prompt or not sys.stdin.isatty():
        return "skip"
    eprint(f"CONFLICT {conflict.rel!r}: LEFT {conflict.left.size} B / RIGHT {conflict.right.size} B")
    while True:
        eprint("Choose [l] LEFT -> RIGHT, [r] RIGHT -> LEFT, [s] skip, [q] quit: ", end="", flush=True)
        choice = input().strip().lower()
        if choice in ("l", "left"): return "left-to-right"
        if choice in ("r", "right"): return "right-to-left"
        if choice in ("s", "skip", ""): return "skip"
        if choice in ("q", "quit"): raise KeyboardInterrupt


def build_plan(args, only_left, only_right, conflicts, equal, type_diff):
    ops = []
    blocked = {rel for rel, _, _ in type_diff}
    def is_blocked(rel):
        parts = rel.split("/")
        return any("/".join(parts[:i]) in blocked for i in range(1,len(parts)+1))
    def add(action, side, entry, dest=None, reason=""):
        other = "right" if side == "left" else "left"
        if is_blocked(entry.rel):
            ops.append(Operation("SKIP", entry.rel, reason="type conflict at path or ancestor"))
        elif action in ("COPY", "UPDATE") and entry.kind not in ("file", "dir", "link"):
            ops.append(Operation("SKIP", entry.rel, reason="unsupported entry type"))
        elif action == "UPDATE" and dest.size > entry.size and not args.allow_shrink:
            ops.append(Operation("SKIP", entry.rel, reason=f"SHRINK BLOCKED: {dest.size} -> {entry.size} bytes; use --allow-shrink to override"))
        else:
            ops.append(Operation(action,entry.rel,side,other,entry,dest,reason))
    if not args.fix_mtime_only:
        for side, entries in (("left",only_left),("right",only_right)):
            if args.sync in ("union", "left-to-right" if side=="left" else "right-to-left"):
                for entry in sort_for_copy(entries): add("COPY",side,entry)
        for c in conflicts:
            if args.sync == "union":
                decision = decide_by_policy(c,args.conflict_policy,args.mtime_tolerance)
                if decision == "ask":
                    decision = (ask_conflict_decision(c,args.no_prompt) if args.apply else
                                "skip" if args.no_prompt or not sys.stdin.isatty() else "ask")
            else:
                decision = args.sync
            if decision in ("left-to-right","right-to-left"):
                side = decision.split("-")[0]
                add("UPDATE",side,c.left if side=="left" else c.right,
                    c.right if side=="left" else c.left,c.reason)
            else:
                ops.append(Operation("ASK" if decision=="ask" else "SKIP",c.rel,reason=c.reason))
    if args.fix_mtime != "none":
        for item in equal:
            side = ("left" if item.left.mtime_ns >= item.right.mtime_ns else "right") if args.fix_mtime=="newer" else args.fix_mtime
            add("TOUCH",side,item.left if side=="left" else item.right,
                item.right if side=="left" else item.left,"identical content hash")
    if not args.fix_mtime_only and args.delete:
        side = "right" if args.sync == "left-to-right" else "left"
        for entry in sort_for_delete(only_right if side=="right" else only_left):
            if is_blocked(entry.rel):
                ops.append(Operation("SKIP",entry.rel,reason="type conflict at path or ancestor"))
            else:
                ops.append(Operation("DELETE",entry.rel,dst_side=side,dst=entry))
    return ops


def checked_path(root, rel):
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise OSError(f"Unsafe relative path: {rel!r}")
    if root.resolve(strict=True) != root or not root.is_dir():
        raise OSError(f"Root changed: {root}")
    current = root
    for part in parts[:-1]:
        current = current / part
        st = current.lstat()
        if not stat.S_ISDIR(st.st_mode):
            raise OSError(f"Unsafe non-directory/symlink ancestor: {current}")
    return root.joinpath(*parts)


def verify_entry(path, entry, remote=False):
    st = path.lstat()
    kind = ("link" if stat.S_ISLNK(st.st_mode) else "dir" if stat.S_ISDIR(st.st_mode)
            else "file" if stat.S_ISREG(st.st_mode) else "other")
    if kind != entry.kind:
        raise OSError(f"Entry type changed since scan: {path}")
    if kind == "file":
        if remote:
            # SSH and mounted views may expose different inode/device/ctime values.
            if st.st_size != entry.size or st.st_mtime_ns != entry.mtime_ns:
                raise OSError(f"Mounted and SSH metadata disagree: {path}")
        elif stat_signature(st) != entry.signature:
            raise OSError(f"File changed since scan: {path}")
    return st


def verify_absent(path):
    try: path.lstat()
    except FileNotFoundError: return
    raise OSError(f"Destination appeared since scan: {path}")


def verify_mtime(path, expected, tolerance):
    st = path.stat()
    if abs(st.st_mtime_ns - expected) > int(tolerance*1e9):
        raise OSError(f"MTIME NOT PRESERVED: {path}: expected {expected}, got {st.st_mtime_ns}")
    return st


def copy_file_checked(src, dst, op, args, remote_src, remote_dst):
    # Copy to a sibling temporary file and verify before replacing the destination.
    # Never retry a failed metadata copy by copying directly over the original.
    before = verify_entry(src,op.src,remote_src)
    fd, name = tempfile.mkstemp(prefix=".diff-sync-", dir=dst.parent)
    os.close(fd)
    tmp = Path(name)
    try:
        shutil.copyfile(src,tmp)
        try:
            shutil.copystat(src,tmp)
        except OSError as exc:
            eprint(f"WARNING: other metadata could not be copied: {src}: {exc}")
        # Explicitly set and verify mtime even if copystat failed or silently rounded it.
        os.utime(tmp, ns=(before.st_atime_ns,before.st_mtime_ns))
        st = verify_mtime(tmp,before.st_mtime_ns,args.copy_mtime_tolerance)
        if st.st_size != before.st_size:
            raise OSError(f"Copied size mismatch: {tmp}")
        verify_entry(src,op.src,remote_src)
        if op.dst: verify_entry(dst,op.dst,remote_dst)
        else: verify_absent(dst)
        os.replace(tmp,dst)
        verify_mtime(dst,before.st_mtime_ns,args.copy_mtime_tolerance)
        if dst.stat().st_size != before.st_size:
            raise OSError(f"Final copied size mismatch: {dst}")
    finally:
        tmp.unlink(missing_ok=True)


def execute_operation(op, roots, remotes, args):
    if op.action in ("SKIP","ASK"): return
    dst = checked_path(roots[op.dst_side],op.rel)
    if op.action == "DELETE":
        verify_entry(dst,op.dst,remotes[op.dst_side])
        # Never recursively delete unseen/ignored children.
        if op.dst.kind == "dir": dst.rmdir()
        else: dst.unlink()
        return
    src = checked_path(roots[op.src_side],op.rel)
    before = verify_entry(src,op.src,remotes[op.src_side])
    if op.dst: verify_entry(dst,op.dst,remotes[op.dst_side])
    else: verify_absent(dst)
    if op.action == "TOUCH":
        st = dst.lstat()
        os.utime(dst, ns=(st.st_atime_ns,before.st_mtime_ns), follow_symlinks=False)
        verify_mtime(dst,before.st_mtime_ns,args.copy_mtime_tolerance)
    elif op.src.kind == "dir":
        dst.mkdir()
    elif op.src.kind == "link":
        dst.symlink_to(os.readlink(src))
    else:
        copy_file_checked(src,dst,op,args,remotes[op.src_side],remotes[op.dst_side])


def print_operation(op, roots, dry_run):
    prefix = "WOULD " if dry_run else ""
    if op.action in ("SKIP","ASK"):
        print(f"{prefix}{op.action} {op.rel!r} ({op.reason})",flush=True)
    elif op.action == "DELETE":
        print(f"{prefix}DELETE {roots[op.dst_side]/op.rel}",flush=True)
    else:
        print(f"{prefix}{op.action} {roots[op.src_side]/op.rel} -> {roots[op.dst_side]/op.rel}"
              + (f" ({op.reason})" if op.reason else ""),flush=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compare two directory trees and optionally synchronize them."
    )

    parser.add_argument("left", help="Left directory contents (trailing slash has no effect)")
    parser.add_argument("right", help="Right directory contents (trailing slash has no effect)")

    parser.add_argument(
        "--show",
        choices=["all", "left", "right", "type-diff", "changed", "hash-equal"],
        default="all",
        help="What to show when not synchronizing",
    )

    parser.add_argument("--summary", action="store_true", help="Show a numeric summary")
    parser.add_argument("--summary-only", action="store_true", help="Show only the numeric summary")
    parser.add_argument("--size", action="store_true", help="Show file sizes")
    parser.add_argument("--mtime", action="store_true", help="Show modification times")
    parser.add_argument("--verbose", "-v", action="store_true", help="Print operations during --apply")
    parser.add_argument("--quiet", "-q", action="store_true", help="Print only errors")

    parser.add_argument(
        "--ignore",
        action="append",
        default=[],
        help="Glob pattern to ignore. Can be repeated. Example: --ignore Thumbs.db --ignore '*.tmp'",
    )

    parser.add_argument("--max-depth", type=int, default=None, help="Maximum scan depth")
    parser.add_argument("--follow-symlinks", action="store_true", help="Follow symbolic links to directories")

    parser.add_argument(
        "--mtime-tolerance",
        type=float,
        default=2.0,
        help="Allowed modification time difference in seconds",
    )

    parser.add_argument(
        "--hash-on-conflict",
        action="store_true",
        help="Hash equal-sized files when their modification time differs",
    )

    parser.add_argument(
        "--hash-alg",
        choices=sorted(hashlib.algorithms_guaranteed.intersection({"md5", "sha1", "sha256", "blake2b"})),
        default="md5",
        help="Hash algorithm used by --hash-on-conflict",
    )

    parser.add_argument(
        "--fix-mtime",
        choices=["none", "newer", "left", "right"],
        default="none",
        help=(
            "When hashing proves same content but different mtime, align modification time: "
            "none, newer, left, or right"
        ),
    )

    parser.add_argument(
        "--sync",
        choices=["union", "left-to-right", "right-to-left"],
        help="Synchronize mode: union, left-to-right, or right-to-left",
    )

    parser.add_argument(
        "--delete",
        action="store_true",
        help="In directional sync, delete destination entries missing from the source",
    )

    parser.add_argument("--apply", action="store_true", help="Actually perform changes. Without this, run dry-run only.")

    parser.add_argument(
        "--conflict-policy",
        choices=["ask", "skip", "bigger-newer", "newer", "larger", "left", "right"],
        default="ask",
        help=(
            "Automatic policy for conflicting files in union mode: ask, skip, bigger-newer, "
            "newer, larger, left, or right"
        ),
    )

    parser.add_argument(
        "--auto-resolve",
        action="store_true",
        help="Compatibility alias: use --conflict-policy bigger-newer when no explicit policy is set",
    )

    parser.add_argument(
        "--no-prompt",
        action="store_true",
        help="Do not ask interactively; unresolved conflicts are skipped",
    )

    parser.add_argument("--progress-interval", type=float, default=5.0,
                        help="Progress interval in seconds on stderr (0 disables it)")
    parser.add_argument("--no-progress", action="store_true", help="Disable progress messages")
    cache_options = parser.add_mutually_exclusive_group()
    cache_options.add_argument("--hash-cache", metavar="SQLITE_FILE", help="Override default hash cache location")
    cache_options.add_argument("--no-hash-cache", action="store_true", help="Disable persistent cache (no cache writes)")
    parser.add_argument("--hash-workers", type=int, default=1, help="Parallel hash pairs (default 1; try 4)")
    parser.add_argument("--confirm-hash-over", type=float, metavar="GIB", help="Ask before total planned hash reads exceed GIB (before cache hits)")
    parser.add_argument("--compare", choices=["metadata","size-only"], default="metadata")
    parser.add_argument("--fix-mtime-only", action="store_true", help="Only fix timestamps of hash-identical files; requires --fix-mtime left/right/newer; enables hashing")
    parser.add_argument("--allow-shrink", action="store_true", help="Allow a smaller source to overwrite a larger destination (default blocked)")
    parser.add_argument("--copy-mtime-tolerance", type=float, default=2.0, help="Maximum rounding allowed for copied/fixed mtime (seconds, default 2; independent of comparison tolerance)")
    for side in ("left", "right"):
        parser.add_argument(f"--require-{side}-mount", metavar="MOUNTPOINT", help=f"Require this mounted ancestor of the {side} root; abort if not mounted")
    for side in ("left", "right"):
        parser.add_argument(f"--{side}-ssh", metavar="USER@HOST",
                            help=f"Scan and hash the {side} tree on this SSH host")
        parser.add_argument(f"--{side}-remote-root", metavar="PATH",
                            help=f"Absolute server path corresponding to the {side} mount")
    parser.add_argument("--remote-python", default="python3",
                        help="Python 3 executable on SSH server (default python3)")
    parser.add_argument("--trust-remote-mapping", action="store_true",
                        help="Allow --apply with SSH metadata; confirms both paths refer to the same tree")

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if not (0 <= args.progress_interval < float("inf")):
        parser.error("--progress-interval must be finite and non-negative")
    if not (0 <= args.mtime_tolerance < float("inf")):
        parser.error("--mtime-tolerance must be finite and non-negative")
    if args.max_depth is not None and args.max_depth < 0:
        parser.error("--max-depth must be non-negative")
    for side in ("left", "right"):
        host, root = getattr(args, side + "_ssh"), getattr(args, side + "_remote_root")
        if bool(host) != bool(root):
            parser.error(f"--{side}-ssh and --{side}-remote-root must be used together")
        if root and (not root.startswith("/") or host.startswith("-")):
            parser.error("Remote root must be absolute and host must not start with '-'")
        if root:
            setattr(args, side + "_remote_root", root.rstrip("/") or "/")
    if args.apply and (args.left_ssh or args.right_ssh) and not args.trust_remote_mapping:
        parser.error("--apply with SSH requires --trust-remote-mapping (verify mount and remote root are identical)")
    if args.fix_mtime_only:
        if args.fix_mtime == "none" or args.delete:
            parser.error("--fix-mtime-only requires --fix-mtime left/right/newer and forbids --delete")
        args.hash_on_conflict = True
        args.sync = args.sync or "union"
    if args.compare == "size-only" and (args.hash_on_conflict or args.fix_mtime != "none"):
        parser.error("--compare size-only is incompatible with hashing and mtime repair")
    if not 1 <= args.hash_workers <= 64:
        parser.error("--hash-workers must be in 1..64")
    for name in ("confirm_hash_over", "copy_mtime_tolerance"):
        value = getattr(args,name)
        if value is not None and not 0 <= value < float("inf"):
            parser.error(f"--{name.replace('_','-')} must be finite and non-negative")
    if args.apply and not args.sync:
        parser.error("--apply requires --sync or --fix-mtime-only")
    if args.apply and args.follow_symlinks:
        parser.error("--apply with --follow-symlinks is unsafe; use without --follow-symlinks")
    if args.delete and (not args.sync or args.max_depth is not None):
        parser.error("--delete requires full-depth directional sync")
    if args.hash_cache and not args.hash_on_conflict:
        parser.error("--hash-cache requires --hash-on-conflict")
    try:
        with Progress(0 if args.no_progress else args.progress_interval, args.quiet) as progress, ExitStack() as stack:
            return run(args, progress, stack)
    except KeyboardInterrupt:
        eprint("Interrupted by user.")
        return 130
    except (OSError, sqlite3.Error, ValueError) as exc:
        eprint(f"ERROR: {exc}")
        return 1


def run(args, progress, stack) -> int:

    if args.auto_resolve and args.conflict_policy == "ask":
        args.conflict_policy = "bigger-newer"

    if args.quiet:
        args.verbose = False

    left = Path(args.left).resolve()
    right = Path(args.right).resolve()

    if args.delete and args.sync == "union":
        print("Error: --delete is not allowed with --sync union", file=sys.stderr)
        return 2

    if args.fix_mtime != "none" and not args.hash_on_conflict:
        print("Error: --fix-mtime requires --hash-on-conflict", file=sys.stderr)
        return 2

    if not left.is_dir():
        print(f"Error: not a directory: {left}", file=sys.stderr)
        return 2

    if not right.is_dir():
        print(f"Error: not a directory: {right}", file=sys.stderr)
        return 2

    if left == right or left in right.parents or right in left.parents or os.path.samefile(left,right):
        raise ValueError("Compared roots must be different and must not contain one another")
    if args.apply and (left == Path("/") or right == Path("/")):
        raise ValueError("Refusing --apply to filesystem root /")
    roots = {"left": left, "right": right}
    root_identities = {side: (st.st_dev, st.st_ino) for side, root in roots.items() for st in [root.stat()]}
    required_mounts = {}
    for side, root in roots.items():
        requested = getattr(args, "require_"+side+"_mount")
        if requested:
            mount = Path(requested).resolve(strict=True)
            if not (mount == root or mount in root.parents) or not os.path.ismount(mount):
                raise ValueError(f"Required {side} mount is absent or not an ancestor: {mount}")
            required_mounts[side] = mount
    def verify_roots():
        for side, root in roots.items():
            st = root.stat()
            if (st.st_dev,st.st_ino) != root_identities[side] or root.resolve(strict=True) != root:
                raise OSError(f"Root changed or mount disappeared: {root}")
            if side in required_mounts and not os.path.ismount(required_mounts[side]):
                raise OSError(f"Required mount disappeared: {required_mounts[side]}")
    if not args.quiet:
        eprint(f"LEFT  contents: {left}")
        eprint(f"RIGHT contents: {right}")
        eprint("Root mapping: LEFT/relative/path <-> RIGHT/relative/path (trailing slash ignored)")
        if args.compare == "size-only":
            eprint("WARNING: size-only cannot detect changed content of equal size")
    if args.sync and not args.quiet:
        eprint("Mode: APPLY" if args.apply else "Mode: DRY-RUN (no synchronization writes)", flush=True)
    cache = None
    if args.hash_on_conflict and not args.no_hash_cache:
        default_dir = Path(os.environ.get("XDG_CACHE_HOME") or Path.home()/".cache") / "diff_sync_dirs"
        cache_path = Path(args.hash_cache or default_dir/"hashes.sqlite").expanduser().resolve()
        if any(cache_path == root or root in cache_path.parents for root in (left, right)):
            raise ValueError("Hash cache must be outside both compared trees")
        if not args.quiet:
            eprint(f"Hash cache (local writes enabled): {cache_path}", flush=True)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache = stack.enter_context(HashCache(cache_path))
    left_remote = right_remote = None
    for side in ("left", "right"):
        host, root = getattr(args, side + "_ssh"), getattr(args, side + "_remote_root")
        if host:
            if not args.quiet:
                eprint(f"{side.upper()} SSH mapping: {host}:{root} -> {left if side == 'left' else right}", flush=True)
            remote = stack.enter_context(Remote(host, root, args.remote_python))
            if side == "left":
                left_remote = remote
            else:
                right_remote = remote

    progress.begin("Scan LEFT (SSH)" if left_remote else "Scan LEFT")
    left_entries = scan_tree(left, args.ignore, args.max_depth, args.follow_symlinks, progress, left_remote)
    progress.finish()
    progress.begin("Scan RIGHT (SSH)" if right_remote else "Scan RIGHT")
    right_entries = scan_tree(right, args.ignore, args.max_depth, args.follow_symlinks, progress, right_remote)
    progress.finish()
    progress.begin("Index paths")
    left_keys = set(left_entries)
    right_keys = set(right_entries)
    only_left = [left_entries[k] for k in sorted(left_keys - right_keys)]
    only_right = [right_entries[k] for k in sorted(right_keys - left_keys)]
    type_diff = []
    for rel in sorted(left_keys & right_keys):
        l, r = left_entries[rel], right_entries[rel]
        if l.kind != r.kind:
            type_diff.append((rel, l.kind, r.kind))
        progress.count += 1
    progress.finish()

    file_conflicts, equal_hash_mtime_diff = analyze_common_files(
        left, right, left_entries, right_entries, args, progress,
        cache, left_remote, right_remote)

    if (args.summary or args.summary_only or args.sync) and not args.quiet:
        print("Summary")
        print("-------")
        print(f"Left:  {left}")
        print(f"Right: {right}")
        print(f"Only on left:  {len(only_left)}")
        print(f"Only on right: {len(only_right)}")
        print(f"Type changes:  {len(type_diff)}")
        print(f"Changed files: {len(file_conflicts)}")
        if args.compare == "size-only":
            print("Comparison: size only (equal size does not prove equal content)")
        print(f"Same hash, different mtime: {len(equal_hash_mtime_diff)}")

    if args.summary_only and not args.sync:
        return 0

    if not args.sync:
        if args.show in ("all", "left"):
            print_section(f"Only in {left}", only_left, args.size, args.mtime)

        if args.show in ("all", "right"):
            print_section(f"Only in {right}", only_right, args.size, args.mtime)

        if args.show in ("all", "type-diff"):
            print()
            print("Same relative path but different type")
            print("-------------------------------------")

            if not type_diff:
                print("(no differences)")
            else:
                for rel, lkind, rkind in type_diff:
                    print(f"{rel}: left={lkind} right={rkind}")

        if args.show in ("all", "changed"):
            print_file_conflicts(file_conflicts)

        if args.show in ("all", "hash-equal"):
            print_equal_hash_mtime_diff(equal_hash_mtime_diff)

        return 0

    if type_diff:
        for rel,lkind,rkind in type_diff:
            eprint(f"WARNING type conflict (including descendants blocked): {rel!r}: {lkind} vs {rkind}")
    verify_roots()
    remotes = {"left": bool(left_remote), "right": bool(right_remote)}
    ops = build_plan(args,only_left,only_right,file_conflicts,equal_hash_mtime_diff,type_diff)
    counts = Counter(op.action for op in ops)
    transfer = Counter()
    for op in ops:
        if op.action in ("COPY","UPDATE") and op.src.kind == "file":
            transfer[op.dst_side] += op.src.size
        if "SHRINK BLOCKED" in op.reason:
            eprint(f"WARNING {op.rel!r}: {op.reason}")
        elif op.action == "UPDATE" and op.dst.size > op.src.size:
            eprint(f"WARNING shrinking {op.rel!r}: {op.dst.size} -> {op.src.size} bytes (explicitly allowed)")
    if not args.quiet:
        print("\nOperation plan (" + ("APPLY" if args.apply else "DRY-RUN") + ")",flush=True)
        for action in ("COPY","UPDATE","TOUCH","DELETE","SKIP","ASK"):
            print(f"  {action}: {counts[action]:,}")
        print(f"  File bytes LEFT -> RIGHT: {transfer['right']:,} ({human_bytes(transfer['right'])})")
        print(f"  File bytes RIGHT -> LEFT: {transfer['left']:,} ({human_bytes(transfer['left'])})",flush=True)
    progress.begin("Apply operations" if args.apply else "Plan operations",len(ops))
    executed = Counter()
    conflict_by_rel = {c.rel:c for c in file_conflicts}
    if args.fix_mtime_only and not args.quiet:
        print(f"Mtime-only mode: no copies, updates or deletes; {len(file_conflicts):,} content/size conflicts left untouched.")
    for op in progress.items(ops):
        if not args.quiet and (not args.apply or args.verbose or op.action in ("SKIP","ASK")):
            if op.rel in conflict_by_rel and op.action in ("UPDATE","SKIP","ASK"):
                c = conflict_by_rel[op.rel]
                print(f"CONFLICT {c.rel}")
                print(f"  LEFT  size={fmt_size(c.left.size)} mtime={fmt_mtime(c.left.mtime_ns)}")
                print(f"  RIGHT size={fmt_size(c.right.size)} mtime={fmt_mtime(c.right.mtime_ns)}")
            print_operation(op,roots,not args.apply)
        if args.apply:
            try:
                if op.action not in ("SKIP","ASK"):
                    verify_roots()
                execute_operation(op,roots,remotes,args)
            except OSError as exc:
                eprint(f"ERROR during {op.action} {op.rel!r}: {exc}; stopping (earlier operations may have completed)")
                if not args.quiet: print(f"Completed before error: {dict(executed)}",flush=True)
                return 1
            executed[op.action] += 1
    progress.finish()
    if not args.quiet:
        print("\nOperation result" if args.apply else "\nDry-run result (planned, not executed)")
        totals = executed if args.apply else counts
        for action,label in (("COPY","Copied"),("UPDATE","Updated"),("DELETE","Deleted"),("TOUCH","Mtime fixed"),("SKIP","Skipped"),("ASK","Would ask")):
            print(f"{label if args.apply else 'Planned '+action.lower()}: {totals[action]:,}")
        print("Errors: 0")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
