# Directory Diff and Sync Tool

`diff_sync_dirs.py` compares two directory trees and can optionally synchronize them.

It is designed for local disks, USB disks, NAS shares, SMB/CIFS mounts, and backup folders. It compares relative paths under two roots, detects files that exist only on one side, detects type mismatches, and can copy missing files in one or both directions.

The script is intentionally conservative by default: synchronization is a dry-run unless you explicitly add `--apply`.

---

## Files in this package

```text
diff_sync_dirs.py      Main command-line tool
README.md              This documentation
```

---

## Requirements

Python 3.9 or newer is recommended.

Check your version:

```bash
python3 --version
```

Make the script executable:

```bash
chmod +x diff_sync_dirs.py
```

You can run it either as:

```bash
./diff_sync_dirs.py LEFT_DIR RIGHT_DIR
```

or:

```bash
python3 diff_sync_dirs.py LEFT_DIR RIGHT_DIR
```

---

## Basic comparison

```bash
./diff_sync_dirs.py "/path/to/left" "/path/to/right"
```

This prints:

- entries found only on the left side
- entries found only on the right side
- entries with the same relative path but different type
- files present on both sides but different according to size and modification time

Example:

```text
Only in /path/to/left
---------------------
file   photos/a.jpg
dir    old_album

Only in /path/to/right
----------------------
file   photos/b.jpg
```

---

## Recommended practical backup command

For a practical “make both sides contain the same files” workflow, especially when one side is a FAT/VFAT USB disk:

```bash
./diff_sync_dirs.py "/mnt/source/photos" "/media/user/USB/Photos" \
  --ignore Thumbs.db \
  --sync union \
  --hash-on-conflict \
  --mtime-tolerance 3660 \
  --conflict-policy newer \
  --no-prompt \
  --apply \
  --quiet
```

What it does:

- copies files missing on the right from the left
- copies files missing on the left from the right
- treats modification-time differences of up to about one hour as harmless
- hashes equal-sized files when timestamps differ beyond the tolerance
- treats files with the same hash as identical content
- resolves real conflicting files by keeping the newer file
- asks no questions
- prints only errors

This is usually the best mode for photo backups on FAT/VFAT, SMB/CIFS, and older external disks where timestamps may be shifted or rounded.

---

## Dry-run first

Without `--apply`, sync mode only shows what would happen.

```bash
./diff_sync_dirs.py "/mnt/source/photos" "/media/user/USB/Photos" \
  --ignore Thumbs.db \
  --sync union \
  --hash-on-conflict \
  --mtime-tolerance 3660 \
  --conflict-policy newer \
  --no-prompt
```

When the dry-run looks correct, add:

```bash
--apply
```

---

## Sync modes

### `--sync union`

Copies missing entries both ways.

```bash
./diff_sync_dirs.py LEFT RIGHT --sync union
```

Meaning:

```text
copy entries that exist only on LEFT to RIGHT
copy entries that exist only on RIGHT to LEFT
do not delete anything
```

This is the safest sync mode when merging two backup folders.

### `--sync left-to-right`

Copies from left to right.

```bash
./diff_sync_dirs.py LEFT RIGHT --sync left-to-right
```

Meaning:

```text
source:      LEFT
destination: RIGHT
```

### `--sync right-to-left`

Copies from right to left.

```bash
./diff_sync_dirs.py LEFT RIGHT --sync right-to-left
```

Meaning:

```text
source:      RIGHT
destination: LEFT
```

---

## Mirror mode with `--delete`

`--delete` is allowed only with directional sync.

Example:

```bash
./diff_sync_dirs.py LEFT RIGHT --sync left-to-right --delete
```

This means:

```text
make RIGHT look like LEFT
copy missing entries from LEFT to RIGHT
delete from RIGHT entries that do not exist in LEFT
```

To actually perform the changes:

```bash
./diff_sync_dirs.py LEFT RIGHT --sync left-to-right --delete --apply
```

Be careful: `--delete --apply` really deletes files from the destination.

---

## Conflict detection

A conflict is a file that exists on both sides with the same relative path but different metadata or different content.

By default, two files are considered equal when:

```text
same size
and modification time differs by no more than --mtime-tolerance seconds
```

Default tolerance:

```text
2 seconds
```

This is useful because some filesystems round timestamps.

---

## Hash verification

Use:

```bash
--hash-on-conflict
```

When two files have the same size but different modification times, the script hashes both files.

Default hash algorithm:

```bash
--hash-alg md5
```

MD5 is used here only as a fast file identity check. This is not a security use case.

You can choose another algorithm:

```bash
--hash-alg sha256
```

Supported choices are:

```text
md5
sha1
sha256
blake2b
```

If hashes match, the file contents are considered identical and no copy is needed.

If hashes differ, it is a real conflict.

---

## Modification time tolerance

Use:

```bash
--mtime-tolerance SECONDS
```

Examples:

```bash
--mtime-tolerance 2
--mtime-tolerance 3660
--mtime-tolerance 0
```

For FAT/VFAT USB disks, a one-hour timestamp shift is common due to timezone or daylight-saving handling. In that case:

