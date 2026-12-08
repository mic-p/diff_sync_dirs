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
reported to stderr. Cache writes are explicitly opt-in, even during dry-run.
"""

import argparse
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
        if self.hash_stats is not None:
            read, cached, planned, hits = self.hash_stats
            msg += (f" | read {human_bytes(read)} | cache {hits:,} hits / {human_bytes(cached)}"
                    f" | covered {human_bytes(read+cached)} / {human_bytes(planned)}"
                    f" | read rate {human_bytes(read/elapsed)}/s")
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
        self.db = sqlite3.connect(path, timeout=30)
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
        row = self.db.execute("SELECT digest FROM hashes_v1 WHERE identity=? AND rel=? "
                              "AND alg=? AND signature=?",
                              (identity, json.dumps(entry.rel), alg, json.dumps(entry.signature))).fetchone()
        return row[0] if row else None

    def put(self, identity, entry, alg, digest):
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
                         tolerance_seconds, hash_on_conflict, hash_alg, verbose,
                         quiet, progress, cache=None, left_remote=None, right_remote=None):
    conflicts = []
    equal_hash_mtime_diff = []
    candidates = []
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
        if hash_on_conflict and left.size is not None and left.size == right.size:
            candidates.append((rel, left, right))
        else:
            proposal, reason = propose_bigger_newer(left, right, tolerance_seconds)
            conflicts.append(FileConflict(rel, left, right, proposal, reason))
    progress.finish()

    planned = sum(2 * left.size for _, left, _ in candidates)
    if hash_on_conflict and not quiet and progress.enabled:
        eprint(f"Hash candidates: {len(candidates):,} pairs; up to {human_bytes(planned)} total reads "
               f"({human_bytes(planned//2)} per side, before cache hits).", flush=True)
    progress.begin("Hash verification", len(candidates))
    stats = [0, 0, planned, 0]  # bytes read, bytes cached, target bytes, cache hits
    progress.hash_stats = tuple(stats)

    def on_bytes(n):
        stats[0] += n
        progress.hash_stats = tuple(stats)

    def digest(root, entry, remote, side):
        progress.current = f"{side}: {entry.rel}"
        identity = json.dumps(["ssh", remote.host, remote.root] if remote else ["local", str(root)])
        if cache is not None and entry.signature is not None:
            value = cache.get(identity, entry, hash_alg)
            if value is not None:
                stats[1] += entry.size
                stats[3] += 1
                progress.hash_stats = tuple(stats)
                return value
        if remote:
            value = remote.hash(entry, hash_alg, on_bytes)
        else:
            value = hash_file(root / entry.rel, hash_alg, entry.signature, on_bytes)
        if cache is not None and entry.signature is not None:
            cache.put(identity, entry, hash_alg, value)
        return value

    for rel, left, right in candidates:
        if verbose and not quiet:
            print(f"HASH {rel}", flush=True)
        # Do not silently turn an I/O/hash failure into a sync overwrite.
        left_hash = digest(left_root, left, left_remote, "LEFT")
        right_hash = digest(right_root, right, right_remote, "RIGHT")
        if left_hash == right_hash:
            equal_hash_mtime_diff.append(EqualHashMtimeDiff(rel, left, right, left_hash, hash_alg))
            if verbose and not quiet:
                print(f"HASH OK {rel}: same content, different modification time", flush=True)
        else:
            conflicts.append(FileConflict(rel, left, right, None, f"same size but different {hash_alg} hash"))
        progress.count += 1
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


def copy_file(src: Path, dst: Path, verbose: bool, quiet: bool) -> None:
    """
    Copy a file, preserving metadata when the target filesystem supports it.

    Some filesystems or mounts, especially FAT/VFAT/SMB variants, can reject
    precise metadata updates. In that case, the content is still copied.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)

    try:
        shutil.copy2(src, dst)
    except OSError as first_error:
        if verbose and not quiet:
            eprint(f"Warning: copy2 failed for {src} -> {dst}: {first_error}")

        shutil.copyfile(src, dst)

        try:
            shutil.copystat(src, dst)
        except OSError as second_error:
            if verbose and not quiet:
                eprint(f"Warning: metadata could not be copied for {dst}: {second_error}")


