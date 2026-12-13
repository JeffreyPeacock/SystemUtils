# FILEMANAGER(1)

> **Generated file — do not edit.** Rendered from
> [`man/filemanager.1`](filemanager.1) by `scripts/render_man.py`.
> Edit the troff source and regenerate; `tests/test_man_page.py`
> fails while this file disagrees with it.

*FileManager Manual · SystemUtils · 2026-11-19*

## NAME

filemanager - index files by MD5 checksum and report duplicates across filesystems

## SYNOPSIS

```
filemanager [--version] [--help]
filemanager action [path] [--db-path path] [--threads n] [--min-size bytes]
    [--prefix prefix] [--exclude-prefix list] [--min-duplicates n]
    [--keep-path-prefix list] [--filter rule] [--exclude pattern] [--include
    pattern] [--filter-from file] [--max-runtime duration] [--depth n] [--runs n]
    [--removed-log file] [--dirA path] [--dirB path] [--regex] [--dry-run]
    [--prune-missing-dirs] [--from prefix] [--to prefix] [--apply]
    [--cross-mounts]
```

## DESCRIPTION

**filemanager** walks one or more directory trees, computes an MD5 checksum for every
regular file it finds, and records (*md5sum*, *size*, *last_modified*, *path*) in a
SQLite database. The database is then queried to find files whose contents are
identical, including across separate filesystems and mount points, which is what
duplicate finders scoped to a single tree cannot do.

Its output is a list of files a human may then delete. A wrong answer therefore has
consequences past this process, and the program is built around that: a question it
cannot answer is reported as unanswered rather than guessed, and an action that
completed only partly says so in its exit status.