```bash
--mtime-tolerance 3660
```

is often the most practical choice.

---

## Why not always fix timestamps?

FAT/VFAT stores timestamps differently from Linux filesystems. It may round them or reinterpret them according to local time. As a result, trying to make timestamps exactly equal can cause repeated “differences” even when the file content is identical.

For FAT/VFAT backups, the best practical definition of equality is:

```text
same path
same size
same content hash when needed
timestamp differences tolerated
```

That is why the recommended command uses:

```bash
--hash-on-conflict --mtime-tolerance 3660
```

and does not use `--fix-mtime`.

---

## Optional timestamp fixing

If you still want to align modification times when hashes prove the content is identical, use:

```bash
--fix-mtime newer
```

Other options:

```text
--fix-mtime left     copy LEFT mtime to RIGHT
--fix-mtime right    copy RIGHT mtime to LEFT
--fix-mtime newer    use the newer mtime
--fix-mtime none     do nothing
```

`--fix-mtime` requires:

```bash
--hash-on-conflict
```

Example:

```bash
./diff_sync_dirs.py LEFT RIGHT \
  --sync union \
  --hash-on-conflict \
  --fix-mtime newer \
  --apply
```

For VFAT disks, this may not produce stable results because the filesystem itself may alter the timestamp.

---

## Conflict policies in union mode

Use:

```bash
--conflict-policy POLICY
```

Available policies:

```text
ask            ask interactively
skip           skip conflicting files
bigger-newer   overwrite only when one side is both larger and newer
newer          keep the newer file
larger         keep the larger file
left           always keep the left file
right          always keep the right file
```

Examples:

```bash
--conflict-policy newer
--conflict-policy bigger-newer
--conflict-policy skip
```

### No prompts

Use:

```bash
--no-prompt
```

This prevents interactive questions. Unresolved conflicts are skipped unless your conflict policy resolves them automatically.

---

## Quiet and verbose modes

### Quiet mode

```bash
--quiet
```

Prints only errors. Useful for clean backup runs.

### Verbose mode

```bash
--verbose
```

Prints operations while they happen.

Example:

```bash
./diff_sync_dirs.py LEFT RIGHT --sync union --apply --verbose
```

---

## Ignore patterns

Ignore a file:

```bash
--ignore Thumbs.db
```

Ignore more patterns:

```bash
--ignore Thumbs.db --ignore "*.tmp" --ignore ".git" --ignore "__pycache__"
```

Patterns match both the full relative path and the basename.

---

## Show modes

When not synchronizing, use:

```bash
--show all
--show left
--show right
--show type-diff
--show changed
--show hash-equal
```

Examples:

```bash
./diff_sync_dirs.py LEFT RIGHT --show left
./diff_sync_dirs.py LEFT RIGHT --show changed --hash-on-conflict
./diff_sync_dirs.py LEFT RIGHT --show hash-equal --hash-on-conflict
```

---

## Summary

Show a summary plus details:

```bash
./diff_sync_dirs.py LEFT RIGHT --summary
```

Show only the summary:

```bash
./diff_sync_dirs.py LEFT RIGHT --summary-only
```

---

## Display size and modification time

```bash
./diff_sync_dirs.py LEFT RIGHT --size --mtime
```

---

## Maximum scan depth

```bash
./diff_sync_dirs.py LEFT RIGHT --max-depth 2
```

---

## Symbolic links

By default, symbolic links are treated as links.

To follow symlinks to directories:

```bash
--follow-symlinks
```

The script tracks visited directories to reduce the risk of symlink loops.

---

## Exit codes

```text
0   success
1   completed with errors
2   invalid arguments or invalid paths
130 interrupted by user
```

---

## Safe workflow examples

### Merge two folders without deleting anything

Dry-run:

```bash
./diff_sync_dirs.py LEFT RIGHT --sync union
```

Apply:

```bash
./diff_sync_dirs.py LEFT RIGHT --sync union --apply
```

### Merge two photo folders on VFAT/SMB without noisy timestamp warnings

```bash
./diff_sync_dirs.py LEFT RIGHT \
  --ignore Thumbs.db \
  --sync union \
  --hash-on-conflict \
  --mtime-tolerance 3660 \
  --conflict-policy newer \
  --no-prompt \
  --apply \
  --quiet
```

### Mirror left to right

Dry-run:

```bash
./diff_sync_dirs.py LEFT RIGHT --sync left-to-right --delete
```

Apply:

```bash
./diff_sync_dirs.py LEFT RIGHT --sync left-to-right --delete --apply
```

### See real changed files only

```bash
./diff_sync_dirs.py LEFT RIGHT --show changed --hash-on-conflict
```

---

## Important notes

The script compares relative paths. For example:

```text
LEFT/photos/a.jpg
RIGHT/photos/a.jpg
```

are considered the same path because both are:

```text
photos/a.jpg
```

In union mode, the script does not delete anything.

In directional mode with `--delete`, destination-only entries are deleted when `--apply` is provided.

For FAT/VFAT/exFAT/SMB/CIFS volumes, exact timestamp equality may not be reliable. Use hash verification and a reasonable modification-time tolerance instead.
