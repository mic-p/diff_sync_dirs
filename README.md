# Directory Diff and Sync Tool

`diff_sync_dirs.py` compares two directory trees and optionally synchronizes them.

It is designed for local disks, USB disks, NAS shares, SMB/CIFS and SSHFS mounts, and backup folders. It compares relative paths, detects missing entries, type mismatches and file conflicts, and supports bidirectional and directional synchronization.

**Synchronization is a dry-run by default. Only `--apply` modifies the compared trees.** Hash verification still reads file contents, and its local cache is enabled by default.

## Files and requirements

```text
diff_sync_dirs.py        Main command-line tool
test_diff_sync_dirs.py   Automated regression tests
README.md                This documentation
```

Python 3.9 or newer; no third-party Python packages required. SSH mode additionally requires an SSH client and Python 3 on the remote host.

```bash
python3 --version
chmod +x diff_sync_dirs.py
./diff_sync_dirs.py --help
python3 test_diff_sync_dirs.py
```

You can replace `./diff_sync_dirs.py` with `python3 diff_sync_dirs.py` in any example.

## Directory roots and trailing slashes

Both directory arguments always refer to their **contents**, independently of the trailing slash. Unlike `rsync`, a trailing slash does not change the meaning.

All four commands are equivalent:

```bash
./diff_sync_dirs.py /src /dest --sync union
./diff_sync_dirs.py /src/ /dest --sync union
./diff_sync_dirs.py /src /dest/ --sync union
./diff_sync_dirs.py /src/ /dest/ --sync union
```

A file at `/src/photos/a.jpg` maps to `/dest/photos/a.jpg`, never to `/dest/src/photos/a.jpg`.

Both roots must already exist, must be distinct and must not contain one another. Applying changes to the filesystem root `/` is refused. The resolved roots and their mapping are printed at startup unless quiet mode is enabled.

## Basic comparison

```bash
./diff_sync_dirs.py "/path/to/left" "/path/to/right"
```

The output includes entries only on LEFT or RIGHT, type mismatches and conflicting files. Matching relative paths are compared, not the names of the roots.

## Recommended backup workflow

Start with a dry-run, especially with FAT/VFAT, USB disks or NAS shares:

```bash
./diff_sync_dirs.py "/mnt/source/photos" "/media/user/USB/Photos" \
  --ignore Thumbs.db \
  --sync union \
  --hash-on-conflict \
  --mtime-tolerance 3660 \
  --conflict-policy skip \
  --hash-workers 4 \
  --no-prompt
```

This proposes copying missing entries both ways, compares equal-sized timestamp conflicts by hash, and leaves unresolved content or size conflicts untouched. The example uses a timestamp tolerance of one hour and one minute for filesystems with known clock offsets; use the default of 2 seconds if no such offset is expected.

Review the operation plan, including the resolved roots, copy directions and byte counts. To execute the reviewed policy, rerun with `--apply`. Use `--conflict-policy newer` only if modification times are trustworthy; a newer timestamp does not necessarily mean newer content.

## Sync modes

| Option | Behavior |
|---|---|
| `--sync union` | Copy missing entries both ways; handle file conflicts using the selected conflict policy; no deletions. |
| `--sync left-to-right` | Copy missing entries and update conflicting files from LEFT to RIGHT. |
| `--sync right-to-left` | Copy missing entries and update conflicting files from RIGHT to LEFT. |
| `--apply` | Actually execute the operations; without it, only plan them. |

```bash
./diff_sync_dirs.py LEFT RIGHT --sync union
./diff_sync_dirs.py LEFT RIGHT --sync left-to-right
./diff_sync_dirs.py LEFT RIGHT --sync right-to-left
```

### Mirror mode with `--delete`

Only available in directional, full-depth sync:

```bash
./diff_sync_dirs.py LEFT RIGHT --sync left-to-right --delete
```