def copy_entry(
    src_root: Path,
    dst_root: Path,
    entry: Entry,
    dry_run: bool,
    verbose: bool,
    quiet: bool,
    counters: Counters,
    label: str = "COPY",
) -> None:
    src = src_root / entry.rel
    dst = dst_root / entry.rel

    if (dry_run or verbose) and not quiet:
        prefix = f"WOULD {label}" if dry_run else label
        print(f"{prefix} {src} -> {dst}", flush=True)

    if dry_run:
        return

    try:
        if entry.kind == "dir":
            dst.mkdir(parents=True, exist_ok=True)
            counters.copied += 1
        elif entry.kind == "file":
            copy_file(src, dst, verbose, quiet)

            if label == "UPDATE":
                counters.updated += 1
            else:
                counters.copied += 1
        elif entry.kind == "link":
            dst.parent.mkdir(parents=True, exist_ok=True)

            if dst.exists() or dst.is_symlink():
                counters.skipped += 1
                return

            target = os.readlink(src)
            os.symlink(target, dst)
            counters.copied += 1
        else:
            if not quiet:
                eprint(f"SKIP unsupported entry type: {src}")
            counters.skipped += 1
    except OSError as exc:
        eprint(f"ERROR copying {src} -> {dst}: {exc}")
        counters.errors += 1


def set_mtime(path: Path, mtime_ns: int) -> None:
    """Preserve access time while changing only modification time."""
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, mtime_ns))


def touch_equal_hash_mtime(
    item: EqualHashMtimeDiff,
    left_root: Path,
    right_root: Path,
    mode: str,
    dry_run: bool,
    verbose: bool,
    quiet: bool,
    counters: Counters,
) -> None:
    """
    Align modification times for files proven equal by hash.

    This is optional. It is usually not recommended for VFAT/FAT32 volumes because
    their timestamp handling can be coarse or timezone-dependent.
    """
    left_path = left_root / item.rel
    right_path = right_root / item.rel

    if item.left.mtime_ns is None or item.right.mtime_ns is None:
        counters.skipped += 1
        return

    if mode == "newer":
        if item.left.mtime_ns >= item.right.mtime_ns:
            target = right_path
            new_mtime_ns = item.left.mtime_ns
            direction = "LEFT mtime -> RIGHT"
        else:
            target = left_path
            new_mtime_ns = item.right.mtime_ns
            direction = "RIGHT mtime -> LEFT"
    elif mode == "left":
        target = right_path
        new_mtime_ns = item.left.mtime_ns
        direction = "LEFT mtime -> RIGHT"
    elif mode == "right":
        target = left_path
        new_mtime_ns = item.right.mtime_ns
        direction = "RIGHT mtime -> LEFT"
    else:
        counters.skipped += 1
        return

    if (dry_run or verbose) and not quiet:
        prefix = "WOULD TOUCH" if dry_run else "TOUCH"
        print(f"{prefix} {target} ({direction})", flush=True)

    if dry_run:
        return

    try:
        set_mtime(target, new_mtime_ns)
        counters.touched += 1
    except OSError as exc:
        if verbose and not quiet:
            eprint(f"ERROR updating modification time for {target}: {exc}")
        counters.errors += 1


def remove_entry(root: Path, entry: Entry, dry_run: bool, verbose: bool, quiet: bool, counters: Counters) -> None:
    target = root / entry.rel

    if (dry_run or verbose) and not quiet:
        prefix = "WOULD DELETE" if dry_run else "DELETE"
        print(f"{prefix} {target}", flush=True)

    if dry_run:
        return

    try:
        if target.is_symlink() or target.is_file():
            target.unlink(missing_ok=True)
        elif target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink(missing_ok=True)

        counters.deleted += 1
    except OSError as exc:
        eprint(f"ERROR deleting {target}: {exc}")
        counters.errors += 1


def sort_for_copy(items: List[Entry]) -> List[Entry]:
    """Create parent directories before their children."""
    return sorted(items, key=lambda e: (e.rel.count("/"), 0 if e.kind == "dir" else 1, e.rel))


def sort_for_delete(items: List[Entry]) -> List[Entry]:
    """Delete children before parent directories."""
    return sorted(items, key=lambda e: (e.rel.count("/"), e.rel), reverse=True)


def print_conflict_to_stderr(conflict: FileConflict) -> None:
    eprint()
    eprint(f"File conflict: {conflict.rel}")
    eprint(f"  LEFT  size={fmt_size(conflict.left.size)} mtime={fmt_mtime(conflict.left.mtime_ns)}")
    eprint(f"  RIGHT size={fmt_size(conflict.right.size)} mtime={fmt_mtime(conflict.right.mtime_ns)}")

    if conflict.proposal == "left-to-right":
        eprint(f"  Suggestion: LEFT -> RIGHT, because {conflict.reason}.")
    elif conflict.proposal == "right-to-left":
        eprint(f"  Suggestion: RIGHT -> LEFT, because {conflict.reason}.")
    else:
        eprint(f"  No automatic suggestion: {conflict.reason}.")


