# FileManager

Finds duplicate files across separate filesystems and mount points. It walks a
directory tree, computes an MD5 checksum for every file, records
`(md5sum, size, last_modified, path)` in a SQLite database, and then answers
questions against that database — which files are duplicates, how much space they
occupy, what exists in one tree but not another.

Part of [SystemUtils](../README.md). Standard-library Python only.

### Documentation map

| File | Purpose |
|------|---------|
| `README.md` (this file) | New-developer orientation — what it does, how to run it, how it works |
| `CLAUDE.md` | Operational reference for Claude Code: commands, invariants, gotchas |
| [`man/filemanager.md`](man/filemanager.md) | **The manual** — every action, option, exit code and output stream. Generated from `man/filemanager.1`; read it with `man -l man/filemanager.1` |
| [`docs/Architecture+Design.md`](docs/Architecture+Design.md) | Design decision record — problem, decision, alternatives rejected |
| [`docs/REQUIREMENTS.txt`](docs/REQUIREMENTS.txt) | The original 2024 specification, kept as written |
| [`../docs/Development-Principles.md`](../docs/Development-Principles.md) | Repo-wide principles on building and sequencing work |

---

## Why it is built this way

Hashing a multi-terabyte archive is expensive, and the point of this tool is to
be run **repeatedly** over the same trees as they grow. So the database is not
just a result — it is a cache. Before hashing anything, `process_file` compares
the file's current size and modification time against what the database already
holds and skips the read entirely when both match. A rescan of an unchanged
archive touches metadata only.

Everything else follows from that: the schema stores size and mtime alongside the
checksum, `audit-db` exists to re-verify the cache against reality, and mtime is
stored as an integer count of milliseconds so the comparison is exact rather than
a float equality test.

---

## Running it

The complete reference is the manual — `man -l man/filemanager.1`, or
[`man/filemanager.md`](man/filemanager.md) to read it in a browser. What follows is
the orientation version.

All commands run from this directory.

```bash
# Build or update the database over one or more trees. --min-size is required
# here and in every action that compares checksums: 0 records every file, 1
# leaves out empty files, which all have the same MD5. Put options before the
# action: the bundle's Python 3.12 rejects an option between action and path.
python src/main.py --threads 8 --db-path /path/to/db.db --min-size 1 scan /dir/one,/dir/two

# Report the duplicates as a bash removal script that keeps the copy under
# one directory. Read the KEEP lines before you run it.
python src/main.py --db-path /path/to/db.db --min-size 1 report-duplicates \
    --keep-path-prefix /mnt/organized > remove.sh
bash remove.sh > removed.log
# Then remove the rows of the files the script removed.
python src/main.py --db-path /path/to/db.db audit-db --removed-log removed.log

# Find rows that #97 may have damaged (read-only; one --window per run)
sudo scripts/find_damaged_rows.py --db /path/to/db.db \
    --window 2026-11-20T18:00:11-07:00 2026-11-23T21:32:44-07:00 --rehash

python src/main.py --db-path /path/to/db.db report-duplicate-sizes
python src/main.py --db-path /path/to/db.db report-prefix-count --prefix /mnt/x

# Re-verify the database against the filesystem (metadata)
python src/main.py --threads 8 --db-path /path/to/db.db audit-db \
    --exclude-prefix /mnt/offline

# Re-verify the CONTENTS against the stored checksums. Writes only its own state; exits 4 on a
# mismatch. The only action that detects corruption.
python src/main.py --threads 8 --db-path /path/to/db.db verify-db
python src/main.py --db-path /path/to/db.db verify-db --prefix /mnt/backup
# A slice of a long verify: oldest work first, stop after 5 h, exit 6 if stopped
python src/main.py --db-path /path/to/db.db --prefix /mnt/backup --max-runtime 5h verify-db

python src/main.py help    # every action and option
```

### Actions

