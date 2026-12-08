# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Repo-wide workflow, branch naming, and board configuration are in the
**repo-root `CLAUDE.md`** one directory up. This file covers FileManager only.

## Documentation Hierarchy

**`CLAUDE.md`** (this file) = operational reference: commands, config, non-obvious constraints, gotchas. **Target <34k chars, hard limit 40k.** · **`README.md`** = new-developer orientation · **`docs/Architecture+Design.md`** = design decisions (problem / decision / alternatives rejected) · **`docs/REQUIREMENTS.txt`** = the original 2024 specification · **`man/filemanager.1`** = the user-facing manual, with `man/filemanager.md` generated from it · repo-root **`docs/Development-Principles.md`** = durable lessons about building and sequencing.

**When trimming, assign every removed item to one of those *before* deleting it.**

## What this is

A CLI that recursively walks directories, computes an MD5 checksum for every
file, and stores `(md5sum, size, last_modified, path)` in SQLite. The database is
then queried to find duplicate files across separate filesystems and mount
points. Its output is a list of files a human may then delete — a wrong answer
has consequences past this process, which is what makes the correctness notes
below worth reading before changing anything.

`docs/REQUIREMENTS.txt` is the original specification. Its GUI requirement is
**not met here, and will not be**: the GUI left in #51 and becomes a separate
application (#53). The 95% coverage requirement is met (epic #8, closed).

## Tech Stack

**Python 3.14.7** · **sqlite3** · **hashlib** · **argparse** · **threading** + **concurrent.futures** + **queue** · **pytest** + **pytest-cov** + **pytest-timeout** (`pytest.ini`) · **mypy** (`mypy.ini`).

**No tkinter, and nothing else optional** (#51), so the bundle can pin a system
interpreter in isolated mode. Reasoning in `docs/Architecture+Design.md`.

Standard library only — there are no runtime dependencies. `requirements.txt` is
deliberately empty of packages; test and type tooling is in
`requirements-dev.txt`.

## Commands

All commands run **from this directory** (`SystemUtils/FileManager`).
`src/main.py` prepends its parent to `sys.path` and every module imports its
siblings as `src.<module>`, so running from anywhere else breaks the imports.
Note that git paths carry a `FileManager/` prefix, because the repo root is one
level up.

```sh
# Scan (comma-separated list of directories and/or files)
python src/main.py --threads 8 --db-path /path/to/db.db --min-size 1 scan /dir/one,/dir/two

# Re-verify every recorded path. Deletes rows -- always --dry-run first.
python src/main.py --threads 8 --db-path /path/to/db.db audit-db --dry-run
python src/main.py --threads 8 --db-path /path/to/db.db audit-db \
    --exclude-prefix /mnt/offline,/mnt/other

# Read the stored checksums BACK. The only action that detects corruption.
# Read-only on the database. Exits 4 on a mismatch, 3 on an unreadable file.
python src/main.py --threads 8 --db-path /path/to/db.db verify-db
python src/main.py --db-path /path/to/db.db verify-db --prefix /mnt/backup

# Remove records. LITERAL by default; --regex matches the WHOLE path.
python src/main.py --db-path /path/to/db.db remove-record /exact/path
python src/main.py --db-path /path/to/db.db remove-record '/a/b/.*' --regex

# report-duplicates prints a bash REMOVAL SCRIPT (#89): read it, then run it.
python src/main.py --db-path /path/to/db.db --min-size 1 report-duplicates \
    --keep-path-prefix /mnt/organized > remove.sh
bash remove.sh > removed.log    # rm -v prints "removed '<path>'" per file
python src/main.py --db-path /path/to/db.db audit-db --removed-log removed.log
sudo scripts/find_damaged_rows.py --db DB --window START END [--rehash]
python src/main.py --db-path /path/to/db.db report-duplicate-sizes
python src/main.py help          # full action/option list

# The manual. man/filemanager.1 is the source; the .md is GENERATED from it.
man -l man/filemanager.1                 # read it
groff -man -Tutf8 -ww -z man/filemanager.1   # check the troff; silence = clean
scripts/render_man.py                    # -> man/filemanager.md

# Tests — pytest.ini turns on coverage and enforces the floor
python -m pytest
python -m pytest tests/test_md5sum.py                       # one module
python -m pytest tests/test_md5sum.py::TestComputeMD5       # one class
python -m pytest --no-cov -q                                # skip the floor while iterating

# Types
python -m mypy src/

# Bundle as one executable, for running as root
scripts/build-pyz.sh     # -> dist/FileManager.pyz (~96K); optional arg overrides
FM_ALLOW_DIRTY=1 scripts/build-pyz.sh    # build anyway; artifact says "dirty at build time"
./dist/FileManager.pyz --version         # the commit it was built from
sudo ./dist/FileManager.pyz --threads 8 --db-path /var/lib/filemanager/data.db --min-size 0 scan /data
```

**`sudo python src/main.py` runs the wrong interpreter.** `sudo` resolves
`python` from *root's* PATH, not the pyenv shim. `scripts/build-pyz.sh` pins
`/usr/bin/python3 -I` into a stdlib-only `zipapp` (#52). It verifies the
artifact by **running** it from `/`, so `src.` imports cannot resolve from the
working directory. `tests/test_build_pyz.py` asserts the archive holds no
`.pyc` (CPython invalidates on `(mtime, size)`).

**No test may write into the real `dist/`** (#78). The deployment installer
reads `dist/FileManager.pyz`, and a full suite run once replaced it with a
dirty build. The default-path test builds in a scratch repository under
`tmp_path`, and `_dist_is_not_touched` in `tests/conftest.py` fails the run if
any file under `dist/` changed.

## Testing

**849 tests across 47 modules, all passing, no xfails** (in a fresh clone and in CI; `tests/test_script_conventions.py` collects 2 more for the gitignored `cmpdirs.sh` and 3 for `fm-local.sh`). Coverage is on by default
via `pytest.ini` (`--cov=src --cov-branch`), writes `coverage.xml` and
`test-results.xml`, and enforces `--cov-fail-under=99` against a measured
**99.89%** combined line+branch coverage.

Per-module figures live in `.coverage-summary.md`, regenerated every run and
committed — read that rather than duplicating a table here. The statements
left uncovered in `main` are uncovered on purpose and named in
`tests/test_main_dispatch.py`: both are states the CLI cannot produce.

**Nothing is omitted from measurement.** `.coveragerc` has no `omit` key
(coverage.py does not read `pytest.ini`). **Adding the first exclusion back
needs three things**, and `tests/test_coverage_config.py` enforces each: a
reason in `EXCLUSION_REASONS` (`scripts/coverage_summary.py`), a ticket, and an
edit to that test, which asserts the live config omits nothing. That test drives
the renderer with a fabricated `coverage.xml` and omit list, because with an
empty list every "for each omitted file" assertion passes on nothing (§3a).
Keep the machinery and the empty dict.

**The floor is a ratchet — it only goes up.** Raise `--cov-fail-under` in the
same PR that raises real coverage; never lower it to make a red build green.
Same rule for the per-module opt-out stanzas in `mypy.ini`: a module leaves that
list by **passing** `check_untyped_defs`, never by the defaults being loosened.
`gui` and `main` left it in #36 without needing annotation at all — the stanzas
had been guarding nothing. **`db` left it in #60**, and that one needed work: a
`TypedDict` for `audit_db`'s return plus annotations on `duplicates` and
`md5_to_paths`. mypy now checks 10 files (`regular_files` joined in #74, fully checked). **Two stanzas remain**, `file_ops` and
`reporting`, each failing on its one `file_queue` literal.

**Re-run mypy with the stanzas stripped when checking the ratchets, and compare
the per-module counts against what `mypy.ini` says it covers.** An exempt module
absorbs a *new* error without `python -m mypy src/` noticing, as #57 did in
`src/db.py` while the suite stayed green. Reasoning in repo-root `docs/Development-Principles.md` §4.

**`audit_db` returns an `AuditCounts` TypedDict, and the caller is checked
against it.** `src/main.py` was never exempt, so before #60 it typechecked only
because `audit_db` returned `Any` out of an unchecked module —
`_print_audit_summary` indexes that dict and calls `len()` on one of its values.
A `type: ignore` would still silence mypy, so
`tests/test_audit_counts_shape.py` compares the declared fields against the keys
a real audit returns.

Every run writes **`.coverage-summary.md`**, and it is **committed**: overall line and
branch tables, a per-file breakdown with 🟢/🟡/🔴 badges, and the test counts.
Below them, an **Excluded from measurement** section names every file omitted in
`.coveragerc` with its reason from `EXCLUSION_REASONS` in
`scripts/coverage_summary.py`. The *list* is not duplicated there — the script
reads `.coveragerc`, so the two cannot drift; an omission with no recorded
reason renders as a warning rather than disappearing.

**`--no-cov` runs skip it**, on purpose: otherwise the report is rewritten from
the previous run's stale `coverage.xml`. It is tracked so the per-file numbers
move in a PR diff, so a commit touching tests usually carries a one-line churn
in it. Regenerate it with `python -m pytest` and include it.

**`timeout = 60`, `timeout_method = thread` is a gate, not a nicety.** Both
producer/consumer scans shut their workers down with one sentinel per worker,
and getting that wrong *hangs* rather than raises — #43 was exactly that, and
`scan-dir-report` never returned at all until it was found. pytest-timeout kills
the process and prints every thread's stack, naming the consumers blocked in
`queue.get()`.

Do not swap it for `faulthandler_timeout` (stops nothing, the test passes) or a
daemon-thread fixture (the run wedges at exit). Both were measured: repo-root
`docs/Development-Principles.md` §3a.

Note the summary reports lines and branches **separately**, while pytest prints
one combined figure — `--cov-fail-under` compares against the combined one, so
the numbers differ without disagreeing.

Fixtures live in `test_data/`. `data/` and `duplicate_data/` are a
**byte-identical pair, file for file** — that pairing is the duplicate-detection
fixture, and a file present in one but not the other breaks tests with a
`FileNotFoundError` that names nothing useful. `test_data/bin/generate-files.sh`
regenerates the numbered files.

## Architecture

`src/main.py` is an argparse dispatcher — one `elif` per action — with no logic
beyond argument validation. Below it is a flat module layer, no classes:

- `src/db.py` — the only module that calls `sqlite3.connect`. Owns the schema, every query, and the lock-retry behaviour, all through one gateway: `with_connection(db_path, work, commit=...)`. Also owns `UniquenessUnknown`, raised when a file's uniqueness cannot be determined — never answered as `False`, which is a verdict (#41).
- `src/file_ops.py` — directory walking and the decision of whether a file needs hashing. `process_file` is the core routine. Also `verify_db` and `VerifyTally` (#50): the orchestration lives here because it is a decision about hashing, while its bulk read, `db.iter_recorded_checksums`, lives in `db.py` with every other statement.
- `src/reporting.py` — formats and prints; every query it runs is a `db.py` function (#10). It must not import `sqlite3`, and `tests/test_db_owns_the_connection.py` fails if it does.
- `src/version.py`, `src/build_info.py` — what `--version` prints. `build_info.py` is **data only**, because the build overwrites it; every line of logic and the live-git fallback are in `version.py` (#62).
- `src/regular_files.py` — **the one definition of which files are read** (#74): `walk_regular_files`, `require_regular_file`, `NotARegularFile`, and `SkippedEntries`, the per-kind count. Every walk and every hash goes through it.
- `src/md5sum.py`, `src/utils.py` — `compute_md5` (4 KB chunks), `get_file_mtime_in_ms`,
  and `report_settings`, which prints each setting's name, value and origin before a
  destructive run and refuses a credential-shaped name outright
  (`docs/Development-Principles.md` §2).
- `scripts/render_man.py` — renders `man/filemanager.1` as `man/filemanager.md`,
  invoked by the same `pytest_sessionfinish` hook. Stdlib only, and it **refuses**
  on a macro or escape it does not know rather than dropping it (#54-era rule: a
  file that looks complete and is missing a paragraph is worse than no file).
- `scripts/coverage_summary.py` — renders `coverage.xml` as `.coverage-summary.md`,
  invoked by a `pytest_sessionfinish` hook in `tests/conftest.py`.

### Schema

`initialize_db` runs before every action and owns the schema version (`PRAGMA user_version`, `SCHEMA_VERSION` in `db.py`, #121). Version 1 is:

```sql
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    md5sum TEXT,
    size INTEGER,
    last_modified INTEGER,
    path TEXT UNIQUE,
    last_verified INTEGER  -- trigger last_verified_on_change, index files_last_verified
)
```

plus `scan_state` (#123) and `runs` (#124). **A schema change is a new version**: add `MIGRATIONS[n]`, each step safe to run twice, all in one `BEGIN IMMEDIATE` transaction. A current database is never written; an older one this user cannot write, or a newer one, exits 5 naming each blocking condition. No other code checks whether a table or column exists. **State about a file goes in the file's row** (owner, 2026-12-07); #121 first shipped a `verify_state` table, which version 1 copies and drops. Duplicate reporting is a full table scan and group-by.

If `--db-path` names an existing directory, `file_manager.db` is appended to it.
If `--db-path` is omitted, the database is `./file_manager.db` in the current
directory.

### The skip check

`process_file` (`src/file_ops.py:63`) is what makes rescanning a large tree
cheap: it reads the stored `size` and `last_modified` for the path and returns
without hashing when both match. `last_modified` is
`int(os.path.getmtime(path) * 1000)` — milliseconds as an integer.

**Any change to how mtime is stored or compared invalidates every existing
database and forces a full rehash of every recorded file.** Keep
`get_file_mtime_in_ms`, the inline computation in `process_file` and `hash_file` (`src/md5sum.py`, from the descriptor) in agreement.

### Concurrency and SQLite

Threads are the only concurrency model. `scan_dir` uses a producer thread feeding
a `Queue` consumed by `--threads` workers, terminated by one empty-string
sentinel per worker. That queue, and the one in `scan_dir_report`, is **bounded**
at `SCAN_QUEUE_MAXSIZE` (#67): an 8 MiB budget divided by a measured 122 bytes
per queued path, so 68,759 paths. The producer blocks when the workers fall
behind. Before #67 the walk queued the whole tree on a baseline scan (~0.63 GiB
for 5.58M files). The sentinel puts can block too, and still complete, because
the workers keep draining until each has its sentinel -- tested with more
workers than slots in `tests/test_scan_queue_bound.py`. `audit_db` and
`scan_and_report_unique_files` use `ThreadPoolExecutor` directly.

**`verify_db` reads a page at a time and bounds its pool** (#68).
`iter_recorded_checksums` reads `VERIFY_PAGE_SIZE` (10,000) rows per query, keyset on
`path`, each page one `with_connection` call, so no connection is open while a row is
handled. NULL-path rows are read first in a query of their own, because paging by path
cannot reach them. The pool holds at most `VERIFY_IN_FLIGHT_PER_WORKER` (4) files per
worker. Before #68 the rows were one list and every row had a future before the first
was collected: under `tracemalloc`, about 2,000 bytes per row, so the ticket's 253
bytes per row counted the list and not the futures. Peak is now about 4 MiB at 20,000,
60,000 and 200,000 rows. `tests/test_verify_db_memory.py`; its pool and peak tests
both fail against the old code.

No connection is shared between threads, and none is reused: `with_connection`
opens one, runs the callable it was given, and closes. It retries up to
`MAX_RETRIES = 10` times at `RETRY_DELAY = 0.1`s, catching **only**
`OperationalError` containing "database is locked" and re-raising everything
else, so a malformed statement fails on the first attempt rather than a second
later. Reads get the same retry as writes as of #10 — before that they had
none, and a report run during a scan raised instead of waiting.

`audit_db` sets `PRAGMA journal_mode=WAL`; nothing else does, so a database that
has never been audited is still in rollback-journal mode.

## Behaviours that will surprise you

Every entry here is a trap someone already fell into. Do not trim this section.
Entries change only when the behaviour does — four went on 2026-09-04 with
#1, #2, #4 and #5, and the `--min-duplicates` and `remove_record` entries were
rewritten the same day when #6 and #7 landed.

- **Only regular files are read or recorded, and a symlink is never followed** (#74). Every walk goes through `walk_regular_files`, which uses `lstat` and counts everything else by kind, including a symlink to a directory that `os.walk` would otherwise drop without a word. `scan` prints `skipped N not regular file(s), not read: ...` as a second summary line; a skip **does not** change the exit status, but a non-regular path named on the command line is a failure (exit 3). Three layers, each with a test that fails without it: the walk, a check at the top of `process_file` (before the skip check, or an old symlink row matching its stored (size, mtime) would report `skipped`), and `compute_md5`, which checks up front, opens with `O_NOFOLLOW | O_NONBLOCK`, and re-checks the descriptor with `fstat` — so a path replaced by a FIFO after the check cannot block the `open()`. Before this, a copied `/dev/random` in a backed-up postfix chroot kept a worker reading for 36 hours.
- **`audit-db` removes rows that are not regular files, and an `lstat` error is a failure, not a deletion** (#74). Such rows (`not regular` in the summary) were left by versions that followed symlinks. The audit used `os.path.exists`, which returns False for *any* error — so a row under a directory the auditor could not search was removed as deleted. Now only `FileNotFoundError`/`NotADirectoryError` count as missing; anything else is counted as failed, the row is kept, and the audit exits 3. `verify-db` never writes, so it reports such a row as unreadable and names `audit-db`.
- **`--use-gui` no longer exists, and passing it is a hard failure.** The GUI left this project in #51, so `report-duplicates --use-gui` is an argparse rejection — exit code 2, no report produced. Any wrapper, cron entry or shell history carrying the flag stops working rather than quietly ignoring it, which is the intended direction: a scan that silently dropped the flag would look like it had run normally. The replacement is a separate application (#53).
- **`--min-duplicates` counts copies, and its default is 2.** `find_duplicates_with_min_count` compares with `>=`, so 2 means "a file and at least one other like it". Until #6 the comparison was `>` with a default of 1: the same output, reached by an argument that meant one less than it said, so `--min-duplicates 3` returned groups of four.
- **Record removal is two functions in `db.py`, named apart.** `remove_record_by_path` takes one exact path; `remove_records_by_regex` takes a pattern matched against the whole path. Until #7 both were called `remove_record`, in different modules, with opposite behaviour. `tests/test_removal_function_names.py` fails if any module under `src/` reintroduces the bare name.
- **`scan-unique-files` writes into the directory it scans.** It appends a `.processed_files.txt` resume log at the root of the target directory and reads it back on the next run. Delete it to force a full recheck. Because the log lands *inside* the scanned tree, the next `os.walk` finds it and checks it like any other file — so a second run over an unchanged tree reports exactly one file: the log.
- **`is_file_unique` raises rather than answering when it cannot tell.** `UniquenessUnknown` — not `False`, which is a verdict meaning *not unique*, and not a falsy sentinel any caller would reproduce the bug with (#41). `scan-unique-files` logs such files as `unreadable` in the resume log, leaves them out of both lists, warns how many, and **re-checks them next run**: a verdict is final, "could not check" is not.
- **`compare-directories` ignores the database.** It hashes both trees in full, in-process, and compares with an O(n·m) `md5 not in dict.values()` scan.
- **`audit-db` keeps rows whose *directory* is also missing.** A deleted file leaves its parent directory behind; an unmounted volume does not. Rows in the second case are reported as `SUSPECT` and **not** removed, so a failed mount no longer empties a subtree (#2). The cost is that a directory you genuinely deleted also survives — `--prune-missing-dirs` removes those deliberately, and `--dry-run` shows either case first.
- **`remove-record` is literal by default.** `--regex` opts into pattern matching, and the pattern must match the **whole** path (`re.fullmatch`). Deleting a subtree is therefore explicit: `'/a/b/.*'`. Before #1 the argument was always a prefix-anchored regex, so a literal `/a/b` also deleted `/a/bc`.
- **An invalid invocation exits non-zero.** 1 for a missing or invalid argument, 2 for an argparse rejection, 0 for `help` (#23). Scripts under `set -e` therefore stop, which they did not before.
- **`verify-db` is the only action that can detect corruption, and it never writes the baseline.** `scan` and `audit-db` both compare `(size, mtime)` and skip hashing when they match, so they skip exactly the files whose contents were in question — bit rot, a bad sector and a failing cable all rewrite bytes without touching either (#50). `verify-db` rehashes unconditionally and compares against the **stored** `md5sum`. It never writes `files`, deliberately: a verify that repaired the baseline on a mismatch would destroy the only evidence *and* pass on its second run. Its one write is the column `last_verified` (#121): the time of a match, -1 for a failed read (NULL means not yet verified), batched, guarded by `md5sum IS ?`. A schema trigger sets it NULL when any writer changes `md5sum`, `size`, `last_modified` or `path`; `store_file_info` cannot, because the column does not exist until the first verify. Three outcomes, never two — match, mismatch, could-not-read — and an unreadable file is **not** a pass. `tests/test_verify_db.py` also records that `scan` and `audit-db` still miss corruption in place, because that is the action's whole reason for existing.
- **The database's directory is checked before anything opens it, never created, and a problem exits 5** (#69). `_database_directory_problem` in `src/main.py` runs after the header and before `initialize_db`, with four messages: does not exist, not a directory, not writable, and cannot check (an unsearchable ancestor, which `os.path.isdir` would have called missing). Writability is checked **only when the database file does not exist yet**, so a report off an existing database in a read-only directory still runs. 5 is not 1: the argument was well formed. Before #69 the run died in sqlite3 with a traceback and exited 1 by accident, as Python's status for an uncaught exception. `tests/test_database_directory.py`; with the check disabled, 8 of its 11 tests fail, and the 3 that pass assert the healthy cases.
- **A file name that is not valid UTF-8 cannot stop a run, and the scan lists it to be renamed** (#82). Python decodes such a name with `surrogateescape` (0x82 becomes U+DC82), and a UTF-8 locale writes stdout in strict mode, so before #82 one such path in the scan summary raised `UnicodeEncodeError` after a three-day `/data` scan and the run exited 1, not 3. Two layers: `main()` sets stdout to `errors='backslashreplace'` before anything prints, and the header and the three summaries print such paths with `utils.display_path`, a bash `$'...'` string with the exact bytes (`shell_quoted`). The scan summary puts these names in their own untruncated block, with a directory listed once and its file count (`name_to_rename`). The other failures follow as `other failures (N):`. Such a file is still counted as failed, because sqlite3 cannot bind it (#83, open). **The subprocess tests set `LC_ALL=C.UTF-8`**: in the C locale Python uses `surrogateescape` on stdout and the old code passed. `tests/test_non_utf8_names.py`. Without the stdout setting the report test fails, and without `display_path` 7 tests fail.
- **`report-duplicates` prints a bash script, and the whole of stdout is that script** (#89). Line 1 is `#!/bin/bash`, line 2 `export LC_ALL=C`, and the run header, `# Found N duplicates` and a database-directory error are `#` comments, so `> remove.sh` gives a file bash runs. The keep rule is `src/removal.py`, `choose_keep`, a pure function (#87, #88). A preamble function `unchanged` tests every file for regular, not a symlink, recorded size, and recorded mtime within 1 ms (float vs `stat` truncation): a kept file that fails skips its group (#90), a copy that fails is kept (#100), a gone copy is passed over. The script exits 3 if it skipped anything, and its stdout holds only `rm -v`'s `removed` lines. `tests/test_removal_script.py` runs the script with bash on real files; each guard was removed and seen to fail.
- **With a `P` filter rule, a group with no protected file removes nothing** (#108). Rules are rsync syntax (`src/filter_rules.py`), but the first rule in order wins, not the shallowest directory: `R /b/Disc2/` before `P VIDEO_RM/` wins for a file in `/b/Disc2/VIDEO_RM/`. Without a `P` rule, `-` rules only leave groups and #87 keeps. `--keep-path-prefix` with a rule exits 1. The header counts each rule over every recorded file, a second pass over the database. `tests/test_filter_rules.py`; each guard was removed and seen to fail.
- **`audit-db --removed-log` decodes bash quoting, not `'<path>'`** (#91). `rm -v` writes `"it's"`, `'nl'$'\n''x'` and, under the script's `LC_ALL=C`, `$'\303\251'` for non-ASCII; `src/removed_log.py` decodes all of them to the exact bytes (`shlex` cannot read `$'...'`). It walks nothing else. An unparsed line, a file still present, or an `lstat` error is a failure (exit 3) and the row stays; a path with no row is `not recorded`, not a failure, so a log can be given twice. `--exclude-prefix` and `--prune-missing-dirs` with it exit 1. `tests/test_removed_log.py` holds the measured lines.
- **The size and mtime stored with a checksum come from the descriptor that was hashed** (#97). `hash_file` `fstat`s before and after the read; a change raises `FileChangedWhileHashed` (an OSError: scan failure, exit 3) and nothing is stored. Older bundles read them by path after the hash; `scripts/find_damaged_rows.py` finds the rows they damaged.
- **Six actions require `--min-size`, with no default, and every other action refuses it** (#104, #105, #106): `scan`, `check-file`, `scan-dir-report`, `report-duplicates`, `scan-unique-files`, `compare-directories`. Every empty file has one MD5, so without a floor the removal script deleted every empty file but one. `size_condition` in `db.py` is the one SQL filter; 0 adds no condition. `scan` deletes the row of a file below the floor. `audit-db` rehashes a changed file with no floor, and the next scan removes it. **Put options before the action:** under `/usr/bin/python3` (3.12, the bundle) `scan --min-size 0 /tree` exits 2, because argparse fills the optional `path` before the option. 3.14 accepts it, so a source-checkout test passes. `tests/test_min_size.py`; each guard was removed and seen to fail.
- **`verify-db` reads oldest work first, and `--max-runtime` or SIGTERM/SIGINT stops it with exit 6** (#122). Order (`db.iter_verify_order`): -1 by row id, NULL by row id, then the oldest match by (`last_verified`, id), all through the index `files_last_verified`; a row matched at or after the run's start is left out, so a run reads it once; the start is after every stored time (`latest_match`), or a run in the same ms skips rows. Tests must not assume path order: the scan's workers insert in no fixed order. On a stop the queued futures are **cancelled** (a cancelled one is not unreadable) and the running ones finish. `stop_on_signals` restores the old handlers after the first signal. 4 > 3 > 6. `tests/test_verify_budget.py`.
- **`scan --max-runtime` resumes the walk where it stopped** (#123). The walk is sorted (files, then subdirectories, by name; `regular_files.walk_key`). Workers **take a path and check the stop under one lock** (`take_lock`), so what was read is a gap-free run from the start; `tally.last_taken` is the checkpoint, kept in `scan_state` per exact path list. A complete pass deletes it. A resumed walk prunes directories wholly before the checkpoint. 3 > 6. `tests/test_scan_budget.py`.
- **Every `scan` and `verify-db` run is a row of `runs`, written at start and end** (#124); a row with no end did not finish, and an exception records `error`. `report-verify-status` reads only the database. Checkpoint and run paths are stored as `os.fsencode` bytes (`db._fs`): sqlite3 cannot bind a name that is not UTF-8, and a stop must not crash on one. `tests/test_run_records.py`.
- **A mismatch exits 4, which is deliberately not 3.** 3 means part of the answer is unknown; 4 means the answer is known and bad, and an operator does something different about each. A mismatch outranks an unreadable file when both happen in one run.
- **A walk that stops early is a failure, and the workers still exit** (#75). Both producers (`scan_dir`, `scan_dir_report`) put their sentinels in `finally` — before this, an exception in the walk left every worker waiting in `get()` and the scan never returned. The `finally` alone would have hidden the gap, so the stopped walk is also recorded: `scan` lists the directory as `walk stopped early: <reason>` and exits 3; `scan_dir_report` returns False and `main` exits 3. The traceback is logged. `tests/test_producer_failure.py`; each half was removed and seen to fail — the hang through pytest-timeout.
- **An incomplete scan exits 3, and the counts are on stdout.** `scan` and `audit-db` print `scan complete: N hashed, N skipped unchanged, N failed` followed by each failed path, and return **3** if anything failed (#57). 3 is deliberately not 1 or 2: those mean nothing was recorded, while 3 means part of the tree was recorded and part was not. Before this, an unreadable file produced one ERROR line among the per-file log lines and **exit 0**, so a partial index was indistinguishable from a complete one — and it cannot be detected afterwards, because the database looks the same whether a file was absent or unreadable. A path on the command line that is neither a file nor a directory counts as a failure for the same reason. The summary goes to **stdout** while all logging goes to stderr, so it survives the `2>/dev/null` a scheduled scan uses.
- **Every action prints a header on stdout before it does anything** (#54 requirement 10): the start time *with its zone*, the version, the action, the paths, the database and the thread count. stdout rather than the logging stream, because a scheduled scan runs with `2>/dev/null`. `help` and `--version` do **not** print it -- they are questions about the tool rather than runs of it, and `scripts/build-pyz.sh` verifies the artifact by grepping `--version` output, which a header would sit in front of. This replaced a `logging.info` line that carried four of the same fields on stderr, with no version and no zone. `TIME_FORMAT` in `src/version.py` is the one definition of the format and the build stamper imports it.
- **No module under `src/` may import inside a function** (#54 requirement 7), and `tests/test_imports_at_startup.py` fails on one. The zip importer reopens the archive **by its path** on every resolution, so an import executed mid-run reads whichever `.pyz` is at that path then -- and an unattended scan runs 20+ hours, long enough for the file to be replaced under it. Two report arms did this lazily until #54.
- **`--version` is embedded at build time, and a dirty tree refuses to build.** The archive has no git repository at run time, so `scripts/stamp_build_info.py` writes `src/build_info.py` into the copy `build-pyz.sh` archives (#62). The **committed** copy holds `None` for every field, and that `None` is how `--version` knows it is not a bundle: a source checkout says `not a build -- source checkout` and reads git live. A question git cannot answer prints `CANNOT DETERMINE`, never `clean`. Two consequences that will catch you out: **`scripts/build-pyz.sh` refuses to run while anything under `FileManager/` is uncommitted** — `FM_ALLOW_DIRTY=1` overrides and the artifact then reports `dirty at build time` permanently — and `tests/test_build_pyz.py` therefore sets that variable in its `built` fixture, because a developer's tree is normally dirty and the module asserts on the archive, not on the checkout. The refusal itself is tested against throwaway repositories in `tests/test_stamp_build_info.py`, so opting out of it in one place does not leave it untested. **When a consumer needs a clean build and the tree cannot be committed yet, build from a detached worktree rather than reaching for `FM_ALLOW_DIRTY`** — `git worktree add --detach <tmp> <commit>` is clean by construction, and the `.python-version` it lacks can be copied in (it is gitignored, so it does not dirty the worktree). `FM_ALLOW_DIRTY` marks that artifact for the rest of its life, and an index built by a bundle that names no commit cannot be traced to code afterwards (#54, 2026-11-17). Measured the same day: a dirty build and a clean build of the same commit differed in `src/build_info.py` and nothing else, so the flag is about provenance, not about different code.
- **Every git call scrubs `GIT_*` out of the environment, and that is load-bearing** (#71). `GIT_DIR` and `GIT_INDEX_FILE` outrank `-C <root>`, so a command that inherits them answers about a *different* repository while looking as though it worked. git exports both into every hook it runs, which is how an inherited value reaches code that never asked for one: the pre-commit hook runs this suite, so `tests/test_stamp_build_info.py`'s throwaway repositories were addressed through this repository's index — nine tests failed at fixture setup with `error: invalid object ... Error building trees`, and every local commit touching FileManager code was refused. PR #63 was merged on GitHub, so no local hook had ever run those tests. **`src.version.git_env()` is the one definition**; `scripts/stamp_build_info.py` imports it exactly as it imports `TIME_FORMAT`, and the test helpers in `tests/test_stamp_build_info.py` and `tests/test_build_pyz.py` use it too. The stamper is the case that reaches past the tests: a build driven from a hook would read another repository's HEAD and tree state and stamp them into the archive as facts about `root`, which is the confidently-wrong `--version` the dirty-tree refusal exists to prevent, arrived at by another route. Three tests fail if the scrubbing goes away, and each was run against a disabled `git_env()` to prove it fires.
- **`man/filemanager.md` is generated, and editing it fails the suite.** `man/filemanager.1` is the manual; the markdown beside it is rendered from the troff by `scripts/render_man.py`, which `tests/conftest.py` runs after **every** test session — including `--no-cov` ones, because unlike the coverage summary its only input is the troff file, so it can never be rebuilt from stale data. `tests/test_man_page.py` compares the committed markdown against a fresh render byte for byte, so a hand-edit or a commit of the troff alone goes red. Two consequences: the gate fires **once** and the hook then fixes the file, so a stale commit is refused and the second attempt succeeds; and the markdown is **not** the place to fix a typo. One test there reads the section headings straight out of the troff rather than through the renderer — with the renderer blinded to `.SS` and the markdown regenerated, the byte comparison passes and only that test fails (§3a).
- **Help is intercepted before argparse, on purpose.** `-h`, `--help`, `-?` and the positional `help` all print `usage()` and exit 0 (#58). The flags are matched against `sys.argv` rather than registered with the parser, because the help text is `usage()` — which documents the actions, options, exit codes and examples that argparse's generated help does not — and because `action` is a required positional, so `--help` alone would otherwise fail the missing-argument check first. All four exited 0 only as of #58: `add_help=False` had removed the flags from the parser, and the `except SystemExit` around `parse_args` returned 2 for every exit code including 0. Both had to change together. The `exc.code` fix stands on its own; `--version` ended up **not** using it (#62) — it is matched against `sys.argv` in the same place and for the same reasons as the help flags, rather than registered as argparse's `action='version'`, because two mechanisms answering two conventional flags in two places is one more thing to keep true.

## Logging output

Logging goes to stderr at INFO. The scan path also writes a bare `.` to stdout
per skipped file, so redirecting stdout from a large rescan produces a long line
of dots mixed with any report output.

## Shell wrappers

`fm-scan-Video.sh`, `fm-scan-unique.sh` and `fm-audit-db-Video.sh` run **this**
checkout. They resolve their own location from `BASH_SOURCE` and share
`fm-common.sh`, which is sourced and therefore carries neither a shebang nor the
executable bit.

The interpreter comes from `.python-version` via `pyenv exec`, deliberately —
a shell that inherited `VIRTUAL_ENV` from another project silently beats the
pyenv shim, so a bare `python` can be a different interpreter from the one
`pyenv version` reports.

Overrides, all environment variables: `FM_DB` (default `/home/public/Video.db`),
`FM_THREADS` (8). `FM_VIDEO_DIRS` has **no default**: the real list goes in the
gitignored `fm-local.sh`, sourced by `fm-common.sh`, because this repo is public.
Each run prints the resolved settings before doing anything.

**`fm-audit-db-Video.sh` defaults to `--dry-run`** and needs `--commit` to
remove rows.

`tests/test_script_conventions.py` pins #9: no wrapper may hard-code an
absolute `cd` or activate a `.venv` (they once ran an older copy, so fixes never
reached the scheduled scans), and shebang must match the executable bit.

`cmpdirs.sh` is gitignored — its paths are machine-specific.

## Backlog

**Tickets, PRs and commits are public.** Never write a real path or name from a scanned tree, a host
or user name, or a private project name; use placeholders (`/<mount-point>/<dir>`). The API cannot
delete edit history.

All known work is filed on the board — filter `component:file-manager`:
https://github.com/users/JeffreyPeacock/projects/14

Do not keep a parallel list here. The board carries Status, Priority and Area;
a list in this file only goes stale. `/priority-review` renders it as a
priority-ordered table in `FileManager/docs/ticket-priority-review.md` when you
want it at a glance.

Closed work is in the board's Completed column, and its reasoning is in
`docs/Architecture+Design.md`. Two standing points: `scan` and `audit-db` cannot
detect corruption, by design (the `(size, mtime)` skip), so use `verify-db`,
scoped with `--prefix`. #54 requirement 6 (dropping the `sys.path.append` in
`main.py`) was **rejected by the owner**: it stays.