def ask_conflict_decision(conflict: FileConflict, no_prompt: bool) -> str:
    """Ask the user how to resolve a conflict unless prompting is disabled."""
    if no_prompt or not sys.stdin.isatty():
        return "skip"

    print_conflict_to_stderr(conflict)

    while True:
        eprint("  Choose: [l] LEFT -> RIGHT, [r] RIGHT -> LEFT, [s] skip, [q] quit")
        choice = input("> ").strip().lower()

        if choice in ("l", "left"):
            return "left-to-right"
        if choice in ("r", "right"):
            return "right-to-left"
        if choice in ("s", "skip", ""):
            return "skip"
        if choice in ("q", "quit", "exit"):
            return "quit"

        eprint("Invalid choice.")


def handle_union_conflicts(
    conflicts: List[FileConflict],
    left_root: Path,
    right_root: Path,
    apply: bool,
    verbose: bool,
    quiet: bool,
    conflict_policy: str,
    mtime_tolerance: float,
    no_prompt: bool,
    counters: Counters,
    progress: Progress,
) -> None:
    """Resolve conflicts in union mode using the selected policy."""
    dry_run = not apply

    for conflict in progress.items(conflicts):
        if dry_run:
            if not quiet:
                print()
                print(f"CONFLICT {conflict.rel}")
                print(f"  LEFT  size={fmt_size(conflict.left.size)} mtime={fmt_mtime(conflict.left.mtime_ns)}")
                print(f"  RIGHT size={fmt_size(conflict.right.size)} mtime={fmt_mtime(conflict.right.mtime_ns)}")

                policy_decision = decide_by_policy(conflict, conflict_policy, mtime_tolerance)

                if policy_decision == "left-to-right":
                    print(f"  WOULD UPDATE RIGHT with LEFT ({conflict.reason})")
                elif policy_decision == "right-to-left":
                    print(f"  WOULD UPDATE LEFT with RIGHT ({conflict.reason})")
                elif policy_decision == "skip":
                    print(f"  WOULD SKIP ({conflict.reason})")
                else:
                    print(f"  WOULD ASK ({conflict.reason})")
            continue

        decision = decide_by_policy(conflict, conflict_policy, mtime_tolerance)

        if decision == "ask":
            decision = ask_conflict_decision(conflict, no_prompt)

        if decision == "quit":
            raise KeyboardInterrupt

        if decision == "left-to-right":
            copy_entry(left_root, right_root, conflict.left, False, verbose, quiet, counters, label="UPDATE")
        elif decision == "right-to-left":
            copy_entry(right_root, left_root, conflict.right, False, verbose, quiet, counters, label="UPDATE")
        else:
            counters.skipped += 1
            if verbose and not quiet:
                print(f"SKIP {conflict.rel}", flush=True)