After reviewing the plan, add `--apply` to execute it. Destination-only entries are then deleted. Ignored or unscanned children are not recursively removed: a nonempty directory may cause the operation to fail safely. Type conflicts and their descendants are blocked.

## Conflict detection

Default comparison (`--compare metadata`) considers regular files equal when:

- their relative paths and sizes match;
- their modification times differ by at most `--mtime-tolerance` seconds.

The default tolerance is 2 seconds. Examples: `--mtime-tolerance 0`, `--mtime-tolerance 2`, `--mtime-tolerance 3660`.

Equal metadata does not prove equal contents. Different-sized files are conflicts regardless of the timestamp tolerance.

### Fast size-only comparison

```bash
./diff_sync_dirs.py LEFT RIGHT --compare size-only --summary-only
```

This ignores timestamp differences between equal-sized files. It cannot detect changed content of equal size and is incompatible with hashing or timestamp repair. Prefer it for a quick inventory, not as proof of backup integrity.

### Hash verification

```bash
./diff_sync_dirs.py LEFT RIGHT --hash-on-conflict --show changed
```

`--hash-on-conflict` hashes both files when their sizes match but their timestamps differ beyond the tolerance. Matching hashes are treated as identical content; different hashes are conflicts. Files with matching metadata are not hashed, so this is not a full integrity audit.

`--hash-alg` accepts `md5` (default), `sha1`, `sha256` or `blake2b`. MD5 is intended for ordinary non-adversarial file comparison; use SHA-256 if stronger collision resistance is needed.

Hashing reads entire candidate files, even in a dry-run. When using a mounted NAS, these reads may transfer many GiB over the network.

## Performance, hash cache and progress

The scanner uses `os.scandir()` and obtains metadata without repeated path classification calls. Hashing supports parallel file pairs, a persistent SQLite cache and optional remote execution.

| Option | Meaning |
|---|---|
| `--hash-workers N` | Parallel hash pairs (1–64; default 1). Try 2–4 and benchmark your disks/network. |
| `--hash-cache FILE` | Custom SQLite cache location, outside both compared roots. Requires hashing. |
| `--no-hash-cache` | Disable persistent cache reads and writes. |
| `--confirm-hash-over GIB` | Require confirmation above the planned total hash reads, before cache hits; abort if confirmation is unavailable. |
| `--progress-interval SECONDS` | Progress interval on stderr; default 5; 0 disables progress. |
| `--no-progress` | Disable periodic progress reporting. |

When hashing is enabled, the default cache is `${XDG_CACHE_HOME:-$HOME/.cache}/diff_sync_dirs/hashes.sqlite`. It is written even during dry-runs. Cache keys include file identity, metadata and hash algorithm; changes in metadata invalidate matching cache entries. Cache reliability depends on accurate filesystem metadata. Use `--no-hash-cache` to force fresh reads.

```bash
./diff_sync_dirs.py LEFT RIGHT --sync union --hash-on-conflict \
  --hash-workers 4 --progress-interval 5 --conflict-policy skip
```

Progress includes scan counts and rates, metadata comparison, hash candidates and expected bytes, cache hits, per-side read rates, an estimated time remaining, and operation planning/execution. The ETA is approximate. Remote hash read statistics describe bytes processed on the remote host, not necessarily network traffic.

Timestamp diagnostics show common modification dates and a histogram of differences for equal-sized files outside tolerance. Clusters of timestamps may indicate a bulk copy that did not preserve original dates.

### Save results and progress separately

Results normally go to stdout; progress and warnings go to stderr.

```bash
./diff_sync_dirs.py LEFT RIGHT --sync union > plan.txt
./diff_sync_dirs.py LEFT RIGHT --sync union > plan.txt 2> progress.log
./diff_sync_dirs.py LEFT RIGHT --sync union > all.log 2>&1
```

## Remote scanning and hashing via SSH

