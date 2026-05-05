#!/usr/bin/env python3
"""
diff.py

Compare two directory trees and optionally synchronize them.

The tool compares relative paths under two roots. It can copy files that exist
only on one side, detect files that exist on both sides but differ by metadata,
optionally hash equal-sized files to verify their contents, and resolve conflicts
according to a selected policy.

Default behavior is safe: synchronization runs in dry-run mode unless --apply is
provided.
"""

import argparse
import fnmatch
import hashlib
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
    """Return True when a relative path matches one of the ignore patterns."""
    name = Path(rel).name

    for pattern in patterns:
        if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(name, pattern):
            return True

    return False


def kind_of(path: Path, follow_symlinks: bool) -> str:
    """Classify a path as file, dir, link, other, or error."""
    try:
        if path.is_symlink() and not follow_symlinks:
            return "link"
        if path.is_dir():
            return "dir"
        if path.is_file():
            return "file"
        return "other"
    except OSError:
        return "error"


def stat_for_entry(path: Path, kind: str, follow_symlinks: bool) -> Tuple[Optional[int], Optional[int]]:
    """Return file size and modification time in nanoseconds when available."""
    try:
        st = path.stat() if follow_symlinks else path.lstat()
    except OSError:
        return None, None

    size = st.st_size if kind == "file" else None
    return size, st.st_mtime_ns


def scan_tree(
    root: Path,
    ignore: List[str],
    max_depth: Optional[int],
    follow_symlinks: bool,
    quiet: bool,
) -> Dict[str, Entry]:
    """Scan a directory tree and return entries indexed by relative path."""
    result: Dict[str, Entry] = {}
    seen_dirs: set[Tuple[int, int]] = set()

    def mark_seen_dir(path: Path) -> bool:
        # Track visited directories by device and inode to avoid symlink loops.
        try:
            st = path.stat()
        except OSError:
            return False

        ident = (st.st_dev, st.st_ino)
        if ident in seen_dirs:
            return False

        seen_dirs.add(ident)
        return True

    def walk(current: Path, parts: List[str]) -> None:
        # Following directory symlinks can create cycles; guard against them.
        if follow_symlinks and not mark_seen_dir(current):
            return

        try:
            with os.scandir(current) as it:
                for item in it:
                    item_path = Path(item.path)
                    rel_parts = parts + [item.name]
                    depth = len(rel_parts)

                    if max_depth is not None and depth > max_depth:
                        continue

                    rel = "/".join(rel_parts)

                    if should_ignore(rel, ignore):
                        continue

                    kind = kind_of(item_path, follow_symlinks)
                    size, mtime_ns = stat_for_entry(item_path, kind, follow_symlinks)

                    result[rel] = Entry(
                        rel=rel,
                        kind=kind,
                        size=size,
                        mtime_ns=mtime_ns,
                    )

                    if kind == "dir" and (max_depth is None or depth < max_depth):
                        walk(item_path, rel_parts)

        except PermissionError:
            if not quiet:
                eprint(f"Permission denied: {current}")
        except FileNotFoundError:
            if not quiet:
                eprint(f"Not found: {current}")
        except OSError as exc:
            if not quiet:
                eprint(f"Error while reading {current}: {exc}")

    walk(root, [])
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