| Action | What it does |
|--------|--------------|
| `scan` | Walk a comma-separated list of directories/files, hash what changed, store it; `--exclude`, `--include`, `--filter` and `--filter-from` leave files and directories out, tested as rsync's walk tests them (#109); stays on the filesystem of each path and lists the mount points it did not enter, `--cross-mounts` enters them (#133) |
| `check-file` | Hash one file and report whether the database already holds a match |
| `scan-dir-report` | Scan a directory and report duplicates as it goes |
| `report-duplicates` | Print a bash script that keeps one file of each duplicate group and removes the others with `/usr/bin/rm -fv`; `--keep-path-prefix` chooses the copy to keep, from a comma-separated list of directories in priority order. Filter rules in rsync syntax (`--filter`, `--exclude`, `--include`, `--filter-from`) leave files out of every group (`-`) or protect them (`P`); with a `P` rule, a group keeps every protected file and removes nothing if it has none (#108) |
| `report-duplicate-sizes` | Count the duplicate copies (every file of a group but one) and the exact bytes that removing them reclaims; empty copies on their own line |
| `move-tree` | Rewrite the recorded paths of a tree that moved (`--from` old, `--to` new) without rehashing; only reports unless `--apply` is given |
| `report-prefix-count` | Count recorded files under a path prefix |
| `report-files-for-prefix` | List recorded files under a path prefix |
| `audit-db` | Re-check every recorded path; drop rows for files that are gone, rehash those that changed |
| `report-verify-status` | How much of the database was verified and when, by directory (`--depth`) or `--prefix`; the last complete walk of each scan; the last `--runs` runs. Every `scan` and `verify-db` run is recorded (#124) |
| `verify-db` | Rehash recorded files and compare against the **stored** checksum; the only action that detects corruption. Never writes the baseline; records in the `last_verified` column the time of each row's last match, or -1 when its last read failed (#121) |
| `remove-record` | Delete database rows whose path matches a regex |
| `compare-directories` | Hash two trees in full and report what is unique to each |
| `get-file-info` | Print the stored size, mtime, and checksum for one path |
| `scan-unique-files` | Report files in a directory that have no match in the database |

### Where the database goes

`--db-path` pointing at a **directory** appends `file_manager.db` to it. Omitting
`--db-path` entirely uses `./file_manager.db` in the current directory. `*.db` is
gitignored.

**Keep the database outside every tree you scan.** A `.db` sitting inside the
target is found by `os.walk` and hashed like any other file, so the scan records
its own database and the file changes under it as it goes.

### What a run tells you, and its exit code

Every action opens with a header on **stdout**, so a log read days later says
what the run was configured to do:

```
FileManager run
started : 2026-11-17 13:20:32 MST
version : b91d5ae447714e46e2127727c155b0b3fb283c4f (source checkout, clean)
action  : scan
paths   : /data
db      : /var/lib/filemanager/data.db
threads : 8
```

The zone is deliberate: a bare clock time has already been read against the
wrong zone here. `help` and `--version` print no header.

`scan` and `audit-db` then end with a summary, also on **stdout**:

```
scan complete: 4821 hashed, 1337903 skipped unchanged, 2 failed
failed (2):
  /data/some/file: [Errno 13] Permission denied: '/data/some/file'
  /data/other/file: [Errno 5] Input/output error
```

All the per-file logging goes to stderr, so the summary survives the
`2>/dev/null` a scheduled scan uses to suppress it.

A file name that is not valid UTF-8 cannot be recorded yet (#83). The scan
counts each such file as failed and lists the names to rename in their own
block, as bash `$'...'` strings that hold the exact bytes. You can paste a name
into `mv` (#82):

```
names not valid UTF-8 (1), so 3 file(s) were not recorded; rename these to record them:
  $'/data/dir\x82'  (3 files)
$ mv $'/data/dir\x82' /data/dir-renamed
```

| Exit | Meaning |
|---|---|
| 0 | the action completed and read everything it was asked to read, or help was requested |
| 1 | a required argument was missing or invalid |
| 2 | `argparse` rejected the command line |
| 3 | it completed but **could not read part of the tree** |
| 4 | `verify-db` found a file whose contents no longer match its stored checksum |
| 5 | the database's directory is missing, is not a directory, cannot be written to create the database, or cannot be checked. Nothing was read or recorded |
| 6 | `scan` or `verify-db` stopped before it read its whole scope, at `--max-runtime` or on SIGTERM or SIGINT; the next verify continues with the oldest work (#122), the next scan of the same paths after the last file it read (#123) |

**The database's directory is never created for you.** Where the index lives is
an operational decision, so `mkdir -p /var/lib/filemanager` comes first. A run
without it prints the header, then one line naming the directory, and exits 5
(#69). Before #69 it died with a traceback and exited 1, which means a bad
argument.

**3 is the one that matters for an unattended run.** Some files were recorded and
some were not, and that gap cannot be found afterwards: the database looks the
same whether a file was absent from the tree or merely unreadable. Until #57 this
case exited **0**, so a partial index was indistinguishable from a complete one.
A path given on the command line that is neither a file nor a directory counts as
a failure for the same reason.

`-h`, `--help`, `-?` and the positional `help` all print the help and exit 0.

`--version` prints what the code was built from and exits 0:

```
FileManager
commit : 92eb5f6dc6f51fa6eaf0a7732862c15af836dc27
built  : 2026-11-17 13:10:29 MST
tree   : clean
source : zipapp bundle
```

A **source checkout** says `not a build -- source checkout` and reads git live
instead; a question git cannot answer prints `CANNOT DETERMINE` rather than a
placeholder, because an un-rebuilt bundle and a source run must not look alike.
`scripts/build-pyz.sh` **refuses to build while anything under `FileManager/` is
uncommitted** — a bundle built from uncommitted edits would name a commit that
does not contain the code inside it. `FM_ALLOW_DIRTY=1` overrides, and the
artifact then reports `dirty at build time` for as long as it exists (#62).

### Running as root: build the bundle

A whole-filesystem scan generally has to run as root, because a file the scanner
cannot read contributes nothing to the database. `sudo python src/main.py` does
**not** do what it looks like: `sudo` resolves `python` from *root's* `PATH`, not
from the pyenv shim, so it silently runs a different interpreter or none at all.

```sh
scripts/build-pyz.sh      # -> dist/FileManager.pyz, about 96K
sudo ./dist/FileManager.pyz --threads 8 --db-path /var/lib/filemanager/data.db --min-size 0 scan /data
```

`scripts/build-pyz.sh` uses `python -m zipapp` from the standard library and
pins `/usr/bin/python3 -I` as the archive's shebang, which is the whole point —
the bundle stops depending on the caller's `PATH` and on pyenv existing. There
are no runtime dependencies to vendor, so nothing heavier is needed; the script
verifies the result by *running* it, and `tests/test_build_pyz.py` builds it in
CI and asserts the archive carries no stale bytecode.

`dist/` and `build/` are gitignored. The bundle is built, never committed — a
committed one goes stale against the source silently.

The test suite never writes into `dist/`. Every build it makes goes under a
temporary directory, and the run fails if anything in `dist/` changes (#78).
So you can run the suite while a release bundle waits in `dist/` for
installation.

---

## Things to know before you run it

The output of this tool is a list of files a human may then delete, so these are
worth reading first. The full list is in `CLAUDE.md`.

- **`audit-db` deletes rows, so run it with `--dry-run` first.** It keeps rows whose *directory* is also missing and reports them as `SUSPECT`, so a volume that failed to mount no longer empties its subtree. The trade: a directory you genuinely deleted also survives — `--prune-missing-dirs` removes those on purpose.
- **A database written by a bundle older than the #97 fix can hold a wrong checksum with the right size and mtime.** If a file changed while such a scan hashed it, the row kept a checksum of the old contents, and later scans skip it. Since #97, a file that changes during its read is a scan failure and is not recorded. Before you act on a duplicate report from such a database, run `scripts/find_damaged_rows.py` with the time window of every run that stored checksums. It lists the candidates, and `--rehash` names the damaged rows.
- **`remove-record` is literal by default.** `--regex` opts in, and the pattern must match the whole path, so deleting a subtree is explicit: `'/a/b/.*'`.
- **`--min-duplicates` counts copies** — the default is 2, meaning a file and at least one other like it. It was off by one until #6.
- **`scan-unique-files` writes `.processed_files.txt` into the directory it is scanning** as a resume log. Delete it to force a full recheck. The log lands inside the scanned tree, so the next run finds and checks it like any other file.
- **A file `scan-unique-files` could not read is in neither list.** It is not called unique and not called a duplicate; it is logged as `unreadable` and re-checked on the next run, and the run warns how many there were (#41).
- **The `fm-*.sh` wrappers run whichever checkout they live in**, resolved from `BASH_SOURCE`, with the interpreter from `.python-version` via `pyenv exec`. They used to `cd` to an older copy with its own `.venv`, so fixes never reached the scheduled scans (#9); `tests/test_script_conventions.py` now fails any wrapper that hard-codes a path or activates a `.venv`.

---

## How it works

```
main.py  (argparse dispatch, no logic)
   │
   ├── file_ops.py    walk the tree, decide what needs hashing
   │      └── md5sum.py     4 KB-chunked hashlib.md5
   ├── db.py          every write; owns the schema and lock retries
   └── reporting.py   read-only queries, printed to stdout
```

### Schema

```sql
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    md5sum TEXT,
    size INTEGER,
    last_modified INTEGER,   -- int(mtime * 1000), milliseconds
    path TEXT UNIQUE
)
```

There are no indexes beyond the implicit unique index on `path`, so duplicate
reporting is a full scan and group-by. That is acceptable at current scale and is
the first thing to change if it stops being.

### Concurrency

Threads throughout; `--threads` sets the width. `scan_dir` runs a producer thread
filling a `Queue` that N workers drain, each stopped by its own sentinel.
Connections are never shared — every function opens SQLite, runs one statement,
and closes. Writers retry up to 10 times at 100 ms intervals on
`database is locked`; readers do not retry at all. `audit-db` is the only action
that sets `PRAGMA journal_mode=WAL`.

---

## Development

Setup is repo-wide — see the [root README](../README.md). In short:
Python 3.14.7 via the `sys-utils` pyenv-virtualenv, then
`pip install -r requirements-dev.txt`.

```bash
python -m pytest              # 467 tests; coverage on, floor enforced
python -m pytest --no-cov -q  # faster while iterating
python -m mypy src/           # must be clean
```

### Testing

467 tests in 33 modules, no xfails (2 more in a checkout that has the gitignored `cmpdirs.sh`). `pytest.ini` enables branch coverage, writes
`coverage.xml` and `test-results.xml`, and fails under **99%** — the current real
measurement is 99.77%, which meets the 95% `docs/REQUIREMENTS.txt` has asked for
since 2024. **Nothing is excluded from measurement**: `src/gui.py` was the only
omission and it left with the GUI in #51, so `.coveragerc` has no `omit` key at
all. The gap was closed by epic
[#8](https://github.com/JeffreyPeacock/SystemUtils/issues/8) and its children
#32–#36 and #45.

Every run also writes **`.coverage-summary.md`**, which is committed — read it
for the per-file breakdown rather than trusting a table in a README. Every
module is at 100% line and branch except `main`, at 98%, whose two remaining
statements are uncovered on purpose and named in
`tests/test_main_dispatch.py`.

Re-adding an exclusion needs a recorded reason, a ticket, and an edit to
`tests/test_coverage_config.py`, which asserts that the live config omits
nothing. That test drives the exclusion machinery with fabricated configs
rather than the live one, because with an empty omit list every "for each
omitted file" assertion would iterate nothing and pass without testing
anything.

The floor **only moves up** — raise it in the same PR that raises real coverage.
Same for the per-module opt-outs in `mypy.ini`: a module leaves the list by
passing `check_untyped_defs`, not by loosening the defaults. `gui` and `main`
left it in #36 (and `gui` has since left the project entirely); `db` left it in
#60 by way of a `TypedDict` for `audit_db` and two dict annotations. **Two
remain**, `file_ops` and `reporting`, each needing one `file_queue` annotation.
Check the list by running mypy with the stanzas removed: an exempt module can
absorb a new error silently, which is what #61 corrected and #60 finished. See
[Development-Principles §4](../docs/Development-Principles.md).

### Fixtures

`test_data/data/` and `test_data/duplicate_data/` are a byte-identical pair, file
for file — that pairing *is* the duplicate-detection fixture. Adding a file to
one means adding it to the other.
`test_data/bin/generate-files.sh` regenerates the numbered files.

---

## Backlog

Tracked on the [SystemUtils board](https://github.com/users/JeffreyPeacock/projects/14),
filtered by `component:file-manager`. The GUI tickets #3 and #11 closed with
#51, when the GUI left this project for one of its own (#53).

Eight silent-wrong-answer paths are fixed: #1 and #2; #43, where
`scan-dir-report` never returned at all until its shutdown was tested; #41,
where a file that could not be read was reported as a duplicate; #57, where a
scan that could not read part of a tree still exited 0; and #50, where a
corrupted file was skipped by both `scan` and `audit-db` because its size and
mtime had not changed; #74, where devices and FIFOs were read and symlinks were
followed and recorded; and #75, where a walk that stopped early hung the scan.