When the NAS supports SSH and Python 3, metadata collection and hashing can run directly on it instead of reading all candidate files over the mount.

```bash
./diff_sync_dirs.py /mnt/usb/Photos /mnt/nas/Photos \
  --sync union --hash-on-conflict --conflict-policy skip \
  --right-ssh user@nas \
  --right-remote-root /volume1/Photos
```

| Option | Meaning |
|---|---|
| `--right-ssh USER@HOST` | Scan and hash RIGHT on this SSH host. |
| `--right-remote-root PATH` | Absolute server path corresponding to RIGHT. |
| `--left-ssh USER@HOST` | Scan and hash LEFT on this SSH host. |
| `--left-remote-root PATH` | Absolute server path corresponding to LEFT. |
| `--remote-python PATH` | Remote Python executable (default `python3`). |
| `--trust-remote-mapping` | Required with `--apply` in SSH mode; explicitly confirms the mapping. |

Each SSH host option requires its matching remote root. SSH uses non-interactive authentication (`BatchMode=yes`), so configure keys and host verification before running. The program opens a persistent SSH connection for remote metadata and hashes. Both local directory arguments must still exist: all actual copies, deletions and timestamp fixes use the mounted filesystem. Verify that each mount and its SSH root represent the same data before allowing changes.

SSH processing does not eliminate the cost of actual file transfers in apply mode.

## Timestamp repair

FAT/VFAT/exFAT and NAS filesystems may round or reinterpret timestamps. A bulk copy that fails to preserve modification times can also produce thousands of false metadata conflicts.

### Repair timestamps only

When one side has the original dates and the other side has incorrect dates:

```bash
./diff_sync_dirs.py LEFT RIGHT \
  --ignore Thumbs.db \
  --fix-mtime-only \
  --fix-mtime left \
  --mtime-tolerance 2 \
  --hash-workers 4 \
  --no-prompt
```

This mode automatically enables hashing and plans only timestamp changes for equal-sized files whose hashes match and whose mtimes differ beyond tolerance. Missing files and real content conflicts are left untouched. No copies, overwrites or deletions are performed.

Use `--mtime-tolerance 3660` instead only if differences up to one hour and one minute should deliberately be ignored. Use `--mtime-tolerance 0` to consider every timestamp difference, subject to destination filesystem precision.

After reviewing the plan, rerun the same command with `--apply`. The local cache may reuse hashes from the dry-run.

### Repair while synchronizing

```bash
./diff_sync_dirs.py LEFT RIGHT --sync union --hash-on-conflict \
  --fix-mtime left --conflict-policy skip
```

| Option | Behavior |
|---|---|
| `--fix-mtime none` | Do not repair timestamps (default). |
| `--fix-mtime left` | Copy LEFT mtime to RIGHT for hash-identical candidates. |
| `--fix-mtime right` | Copy RIGHT mtime to LEFT for hash-identical candidates. |
| `--fix-mtime newer` | Use the newer mtime for hash-identical candidates. |

Regular sync with `--fix-mtime` requires `--hash-on-conflict`. The selected timestamp direction is explicit, independently of the sync direction. Do not select `newer` if the newer dates are known to be incorrect.

### Verified mtime preservation on copy

Regular file copies use a temporary sibling file, explicitly set the source mtime, and verify size and mtime before replacing the destination. Source and destination are checked again before replacement, followed by final size and mtime verification.

`--copy-mtime-tolerance SECONDS` controls acceptable rounding when copying or fixing a file's mtime (default 2 seconds). It is independent of `--mtime-tolerance`.

```bash
./diff_sync_dirs.py LEFT RIGHT --sync union --copy-mtime-tolerance 0
```

A pre-replacement verification failure leaves the existing destination file intact. An error after replacement or during a timestamp fix cannot automatically roll back the completed change. Other metadata is best-effort; directory mtimes and post-copy content hashes are not verified.

## Conflict policies in union mode