def hash_file(path: Path, algorithm: str, chunk_size: int = 1024 * 1024) -> str:
    """Hash a file using streaming reads to avoid loading large files in memory."""
    h = hashlib.new(algorithm)

    with path.open("rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)

    return h.hexdigest()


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


def analyze_common_files(
    left_root: Path,
    right_root: Path,
    left_entries: Dict[str, Entry],
    right_entries: Dict[str, Entry],
    tolerance_seconds: float,
    hash_on_conflict: bool,
    hash_alg: str,
    verbose: bool,
    quiet: bool,
) -> Tuple[List[FileConflict], List[EqualHashMtimeDiff]]:
    """
    Analyze files that exist on both sides.

    Files with matching metadata are considered equal. If metadata differs and
    --hash-on-conflict is enabled for equal-sized files, content hashes are used
    to avoid unnecessary overwrites caused by timestamp quirks.
    """
    conflicts: List[FileConflict] = []
    equal_hash_mtime_diff: List[EqualHashMtimeDiff] = []

    for rel in sorted(set(left_entries) & set(right_entries)):
        left = left_entries[rel]
        right = right_entries[rel]

        if left.kind != "file" or right.kind != "file":
            continue

        if same_file_metadata(left, right, tolerance_seconds):
            continue

        if hash_on_conflict and left.size is not None and left.size == right.size:
            left_path = left_root / rel
            right_path = right_root / rel

            if verbose and not quiet:
                print(f"HASH {rel}", flush=True)

            try:
                left_hash = hash_file(left_path, hash_alg)
                right_hash = hash_file(right_path, hash_alg)
            except OSError as exc:
                conflicts.append(
                    FileConflict(
                        rel=rel,
                        left=left,
                        right=right,
                        proposal=None,
                        reason=f"hash could not be calculated: {exc}",
                    )
                )
                continue

            if left_hash == right_hash:
                equal_hash_mtime_diff.append(
                    EqualHashMtimeDiff(
                        rel=rel,
                        left=left,
                        right=right,
                        hash_value=left_hash,
                        hash_alg=hash_alg,
                    )
                )

                if verbose and not quiet:
                    print(f"HASH OK {rel}: same content, different modification time", flush=True)

                continue

            conflicts.append(
                FileConflict(
                    rel=rel,
                    left=left,
                    right=right,
                    proposal=None,
                    reason=f"same size but different {hash_alg} hash",
                )
            )
            continue

        proposal, reason = propose_bigger_newer(left, right, tolerance_seconds)

        conflicts.append(
            FileConflict(
                rel=rel,
                left=left,
                right=right,
                proposal=proposal,
                reason=reason,
            )
        )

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
) -> None:
    """Resolve conflicts in union mode using the selected policy."""
    dry_run = not apply

    for conflict in conflicts:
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
) -> None:
    """In directional sync, source always overwrites destination conflicts."""
    dry_run = not apply

    for conflict in conflicts:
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

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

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

    left_entries = scan_tree(left, args.ignore, args.max_depth, args.follow_symlinks, args.quiet)
    right_entries = scan_tree(right, args.ignore, args.max_depth, args.follow_symlinks, args.quiet)

    left_keys = set(left_entries)
    right_keys = set(right_entries)

    only_left = [left_entries[k] for k in sorted(left_keys - right_keys)]
    only_right = [right_entries[k] for k in sorted(right_keys - left_keys)]

    type_diff = []
    for rel in sorted(left_keys & right_keys):
        l = left_entries[rel]
        r = right_entries[rel]

        if l.kind != r.kind:
            type_diff.append((rel, l.kind, r.kind))

    file_conflicts, equal_hash_mtime_diff = analyze_common_files(
        left,
        right,
        left_entries,
        right_entries,
        args.mtime_tolerance,
        args.hash_on_conflict,
        args.hash_alg,
        args.verbose,
        args.quiet,
    )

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

    try:
        if args.sync == "union":
            if not args.quiet:
                print()
                print("Mode: union")
                print("Missing entries are copied both ways; changed files use the selected conflict policy.")

            for entry in sort_for_copy(only_left):
                copy_entry(left, right, entry, dry_run, args.verbose, args.quiet, counters)

            for entry in sort_for_copy(only_right):
                copy_entry(right, left, entry, dry_run, args.verbose, args.quiet, counters)

            if args.fix_mtime != "none":
                for item in equal_hash_mtime_diff:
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
            )

        elif args.sync == "left-to-right":
            if not args.quiet:
                print()
                print("Mode: left-to-right")
                print(f"Source:      {left}")
                print(f"Destination: {right}")

            for entry in sort_for_copy(only_left):
                copy_entry(left, right, entry, dry_run, args.verbose, args.quiet, counters)

            if args.fix_mtime != "none":
                for item in equal_hash_mtime_diff:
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
            )

            if args.delete:
                for entry in sort_for_delete(only_right):
                    remove_entry(right, entry, dry_run, args.verbose, args.quiet, counters)

        elif args.sync == "right-to-left":
            if not args.quiet:
                print()
                print("Mode: right-to-left")
                print(f"Source:      {right}")
                print(f"Destination: {left}")

            for entry in sort_for_copy(only_right):
                copy_entry(right, left, entry, dry_run, args.verbose, args.quiet, counters)

            if args.fix_mtime != "none":
                for item in equal_hash_mtime_diff:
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
            )

            if args.delete:
                for entry in sort_for_delete(only_left):
                    remove_entry(left, entry, dry_run, args.verbose, args.quiet, counters)

    except KeyboardInterrupt:
        eprint()
        eprint("Interrupted by user.")
        return 130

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