**Only regular files are read or recorded, and a symlink is never followed.** Every
other entry — a symlink, whatever it points at; a character or block device; a FIFO; a
socket — is skipped without being opened, logged as `NOT REGULAR (kind), skipped: path`,
and counted by kind for the run's summary. A skip is not a failure, because nothing that
belongs in the index was missed. A copy of */dev/random* never reaches end of file and a
FIFO blocks the **open**(2) until a writer appears, so reading either one made a scan
never finish. A root backup made with `rsync -a` recreates both, so any backup volume
can hold them (#74).

### The skip check

Rescanning a large tree is cheap because **scan** and **audit-db** read the stored
*size* and *last_modified* for each path and return without hashing when both still
match. *last_modified* is stored as integer milliseconds, `int(os.path.getmtime(path) *
1000)`.

The consequence matters when choosing an action: **the skip check is blind to any change
that does not alter size or mtime.** Bit rot, a bad sector, a failing cable and a
silently truncated copy all rewrite bytes without touching either, so those are exactly
the files **scan** skips. **verify-db**, and only **verify-db**, rehashes
unconditionally.

### Invocation

There are two supported forms, and they differ in which interpreter runs.

- **From a checkout**

  `python src/main.py` run from the *FileManager* directory. **src/main.py** prepends
  its parent to *sys.path* and every module imports its siblings as *src.\<module\>*, so
  running it from any other working directory breaks the imports.

- **From the bundle**

  `./FileManager.pyz`, a single-file Python **zipapp** archive built by
  *scripts/build-pyz.sh*. It pins `/usr/bin/python3 -I` in its shebang and depends on
  nothing outside the standard library, which is what makes it safe to run as another
  user.

**Do not run** `sudo python src/main.py`. **sudo**(8) resolves **python** from root's
*PATH*, not from the invoking user's **pyenv**(1) shim, so it silently selects a
different interpreter or none at all. Use the bundle for privileged runs. The name under
which the bundle is installed is the installer's choice; this page calls it
**filemanager**.

## ACTIONS

Exactly one action is required, as the first non-option argument. **scan**,
**check-file**, **scan-dir-report**, **remove-record** and **get-file-info** also
require *path*. The six actions that compare checksums, which are **scan**,
**check-file**, **scan-dir-report**, **report-duplicates**, **scan-unique-files** and
**compare-directories**, also require **--min-size**; see **OPTIONS** below.

- **scan** *path*\[*,path...*\]

  Walk each directory or file in the comma-separated list and record a checksum for
  every regular file, honouring the skip check. All paths share one tally, because the
  caller asked for one scan and so gets one answer about whether it was complete. Prints
  `scan complete: N hashed, N skipped unchanged, N failed` and then every failed path.
  When anything was skipped because it is not a regular file, a second line follows:
  `skipped N not regular file(s), not read: fifo N, symlink N`, with one count per kind.
  **Exits 3 if anything failed;** a skipped entry does not count. A listed path that is
  neither a regular file nor a directory counts as a failure, and a symlink named on the
  command line is not followed.

  A file smaller than **--min-size** is not read and not recorded. If it already has a
  row, the scan deletes that row, because the row keeps a checksum the file no longer
  has. The first scan of a tree with a floor above 0 therefore removes the rows of that
  tree below the floor. With a floor above 0, a line follows the counts: `skipped N
  below min size (M bytes), not read; removed N row(s) below min size`.

  The walk is in a fixed order: in each directory, the files by name, then the
  subdirectories by name. With **--max-runtime**, or on SIGTERM or SIGINT, the scan
  takes no new file, finishes the files it is reading, records where the walk stopped
  and exits 6. The files it read are always a run from the start of the walk, with no
  gap. The next scan of the same comma-separated list continues after the last file it
  read, and does not enter a directory that comes wholly before it. A scan given a
  different list starts at the top. When a scan reaches the end of the last path, the
  next one starts at the top. A file added before the resume point is found by the next
  full pass, and the summary says so. A scan that stops early deletes no row of a file
  it did not reach.

- **check-file** *path*

  Hash one file and print any recorded paths holding the same checksum. Does not record
  anything. Exits 1 if *path* is not a regular file.

- **scan-dir-report** *path*

  Scan one directory and report the duplicates found within it in the same run. **Exits
  3 if the walk of the tree stopped early,** so that part of it was not scanned.

- **report-duplicates**

  Print a bash script that removes the duplicates: for each checksum held by at least
  **--min-duplicates** files, one file to keep and a **/usr/bin/rm -fv** line for each
  other copy. The whole of standard output is the script, so redirect it to a file, read
  the **KEEP** lines, and then run it. The run header and every other line that is not a
  command start with **#**. **--keep-path-prefix** chooses the copy to keep; see
  **Choosing the file to keep** below. Filter rules can protect files and leave files
  out of every group; see **Filter rules** below. With **--prefix**, report duplicates
  only under that prefix — and note that **--min-duplicates** is then not applied,
  because the two are separate queries.

  The database can be older than the disk, so the script tests each file before it
  removes anything. A file passes only if it is still a regular file, not a symbolic
  link, with the size and the modification time the database recorded. The modification
  time can differ by 1 ms, because the scan stores it from a floating-point value and
  **stat** truncates it. If the kept file fails, the script removes nothing in that
  group and writes `SKIPPED: kept file missing or changed: ...` to standard error. If a
  copy fails, the script keeps that copy, writes `SKIPPED: copy changed since the scan:
  ...`, and still removes the other copies of the group. A copy that is already gone is
  passed over without a message, so the same script can run twice.

  A recorded file smaller than **--min-size** is in no group, and a comment line gives
  how many were left out. Every empty file has the same checksum, so with **--min-size
  0** the script removes every empty file but one. **The script exits 3 if it skipped a
  group or a copy.** Its standard output holds only the `removed '...'` lines of **rm
  -v**. The script sets **LC_ALL=C**, so that output has the same form on every machine.

  The script ends with two summaries, as comments. The first counts this script: its
  groups, the files it keeps and removes, and the bytes it frees. The second is the
  output of **report-duplicate-sizes** for the whole database, with no keep rule,
  filter, **--prefix** or **--min-size**, so the two can differ.

- **audit-db**

  Re-verify every recorded path: drop rows for files that no longer exist, rehash those
  whose (*size*, *mtime*) changed. **This action deletes rows; run it with --dry-run
  first.** Rows whose parent directory is also missing are reported as **SUSPECT** and
  **not** removed, because that is what an unmounted volume looks like —
  **--prune-missing-dirs** removes them deliberately. A row whose path is no longer a
  regular file — a symlink recorded by a version before #74, for example — is removed
  too, under the same **--dry-run**, and counted as **not regular**. Only a path that
  does not exist counts as missing. A path that cannot be examined, such as one under a
  directory the auditor cannot search, counts as a failure and its row is kept. Prints
  its settings and their origins before doing anything, then `audit complete: ...`.
  **Exits 3 if anything failed.** This is the only action that sets `PRAGMA
  journal_mode=WAL`, so a database that has never been audited is still in
  rollback-journal mode.

  With **--removed-log**, the audit walks nothing. It reads the output of a removal
  script from **report-duplicates**, one `removed '...'` line of **rm -v** for each file
  removed, and decodes each path from the quoting that **rm** used. For each path that
  is gone, it removes the row. A line that does not parse, a file that still exists, and
  a path that cannot be examined each count as a failure, and the row stays. A path with
  no row is counted as **not recorded**, which is not a failure, so the same log can be
  given twice. **Exits 3 if anything failed.**

- **verify-db**

  Rehash recorded files and compare each against the **stored** checksum, reporting
  every mismatch with both values. **The only action that can detect silent
  corruption,** for the reason given under **The skip check** above. **Never writes a
  recorded checksum, size or time:** a verify that repaired the baseline on a mismatch
  would destroy the only evidence of corruption and would pass on its second run. The
  one thing it writes is the *last_verified* column of each row it read: the time when
  the checksum matched, and -1 for a mismatch or a file it could not read. An empty
  column (NULL) means the row is not yet verified. A **scan** or **audit-db** that
  rewrites a row empties the column, because its new checksum was never verified. A
  database that was never verified has no such column until the first **verify-db**.
  Three outcomes, never two — matched, mismatched, could not read — and an unreadable
  file is **not** a pass. A recorded path that is not a regular file is not opened, and
  is reported as unreadable; **audit-db** removes such rows. Scope a long run with
  **--prefix**; verifying millions of recorded files takes hours.

  The rows are read oldest work first: rows whose last read failed; then rows not yet
  verified, in the order they were recorded; then the oldest matches. A run reads each
  row at most once. So repeated runs with **--max-runtime** cover every row in scope,
  and no state is kept outside the database. When the budget ends, or on SIGTERM or
  SIGINT, the run takes no new file, finishes the files it is reading, records them and
  exits 6. A second signal acts as it did before the run. The summary gives the number
  of rows in scope that have no match recorded since the run started. **Exits 4 on a
  mismatch, 3 on an unreadable file, 6 on a stop,** and 4 wins over 3, which wins over
  6.

- **report-duplicate-sizes**

  Print how many duplicate copies are recorded and the space that removing them would
  reclaim. A group is the set of files that share one checksum, and its copies are every
  file of the group but one. The report prints the number of groups, the number of
  copies, the reclaimable size in bytes and in MiB, GiB or TiB, and how many of the
  copies are empty files. If some copies have no recorded size, a last line says how
  many; their bytes are not in the total. A row with no checksum is in no group. The
  report applies no keep rule, filter or **--min-size**: it is the most that a removal
  script from **report-duplicates** can remove.

- **report-prefix-count** **--prefix** *prefix*

  Print how many recorded paths begin with *prefix*. Requires **--prefix**.

- **report-verify-status**

  How much of the database was verified, and when. For each directory at **--depth**
  (default 1), or for **--prefix** as one group: the rows, the bytes, the rows not yet
  verified, the rows whose last read failed, and the oldest and newest match. A row is
  not yet verified when it was never read, or when it changed after the read. A total
  line follows, and it equals the rows and the bytes of the database in scope. Then each
  list of scan paths, with the time of its last complete walk and, for an unfinished
  walk, where it stopped. Then the last **--runs** (default 10) runs of **scan** and
  **verify-db**. Every run of those two actions is recorded in the database when it
  starts and when it ends: its scope, its budget, how it ended (complete, time budget,
  signal or error), what it read, and where a stopped scan resumes. A run with no end
  did not finish. Reads only the database.

- **report-files-for-prefix** **--prefix** *prefix*

  Print every recorded path beginning with *prefix*. Requires **--prefix**. Accepted by
  the parser but absent from the program's own **help** output; see **BUGS** below.

- **remove-record** *path*

  Remove the record for **exactly** *path*. With **--regex**, *path* is instead a
  regular expression matched against the **whole** recorded path (**re.fullmatch**).
  Removing a subtree is therefore explicit: `'/a/b/.*'`. Prints the number of rows
  removed.

- **move-tree** **--from** *old* **--to** *new* \[**--apply**\]

  Move the recorded paths of a tree: every path that starts with *old*/ starts with
  *new*/ instead. Nothing else in the row changes, so no file's contents are read and
  nothing is rehashed. Use it after a tree moved to another volume with the same subtree
  below it, or after a mount point moved. **Without --apply it only reports.**

  The match is the literal path followed by **/**, so **/a/Video** does not take
  **/a/VideoX**, and **\_** and **%** match only themselves. Both paths must be
  absolute, with no trailing **/**, and neither may be inside the other.

  Each new path is checked with **lstat**: it must be a regular file with the recorded
  size and a modification time within 1 ms of the recorded one. Every problem is listed,
  but the rows move anyway; **audit-db** finds them later. A new path that is already
  recorded stops the move, and nothing moves. All rows move in one transaction.
  **last_verified** is kept, because the contents did not change. The checkpoint of a
  stopped scan and the run records keep their old paths. **Exits 3** if a new path is
  already recorded or a new path did not check out.

- **compare-directories** **--dirA** *a* **--dirB** *b*

  Hash both trees in full, in process, and report the files unique to each. **Ignores
  the database entirely** — it is an O(n×m) comparison of two freshly hashed trees, not
  a query. Requires both **--dirA** and **--dirB**.

- **get-file-info** *path*

  Print the size, stored modification time and checksum the database holds for one path.

- **scan-unique-files** *path*

  Scan a directory and report the files whose checksum appears nowhere else. **Writes
  into the directory it scans:** a *.processed_files.txt* resume log at the root of the
  target tree, read back on the next run. Delete it to force a full recheck. Because the
  log lands inside the scanned tree, the next walk finds and checks it like any other
  file, so a second run over an unchanged tree reports exactly one file: the log. A file
  whose uniqueness could not be determined is logged as **unreadable** rather than
  reported either way, and is **rechecked** on the next run; a verdict is final, "could
  not check" is not.

- **help**

  Print the program's own usage text and exit 0. **-h**, **--help** and **-?** do the
  same. Note that **?** is a shell glob character and needs quoting as `'-?'`.

## OPTIONS

- **--version**

  Print the commit this code was built from, the build time and whether the source tree
  was clean, then exit 0. A bundle reports the values embedded when it was built; a
  source checkout says so and reads **git**(1) live. A question git cannot answer prints
  **CANNOT DETERMINE**, never a placeholder and never **clean**. The clean/dirty check
  is scoped to the *FileManager* directory only, so an edit elsewhere in the repository
  does not make a bundle's source dirty. Takes precedence over every action; **--help**
  in turn takes precedence over **--version**, since a caller asking both questions at
  once is asking how to use the tool.

- **--db-path** *path*

  The database file, or a directory to hold one. If *path* is an existing directory,
  *file_manager.db* is appended to it. **Default:** *./file_manager.db* in the current
  working directory.

- **--threads** *n*

  Width of the hashing pool. **Default: 4**. Threads are the only concurrency model; no
  database connection is ever shared between them.

- **--min-size** *bytes*

  **Required** by the six actions that compare checksums, which are **scan**,
  **check-file**, **scan-dir-report**, **report-duplicates**, **scan-unique-files** and
  **compare-directories**, and refused by every other action. There is no default, so
  each run states its choice. *bytes* is a whole number, 0 or more. A file, or a
  recorded row, smaller than *bytes* is left out of the comparison, and the action
  prints how many it left out. Every empty file has the same MD5, so without a floor
  each of these actions treats every empty file as a copy of every other one. **0**
  leaves nothing out; **1** leaves out empty files. Above 0, a row of unknown size is
  left out as well. **scan** also deletes the row of a file it leaves out.

- **--prefix** *prefix*

  Required by **report-prefix-count** and **report-files-for-prefix**. For **verify-db**
  it scopes the run to recorded paths under *prefix*, which is how a verify is made to
  fit in an available window. For **report-duplicates** it switches the query to prefix
  mode.

- **--exclude-prefix** *list*

  **audit-db** only: comma-separated prefixes whose paths are left untouched by the
  audit.

- **--min-duplicates** *n*

  **report-duplicates** only: report a checksum only when at least *n* files hold it.
  **Default: 2**. **It counts copies, not copies beyond the first** — 2 means a file and
  at least one other like it, so **--min-duplicates 3** returns groups of three.

- **--max-runtime** *duration*

  **scan** and **verify-db** only: a time budget, as hours, minutes and seconds in that
  order, such as **5h**, **90m**, **1h30m** or **45s**. A bare number exits 1, and so
  does the option on any other action.

- **--depth** *n*\
  **--runs** *n*

  **report-verify-status** only: group the rows by their first *n* directories, and list
  the last *n* runs. A value below 1, or either option on another action, exits 1.

- **--removed-log** *file*

  **audit-db** only: read the output of a removal script from *file*, or from standard
  input when *file* is **-**, and remove the rows of the files it removed; see
  **audit-db** above. It cannot be combined with **--exclude-prefix** or
  **--prune-missing-dirs**, which belong to the full audit.

- **--keep-path-prefix** *list*

  **report-duplicates** only: in each group, keep a file under a directory in *list* and
  remove the others. *list* is one directory, or several separated by commas, in
  priority order. Give the option once: a second **--keep-path-prefix** exits 1, and so
  does an empty directory name or one that starts or ends with a space. A directory
  whose name contains a comma cannot be given. The match is on whole path components, so
  **/mnt/a/01** does not match **/mnt/a/010**, and a trailing **/** makes no difference.
  Without it, a warning goes to standard error and into the script, and the default rule
  chooses. A filter rule given with it exits 1; use a **P** rule instead.

- **--filter** *rule*

  **report-duplicates** and **scan**: one filter rule, in the syntax of **rsync**(1): a
  type, one space, and a pattern. The option can be given more than once. See **Filter
  rules** and **Filter rules for scan** below: the two actions read the same rules in
  different ways. An unknown type or an empty pattern exits 1, and so does a filter
  option on any other action.

- **--exclude** *pattern*\
  **--include** *pattern*

  The same as **--filter** with the rule `- pattern` or `+ pattern`.

- **--filter-from** *file*

  Read one rule per line from *file*. A blank line and a line that starts with **#** are
  not rules. The rules keep their place among the other filter options. A file that
  cannot be read exits 1.

- **--dirA** *path*\
  **--dirB** *path*

  The two trees **compare-directories** hashes. Both are required by that action and
  ignored by every other.

- **--regex**

  **remove-record** only: treat *path* as a regular expression matched against the whole
  recorded path. Without it the argument is taken literally. The regex form is opt-in
  because this action's argument looks like a path, and a path silently interpreted as a
  pattern deletes siblings.

- **--dry-run**

  **audit-db** only: report every change the audit would make, and make none of them.

- **--from** *old*, **--to** *new*

  **move-tree** only: the path of the tree as it is recorded, and the path it has now.

- **--apply**

  **move-tree** only: move the rows. Without it, **move-tree** only reports.

- **--cross-mounts**

  **scan**, **scan-dir-report**, **scan-unique-files** and **compare-directories** only:
  enter the mount points below the paths given. See **Mount points** below.

- **--prune-missing-dirs**

  **audit-db** only: also remove rows whose parent directory is gone. Off by default;
  see **audit-db** above for why.

## EXIT STATUS

An invalid invocation exits non-zero, so a caller under `set -e` stops.

- **0**

  The action completed and read everything it was asked to read, or help or
  **--version** was requested.

- **1**

  A required argument was missing or invalid. Nothing was recorded.

- **2**

  The argument parser rejected the command line — an unknown option, or an action
  outside the accepted set. Nothing was recorded.

- **3**

  **scan**, **scan-dir-report**, **audit-db** or **verify-db** completed but could not
  read part of what it was asked to read. That includes a walk that stopped early: the
  files already found are recorded, the rest of the tree is not, and **scan** lists the
  directory as failed with \`**walk stopped early:** *reason*'**(#75).** **Part of the
  tree was recorded or checked and part was not.** The counts and every failed path are
  on standard output.

  3 is deliberately neither 1 nor 2: those mean nothing happened at all, while this
  leaves a partial index behind — and a partial index **cannot be detected afterwards,**
  because the database looks the same whether a file was absent from the tree or merely
  unreadable. **This is the status an unattended run must check.**

  **move-tree** also exits 3: a new path is already recorded, so nothing moved, or a new
  path is missing or is not the recorded file.

- **4**

  **verify-db** found a recorded file whose contents no longer match its stored
  checksum. Not 3: 3 means part of the answer is unknown, 4 means the answer is known
  and bad, and an operator does something different about each. A mismatch outranks an
  unreadable file when both occur in one run.

- **5**

  The environment the run needs is not there: the directory that holds the database does
  not exist, is not a directory, cannot be written when the database file has to be
  created, or cannot be checked at all (#69). Or the database's schema version is newer
  than this build knows, or older and this user cannot write the database to migrate it
  (#121). Or an action that walks a tree cannot read the mount table
  **/proc/self/mountinfo** and **--cross-mounts** was not given (#133). **Nothing was
  read or recorded.** The message names the directory, or each condition that blocks the
  migration. Not 1: the argument was well formed.

- **6**

  **scan** or **verify-db** stopped before it read its whole scope: its
  **--max-runtime** ended, or SIGTERM or SIGINT stopped it. Every file it read is
  recorded, and the next run continues: a verify with the oldest work, a scan after the
  last file it read. Not 0, because a partial run is not a pass, and not 3, because
  every file it took was read. 4 and 3 win over 6.

## OUTPUT

**The split between the two streams is a contract, not a convention.** A scheduled scan
is normally run with `2>/dev/null` to suppress the per-file log, so anything that is the
**result** of the run goes to standard output and survives that redirection.

- **Standard output**

  The run header; the per-action report; the scan, audit and verify summaries with their
  failed and mismatched paths; and, during a scan, a bare **.** per skipped file. Each
  summary is preceded by a blank line, because those dots otherwise leave it at the end
  of a very long one. Failure lists are truncated at 20 entries, with a count of the
  remainder; every one of them is still on its own log line.

- **Standard error**

  All logging, at **INFO**, in the form `%(asctime)s - %(levelname)s - %(message)s`.

**A file name that is not valid UTF-8** cannot be recorded (#83), so **scan** counts the
file as failed and lists the name in its own block, before the other failures:

```
names not valid UTF-8 (2), so 4 file(s) were not recorded; rename these to record them:
  $'/data/dir\x82'  (3 files)
  $'/data/caf\x82.txt'
other failures (1):
  /data/locked: [Errno 13] Permission denied
```

Each name is a bash **$'...'** string that holds the exact bytes, so it can be pasted
into **mv**. When a directory name is the problem, the directory is listed once with the
number of files under it. This block is never truncated: it is the list of names to
rename (#82). The header and the **audit-db** and **verify-db** summaries print such a
path in the same form. Any other output prints it with Python's **\\udc82** escape, and
a name never stops a run.

Every action that runs prints a header first, before it creates or opens anything:

```
FileManager run
started : 2026-11-17 17:53:54 MST
version : 1c720f402037ce3f4f6941b2bb7d893fcf10bb93 (source checkout, clean)
action  : scan
paths   : /data
db      : /var/lib/filemanager/data.db
threads : 2
```

The zone is part of the requirement, not decoration: this output is read out of a log
days later, and a bare clock time gets read against the wrong zone. **help** and
**--version** print no header — they are questions about the tool rather than runs of
it.

**audit-db** and **verify-db** additionally print each setting with its **origin**
before doing any work:

```
verify-db settings:
  db_path = /var/lib/filemanager/data.db  (set)
  threads = 4  (default)
  prefix  = (every recorded path)  (default)
```

`(set)` versus `(default)` is the point. A value that merely looks right is not evidence
that it was set, and **audit-db** deletes rows — the configuration that governed a past
run is not recoverable from its effects. A setting whose name looks like a credential is
refused outright rather than printed, because this output is written to disk.

## FILES

- *./file_manager.db*

  The database, when **--db-path** is not given.

- *\<scanned tree\>*/.processed_files.txt

  **scan-unique-files** resume log, written inside the directory being scanned.

- *dist/FileManager.pyz*

  The bundle, built by *scripts/build-pyz.sh*.

**Two notes on the database file.** Its parent directory is **not** created for you,
because where the index lives is an operational decision. Name a directory that does not
exist and the run prints its header, then one line naming the directory, and exits 5. A
directory that cannot be written is refused only when the database file does not exist
yet, so the report actions still read an existing database from a read-only directory.
And every action except **help** and **--version** opens and initialises the database
before dispatching, so even **compare-directories**, which never queries it, creates an
empty one as a side effect.

## ENVIRONMENT

**The program itself reads no environment variables.** The following are read by the
tooling around it and are listed because they are easily mistaken for program options.

- **FM_ALLOW_DIRTY**

  Read by *scripts/build-pyz.sh*. The build refuses to run while anything under
  *FileManager/* is uncommitted, because the artifact would then be unidentifiable.
  Setting it to exactly **1** builds anyway, and the artifact reports **dirty at build
  time** permanently.

- **FM_DB**, **FM_THREADS**, **FM_VIDEO_DIRS**

  Read by the *fm-\*.sh* wrapper scripts to override the database, the thread count and
  the scanned directories. **FM_VIDEO_DIRS** has no default, and **fm-scan-Video.sh**
  exits 1 without it. Set it in the environment, or in the file *fm-local.sh* beside the
  wrappers, which is not committed.

- **VIRTUAL_ENV**

  Not read deliberately, but worth knowing about: a shell that inherited it from another
  project silently beats the **pyenv**(1) shim, so a bare **python** can be a different
  interpreter from the one `pyenv version` reports. The wrappers use `pyenv exec` for
  exactly this reason.

## EXAMPLES

Index two trees with eight threads, keeping the database off both of them:

```
filemanager --threads 8 --db-path /var/lib/filemanager/data.db \
    scan /data,/mnt/backup
```

Run the same scan from **cron**(8), checking the status that matters:

```
filemanager --threads 8 --db-path /var/lib/filemanager/data.db \
    scan /data 2>/dev/null
case $? in
    0) ;;                                  # complete
    3) echo "PARTIAL INDEX - see the failed paths above" >&2 ;;
    *) echo "scan did not run" >&2 ;;
esac
```

Report what the audit would delete, before letting it delete anything:

```
filemanager --db-path /var/lib/filemanager/data.db audit-db --dry-run
filemanager --db-path /var/lib/filemanager/data.db audit-db \
    --exclude-prefix /mnt/offline,/mnt/other
```

Read the stored checksums back for one volume, which is the only way to find corruption
that has already happened:

```
filemanager --threads 8 --db-path /var/lib/filemanager/data.db \
    verify-db --prefix /mnt/backup
```

Write a script that keeps the copy under the organized tree and removes the others, read
it, run it, and remove the rows of the files it removed:

```
filemanager --db-path /var/lib/filemanager/data.db report-duplicates \
    --keep-path-prefix /mnt/vol1/Video/Library > remove.sh
less remove.sh
bash remove.sh > removed.log
filemanager --db-path /var/lib/filemanager/data.db audit-db \
    --removed-log removed.log
```

Report only groups of three or more identical files, then remove a subtree's records:

```
filemanager --db-path /var/lib/filemanager/data.db \
    report-duplicates --min-duplicates 3
filemanager --db-path /var/lib/filemanager/data.db \
    remove-record '/mnt/retired/.*' --regex
```

Ask an installed bundle which commit it is:

```
filemanager --version
FileManager
commit : 1c720f402037ce3f4f6941b2bb7d893fcf10bb93
built  : 2026-11-17 13:50:31 MST
tree   : clean
source : zipapp bundle
```

## DATABASE

Every run that reaches an action creates the table *files*:

```
CREATE TABLE IF NOT EXISTS files (
    id            INTEGER PRIMARY KEY,
    md5sum        TEXT,
    size          INTEGER,
    last_modified INTEGER,
    path          TEXT UNIQUE
)
```

The table also has the column *last_verified INTEGER* (see **verify-db**), with an index
on it and a trigger that empties it when a row's checksum, size, time or path changes.
The table *scan_state* records a stopped walk, and the table *runs* records each run of
**scan** and **verify-db**. Duplicate reporting uses no index, so it is a full table
scan and group-by.

**The schema has a version** (SQLite's user_version), and every run checks it before the
action starts. A new database is created at the current version. A database at the
current version is not written, so a report runs on a database that its user cannot
write. An older database is migrated in one transaction, and the run prints a line
before and after the migration. A failed migration changes nothing. The run exits 5 and
names the reason when the database is newer than this build knows, or when it is older
and this user cannot write the database or create files in its directory, or its file
system is read-only. Run any action once as a user who can write it, for example root.

**Any change to how last_modified is stored or compared invalidates every** **existing
database** and forces a full rehash of every recorded file, because the skip check
compares the stored value directly.

Connections are never shared or reused: one is opened per unit of work, used, and
closed. A locked database is retried up to 10 times at 0.1s intervals, catching **only**
an **OperationalError** containing "database is locked" and re-raising anything else, so
a malformed statement fails immediately rather than a second later.

## NOTES

### Choosing the file to keep

The paths of a group are sorted by path, in byte order, so the same database gives the
same script on every run.

Without **--keep-path-prefix**, the script keeps the first path. But if the first path
has a copy name, *stem* (*N*).*suffix* or *stem*(*N*).*suffix*, and the group holds a
file named *stem*.*suffix* in any directory, the script keeps that file. *N* is one or
more digits, the suffix can be empty, and the match is case-sensitive.

With **--keep-path-prefix**, the script keeps a file under the prefix. If two or more
are under it, the rule above chooses one of them, and the others are removed with the
rest of the group. If none is under it, the rule above applies to the whole group.

With a list of prefixes, the first prefix in the list that holds a file of the group
decides, and the later prefixes are not used for that group. For example,
**--keep-path-prefix /mnt/organized,/mnt/backup** keeps the copy under
**/mnt/organized** when there is one, and otherwise a copy under **/mnt/backup**.

### Filter rules

A rule is a type, one space, and a pattern. The rules are tested in the order given, and
the first rule that matches a file, or a directory above the file, decides:

- **-** *pattern*

  The file is in no group. It is never removed, and it does not count as a copy.

- **+** *pattern*

  The file is treated normally.

- **P** *pattern*

  The file is protected: it is never removed, and it is a kept copy.

- **R** *pattern*

  The file can be removed.

A file that no rule matches is treated normally. Unlike **rsync**(1), the order of the
rules decides, not the depth of the directory, so a rule on a directory wins over a
later rule on a directory below it.

If any rule is a **P** rule, each group keeps every protected file and removes the other
files. A group with no protected file removes nothing, and so does a group in which
every file is protected. If no rule is a **P** rule, the default rule above chooses the
file to keep. If one protected file fails the test before removal, nothing in its group
is removed.

Patterns are matched against the recorded path, with the rules of **rsync**(1): **\***
and **?** match inside one name, **\*\*** matches across **/**, and **\[...\]** is a
character class. A leading **/** anchors the pattern at the root of the file system. Any
other pattern matches the end of the path, at a name boundary, so a pattern with no
**/** matches one name at any depth. A trailing **/** matches a directory only, so
**VIDEO_TS/** does not match **VIDEO_TS2**. Matching is case-sensitive.

The script header lists each rule with the number of recorded files it decides, so a
rule with a typing error shows 0. It also gives the number of groups that had no
protected copy and the number in which every file was protected.

For example, this rules file keeps the disc folder **/mnt/a/Video/Disc** complete,
removes each file of a second copy that has a protected copy, and protects every DVD and
Blu-ray folder, whose **.IFO** and **.BUP** files are identical by design:

```
P /mnt/a/Video/Disc/
R /mnt/b/Video/REVIEW/Disc2/
P VIDEO_TS/
P VIDEO_RM/
P BDMV/
```

### Filter rules for scan

**scan** takes only **-** and **+** rules, because it removes no file. A **P** or **R**
rule exits 1 before the run header. The patterns are the patterns above, but **scan**
tests them as **rsync**(1) does during its walk, not in the way of **Filter rules**
above:

When the walk reaches a directory, the directory is tested on its own path. If the first
rule that matches it is a **-** rule, the walk does not enter it.

A file is tested on its own path. If the first rule that matches it is a **-** rule, it
is not read and not recorded. A rule that matches a directory does not decide the files
below it.

A **+** rule cannot bring back a file in a directory that the walk does not enter: **+
keep.txt** after **- cache/** does not record **cache/keep.txt**.

The path given on the command line is not tested, and a file named on the command line
is read.

So **+ \*/** lets the walk enter every directory without keeping the files in it. With
these rules, a scan of **/home** records only the two settings files of the application
and leaves out every other file under **/home/user/.app**:

```
+ /home/user/.app/profiles.ini
+ /home/user/.app/*/prefs.js
+ */
- /home/user/.app/**
```

For **report-duplicates**, **+ \*/** matches every directory above every file and so
decides every file.

The run header lists each rule in order. The summary gives the number of excluded files
and directories. **scan** does not delete the rows already recorded under an excluded
path. It gives their number. **audit-db** does not remove them either, because the files
still exist. **remove-record --regex** removes them on purpose. An exclusion does not
change the exit status.

### Choosing between scan and verify-db

They answer different questions and neither substitutes for the other. **scan** answers
"is the index current?" cheaply, by trusting (*size*, *mtime*). **verify-db** answers
"is what the index says still true?" expensively, by rehashing.

Whether that second question needs asking depends on the filesystem. On one with data
checksums — **btrfs**(5), ZFS — the kernel already detects corruption per block, and
**btrfs-scrub**(8) is the cheaper tool for it. On **ext4**(5), which checksums metadata
only, an application-level verify is the only thing that will notice a file whose
contents changed without its mtime.

### Memory

**scan** holds at most 68,759 queued file paths in memory, about 8 MiB for paths of 67
characters; the walk waits when the hashing workers fall behind (#67). Longer paths cost
about one byte more per character. **verify-db** is not bounded: it materialises every
row it will check before it starts, on the order of 1.3 GiB for 5.6 million rows; see
**BUGS**.

### Mount points

A walk stays on the filesystem of each path it is given. **scan**, **scan-dir-report**,
**scan-unique-files** and **compare-directories** do not enter a directory below that
path if the mount table **/proc/self/mountinfo** lists it as a mount point, a bind mount
included. The table is read once, at the start of the run, so a mount made during the
run is not seen. The path given is walked even if it is a mount point. A btrfs subvolume
that is not mounted has a device number of its own, but it is not a mount point, so the
walk enters it.

The summary lists every mount point that the walk did not enter. That does not change
the exit status. **--cross-mounts** enters them. If the mount table cannot be read, the
run exits 5 before it walks, because it cannot tell a mount point from a directory.
**--cross-mounts** does not read the table.

### Database placement

Keep the database off the trees being scanned, and on an SSD if there is one. A scan
opens a connection per file and commits one transaction per recorded file, so the
database is the write-heavy part of the run; putting it inside a scanned tree
additionally makes it an input to the next walk.

## BUGS

Known and open, with the issue numbers in [the SystemUtils
board](https://github.com/users/JeffreyPeacock/projects/14):

- **report-files-for-prefix is undocumented and validated late**

  The action is accepted by the parser but does not appear in the program's own **help**
  output, and its **--prefix** check runs after the header has been printed and the
  database created, rather than alongside the other argument checks.

## SEE ALSO

**md5sum**(1), **sqlite3**(1), **find**(1), **btrfs-scrub**(8), **cron**(8)

In the repository: *FileManager/README.md* for orientation, *FileManager/CLAUDE.md* for
the operational reference, *FileManager/docs/Architecture+Design.md* for why each of the
above is the way it is, and *docs/Development-Principles.md* for the rules those
decisions follow.

## AUTHOR

Jeffrey Peacock. Part of [SystemUtils](https://github.com/JeffreyPeacock/SystemUtils).