| `--conflict-policy` | Behavior |
|---|---|
| `ask` | Ask interactively (default). |
| `skip` | Leave conflicts unchanged. |
| `bigger-newer` | Update only when one file is both larger and newer beyond tolerance. |
| `newer` | Keep the newer file if the timestamp difference exceeds tolerance. |
| `larger` | Keep the larger file. |
| `left` | Prefer LEFT. |
| `right` | Prefer RIGHT. |

`--no-prompt` skips unresolved interactive conflicts. `--auto-resolve` is a compatibility alias for `bigger-newer` when the selected policy is `ask`.

### Protection against shrinking files

By default, an update that would replace a larger file with a smaller one is blocked, even in directional mode or with an automatic conflict policy. Review any `SHRINK BLOCKED` warning manually.

`--allow-shrink` explicitly permits such updates. A larger file is not necessarily better, so this is a precaution rather than proof of file integrity.

## Mount and path safety

Use required mountpoint checks to avoid accidentally writing into an ordinary directory when a USB or NAS mount is absent.

```bash
findmnt -T /mnt/usb/Photos
findmnt -T /mnt/nas/Photos

./diff_sync_dirs.py /mnt/usb/Photos /mnt/nas/Photos \
  --sync union \
  --require-left-mount /mnt/usb \
  --require-right-mount /mnt/nas
```

`--require-left-mount` and `--require-right-mount` must name actual mounted ancestors of the respective roots (or the roots themselves). Adapt the example to your real mountpoints.

The tool also checks root identities before applying operations, rejects unsafe relative paths and symlink ancestors, and blocks type conflicts including descendants. It stops on scan/hash errors rather than applying a plan based on incomplete information.

By default, symlinks are treated as links. `--follow-symlinks` can be used for comparison; visited directories are tracked to prevent cycles. It is not allowed with `--apply`.

These checks are not a substitute for backups. Synchronization is not a global transaction: earlier completed operations remain in effect after a failure. Avoid concurrent modifications to both trees during synchronization.

## Other options

| Option | Meaning |
|---|---|
| `--ignore PATTERN` | Ignore a glob matching the relative path or basename; repeat as needed. |
| `--max-depth N` | Limit scan depth; incompatible with `--delete`. |
| `--show all/left/right/type-diff/changed/hash-equal` | Select comparison output without sync. |
| `--summary` | Include a numeric summary. |
| `--summary-only` | Show only the summary in comparison mode. |
| `--size` | Display file sizes in comparison listings. |
| `--mtime` | Display modification times in comparison listings. |
| `--verbose`, `-v` | Show individual hash results and operations during apply. |
| `--quiet`, `-q` | Suppress normal output and progress; warnings and errors may still appear. |
| `--help`, `-h` | Show all command-line options. |

Examples:

```bash
./diff_sync_dirs.py LEFT RIGHT --ignore Thumbs.db --ignore '*.tmp'
./diff_sync_dirs.py LEFT RIGHT --show left
./diff_sync_dirs.py LEFT RIGHT --show hash-equal --hash-on-conflict
./diff_sync_dirs.py LEFT RIGHT --summary-only
./diff_sync_dirs.py LEFT RIGHT --size --mtime --max-depth 2
```

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Successful run; differences or skipped conflicts may still exist. |
| `1` | Runtime error, failed safety check or aborted operation. Earlier operations may have completed. |
| `2` | Invalid arguments or directory paths. |
| `130` | Interrupted by the user. |

## Regression tests

Run the test suite from the directory containing both Python files:

```bash
python3 test_diff_sync_dirs.py
```

Tests cover trailing slash combinations, actual copies, mtime-only repair, parallel hashing, cache reuse/invalidation, size-only mode, shrinking protection, root and mount guards, symlink/type conflicts, ignored children, timestamp failures and simulated SSH. Real NAS filesystem behavior and SSH connectivity should be tested separately using disposable directories before production use.