def handle_directional_conflicts(
    conflicts: List[FileConflict],
    src_root: Path,
    dst_root: Path,
    source_side: str,
    apply: bool,
    verbose: bool,
    quiet: bool,
    counters: Counters,
    progress: Progress,
) -> None:
    """In directional sync, source always overwrites destination conflicts."""
    dry_run = not apply

    for conflict in progress.items(conflicts):
        entry = conflict.left if source_side == "left" else conflict.right
        copy_entry(src_root, dst_root, entry, dry_run, verbose, quiet, counters, label="UPDATE")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compare two directory trees and optionally synchronize them."
    )

    parser.add_argument("left", help="Left directory")
    parser.add_argument("right", help="Right directory")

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
    parser.add_argument("--hash-cache", metavar="SQLITE_FILE",
                        help="Optional persistent hash cache outside both trees (also written in dry-run)")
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
    if args.apply and (args.left_ssh or args.right_ssh) and not args.trust_remote_mapping:
        parser.error("--apply with SSH requires --trust-remote-mapping (verify mount and remote root are identical)")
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

    if args.sync and not args.quiet:
        eprint("Mode: APPLY" if args.apply else "Mode: DRY-RUN (no synchronization writes)", flush=True)
    cache = None
    if args.hash_cache:
        cache_path = Path(args.hash_cache).expanduser().resolve()
        if any(cache_path == root or root in cache_path.parents for root in (left, right)):
            raise ValueError("Hash cache must be outside both compared trees")
        if not args.quiet:
            eprint(f"Hash cache (local writes enabled): {cache_path}", flush=True)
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
        left, right, left_entries, right_entries, args.mtime_tolerance,
        args.hash_on_conflict, args.hash_alg, args.verbose, args.quiet, progress,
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

    counters = Counters()
    dry_run = not args.apply

    if not args.quiet:
        print()
        if dry_run:
            print("SYNC DRY-RUN: no changes will be made. Add --apply to perform changes.")
        else:
            print("SYNC APPLY: changes will be performed.")

    if type_diff and not args.quiet:
        print()
        print("WARNING: some relative paths have different types.")
        print("These entries will not be synchronized automatically:")
        for rel, lkind, rkind in type_diff:
            print(f"  {rel}: left={lkind} right={rkind}")

    operation_total = len(file_conflicts)
    if args.sync in ("union", "left-to-right") or (args.sync == "right-to-left" and args.delete):
        operation_total += len(only_left)
    if args.sync in ("union", "right-to-left") or (args.sync == "left-to-right" and args.delete):
        operation_total += len(only_right)
    if args.fix_mtime != "none":
        operation_total += len(equal_hash_mtime_diff)
    progress.begin("Apply operations" if args.apply else "Plan operations", operation_total)
    try:
        if args.sync == "union":
            if not args.quiet:
                print()
                print("Mode: union")
                print("Missing entries are copied both ways; changed files use the selected conflict policy.")

            for entry in progress.items(sort_for_copy(only_left)):
                copy_entry(left, right, entry, dry_run, args.verbose, args.quiet, counters)

            for entry in progress.items(sort_for_copy(only_right)):
                copy_entry(right, left, entry, dry_run, args.verbose, args.quiet, counters)

            if args.fix_mtime != "none":
                for item in progress.items(equal_hash_mtime_diff):
                    touch_equal_hash_mtime(
                        item,
                        left,
                        right,
                        args.fix_mtime,
                        dry_run,
                        args.verbose,
                        args.quiet,
                        counters,
                    )

            handle_union_conflicts(
                file_conflicts,
                left,
                right,
                args.apply,
                args.verbose,
                args.quiet,
                args.conflict_policy,
                args.mtime_tolerance,
                args.no_prompt,
                counters,
                progress,
            )

        elif args.sync == "left-to-right":
            if not args.quiet:
                print()
                print("Mode: left-to-right")
                print(f"Source:      {left}")
                print(f"Destination: {right}")

            for entry in progress.items(sort_for_copy(only_left)):
                copy_entry(left, right, entry, dry_run, args.verbose, args.quiet, counters)

            if args.fix_mtime != "none":
                for item in progress.items(equal_hash_mtime_diff):
                    touch_equal_hash_mtime(item, left, right, "left", dry_run, args.verbose, args.quiet, counters)

            handle_directional_conflicts(
                file_conflicts,
                left,
                right,
                "left",
                args.apply,
                args.verbose,
                args.quiet,
                counters,
                progress,
            )

            if args.delete:
                for entry in progress.items(sort_for_delete(only_right)):
                    remove_entry(right, entry, dry_run, args.verbose, args.quiet, counters)

        elif args.sync == "right-to-left":
            if not args.quiet:
                print()
                print("Mode: right-to-left")
                print(f"Source:      {right}")
                print(f"Destination: {left}")

            for entry in progress.items(sort_for_copy(only_right)):
                copy_entry(right, left, entry, dry_run, args.verbose, args.quiet, counters)

            if args.fix_mtime != "none":
                for item in progress.items(equal_hash_mtime_diff):
                    touch_equal_hash_mtime(item, left, right, "right", dry_run, args.verbose, args.quiet, counters)

            handle_directional_conflicts(
                file_conflicts,
                right,
                left,
                "right",
                args.apply,
                args.verbose,
                args.quiet,
                counters,
                progress,
            )

            if args.delete:
                for entry in progress.items(sort_for_delete(only_left)):
                    remove_entry(left, entry, dry_run, args.verbose, args.quiet, counters)

    except KeyboardInterrupt:
        eprint()
        eprint("Interrupted by user.")
        return 130

    progress.finish()
    if not args.quiet:
        print()
        print("Operation result")
        print("----------------")
        print(f"Copied:         {counters.copied}")
        print(f"Updated:        {counters.updated}")
        print(f"Deleted:        {counters.deleted}")
        print(f"Mtime fixed:    {counters.touched}")
        print(f"Skipped:        {counters.skipped}")
        print(f"Errors:         {counters.errors}")

    return 1 if counters.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
