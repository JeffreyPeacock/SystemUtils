# FileManager — Architecture & Design

A decision record. Each entry states the problem, the decision, what was ruled
out, and the issues involved. Newest first. Entries dated before this file
existed are reconstructed from the code and are marked as such.

---

## The repository holds no real path of the machine it scans (#115)

**Problem.** The repository is public, but the trees FileManager scans are
private, and so are the names of their directories and files. Examples, tests
and this record held real mount points, directory names, a user name and a
host name. `fm-scan-Video.sh` had the real list of scan directories as its
default, so the list was published with the code.

**Decision.** Examples and tests use generic paths: `/data`, `data.db`,
`/mnt/vol1/Video/Library`, `/mnt/backup`. A common path such as
`/home/public/Video.db` can stay. Each test fixture was renamed so that its
byte order did not change. `FM_VIDEO_DIRS` has no default. `fm-common.sh`
sources the gitignored `fm-local.sh` beside the wrappers, which holds the
settings of one machine, and `fm-scan-Video.sh` exits 1 when the list is set in
neither place. A value in the environment still wins. Other projects are not
named: this record describes the model that was borrowed in generic terms.

**Ruled out.** A default list with generic paths. Those directories exist on
no real machine, so every run would fail with exit 3 for a missing path instead
of saying which setting is missing.

**Related issues:** #115

---

## Test fixtures port the shape of a reference project's conftest, not its contents

**Problem.** `file_ops.py` and `reporting.py` sat at 14% and 16% coverage. The
reason was not difficulty but setup cost: every test first had to build a
database and a tree of files with known duplicate relationships, so no test got
written. The model was a larger reference project, a web service with a mature
`conftest.py`, which made "port it" the obvious move.

**Decision.** Port the *shape* — a fresh resource per test, isolated from the
repository — and none of the contents. Most of the reference conftest is
`autouse` mocks for the external services of a web service: object storage, a
task queue, push notifications, email and rate limiters. FileManager talks to no external service, so there is nothing to
mock and those lines would have been inert scaffolding that future readers
assume is load-bearing.

**What replaced them** is the part the reference project has no equivalent of: a fixture
tree whose duplicate relationships are known in advance. Its shape is chosen,
not incidental:

- `left/` and `right/` hold three byte-identical pairs **and** one unique file each, so a query has something to find *and* something it must correctly ignore. A fixture with only duplicates cannot catch a query that returns everything.
- One pair is named `with,comma.txt`, so any test of the group queries also exercises the `GROUP_CONCAT` splitting defect (#5) without a second fixture. That test is a **strict xfail**: it fails when the bug is fixed, which is what stops the fixture and the fix drifting apart.
- `volatile/` carries one file that changes size and one that changes only mtime, because `process_file`'s skip check compares both and the two take different branches.

**Ruled out.** Reusing `test_data/data` and `test_data/duplicate_data`, which is
what the original tests did. Those are a fixed, committed pair, so a test
needing a third copy or a mutated file has to write into the repository — which
is exactly what the old tests did, leaving `test.db` in the working tree.

**Related issues:** #12, and #5 for the xfail.

---

## The database is a cache, not just a result

**Problem.** The tool exists to be run repeatedly over the same multi-terabyte
trees as they grow. Hashing every file on every run makes that unaffordable —
the cost is dominated by reading bytes, and almost none of those bytes changed
since the last run.

**Decision.** Store `size` and `last_modified` alongside the checksum, and have
`process_file` skip the read entirely when both still match what the database
holds. A rescan of an unchanged archive touches metadata only.

**Consequence.** The database can be wrong in a way a pure result cannot: if a
file is modified without its size or mtime changing, the stale checksum survives.
`audit-db` exists to re-verify the cache against the filesystem, which is why it
is a separate action rather than something `scan` does implicitly.

**Ruled out.** Hashing unconditionally and treating the database as pure output —
correct, and far too slow to run often enough to be useful.

*Reconstructed from the code; predates this file.*

---

## mtime is stored as an integer count of milliseconds

**Problem.** `os.path.getmtime()` returns a float. Comparing floats for exact
equality on every file of every scan is fragile: the value round-trips through
SQLite's storage, and a representation difference of one ULP turns a skip into a
full rehash.

**Decision.** Store `int(os.path.getmtime(path) * 1000)` — milliseconds as an
integer — and compare integers.

**Consequence, and the reason this entry exists.** This format is load-bearing
for every database already in existence. Changing the multiplier, the rounding,
or the type invalidates every stored row and forces a full rehash of every
recorded file on the next run. `get_file_mtime_in_ms` in `src/utils.py` and the
inline computation in `src/file_ops.py:process_file` compute the same value in
two places and **must** stay in agreement.

**Ruled out.** Nanosecond precision via `os.stat().st_mtime_ns` — more faithful,
but no filesystem in use here resolves better than a millisecond, and it would
have made the number harder to read in the one place it is read by a human
(`get-file-info`).

*Reconstructed from the code; predates this file.*

---

## Connection-per-call SQLite with a retry loop on writers only

**Problem.** Scanning is I/O-bound on both reading file bytes and writing rows,
and the tool wants many threads. SQLite connections are not safely shared across
threads.

**Decision.** Never share a connection. Every function opens `sqlite3.connect`,
runs its statement, and closes. Writers wrap that in a retry loop — 10 attempts,
100 ms apart, catching only `OperationalError` containing `database is locked`
and re-raising anything else.

**Consequence.** Read paths have no retry, so a reader that collides with a
long-running write raises rather than waiting. `audit-db` sets
`PRAGMA journal_mode=WAL`, and nothing else does — a database that has never been
audited is still in rollback-journal mode, where readers and writers block each
other far more.

**Ruled out.** A single connection guarded by a lock, which serialises the writes
this design is trying to overlap; and a connection pool, which is more machinery
than a tool with one table needs.

*Reconstructed from the code; predates this file.*

---

## The GUI writes `rm_commands.txt` instead of deleting

**Problem.** `/REQUIREMENTS.txt` §5 asks for a UI that "allows the user to
delete the duplicates in bulk (all), or a selected subset". Deleting files from
inside a duplicate browser, driven by checkboxes over a paginated list, puts an
irreversible operation one misclick away.

**Decision.** The GUI writes the shell commands it *would* run to
`rm_commands.txt` and deletes nothing itself. The user reads the file and runs it.

**Ruled out.** Deleting directly with a confirmation dialog — a confirmation on a
bulk action over a list the user has been scrolling for ten minutes is not
meaningful consent.

**Known defect.** The implementation wrote the `BooleanVar` object's repr rather
than the file path, so the generated file was not runnable. The design was right;
the implementation was broken.

**Status: moved, not abandoned (#51, 2026-11-16).** `src/gui.py` is gone from
this project and the GUI becomes a separate application (#53). **This decision
carries forward unchanged** — the browser emits shell commands for review and
deletes nothing itself — and so does the defect, as a lesson: capture the path
alongside the `BooleanVar` when the checkbox is built, rather than reading the
widget back. The broken output shipped for two years, which is what an untested
widget layer buys.

*Reconstructed from the code; predates this file.*

---

## The coverage floor is set to the measurement, not to the requirement

**Problem.** `/REQUIREMENTS.txt` has required 95% coverage since 2024. Real
coverage is 29.81%. Enforcing 95% in `pytest.ini` would fail every run from the
first one.

**Decision.** Set `--cov-fail-under` to the measured value rounded down (29), and
treat it as a ratchet that only moves up — raised in the same PR that raises real
coverage, never lowered to make a build green.

**Why.** A gate that fails constantly gets switched off within a week, and then
there is no gate at all. A gate set at the real number fails the moment anything
regresses, which is the only thing a floor can usefully detect, and every test
written from here moves it closer to the requirement.

**Ruled out.** Setting 95% and marking the suite `xfail` — the same as having no
floor, with extra ceremony. Setting no floor at all — coverage then silently
decays, which is exactly what produced the 29.81%.

**Related:** repo-root `/Development-Principles.md` §4.

---

## One gateway owns every SQLite connection

**Problem.** `reporting.py` called `sqlite3.connect` in five functions while
`db.py` owned the schema, the retry loop and the WAL pragma. The retry loop is
what made this more than untidiness: `db.py`'s writers wait out a
`database is locked`, reporting did not, so a report run alongside a scan raised
instead of waiting. Each of the five writers also carried its own copy of the
loop, two of them sleeping a hard-coded `0.1` while `RETRY_DELAY` sat unused
beside them.

**Decision.** `db.with_connection(db_path, work, commit=...)` is the only place
in the project that calls `sqlite3.connect`. It opens, runs the callable it is
given, commits if asked, and closes — retrying only on
`OperationalError` containing "database is locked", and re-raising everything
else on the first attempt. Every function in `db.py` goes through it, readers
and writers alike, and reporting's queries moved into `db.py` as named
functions.

**Why a callback rather than a context manager.** The unit being retried is the
whole piece of work, not just the connect: `audit_db` holds a cursor across a
`ThreadPoolExecutor` fan-out, and a `with` block cannot be re-entered from
inside itself when the body fails. Passing the work in makes the retry boundary
the same as the work boundary.

**Ruled out.** Leaving the writers with their inline loops and giving only the
readers a helper — the ticket's own reason for existing is that connection
handling in two places gets changed in one. A connection pool or a
long-lived connection per thread: SQLite's default threading mode forbids
sharing a connection across threads, and this codebase's concurrency is
threads throughout.

**Also fixed by the move.** The old `finally: if conn: conn.close()` referenced
`conn` before assignment whenever `sqlite3.connect` itself raised, so the
failure path was the one that could not run.

**Enforced by** `tests/test_db_owns_the_connection.py`, which parses each module
under `src/` and fails if any but `db.py` imports `sqlite3`. It is parsed rather
than grepped so the comments explaining the rule are not mistaken for
violations, and the walker has its own test proving it reports a file that does
import `sqlite3` — otherwise an empty result would be indistinguishable from a
broken walker (`/Development-Principles.md` §3).

**Related issues:** #10

---

## --min-duplicates counts copies, not copies beyond the first

**Problem.** `find_duplicates_with_min_count` compared with `>`, so
`--min-duplicates 1` returned groups of two and `--min-duplicates 3` returned
groups of four. The flag was off by one at every value, and the ticket (#6) left
the choice of meaning open: "at least N copies" or "at least N duplicates beyond
the first".

**Decision.** The flag counts **copies**. The comparison is `>=` and the default
moves 1 → 2.

**Why.** It is what the flag's name says, and pairing `>=` with a default of 2
leaves the tool's output unchanged for anyone running it today — the default
still reports groups of two or more — while every explicit value starts meaning
what it says.

**Ruled out.** Keeping `>` and restating the help as "beyond the first". That
preserves the arithmetic but leaves `--min-duplicates 3` returning groups of
four, which is the thing people actually trip over.

**Note for whoever tests this next.** A two-copy group cannot tell the two
readings apart — `> 1` and `>= 2` agree there, which is why the defect survived.
Every test in `tests/test_min_duplicates_boundary.py` uses a group of three.

**Related issues:** #6

---

## A hang needs a killer, not a reporter

**Problem.** Both scan paths — `file_ops.scan_dir` and `reporting.scan_dir_report` — shut their
workers down by putting one sentinel per worker on a queue. Getting that wrong does not raise; it
**hangs**. A hung suite never goes red. It is killed by a CI job limit, minutes later, with no
output naming the cause. And this was not hypothetical: `scan_dir_report` had never returned at all
(#43), because its consumer skipped `task_done()` on the sentinel and the closing `queue.join()`
waited on one unfinished task per worker forever.

**Decision.** `pytest-timeout` in `requirements-dev.txt`, with `timeout = 60` and
`timeout_method = thread` in `pytest.ini`. It dumps every thread's stack and then kills the process
with a non-zero status.

**Ruled out, both measured rather than reasoned about.**

- *pytest's built-in `faulthandler_timeout`.* It prints the same tracebacks and **stops nothing**: a
  30-second test under `faulthandler_timeout = 5` ran its full 30 seconds and reported `1 passed`.
  Diagnostics, not a gate.
- *A fixture running the scan on a daemon thread, failing fast.* Worse than nothing. The test goes
  red at its own timeout, and then the run wedges at **interpreter exit** instead, because
  `ThreadPoolExecutor`'s threads are not daemons and Python joins them at shutdown. Measured: pytest
  hung past 90 seconds with no output at all. It moved the hang somewhere with worse diagnostics.

**Why a dependency was accepted.** This repository is standard-library-only at *runtime*, and stays
that way; `requirements-dev.txt` already carries pytest, pytest-cov and mypy. Killing a wedged
interpreter from inside a test is not something a test can do to itself, so a plugin is the only
option that changes the outcome.

**Verified in both directions.** Reintroducing each defect — one sentinel for four workers in
`scan_dir`, and the missing `task_done` in `scan_dir_report` — turns the suite red in eight seconds
with the blocked consumers named in the dump. Restoring the fixes passes.

**Related issues:** #32, #43 · repo-root `/Development-Principles.md` §3a

---

## The untestable module leaves the denominator, not the report

**Problem.** `docs/REQUIREMENTS.txt` asks for 95% coverage. `src/gui.py` is a Tkinter widget tree and
a `mainloop()`, deliberately untested — asserting on widget construction tests the library, not this
code. While it sat inside `--cov=src` it was 82 of 601 statements, so the total capped near **88%**
with every other module at 100%. The floor could never ratchet to 95, and #8 could never close, no
matter how much real testing happened.

**Decision.** Omit `src/gui.py` in `.coveragerc`, and set the floor to what is then measured (93).

**The failure mode this had to avoid is silence, not arithmetic.** An omit list is the easiest place
in a repository to make a number say what you want, and a file dropped from a report is
indistinguishable from a file nobody wrote. So the exclusion is built to stay visible:

- `.coverage-summary.md` keeps a section titled **Excluded from measurement** that names `gui` and
  gives the reason, immediately below the measured table.
- The reason lives in `EXCLUSION_REASONS` in `scripts/coverage_summary.py`. The *list* does not —
  the script reads `.coveragerc`, the one place coverage.py itself acts on, so a second copy cannot
  drift. This is the same rule as `scripts/lib/mask.py`: one definition of the thing, or the two
  copies disagree eventually.
- A file omitted with no recorded reason renders as a warning line saying exactly that, rather than
  quietly appearing in neither table.
- `tests/test_coverage_config.py` fails if an omitted file has no reason, if the summary stops naming
  it, if the omitted path does not exist, or if `.coveragerc` and the rendered report disagree. Each
  guard was verified by breaking it.

**Ruled out.** Testing `gui.py` to raise the number: the tests would assert on Tkinter. Lowering the
requirement to 88%: it hides a real decision behind a number nobody could explain later. A blanket
`# pragma: no cover` scattered through the file: the same exclusion, spread across the code where no
report shows it.

**What is meant to happen next.** The part of `gui.py` worth testing — which selected rows map to
which paths — should be extracted out of the widget code, which is #3. When it is, it lands in a
module that **is** measured. The omit list does not grow to follow it.

**Superseded by #51 (2026-11-16), by a better answer to the same problem.** Rather than extract the
testable part of `gui.py` into a measured module, the whole GUI left this project for one of its own
(#53). `.coveragerc` now has no `omit` key at all. The reasoning above is kept because it is the
justification for the ceremony that still guards the list: re-adding an exclusion needs a recorded
reason, a ticket, **and** an edit to the test that asserts the live config omits nothing.

One thing changed in how that is tested, and it is the part worth carrying. With an empty omit list,
every "for each omitted file" assertion iterates nothing and passes without testing anything — which
is indistinguishable from a working guard (§3a). So `tests/test_coverage_config.py` now drives the
renderer with a fabricated `coverage.xml` and a fabricated omit list, covering an omission with a
reason, one without, and one that is not taking effect. The machinery is kept with an empty dict
rather than deleted, because it is the guard for the next exclusion, not a record of the last one —
and it is now proven to work while unused, instead of passing vacuously until someone needs it.

**Related issues:** #45, #8, #3, #51

---

## `--no-cov` must not rewrite the coverage report

**Problem.** `pytest_sessionfinish` regenerated `.coverage-summary.md` whenever `coverage.xml`
existed. Under `--no-cov` nothing is measured, but the previous run's `coverage.xml` is still on
disk — so the hook rewrote the committed report from stale numbers. Found while testing #45: a
`--no-cov` run regenerated the summary against a `coverage.xml` produced under a different
`.coveragerc`, and the report then disagreed with the configuration it claims to describe.

**Decision.** The hook returns early when `--no-cov` was passed, before it looks at `coverage.xml`
at all. Two independent reasons to decline: nothing was measured, or there is nothing to read.

**Why it matters more than it looks.** The summary is committed, and its whole value is being read
in a pull request diff. A file that silently rewrites itself from data belonging to a different
configuration is worse than one that is occasionally absent — a stale report is believed, a missing
one is noticed. `CLAUDE.md` had claimed this behaviour all along; it was the code that disagreed.

**Related issues:** #45

---

## "Could not check" is a third outcome, and it needs its own channel

**Problem.** `is_file_unique` answered `False` whenever hashing or the database lookup raised.
`False` is not "I could not tell" — it is a verdict, the same one returned for a file that genuinely
has a copy elsewhere. `scan-unique-files` reports the files with no copy anywhere, so an unreadable
file dropped out of that list on the strength of an answer nobody had. Read the output as "these are
the ones to keep" and the sole copy of a file goes, because of one I/O error while it was being
hashed (#41).

**Decision.** A dedicated exception, `UniquenessUnknown`, raised in place of the swallowed
`return False`.

**Why not a sentinel return.** `None` is falsy. Any caller writing `if is_file_unique(path, db):`
would reproduce the original defect exactly, and the code would look correct. An exception cannot be
ignored by accident, which is the whole property being bought. A test asserts the function's own
docstring still documents the third outcome, so a later refactor toward "a return value would be
tidier" fails rather than quietly succeeding.

**What the scan does with it.** `scan_and_report_unique_files` records `unreadable` in
`.processed_files.txt` — a status distinct from both verdicts — leaves the file out of the returned
list, and logs a warning naming the count, because the caller is about to treat that list as
complete.

**The resume log now distinguishes answered from asked.** Only `unique` and `not_unique` count as
processed. An `unreadable` row records that the question was asked and could not be answered, so the
next run asks again. The log exists to avoid repeating work, but repeating a question that was never
answered *is* the work — and permissions and mounts routinely differ between runs, so treating one
bad read as final would make it permanent.

**Related:** user-level `~/.claude/CLAUDE.md`, whose rule this is a direct instance of — a check has
three outcomes, and `CANNOT CHECK` must never collapse into `OK`. It is the same failure as #2,
where a missing mount point was read as a mass deletion, and the same reasoning that gives `audit-db`
its `SUSPECT` state.

**Related issues:** #41, #33, #2

## A headless scanner and a GUI are two programs, not one program with a flag

**Problem.** `src/gui.py` was reachable only through `report-duplicates --use-gui`, but it was not
optional in any way that mattered. `src/main.py` imported it at module scope, so **every** run
imported `tkinter` — including a root scan of five million files on a machine with no display. The
costs were spread thin enough to look acceptable individually:

- CI needed a "Verify tkinter is available" step for a dependency nothing under test used, because
  collecting the suite imported the widget tree.
- The module had to be excluded from coverage, since asserting on widget construction tests Tk
  rather than this code. While measured it capped the total near 88% and put the 95% in
  `docs/REQUIREMENTS.txt` out of reach however well everything else was tested (#45).
- Bundling the scanner to run as root meant either bundling Tk or special-casing the import (#52).
- Its only output had been unrunnable for two years (#3), which no CLI test could have caught.

**Decision (owner, 2026-11-16).** Remove the GUI from this project. FileManager is a headless CLI
scanner: no Tk, no display, no optional GUI flag. The graphical duplicate browser and editor becomes
a separate application (#53) that reads the same database.

This also answers #11, which had asked whether the "full featured graphical user-interface" in
`docs/REQUIREMENTS.txt` §4 was still wanted or whether the requirement should be revised to describe
the paginated list that was actually built. It is still wanted — as its own program. **So
`REQUIREMENTS.txt` is not edited.** It is the original 2024 specification and stays as written; the
requirement is satisfied elsewhere, and that is recorded here rather than by rewriting the spec to
match the code.

**Consequence accepted.** `report-duplicates --use-gui` is now an argparse rejection, exit code 2.
Any wrapper or cron entry carrying the flag breaks rather than silently ignoring it, which is the
right direction: a scan that quietly dropped an unrecognised flag would look like a normal run.

**Ruled out.** Making the import lazy and keeping the GUI — one line, and it would have removed the
CI step and the bundling problem. Rejected because it leaves the coverage hole, the untested widget
layer and the broken output in place; it treats the symptom that was cheapest to see. Deleting the
GUI outright with nothing to replace it: the duplicate browser is the only part of this tool a
non-technical user can operate, and a list of duplicates in a terminal is not a substitute.

**Measured effect.** 18 test modules instead of 17, 209 tests, mypy checking 7 files instead of 8,
and coverage 99.59% → **99.58%** — a 0.01pp fall from deleting *covered* code, not from adding
untested code. The floor stays at 99; a ratchet does not move down.

**Related issues:** #51, #53, #3, #11, #45, #52

---

## The bundle is a zipapp with an absolute isolated-mode shebang

**Problem.** The scan that this tool exists to run — a checksum baseline over `/data`
and a backup volume — has to run as root, because the trees contain files the developer
account cannot read, and a file skipped for permissions is recorded as nothing at all.
But the project's interpreter is a pyenv virtualenv in the developer's home directory.
Under `sudo` that is the wrong interpreter to reach for and often an unreachable one, and
a scheduled run that resolves `python` from the caller's environment is how #9 happened:
the wrappers pointed at an older checkout for months while every test passed.

**Decision.** Ship one file. `scripts/build-pyz.sh` copies `src/` into a build directory,
writes a three-line `__main__.py`, and calls `python -m zipapp` with
`-p '/usr/bin/python3 -I'`, producing `dist/FileManager.pyz` — 52K, standard library
only, nothing to install at run time.

Three parts of that are deliberate and each is pinned by a test.

**`/usr/bin/python3`, written absolutely, not `env -S python3`.** `env` resolves `python3`
from the caller's `PATH`, which reintroduces a smaller version of exactly the problem the
bundle exists to remove — under `sudo` the PATH is not the one that was tested. `env -S`
also needs coreutils 8.30 or newer. The absolute path says which interpreter runs, and
`tests/test_build_pyz.py` asserts the first line of the artifact is the exact string
`#!/usr/bin/python3 -I`, because a consumer's installer matches on it.

**`-I`, and exactly one option.** Isolated mode drops `PYTHONPATH`, user site-packages
and the script's directory from `sys.path`, so a root run cannot import a module planted
by an unprivileged user in a directory that happens to be on the path. Only one option
fits: Linux passes everything after the interpreter path in a shebang as a **single**
argument, so `-I -B` arrives as the one string `"-I -B"` and the interpreter exits 2 with
`Unknown option`. Verified rather than assumed.

**The build clears `__pycache__` before archiving.** `cp -r src` copies bytecode next to
the source, and a zipapp serves a stale `.pyc` without complaint: CPython invalidates on
`(mtime, size)`, so a file rewritten to the same length inside one second keeps the old
bytecode. This had already produced one wrong conclusion in this repository before the
guard existed.

**Alternatives rejected.** PyInstaller, shiv and vendoring a virtualenv all add a
dependency and a build toolchain to a project whose entire argument is that it needs
neither — there are no runtime dependencies to bundle. Documenting
`sudo -E ~/.pyenv/versions/sys-utils/bin/python src/main.py` instead was rejected because
it is the #9 failure written down as an instruction.

**What the guards cost to be trusted.** Each was proven to fail with the defect
reintroduced before being believed: disabling the `__pycache__` removal put 15 `.pyc`
files in the archive and failed the test; `chmod -x` on the build script failed the mode
check by name; a zipapp whose `__main__.py` raises made the build script exit non-zero.
A detector that stops nothing is not a gate (`docs/Development-Principles.md` §3a).

**What the bundle does not fix.** It changes how the scanner is invoked, not what it
reports. A bundled scan that cannot read part of the tree still exits 0 with no failure
count (#57), and nothing verifies a checksum once recorded (#50). The remaining
packaging requirements — a `--version` carrying the build commit, and a timestamped
header with the zone — are #54.

**Related issues:** #52, #54, #57, #9

---

## An exit status says what happened, and "partly" is its own answer

**Problem.** Three different outcomes were reaching callers as the same number.
A scan that read the whole tree exited 0. A scan that could not read part of the
tree also exited 0, having logged one `ERROR` line per unreadable file among
thousands of per-file `INFO` lines on stderr, and recorded a database that is
indistinguishable from a complete one. And `--help` — the first thing anyone
runs — exited **2**, the code reserved for a rejected command line.

The partial scan is the one with consequences past the process. The database
holds no marker for a file that was skipped, so after the fact there is no way
to tell a file that was absent from the tree from one that could not be opened.
A later `audit-db` has nothing to report, and a duplicate report over the partial
set is internally consistent. For a checksum baseline whose entire purpose is
detecting later change, a silent gap reads as a file that never existed. The
tool's output is a list of files a human may then delete, so this is not a
reporting nicety.

**Decision.** Four codes, each meaning one thing:

| Exit | Meaning |
|---|---|
| 0 | completed, and read everything it was asked to read, or help was requested |
| 1 | a required argument was missing or invalid |
| 2 | `argparse` rejected the command line |
| 3 | completed, but could not read part of the tree |

`scan` and `audit-db` count hashed, skipped-unchanged and failed, and print the
counts and each failed path.

**3 is separate from 1 and 2 rather than folded into either.** 1 and 2 mean
nothing was recorded at all, so there is nothing on disk to reason about. 3 means
part of the tree was recorded and part was not, which is the only case where a
caller has to decide what to do with a half-built database. Collapsing them would
make the distinction unavailable precisely where it matters.

**The counts go to stdout, not through `logging`.** Every log line in this
project goes to stderr, and a scheduled scan suppresses the per-file noise with
`2>/dev/null`. A summary written to the log stream would be discarded by exactly
the runs that most need it. The counts are the result of the run, not a
diagnostic about it.

**The help flags are matched against `sys.argv` before parsing, not registered
with argparse.** Two constraints have to hold together. The help text is
`usage()`, which documents the actions, the options, the exit-code table and
worked examples — argparse's generated help has none of that. And `action` is a
required positional, so `--help` with nothing else would fail the
missing-argument check before argparse ever looked at the flag. The positional
`help` action is kept as well as the flags, because it is documented, it is in
the `fm-*.sh` wrappers, and an external installer probes it.

**Alternatives rejected.** Reusing exit 1 for a partial scan: it is the code for
a bad command line, and conflating "you asked wrongly" with "I could not finish"
is what this entry exists to undo. `add_help=True` alone: it would still have
exited 2, because the `except SystemExit` around `parse_args` returned 2 for
every code including 0 — that handler discarding its input is the underlying
defect, the same shape as #23, and it has to be fixed for `--version` (#54) to
work at all. Raising on the first unreadable file: a baseline scan of millions of
files must not abandon the work that succeeded because one file was unreadable;
the point is to record what can be recorded **and** report the gap.

**What was retracted while building this.** A test asserting that `ScanTally`'s
lock prevents lost increments passes with the lock removed: 32 threads, 50,000
unsynchronised increments each, a 1 ns switch interval, zero lost, on CPython
3.14.7 and on `/usr/bin/python3` 3.12.3. Both are GIL builds, so no test on
either interpreter can distinguish the two versions. It was replaced by one that
can fail — every file in a concurrent scan lands in exactly one bucket, verified
against both a double-count and a dropped outcome. The lock stays, for a
free-threaded build, held by reasoning rather than by a test, and the test module
says so rather than implying otherwise. A detector that cannot fail is not a gate
(`docs/Development-Principles.md` §3a), and the honest response is to label it,
not to keep it as decoration.

**Related issues:** #57, #58, #23, #54

---

## A build records what it was built from, and refuses to guess

An installed bundle is one file, root-owned, outside any checkout. Asked "which
code is this?", it has nothing to consult: no git repository, no source tree, and
not even a usable checksum — zip entries carry file mtimes, so two builds of the
same commit differ byte for byte. A hash of the `.pyz` identifies a *build*, not
a revision. Yet the question has to be answerable, because the thing produces a
list of files a human may then delete, and a 20-hour unattended scan that gave a
wrong answer has to be traceable to the code that produced it. The consumer's
installer refuses to install an artifact that cannot say.

**The decision: embed the values at build time, into the copy being archived.**
`scripts/stamp_build_info.py` writes `src/build_info.py` into `build/pyz/src/`
after `build-pyz.sh` copies the source and before `zipapp` runs. The committed
`src/build_info.py` holds `None` for every field, and **that `None` is the
signal** — `--version` reads it to mean "not a bundle", falls back to asking git
about the working checkout, and labels the answer as a source run.

`None` rather than an empty string, a placeholder, or a row of zeros, because a
zero hash is a *value*: it gets printed, compared, and believed. The same
reasoning produced `UniquenessUnknown` in `db.py` (#41) — "could not determine"
must not be expressible as an answer that looks like one.

**Alternatives rejected.** Asking git at run time fails for the only case that
matters, an installed artifact with no repository near it. Writing the stamp into
the committed `src/` would leave the checkout permanently dirty or the file
permanently gitignored, and a gitignored source module is one more thing that
exists in a build and not in a test run. Putting the formatting inside
`build_info.py` would put logic in a file the build overwrites, so it would exist
in two versions that drift — hence the split into `version.py` (logic, committed)
and `build_info.py` (data, replaced).

**The build refuses a dirty tree**, because a bundle built from uncommitted edits
names a commit that does not contain the code inside it. That is worse than an
unknown answer: it is confidently wrong, and nothing downstream can detect it.
`FM_ALLOW_DIRTY=1` is the deliberate escape and costs the artifact its clean
claim for as long as it exists. The check is scoped to `FileManager/` rather than
the whole repository — a repo-root README edit refusing a build would train
people to pass the override by reflex, which is how a safety check becomes
decoration.

A git question that **cannot be asked** is a third outcome, not a clean tree:
`git status --porcelain` prints nothing for a clean tree *and* nothing when it
cannot read the repository, so emptiness proves nothing on its own. Both the
stamper and `--version` distinguish the three.

**A note on testing it.** Three refusals were written and each was broken in turn
to see which test failed. Two fired. The third — "git could not tell me the tree
state" — broke nothing, because when git cannot be consulted at all `rev-parse
HEAD` fails first and the stamper returns before it ever asks about the tree. The
branch was real and reachable in principle, and unreachable by every test
written for it. An unreadable `.git/index` separates the two calls (`rev-parse`
reads refs and answers; `git status` opens the index and exits 128), which is now
the test that covers it. Recorded because the lesson is not "write a test" but
**"check that the test can fail"**, and this is the third time in this repository
that checking found one that could not (§3a, and #57's lock test).

**Related issues:** #62, #54, #52, #58, #41

---

## A run states its configuration on the channel that survives redirection

A scan of `/data` takes 20+ hours, runs as root from cron, and produces a
database a human will later delete files on the strength of. The only durable
account of it is its log — read days afterwards, by which time the command line,
the working directory and the state of the checkout are all gone.

There was already a line recording four of the right things:

```python
logging.info(f"ACTION: {args.action}; PATH(s): {args.path}; DB: {db_path}; THREADS: {args.threads}")
```

**It could not do the job, for three separate reasons.** It went to the logging
stream, which is stderr, and every scheduled scan runs with `2>/dev/null` to
suppress the per-file chatter — so the one record of the configuration was thrown
away by the one redirection the real runs all use. It named no version, so the
log could not be tied to the code. And its `asctime` had no zone, which has
already caused output here to be read against the wrong one.

**The decision: a header on stdout, before the first side effect, with the zone.**
Same channel as the scan counts and for the same reason (#57) — the result of a
run and the configuration of a run are both results, not diagnostics. The
per-file logging stays on stderr, where suppressing it remains safe.

`help` and `--version` are excluded. They are questions about the tool rather
than runs of it, and `build-pyz.sh` verifies the artifact by grepping
`--version` output: a header in front of that would turn a passing build check
into a failing one.

**One definition of the timestamp format.** `TIME_FORMAT` lives in
`src/version.py` and `scripts/stamp_build_info.py` imports it rather than
keeping a copy, at the cost of the stamper putting the project root on
`sys.path`. The build time recorded in an artifact and the start time printed by
a run are the same kind of fact; two format strings is how they come to
disagree, and the same argument as `scripts/lib/mask.py` holding the only copy
of the secret patterns.

### Why "no imports inside functions" is a correctness rule here, not style

Requirement 7 of #54 reads like a style preference and is not one. Python's zip
importer resolves a module by **reopening the archive at its path**. A `.pyz`
replaced during a run — an install, an upgrade, a rebuild — leaves the running
process reading the *new* archive for every module it has not yet imported. A
20-hour root scan is long enough for that to happen, and the result is a process
running half of one version and half of another, producing a database that
cannot be accounted for afterwards.

Two report arms imported from `src.reporting` lazily until #54. They are hoisted,
and `tests/test_imports_at_startup.py` parses every module under `src/` with
`ast` and fails on a function-level import. `ast` rather than a text search
because a regex cannot distinguish an import statement from the word "import" in
a docstring — the same choice `tests/test_db_owns_the_connection.py` made.

### What requirement 8 actually required

"No file access relative to `__file__`" is easy to read as "do not call
`open(__file__)`", which nothing here does. The real risk is subtler.
`src/version.py` computes `SOURCE_ROOT` from `__file__`; inside an archive that
is a path like `/…/FileManager.pyz/src/version.py`, naming a directory that does
not exist. The value is **computed but inert**: a bundle reads its commit from
`build_info` and never consults git, so the path is never used.

Nothing in the suite would have noticed that changing. A fallback to asking git
at run time would pass every version test on any machine that has git installed.
So `--version` is also run from the built bundle with `PATH=/nonexistent/bin`:
the one condition under which the difference between "embedded" and "looked up"
is observable.

**Related issues:** #54, #62, #57, #52, #9

---

## Reading the baseline back is a separate action, and it must not repair

The database stores `(md5sum, size, last_modified, path)` and the whole point of
the checksum is to answer "are these bytes still the bytes I recorded?". Until
#50 nothing asked. `scan` and `audit-db` both compare `(size, mtime)` and skip
hashing when they match — which is exactly what makes rescanning a multi-terabyte
archive affordable, and exactly why neither can see corruption: bit rot, a bad
sector and a failing cable all rewrite bytes without touching either field. On a
file rewritten in place with its mtime restored, `scan` reports `0 hashed, 2
skipped unchanged, 0 failed` and `audit-db` reports `failed 0`. Both are correct
about what they measure and both answer the wrong question.

**The decision: a separate action, `verify-db`, that rehashes unconditionally.**
Not a flag on `scan` — the skip check is `scan`'s reason for existing and a
`--force-rehash` would make the cheap path and the expensive path the same code
with opposite performance characteristics. Named as a counterpart to `audit-db`:
that one re-verifies metadata, this one re-verifies content.

**It is read-only on the database, and that is the load-bearing decision.** The
obvious next step after detecting a mismatch — update the row — would be wrong
twice over. It destroys the only evidence that the file ever differed, and it
makes the second run pass, so a scheduled verify would report a problem once and
then be silent forever. A test runs the verify twice and asserts the mismatch is
still reported.

**Three outcomes, never two.** Match, mismatch, could-not-read. An unreadable
file is **not** a pass: its stored checksum is still unverified, which is the
same distinction `UniquenessUnknown` draws (#41) and the same one the scan's
failed count draws (#57).

### Exit 4, and why it is not 3

| code | the operator's question it answers |
|---|---|
| 3 | part of what I asked about is **unknown** — check the volume, run it again |
| 4 | the answer is **known and bad** — a recorded file's contents have changed |

Those call for different actions, so they are different codes. Collapsing them
into "non-zero" would repeat the mistake this area of the code has been fixed
for twice already (#23, #57). A mismatch outranks an unreadable file when both
happen in one run: the definite wrong answer in the database is the more
important fact.

### Scoping: a prefix, not a resume log

Verifying the recorded volumes takes hours, so a run has to be able to be
smaller than all of it. #50 allowed "restartable **or** prefix-scoped" and the
prefix was chosen. A resume log is state that can go stale against the database
— and `scan-unique-files` already demonstrates the second problem with the idea:
its `.processed_files.txt` lands *inside* the tree being scanned and is then
scanned like any other file. A prefix is stateless, and the operator picks the
subtree. The rows are read in path order (`iter_recorded_checksums` since #68,
`recorded_checksums` before it), so two runs over one prefix read in the same
order.

### What the tests had to prove

Two mutations, because this action's value is entirely in catching a case
everything else misses:

- `verify_one_recording` made to trust `(size, mtime)` instead of rehashing — the
  original defect, reintroduced — **fails 14 tests**.
- A mismatch made to rewrite the stored row, as a well-meaning repair would —
  **fails exactly the test written for it**.

The corruption fixture also asserts on its own effect, comparing size and
`st_mtime_ns` before and after, so a fixture that silently stopped preserving
them would fail rather than quietly test nothing. And the suite keeps a test
stating that `scan` and `audit-db` *still* miss corruption in place: it records
the premise, and if it ever starts failing, this design should be re-read before
being trusted.

**Related issues:** #50, #57, #41, #23

---

## The manual is troff, and its markdown copy is generated

The CLI documented itself in two places that a reader had to already know
about: `usage()`, printed by `help`, and this project's `CLAUDE.md`, which is
written for whoever is changing the code rather than for whoever is running it.
Neither is a manual. An operator installing the bundle on another machine has
no checkout to read, and `man filemanager` is where they would look.

The manual is therefore `man/filemanager.1`, written in troff with the
`man(7)` macros: the format `man` renders, the format a package installs, and
the format whose conventions — SYNOPSIS, EXIT STATUS, FILES, ENVIRONMENT,
BUGS — already have the sections this tool needs. Its exit-code table and its
stdout/stderr split are the two things an unattended caller has to get right,
and both now have a home that is not a comment in `main.py`.

Troff is not readable in an editor, so a markdown rendering is committed beside
it. **The troff is the source and the markdown is generated** — never the other
way round, and never both maintained by hand, which is how two copies of one
document come to disagree.

### Why a renderer in this repository rather than pandoc or groff

`scripts/render_man.py` is about 250 lines of standard library. Both obvious
alternatives were tried first and measured.

`groff -man -Tutf8 | col -b` produces the exact `man` rendering as plain text
and is one line. It was rejected on what the check would then be able to prove:
the gate is a byte comparison between the committed copy and a fresh render, so
the renderer has to run **where the gate runs**, and depending on groff being
installed in CI makes a green build depend on a package the project does not
otherwise need.

`pandoc -f man -t gfm` is also one line, and its output was wrong in three
places. Both `.SY`/`.YS` synopsis groups collapsed into a single run-on
paragraph, losing the distinction between the two ways to invoke the tool.
`.BI scan " path"` rendered as `**scan*** path*`, which is not valid emphasis
in any markdown dialect. And the troff `` ` ``…`'` quoting around literal
commands became backslash-escaped punctuation rather than a code span. Beyond
the output, pandoc's rendering changes between pandoc versions, so a byte
comparison would fail on a version bump rather than on a real drift — a gate
that cries wolf is a gate that gets deleted.

### The renderer refuses rather than guesses

It implements exactly the macros and escapes `man/filemanager.1` uses, and
raises `UnsupportedTroff` on anything else. Nothing is written when it raises.

The alternative — skipping what it does not recognise, which is what a
forgiving renderer does — produces a markdown file that looks finished and is
quietly missing a paragraph. That is the same failure as a check that could not
run reporting success, and it is worse here than an error, because the next
reader believes the document. The first inventory of this page's escapes was
taken with a regex that missed `\fB`, `\fR` and `\fP` entirely; the renderer's
refusal is what surfaced them, which is the argument in miniature.

### Two gates, because one of them cannot see the renderer being wrong

`tests/test_man_page.py` compares the committed markdown against a fresh render
byte for byte. That catches a stale file, a hand-edit, and a commit of the
troff without the markdown. It cannot catch the renderer silently dropping
content, because both sides of the comparison would then be missing it.

So a second test reads the section headings out of the troff directly — not
through the renderer — and looks for each one in the markdown. This was
verified by mutation: with `_do_SS` made to return early and the markdown
regenerated, the byte comparison passes and only the heading test fails
(`docs/Development-Principles.md` §3a). The duplication of the `\-` expansion
in that test is deliberate for the same reason; a check that shares the
renderer's code cannot catch the renderer.

Regeneration itself is a `pytest_sessionfinish` hook, the same arrangement as
`.coverage-summary.md`, but without that file's staleness problem: the coverage
summary declines to run under `--no-cov` because it would rewrite itself from a
previous run's numbers, whereas this render's only input is the troff file, so
it is correct on every run. The hook runs *after* the tests, which is the right
order — a session that starts stale still goes red, and the file is correct for
the next one.

**Related issues:** #54, #57, #50

---

## A git question is scoped to a root, and the environment must not re-scope it

Every git call in this project names the directory it is asking about:
`git -C <root> rev-parse HEAD`, `git -C <root> status --porcelain`. That scope
is the whole design -- `src/version.py` reads the live state of a checkout,
`scripts/stamp_build_info.py` decides what a bundle will claim about itself for
the rest of its life, and both are questions about one specific tree.

**`GIT_DIR` and `GIT_INDEX_FILE` in the environment outrank `-C`.** A command
that inherits them answers about a different repository and reports success, so
the scope the call spells out is silently replaced. git exports both into the
environment of every hook it runs, which is how a value nobody set reaches code
that never asked for one.

The symptom arrived from the Claude-operations lane as #71: the pre-commit hook
runs the FileManager suite, so `tests/test_stamp_build_info.py`'s throwaway
repositories were addressed through *this* repository's index. Nine tests failed
at fixture setup with `error: invalid object ... Error building trees`, and every
local commit touching FileManager code was refused. PR #63 was merged on GitHub,
so no local hook had ever run those tests -- the same shape as a gate that has
never been proven to fire.

### The scrub lives in one place, and reaches past the tests

`src.version.git_env()` returns the environment with every `GIT_*` variable
removed, and `_git` passes it. `scripts/stamp_build_info.py` imports it exactly
as it already imports `TIME_FORMAT`, for the same stated reason: two copies of
one definition is how they come to disagree. The test helpers import it too.

**Fixing only the test helper was the tempting reading of the ticket and the
wrong one.** The tests were what hurt, but the stamper is where the consequence
is permanent: a build driven from a hook would read another repository's HEAD
and tree state and write them into the archive as facts about `root`. The result
is a bundle whose `--version` names a commit it does not contain -- precisely the
confidently-wrong answer the dirty-tree refusal exists to prevent, arrived at by
a route the refusal does not watch. An index built by such a bundle cannot be
traced back to code afterwards.

Scrubbing at each call site was rejected for the same reason the definition is
shared: the property wanted is *every* git question in this project is answered
about the root it names, and a per-call-site opt-in is a property that holds
until the next call site is written.

### Proven to fire, three times

A guard that cannot fail is this repository's named defect (`#45`-era reasoning,
`docs/Development-Principles.md` §3a), and a scrub is invisible when it works.
So each of the three tests was run against a deliberately disabled `git_env()`
and observed to fail there: the scrub itself; the live read, which without it
reports `CANNOT DETERMINE` for a checkout git can answer for perfectly well;
and the stamper, driven against a decoy repository whose HEAD it must not
report. The measurement that opened the ticket was reproduced the same way, with
`GIT_INDEX_FILE` pointing at a *copy* of this repository's index rather than the
index itself -- those fixtures run `git add`, and aiming them at the live index
could have rewritten it.

**Related issues:** #71, #62, #54

---

## The scan queue is bounded by a memory budget, expressed as a path count

**The problem.** `scan_dir` and `scan_dir_report` walk the tree on a producer
thread and hand paths to `--threads` workers through a `Queue`. The walk reads
only metadata and the workers hash contents, so on a baseline scan, where every
file is new, the producer is orders of magnitude faster. The queue was
unbounded, so the producer queued the whole tree before the workers caught up:
about 0.63 GiB of path strings for the 5.58M files on `/data`. Memory followed
the size of the tree rather than the amount of work in progress, and the
failure was the OOM killer partway through a 20-hour run, which reports nothing.
Exit 3 (#57) covers files that could not be read, not a process that was killed.

**The decision.** Both queues take `maxsize=SCAN_QUEUE_MAXSIZE`, so `put()`
blocks the producer when the workers fall behind. The owner set the bound as
**8 MiB of memory**. A `Queue` limits items, not bytes, so the budget is
converted with the measured cost of one queued path: 122 bytes for a
67-character path, counting the `str` and its deque slot. That gives 68,759
paths, and a full queue of such paths measured 7.63 MiB. The constants are
`SCAN_QUEUE_MEMORY_BYTES` and `BYTES_PER_QUEUED_PATH` in `src/file_ops.py`, and
`reporting` imports the result, so the two scans cannot disagree.

**What was ruled out.**

- *A fixed count of a few thousand* (the first version of the PR, 4096 paths,
  about 0.5 MiB). It worked, but the number did not state what it was for. A
  budget in bytes does.
- *A true byte limit.* Exact accounting needs a `Queue` subclass that tracks the
  size of what it holds and blocks on bytes. A long path costs about one byte
  more per character, so a tree of very long paths can go past 8 MiB, but the
  error is bounded by path length, not by tree size, which is the property
  that mattered. The extra machinery was not worth it.

**Shutdown with a bounded queue.** The sentinel ordering is unchanged: the
producer puts one sentinel per worker after the last path. Those puts can block
on a full queue, and they complete because the workers keep draining until each
has taken its sentinel. `tests/test_scan_queue_bound.py` runs eight workers
against four slots to prove it, with the `timeout = 60` in `pytest.ini`
unchanged. The tests hold the workers on a gate and check the largest `qsize()`
seen. With the bound removed that check alone failed (41 and 48 against a bound
of 4), so it is known to fire.

**Not fixed here.** If the producer raises before its sentinels, the workers
wait forever. Putting the sentinels in `finally` alone would turn that hang into
a partial index reported as complete, so the fix also needs the failure
recorded in the results. Filed as #75.

**Related issues:** #67, #43, #57, #75

---

## Only regular files are read, and a symlink is never followed

**The problem.** Every action that walks a tree opened whatever `os.walk`
listed under `files`, and that list includes devices, FIFOs, sockets and
symlinks. The baseline scan of `/data` never finished. One worker read a
copied `/dev/random` in a backed-up postfix chroot for about 36 hours, because
a character device never reaches end of file. Another worker was blocked in
`open()`, which is how a FIFO with no writer behaves. A root `rsync -a` backup
recreates these files every night, so any backup volume can contain them. The
scan gave no error and wrote no summary, and the database stopped growing 12
hours before anyone looked.

**The decision.** The owner's rule: only regular files are read or recorded,
and a symlink is never followed, whatever it points at. `src/regular_files.py`
is the one definition, and the rule is enforced in three places, each with a
test that fails without it:

1. `walk_regular_files` uses `lstat` and yields only `S_ISREG` entries. It
   counts every other entry by kind, including a symlink to a directory, which
   `os.walk` lists under `dirs` and skips without any record.
2. `process_file` checks before the skip check. A symlink row recorded by an
   older version matches its stored (size, mtime) through the link, so without
   this check it would report `skipped` and keep the row.
3. `compute_md5` checks before it opens anything, opens with
   `O_NOFOLLOW | O_NONBLOCK`, and re-checks the open descriptor with `fstat`. A
   path replaced by a FIFO after the check therefore cannot block the `open()`.
   The check comes *before* the open, and not only after it, because opening a
   device can have effects of its own: a tape drive rewinds.

**A skip is not a failure, and a named path is.** A skipped entry is logged per
path and counted by kind in a second summary line, and it does not change the
exit status, because nothing that belongs in the index was missed. A
non-regular path named on the command line is different: the operator asked
for it and the scan did not cover it, so it counts as a failure (exit 3), like a
missing path.

**What each action does with an existing row.** `audit-db` removes rows whose
path is no longer a regular file, under `--dry-run`, and counts them as
`not regular` apart from deleted files. `verify-db` never writes, so it reports
such a row as unreadable and names `audit-db`. Calling it a pass would break
the three-outcome rule from #50.

**The audit had to change how it tests for "missing".** It used
`os.path.exists`, which follows symlinks and returns False for *any* error. A
recorded file under a directory the auditor could not search was therefore
removed as deleted. Only `FileNotFoundError` and `NotADirectoryError` now count
as missing. Any other error is a failure, the row is kept, and the audit exits
3. This fails closed: a row lost by mistake can only be recovered by a rescan,
while a kept row costs one more audit.

**What was ruled out.**

- *Following a symlink to a regular file.* This would record one file under
  two paths, so every symlink would appear as a duplicate of its own target,
  in a tool whose output is a list of files to delete.
- *Checking only in the consumer.* It works, but the queue would carry entries
  that are never read. Checking in the walk also counts a symlinked directory,
  which never reaches the consumer at all.
- *Relying only on `O_NONBLOCK` and `fstat`.* That would stop the hang but
  still open every device in the tree.

**Related issues:** #74, #50, #57

---

## A walk that stops early must end the scan and must be reported (#75)

**Problem.** Both producer/consumer scans (`scan_dir` in `src/file_ops.py` and
`scan_dir_report` in `src/reporting.py`) stop their workers with one sentinel
per worker. The producer put those sentinels only after the walk finished. If
the walk raised an exception partway through, no sentinel was put, every worker
waited in `queue.get()`, and the scan never returned.

**Decision.** The producer puts the sentinels in a `finally` block, so the
workers always exit. It also records the stopped walk as a failure, because a
`finally` block alone would turn the hang into a partial index reported as a
complete one, which is the problem #57 fixed. `scan` lists the directory as
`walk stopped early: <reason>` in its failure list and exits 3.
`scan_dir_report` keeps no tally, so it returns False and `main` exits 3. The
traceback is logged in both cases.

**What was ruled out.**

- *Only the `finally` block.* It stops the hang but reports exit 0 for a tree
  that was only partly walked.
- *A timeout on `queue.get()` in the workers.* A worker cannot tell a slow walk
  from a stopped one, and a scan of a large tree has long pauses between
  directories.

Each half was removed in both producers and a test failed: without the
`finally` block the test hung until pytest-timeout stopped it, and without the
recording three tests failed in about one second.

**Related issues:** #75, #57, #43

---

## The test suite must not write into the real `dist/` (#78)

**Problem.** `dist/FileManager.pyz` is the path the deployment installer
reads. The test that checks the default output path ran the real
`scripts/build-pyz.sh` with no argument and `FM_ALLOW_DIRTY=1`, so every full
test run replaced that file with a dirty build of the checked-out branch. On
2026-11-19 a run on the #75 branch replaced the #74 release bundle while it
waited for installation. The installer had no expected sha256, so it accepted
the replacement.

**Decision.** The test copies `src/` and `scripts/` into a scratch git
repository under `tmp_path`, commits the copy, and runs the copy's build script
with no argument. The script finds its project root from its own location, so
the default path resolves to the copy's `dist/`. This tests the unchanged
script, and the copy is clean, so the build no longer needs `FM_ALLOW_DIRTY`.
A session fixture in `tests/conftest.py`, `_dist_is_not_touched`, records every
file under the real `dist/` and fails the run if any was created, changed or
removed. The fixture catches any test that builds there, not only this one.

**What was ruled out.**

- *An environment variable that overrides the project root in
  `build-pyz.sh`.* It would add a setting to a script that runs before a
  root-run install, only so that a test can use it.
- *Checking the default path by reading the script text.* That tests a string,
  not where the build writes.
- *Backing up and restoring `dist/` around the test.* A test that is killed
  before the restore still loses the release bundle.

**Related issues:** #78, #54, #62

---

## A database directory that is not ready exits 5, and is never created (#69)

**Problem.** A `--db-path` whose directory did not exist failed inside sqlite3
with `unable to open database file` and a traceback that named no directory.
The run exited 1, which the contract defines as a missing or invalid argument.
The argument was well formed. The 1 was Python's status for an uncaught
exception, so the code had not chosen it.

**Decision.** `main()` checks the database's directory after the run header
and before `initialize_db`. Four cases each get a message that names the
directory: it does not exist, it is not a directory, it cannot be written when
the database file must be created, and it cannot be checked (for example, a
parent directory with no search permission). All four exit 5, a new code that
means "the environment the run needs is not there, and nothing was read or
recorded". The owner chose 5 on 2026-11-21. The messages are different
because the fixes are different. The exit code is the same because a caller
does the same thing in each case: it stops and fixes the host.

The check uses `os.stat` and catches `FileNotFoundError` and
`NotADirectoryError` as "does not exist". Any other `OSError` is "cannot
check". `os.path.isdir` was not used, because it returns False for any error,
so it reports an unsearchable parent as a missing directory.

The check tests write permission only when the database file does not exist
yet. The report actions read an existing database, and a database in a
read-only directory can be read today, so a stricter check would stop a run
that works.

**What was ruled out.**

- *Creating the directory.* The database is the index for terabytes of
  scanned data, and its location is an operational decision. A typo in a path
  must not create a directory.
- *Exit 1.* 1 tells the operator that the command line was wrong. It was not.
- *Exit 3.* 3 means that part of the tree was recorded and part was not. Here
  nothing was recorded.
- *Catching the sqlite3 error after the fact.* The error text does not say
  which directory, or whether the cause is a missing directory or a
  permission problem.

**Related issues:** #69

---

## verify-db reads the database a page at a time (#68)

**Problem.** `verify_db` read every recorded (path, md5sum) into one list, then
submitted one future per row before it collected any result. Both grew with the
database, and both reached their peak before the first file was hashed. The
ticket measured 253 bytes per row for the list, which is about 1.31 GiB for
/data. Measured under `tracemalloc` with the futures included, the old code
used about 2,000 bytes per row: 41 MB at 20,000 rows and 120 MB at 60,000.

**Decision.** Two changes, because either one alone leaves memory that grows
with the database.

- `db.iter_recorded_checksums` reads the rows in pages of `VERIFY_PAGE_SIZE`
  (10,000) with keyset pagination: each page starts after the last path of the
  page before it. Each page is one `recorded_checksums_page` call through
  `with_connection`, so the connection is closed before any row of that page
  is handled. `path` is UNIQUE and the order is by path, so the pages do not
  overlap or skip a row.
- `verify_db` keeps at most `VERIFY_IN_FLIGHT_PER_WORKER` (4) files per worker
  submitted and not yet collected. When the limit is reached, it waits for one
  to finish.

Peak memory is now about 4 MiB at 20,000, 60,000 and 200,000 rows.

A row with a NULL path cannot be reached by paging on path. Nothing in the
program writes one, but the schema allows it, and the old code reported such a
row as unreadable. So `iter_recorded_checksums` reads NULL-path rows first, in
one query of their own, when no prefix is given. Without that query the row
would be dropped with no report, which turns "could not check" into nothing.

The log line still gives the number of rows before the run starts. It now
comes from a `COUNT(*)` query, so it can differ from the number checked if a
scan writes to the database during the verify. The summary counts what was
checked.

**What was ruled out.**

- *A generator that holds one connection open for the whole run.*
  `with_connection` closes its connection before it returns, and its
  docstring forbids returning a lazy handle. One connection held for hours
  would also hold a read transaction for hours.
- *`LIMIT`/`OFFSET`.* Each page rereads every earlier row, so the total work
  grows with the square of the row count.
- *Keyset on `id`.* It does not keep the path order that a prefix-scoped run
  documents.

The pagination also makes a verify restartable from a path, which #50 deferred.
No restart option is added here.

**Related issues:** #68, #50, #10, #67

---

## A file name that is not valid UTF-8 cannot stop a run, and is listed to be renamed (#82)

**Problem.** Linux allows any bytes except `/` and NUL in a file name. Python
decodes a byte that is not valid UTF-8 with `surrogateescape`, so the byte 0x82
becomes the character U+DC82. With a UTF-8 locale, Python writes stdout in
strict mode, and such a character raises `UnicodeEncodeError`. The /data
baseline scan ran for three days, then crashed in the summary print on one
such path. The run exited 1, not 3. The summary was lost, and the 174 failed
paths were not printed. In the C locale, Python uses `surrogateescape` on
stdout, so the same scan exited 3. The fault depended on the locale of the
caller.

**Decision.** Two layers.

- `main()` sets stdout to `errors='backslashreplace'` before it prints
  anything. No output can then raise, whatever the locale and whatever path
  reaches a `print`.
- The header and the summaries of `scan`, `audit-db` and `verify-db` print a
  path through `utils.display_path`. A valid name prints unchanged. Any other
  name prints as a bash `$'...'` string that holds its exact bytes, for
  example `$'/data/caf\x82.txt'`. The owner asked for this form, because the
  operator can paste it into `mv` to rename the file.

The scan summary lists these names in their own block, before the other
failures, and does not truncate it. Each name is the shortest leading part of
the path that ends in a component that is not valid UTF-8. So a directory with
such a name is listed once, with the number of files under it, and one `mv`
fixes all of them. The other failures follow as `other failures (N):`, and that
list is still truncated at 20.

Such a file still counts as failed, and the scan exits 3. The file is not
recorded, because sqlite3 cannot bind the path (#83). The rename is the
workaround until #83 is decided.

**What was ruled out.**

- *`backslashreplace` alone.* It stops the crash, but it prints `\udc82`. That
  form is not the name of the file, and no shell command accepts it.
- *`surrogateescape` on stdout.* It writes the raw bytes back out. The run does
  not crash, but a terminal shows a replacement character, the log file holds
  bytes that are not valid UTF-8, and the operator cannot copy the name.
- *Setting the locale in the wrapper.* It fixes one caller. The bundle runs
  from cron, from `sudo` and by hand, and each has its own locale.

**Related issues:** #82, #83

---

## Which file of a duplicate group to keep (#87, #88)

**Problem.** `report-duplicates` becomes a removal script (#85): in each group
of files with the same checksum, it keeps one file and removes the others. A
wrong choice removes the copy that the operator wanted. The rule must give the
same answer on every run, and the operator must be able to predict it from the
paths.

**Decision.** `src/removal.py`, `choose_keep(paths, keep_prefix)`, a pure
function of the paths. It reads neither the database nor the disk, so each case
of the rule is a test on a list of strings.

- The paths of a group arrive sorted by path in byte order (#86). Before #86
  the order was the order SQLite returned.
- Without a keep prefix, keep the first path. But if the first path has a copy
  name, `<stem> (N).<suffix>`, and the group holds `<stem>.<suffix>`, keep that
  file. This rule is needed because a space sorts before `.`: `name (1).mp4`
  comes before `name.mp4`.
- With `--keep-path-prefix`, keep a file under the prefix. If two or more are
  under it, the rule above picks one of them, and the others are removed. If
  none is under it, the rule above applies to the whole group. Both are the
  owner's decisions (2026-12-01).
- The prefix matches whole path components: `/mnt/a/01` does not match
  `/mnt/a/010`.
- `--keep-path-prefix` takes a comma-separated list in priority order (#110).
  For each group, the first prefix that holds a file of the group decides.
  The option was an argparse `store` option until #110, so a second
  `--keep-path-prefix` replaced the first without an error. It is now an
  `append` option, and a second one exits 1 before the run header. The
  owner chose both on 2026-12-04. The priority order, and exit 1 for an empty
  prefix or one with a space at either end, were decided in the ticket.

The owner moved #87 and #88 to Ready without settling the details of the copy
name. The implementation took the proposals in the tickets: one or more digits,
an optional space before `(`, the original name in any directory of the group,
a suffix that is empty or starts with `.`, and an exact, case-sensitive match.

**What was ruled out.**

- *Scan order (row id) or the oldest mtime as "first".* The owner chose byte
  order, because the operator can predict it from the paths. Copy tools often
  keep the mtime, so the oldest file is not always the original.
- *Keep every file under the prefix.* The owner wants one file per group.
- *Remove nothing in a group with no file under the prefix.* The owner chose
  the default rule for that group.
- *A plain string prefix.* It matches a sibling volume whose name starts with
  the same characters.

**Related issues:** #85, #86, #87, #88

---

## report-duplicates prints a removal script, guarded by the kept file (#89, #90)

**Problem.** The operator uses `report-duplicates` to remove the extra copies
and get the space back. The listing left each group to be decided and typed by
hand. A script does that work, but the script is built from the database, and
the database can be weeks older than the disk.

**Decision.** The whole of stdout is a bash script, and it replaces the
listing. The owner chose this over an opt-in flag (2026-12-01): the action
stays a report, in a form that helps the operator remove the copies.

- Line 1 is `#!/bin/bash`, line 2 `export LC_ALL=C`. The run header and every
  other line that is not a command are `#` comments, so `> remove.sh` gives a
  file that bash runs.
- Each other copy is removed with `/usr/bin/rm -fv '<path>'`, the owner's form.
  The full path avoids an alias. `-v` prints `removed '<path>'` for each file
  removed, and `audit-db` reads that output (#91). `LC_ALL=C` makes that output
  the same on every machine.
- A path reaches `rm` as its exact bytes: single quotes, with `'` written as
  `'\''`, and the `$'...'` form for a name with a control character. The
  `KEEP` comment uses the same form, because a newline in a comment would make
  the rest of the name a command.
- The `rm` lines of a group run only if the kept file is still a regular file,
  not a symlink, with the size the database recorded (#90). Otherwise the
  script removes nothing in that group, writes `SKIPPED` to stderr, and exits 3
  at the end.

**What was ruled out.**

- *No guard, as in the owner's first example.* A kept file moved or deleted
  after the last scan would leave no copy at all.
- *Exists only.* It misses a kept file whose contents changed.
- *The same MD5.* It proves the contents, but it reads every kept file, and on
  the video volumes that takes hours. Size catches most changes at the cost of
  one `stat`.
- *`[ -f ]` without `[ ! -L ]`.* `-f` follows a symlink. `stat` without `-L`
  reports the length of the link, so the size test usually catches a symlink
  too, but not when that length equals the recorded size.

**Related issues:** #85, #89, #90

---

## audit-db reads the rm -v log of a removal script (#91)

**Problem.** After the operator runs a removal script (#89), the database still
holds a row for each file the script removed. The full `audit-db` finds those
rows, but it walks every recorded path, and on the video volumes that is
millions of rows. The script already knows which files it removed: `rm -v`
prints them.

**Decision.** `audit-db --removed-log <file>` (`-` reads stdin) reads that
output, decodes each path, and removes the row of each file that is gone. It
walks nothing else. `src/removed_log.py`.

- `rm -v` writes a name in bash quoting, and the form depends on the name:
  `'...'`, `"..."` for a name with `'`, and `$'...'` parts for a control
  character or, under the script's `LC_ALL=C`, for each byte that is not
  ASCII. The module has its own decoder, tested on the lines coreutils 9.4
  printed. It returns the exact bytes, decoded with `surrogateescape` as
  Python decodes a file name.
- Three outcomes for a listed path. Gone: the row is removed. Still there, or
  `lstat` failed for a reason other than "not found": a failure, the row stays,
  and the run exits 3, the same rule as the full audit (#74). No row: counted
  as `not recorded`, which is not a failure, so the same log can be given
  twice.
- A line that does not parse is a failure, never a skip. A skipped line would
  leave a row for a file that is gone, and nothing would report it.

**What was ruled out.**

- *`shlex`.* It does not read `$'...'`, so every name with a newline or, under
  `LC_ALL=C`, any non-ASCII byte would fail.
- *Trust the log and remove each listed row.* A log edited by hand, or from a
  run in another directory, would remove rows for files that exist. One
  `lstat` per line prevents that.
- *Accept `--exclude-prefix` and `--prune-missing-dirs` and ignore them.* An
  operator who gives them expects an effect. The combination exits 1.

**Related issues:** #85, #89, #91

---

## The size and mtime come from the file that was hashed (#97)

**Problem.** `store_file_info` read a file's size and mtime by path after the
hash. If the file changed during the read, the row held a checksum of the old
contents, or of a mix of old and new blocks, with the size and mtime of the
new version. The skip check compares only size and mtime, so every later
`scan` and `audit-db` skipped the file and the wrong checksum stayed. Only
`verify-db` could find it. On the host the nightly `rsync -av` into `/data/<user>`
ran during the `/data` scans, so the case was not only theoretical.

**Decision.** `hash_file` (`src/md5sum.py`) returns the checksum with the size
and mtime from the `fstat` of the open descriptor, taken before the first
read. `store_file_info` stores those and reads nothing by path. After the last
read the descriptor is checked again, and a change raises
`FileChangedWhileHashed`:

- A change of size or mtime is a write during the read.
- A change of ctime alone is a write whose mtime was set back (`touch -r`).
  A program cannot set the ctime.
- A change of ctime on a file with no link left is not a change. A rename over
  the path, or a delete, unlinks the old file and changes its ctime, but nothing
  wrote to it. The descriptor kept the old file, so its checksum, size and mtime
  agree, and the next scan sees the new file at the path. Without this, every
  file that rsync replaced during a scan would be a failure.

`FileChangedWhileHashed` is an `OSError`, so every caller that counts a read
error as a failure counts it too. `scan` lists the file and exits 3, and
nothing is stored, so the next scan reads it again. `verify-db` counts it as
unreadable, not as a mismatch: a checksum of no version is not evidence of
corruption. The stored mtime keeps the form `int(st_mtime * 1000)`, so no
existing database is rehashed.

**The rows damaged before the fix** are found by `scripts/find_damaged_rows.py`
(PR #101), agreed with the deployment operator on #97. A damaged row's file changed during
a run, so the run windows narrow the audit to one `lstat` per row: the ctime
inside a window with the size and mtime unchanged, or the stored mtime inside
a window. `--rehash` reads only the flagged files. On 2026-12-02 the `Video.db`
pass flagged no row in its five windows. A window of all of November flagged
13,848 rows, so the test can fire on that database.

**What was ruled out.**

- *Read the size and mtime by path before the hash.* The path can name a
  different file by the time it is opened. Only the descriptor names the file
  that is read.
- *Retry the hash until two reads agree.* A file that is written steadily, such
  as a log, would keep a worker busy. One failure, and a read on the next scan,
  is bounded.
- *Treat a rename over the path as a failure.* Correct but noisy: the checksum
  of the old file is consistent, and the next scan records the new one.
- *Store the ctime.* It would let a later scan detect such a change, but it
  changes the schema and the skip check of every existing database.

**Related issues:** #97

---

## The removal script tests each copy before it removes it (#100)

**The problem.** The removal script from `report-duplicates` tested only the
kept file (#90). A copy that was edited, appended to or replaced after the scan
was removed on the strength of a checksum that no longer described it, and its
new data was lost.

**The decision.** The script starts with one bash function,
`unchanged PATH SIZE MTIME_MS`. It passes only a regular file, not a symlink,
with the recorded size and an mtime within 1 ms of the recorded one. The
script tests every file with it:

- A kept file that fails skips its whole group, as before. It now also fails
  on a new mtime with the same size, because then the copies hold the only old
  version.
- A copy that fails is kept and reported on stderr, and the script exits 3.
  The other copies of the group are still removed.
- A copy that is already gone is passed over without a message, so the same
  script can run twice and the second run exits 0.

The 1 ms allowance is needed because the two sides round differently. The scan
stores `int(st_mtime * 1000)` from a float, and GNU `stat -c %.3Y` truncates.
Measured with coreutils 9.4: an mtime of `.123999999` is stored as `124` and
printed as `.123`. Without the allowance, unchanged copies were skipped at
random.

**What was ruled out.**

- *Read each copy again and compare the checksum.* It catches every change,
  but it reads every copy in full before it removes it, and the script is plain
  bash with no access to the database. It stays a job for `verify-db`.
- *Skip the whole group when a copy fails.* The other copies still match the
  kept file, and keeping them leaves duplicates for no reason.
- *An exact mtime match.* It skips unchanged copies whenever the float rounds
  up, as measured above.

**The limits.** A row damaged by the #97 bug passes the test, because its size
and mtime match the disk. A file whose size and mtime were both put back after
a change also passes. Only reading the file again catches those cases.

**Related issues:** #100

---

## Every action that compares checksums requires --min-size (#104, #105, #106)

**The problem.** Every empty file has the same MD5,
`d41d8cd98f00b204e9800998ecf8427e`. Nothing treated a size of 0 differently, so
`report-duplicates` put every empty file in one group, and its removal script
deleted all of them but one. An empty file usually matters for its name and
place: `__init__.py`, `.gitkeep`, lock files, `.nomedia`. The #100 check does
not stop this, because an unchanged empty file passes it. Four other actions
gave the same wrong answer: `scan-unique-files` called an empty file "not
unique", `compare-directories` did not list it as unique to its tree, and
`check-file` and `scan-dir-report` listed every empty file as its duplicate.

**The decision (owner, 2026-12-03).** The six actions that compare checksums
take `--min-size N`, and the option is required, with no default. Each run
states its choice, and a wrapper written before the option exits 1 instead of
running with a value nobody chose. Every other action refuses the option,
because an option that is accepted and ignored looks as if it had an effect.

- `size_condition` in `db.py` is the one SQL filter. With 0 it adds no
  condition, so `--min-size 0` reads exactly the rows it read before. Above 0,
  a row of unknown size is left out, because these reports decide copies and
  deletions.
- `scan` does not read or record a file below the floor, and deletes the row
  that such a file already has. A row left behind keeps a checksum the file no
  longer has: `audit-db` keeps it because the file exists, and
  `report-duplicates` reports it. Because a scan visits every file of its tree,
  the first scan with a floor removes the tree's rows below it, so `audit-db`
  needs no new option.
- Every action prints how many files it left out, so a report that left files
  out does not look complete.

**What was ruled out.**

- *A default of 1.* It is safe for `report-duplicates`, but the owner chose a
  required option, so that a tree that wants empty files indexed says so.
- *Skip below the floor in `scan` without deleting the row.* It leaves the
  stale row described above.
- *A floor in `audit-db`.* The scan already removes the rows of each tree it
  visits.

**The limits.** `audit-db` rehashes a changed file with no floor, so a file
that shrank below a tree's floor gets a row again until the next scan of that
tree removes it. A file that grows past the floor after the size test is
recorded by the next scan.

**Related issues:** #104, #105, #106

---

## Filter rules decide which files a removal script keeps (#108)

**Problem.** The removal script kept one file of each group and removed the
others. Some groups hold files that must all stay. A DVD folder is the common
case: each `.IFO` file has a `.BUP` backup with the same bytes, so every DVD
folder makes a group, and the script removed half of each pair. In one real
database, 614 files in DVD folders were in 122 groups. The owner also needs
the opposite case: keep one disc folder complete, and remove a second copy of
it from another place. A keep prefix cannot express either case.

**Decision.** `report-duplicates` takes filter rules in the syntax of rsync,
so the operator does not learn a new syntax (owner, 2026-12-04). `-` leaves a
file out of every group, `+` treats it normally, `P` protects it, and `R`
makes it removable. The first rule that matches the file, or a directory above
it, decides. `src/filter_rules.py` holds the rules as pure functions of the
path. `--filter`, `--exclude`, `--include` and `--filter-from` append to one
list, so their order on the command line is the order of the rules.

- If any rule is a `P` rule, a group keeps every protected file and removes
  the rest. A group with no protected file removes nothing (owner,
  2026-12-04). So does a group in which every file is protected.
- If no rule is a `P` rule, the `-` rules only take files out of their groups,
  and the keep rule of #87 chooses among the rest (owner, 2026-12-06). A plain
  `--exclude` is then useful on its own.
- `--keep-path-prefix` with a filter rule exits 1, because the two choose the
  kept file in different ways. `P PREFIX/` does the same work (owner,
  2026-12-06).
- The script tests every protected file before it removes anything in the
  group, as it tested the one kept file (#90).
- The header lists each rule with the number of recorded files it decides.
  The count reads every row of the database a page at a time, not only the
  rows in groups, so a 0 means that no recorded file matches (owner,
  2026-12-06). It is a second pass over the database.

**Where it differs from rsync.** rsync walks the tree from the top, so a rule
that matches a directory is tested before any rule on a path below it. Here the
order of the rules decides. The owner's example needs this: `R /b/Disc2/`
comes before `P VIDEO_RM/`, and it must win for `/b/Disc2/VIDEO_RM/x.IFO`. A
leading `/` anchors at the root of the file system, because the database has
no transfer root.

**The directory cache.** A file is tested against each rule, and each
directory above it is tested once and cached. The rows come sorted by path,
so a cache of 4,096 directories holds the ones in use. A test compares the
cached classifier, with a cache of one entry, against a direct test of every
rule on 500 random paths.

**What was ruled out.**

- *A rule by file suffix.* Of the 122 DVD groups, 17 are `.VOB` files: title
  files with the same contents, and files that match one on another disc.
- *Keep one file when no file is protected.* The owner chose to remove
  nothing, so a group outside every rule waits for a rule.
- *A guard that skips the root directory `/`.* A pattern that matches `/`
  also matches every directory one level below it, so the guard changed no
  result, and no test could fail without it. It was removed.

**Related issues:** #108, #109, #87, #90, #110

---

## verify-db records its state in a column of `files` (#121)

**Problem.** A verify that runs in slices over many nights (#119) must know
which rows were verified and when. FileManager recorded no verify time, so a
run could not continue where the last one stopped. But `verify-db` must never
write the baseline: a verify that repaired a stored checksum on a mismatch
would destroy the evidence and pass on its second run (#50).

**Decision.** One column on `files`, `last_verified INTEGER`, with three kinds
of value. A time in milliseconds since the epoch means the last read matched.
-1 means the last read failed: a mismatch, or a file that could not be read.
NULL means not yet verified: the row was never read, or it changed after the
read. The owner decided on 2026-12-07 that state about a file goes in the
file's row, unless there is a strong case otherwise, and that a failure is -1
and not NULL, because NULL says "not yet".

- The column is not the baseline. A verify writes only `last_verified`, never
  `md5sum`, `size`, `last_modified` or `path`.
- A result is written only if `files` still holds the path with the checksum
  that was verified (`WHERE path = ? AND md5sum IS ?`). A scan that rehashed
  the file during the verify has already cleared the column, and the verify
  must not record a pass for a checksum it did not read.
- A trigger sets the column to NULL when `md5sum`, `size`, `last_modified` or
  `path` changes. It is in the schema, so every writer obeys it, including an
  older bundle, which knows nothing of the column.
- The index is on `last_verified` only. The row id is the tie-break, and SQLite
  keeps the row id in every index, so the index does not store the path again.
- The results are written in batches of 1,000, in one transaction each. One
  commit per file costs about 9 ms (#98). The results of the files that
  finished are written when the run fails.
- The column, the trigger and the index are part of schema version 1, which
  `initialize_db` migrates to before every action (see the next entry).

**What was ruled out.**

- *A separate table, `verify_state(path, last_verified, last_result)`.* This
  was the first version (PR #127). It stored each path twice more, in its
  primary key and in its ordering index, and it needed a delete trigger or it
  kept rows for files that were gone. Its reason, that a verify then never
  writes `files`, protected the table and not the baseline columns. The owner
  replaced it with the column.
- *NULL for a failure.* The first version of the column used NULL for both
  "not yet" and "failed". The report could not count failures, and a failed
  row came early in the order only because of the row id order.
- *A second column for the outcome.* -1 carries the failure in the same
  column. Whether it was a mismatch or an unreadable file is in the run's
  output and in `runs` (#124). The time of the failure is not kept.
- *Clearing the column in `store_file_info`.* An older bundle writes `files`
  too, and only a trigger in the schema reaches it.

**Related issues:** #121, #119, #50, #98, #127

---

## A schema version, checked and migrated before every action (#121)

**Problem.** The schema grew in #121, #123 and #124, and each new table or
column was created by the first action that wrote it. Every reader then had to
check whether a table or column existed and act as if it were empty. That
was one code path per missing object per reader, and nothing told an operator
which schema a database had. An older bundle that met a schema it did not know
could not tell either.

**Decision.** The owner decided on 2026-12-07 that a database check and
migration runs before anything else. `initialize_db`, which every action runs
after the header and the directory check of #69, does it.

- The version is `PRAGMA user_version`. Version 0 is every database made
  before the version existed. Version 1 is `files` with `last_verified`, its
  trigger and its index, `scan_state` and `runs`.
- `MIGRATIONS[n]` takes a database from version n - 1 to n. Each step can run
  twice without harm, because version 0 covers databases from several commits
  of `main`: some have `scan_state` and `runs`, some have the `verify_state`
  table of PR #127, and some have the column already. The `verify_state`
  rows are copied into `last_verified` (a match keeps its time, a failure
  becomes -1), and the table is dropped.
- All the steps and the new version are one `BEGIN IMMEDIATE` transaction. A
  failed step rolls back everything, and a second process waits for the lock
  and finds nothing to do.
- A database at the current version is not written, so a report on a database
  its user cannot write still runs.
- The owner decided two refusals, both exit 5, which already meant "the
  database cannot be used where it is" (#69). A newer version than this build
  knows: an older build cannot know what a newer schema requires of its
  writers. An older version that this user cannot write: the message names
  every condition that holds (the file is not writable, with its owner and
  mode; the directory does not accept new files, which SQLite needs for its
  journal; the file system is read-only). If none of them holds and SQLite
  still refuses, its message is quoted.
- The run prints one line before a migration and one after, on stdout, because
  building the index of a large table takes time. Creating a new database
  prints nothing.

**What was ruled out.**

- *Read-only actions on an older schema without migrating.* This was the rule
  before. It kept a branch in every reader for each missing object.
- *Warning and continuing on a newer schema.* Safe only while every migration
  adds and never changes.
- *A separate `migrate-db` action.* The check must run before every action
  anyway, and any action run once by a user who can write migrates the
  database.

**Related issues:** #121, #69, #123, #124

---

## verify-db works oldest first and stops at a time budget (#122)

**Problem.** A full verify of one database takes one to several days, and the
operator can give it a window of 4 to 6 hours a night (#119). A run stopped
from outside, for example by `timeout`, ended with no summary, and the next
run started again at the first path.

**Decision.** `--max-runtime DURATION`, and an order that puts the oldest
work first, so repeated runs cover every row in scope with no state outside
the database.

- The order is: rows whose last read failed (`last_verified` -1) by row id,
  then rows not yet verified (NULL) by row id, then the oldest match, with the
  row id as the tie-break. The #121 rule says that a failure stays first in
  line until a read matches. This tells the operator early whether a failure
  is still there.
- A row that matched at or after the run's start is left out of the run. Each
  verified row moves to the end of the order, and without this filter a run
  would read it again. A row that fails becomes -1, but the run has already
  passed it: either the -1 group is done, or the row's id is behind the page.
- The times are whole milliseconds, so the run's start is one millisecond
  after the latest time already recorded when the clock says less, and every
  time the run records is at or after its start. Without this, a run that
  started in the millisecond the last run ended left out the rows that run
  matched, and a clock set back did the same. CI found it on PR #131; the
  defect was on `main` from PR #128. The bytes of a run are counted from this
  start, not from the time `main` read before the run.
  The pages are keyset pages: by id for the -1 and the NULL rows, and by
  (last_verified, id) for the matches, all through the index on
  `last_verified`.
- The run asks `RunControl.reason` before it takes each file. On a stop it
  cancels the futures that have not started, finishes the files being read,
  and records them. A cancelled future is not a result: counting it as
  unreadable would make every stop exit 3.
- SIGTERM and SIGINT stop the run the same way. The first signal puts the
  previous handlers back, so a second signal acts as it did before.
- Exit 6 for a stop. Not 0, because a partial run is not a pass. Not 3,
  because every file the run took was read. A mismatch (4) and an unreadable
  file (3) win over it.
- The summary gives the rows in scope with no match recorded since the run
  started. That is one count over the scope at the end of the run.

**What was ruled out.**

- *Interrupting the files being read.* A large video can take minutes, and a
  run can overrun its budget by that much. A half-read file has no outcome,
  and the operator's window has slack.
- *Rows by path.* The first version ordered the rows never verified by path.
  That needs the path in the index, and the path is the largest field.
- *Never-verified rows before failed rows.* The ticket put never-verified rows
  first. The #121 rule says that a failed row stays first in line, and the
  failed rows are few.
- *A resume point kept as a path.* The order moves as rows are verified, so a
  position in it would go stale. The verify state is the resume point.

**Related issues:** #122, #121, #119

---

## scan stops at a time budget and resumes its walk (#123)

**Problem.** A scan walks every directory even when no file changed: the skip
check saves the hash, not the walk. A walk of about 21 million files takes more
than 40 minutes before any hash, and a first scan of a large tree takes days.
A scan stopped from outside began its walk again at the top.

**Decision.** `scan --max-runtime`, with the stop rules of #122, and a
checkpoint that the next scan of the same paths resumes from.

- The walk is in a fixed order: in each directory, the files by name, then
  the subdirectories by name. `walk_key` gives each path its place in that
  order, so a stored path means the same place on the next run.
- A worker takes a path from the queue and decides whether to read it under
  one lock. The queue is in walk order, so the files read are a run from the
  start of the walk with no gap, and the last file taken is the checkpoint.
  Without the lock, a worker could take a file, another could take and read
  the next one, and the first could then drop its file after the stop: a gap
  that no checkpoint can describe. A file taken after the stop is left
  unread, so a stop does not wait for the queue, which holds up to 68,759
  paths, to drain.
- The producer also stops walking, so a stopped scan does not walk the rest
  of the tree only to leave it unread.
- The checkpoint is a row of `scan_state`, keyed by the exact comma-separated
  list of paths: the index of the path being walked and the last file taken.
  A scan given another list starts at the top. A scan that reaches the end of
  the last path deletes the row, so the next scan starts again at the top.
- A resumed walk does not enter a directory whose whole subtree comes before
  the checkpoint, so the walk to the resume point lists only the directories
  on its path.
- Exit 6, as for `verify-db`. A failure (3) wins.

**The limits.** A file created before the resume point is found by the next
full pass, and the summary says so. The producer checks the stop once per
file, so a long walk through directories with no regular file does not stop
until it reaches one. `scan` has no whole-tree step: the deletion of a row
below `--min-size` happens per file, so a stopped scan deletes no row of a
file it did not reach.

**What was ruled out.**

- *Draining the queue on a stop.* Up to 68,759 queued paths could take hours
  to hash on a first scan.
- *A checkpoint per worker.* Workers finish out of order, so the furthest
  file finished says nothing about the files before it.

**Related issues:** #123, #122, #119, #67

---

## Each run is recorded, and report-verify-status reads the records (#124)

**Problem.** When the verify runs in slices over many nights (#119), the
operator must be able to ask at any time how much of a database was verified
in the last days, which directories are oldest, and whether last night's run
used its budget or failed. The answers were in the log of each run, if the
log survived.

**Decision.** A `runs` table, and a report action that reads it with the
verify state and the scan checkpoints.

- A run of `scan` or `verify-db` writes its row when it starts and completes
  it when it ends: the scope, the budget, how it ended (`complete`,
  `time budget`, `signal` or `error`), the files and bytes read, the counts,
  and where a stopped scan resumes. A row with no end is a run that did not
  finish. An exception records `error` and is raised again.
- The bytes of a verify run are the recorded sizes of the rows it matched,
  read from `last_verified` after the run. A mismatched file is read but not
  counted. The bytes of a scan run are the
  sizes of the files it hashed.
- `report-verify-status` groups the rows by their first `--depth`
  directories, or takes `--prefix` as one group. For each group: rows, bytes,
  rows not yet verified, rows whose last read failed, and the oldest and
  newest match. Whether a failure was a mismatch or an unreadable file is
  counted for each run in `runs`. The total line adds up the groups, so it equals the files
  table in scope, and a wrapper needs no SQL of its own to size a run.
- It then lists each list of scan paths with its last complete walk and the
  checkpoint of an unfinished walk, and the last `--runs` runs.
- The report reads only the database. The schema check that runs before
  every action (#121) gives it the current schema, so it needs no branch for a
  missing table or column.

**A name that is not valid UTF-8.** sqlite3 cannot bind such a name as text
(#83). The scan checkpoint of #123 and the run record store a path as its
bytes (`os.fsencode`) and decode it when read. Before this, a stopped scan
whose last file had such a name failed when it saved its checkpoint. These
columns are not `files.path`, so #83 is not changed.

**What was ruled out.**

- *Grouping by top-level directory only.* The ticket asked for it when no
  prefix is given. On most machines every path is under one or two top-level
  directories, so `--depth` (default 1) lets the operator group by disk.
- *Writing the run record only at the end.* A run killed with SIGKILL would
  leave no trace.

**Related issues:** #124, #119, #121, #122, #123, #83


---

## report-duplicate-sizes counts the copies, and the removal script ends with the same totals (#134)

**The problem.** `report-duplicate-sizes` printed one figure, the reclaimable
size rounded to MB, GB or TB, in units of 1024 that it named as units of 1000.
It did not say how many duplicate files there are. Its query grouped by
`md5sum`, and GROUP BY puts every NULL `md5sum` in one group, so rows that
were never hashed were counted as copies of each other. The removal script
from `report-duplicates` never grouped them, because `md5sum IN (...)` is
never true for NULL, so the two reports disagreed.

**The decision.**

- The report gives the number of groups, the number of copies (every file of
  a group but one), the reclaimable bytes exactly and in MiB, GiB or TiB, the
  number of copies that are empty files, and, when it is not zero, the number
  of copies with no recorded size. A row with no checksum is in no group.
- The report applies no keep rule, filter, `--prefix` or `--min-size`. It is
  the most that a removal script can remove. `--min-size` is neither required
  nor accepted (owner, 2026-12-11). The empty-copies line gives the number that
  `--min-size 1` would leave out, so the report needs no option.
- The removal script ends with the same lines, each a comment (owner,
  2026-12-11), after its own summary line, which counts only what that script
  removes. The two can differ, and the manual says so.
- `duplicate_size_lines` in `src/reporting.py` builds the lines once, for both.

**What was ruled out.**

- *Requiring `--min-size`, as the six actions of #104 do.* The owner decided
  against it. An empty copy adds no bytes, and its own line gives the count.
- *A `--summary` option on `report-duplicates`.* The owner chose to extend
  `report-duplicate-sizes` and to add its lines to the end of the script.

**Related issues:** #134, #4, #22, #104

---

## move-tree rewrites the paths of a tree that moved (#137)

**The problem.** Video trees move between external volumes with the same
subtree below them, and mount points move. After a move, every row under the
old path names a file that is gone. The only remedy was `audit-db`, which
removes those rows, and a new `scan`, which rehashes every file. On large
trees on mechanical or USB-attached disks that rehash takes days, and the
contents did not change.

**The decision.** A new action, `move-tree --from OLD --to NEW`, replaces the
leading `OLD` of every path under `OLD/` with `NEW` and changes nothing else in
the row. The owner decided four points on 2026-12-11:

- It only reports unless `--apply` is given. A mistake in `--to` costs nothing
  until the operator has read the report.
- It keeps `last_verified`. The schema trigger `last_verified_on_change`
  clears it on any change of `path`, so `db.move_tree` saves the values and
  writes them back in the same transaction. An update of `last_verified`
  alone does not fire the trigger. The contents did not change, so the last
  match still holds.
- It checks each new path with `lstat` (a regular file, the recorded size, an
  mtime within 1 ms) and lists every problem, but moves the rows anyway.
  `audit-db` finds those rows later. The check reads no contents.
- `scan_state` and `runs` keep the old paths. `runs` is history. A checkpoint
  is keyed by the exact path list of its scan, so a scan of the new path
  starts a new walk and never uses the old checkpoint.

A new path that is already recorded stops the move, because `path` is UNIQUE.
The check runs before the report and again inside the one transaction
(`BEGIN IMMEDIATE`), so a row recorded in between cannot make the move fail
halfway. The match is `substr(path, 1, n) = OLD || '/'`: the `/` keeps
`/a/Video` from taking `/a/VideoX`, and `LIKE` is not used because `_` and `%`
are wildcards in it and it ignores case (#96). The two paths must be absolute
and normalized, and neither may be inside the other, so no moved path can land
on another moved path. Exit 3 on a conflict or a file problem.

**What was ruled out.**

- *Refusing the move on a file problem.* Offered with an `--allow-missing`
  override; the owner chose to list and move.
- *Moving the checkpoints too.* A stopped scan of the old path would resume as
  a scan of the new path, but the owner kept both tables as they are.
- *A backup copy before the move.* The one-off script for the first Video move
  made one. The action relies on the dry run and the single transaction.

**Related issues:** #137, #96, #121, #123, #124

---

## scan reads filter rules as rsync's walk does (#109)

**The problem.** `scan` indexed every regular file under the paths it was
given. Some trees hold files that must never be indexed: a browser profile's
site storage changes all day, so a full verify of a 16 M row database found
thousands of rows that no longer matched, all of them such state. A wrapper
could leave out only a whole top-level directory, and the downstream need was
finer: index an application's settings files and nothing else in its tree.

**The decision.** `scan` takes the filter options of #108 (`--filter`,
`--exclude`, `--include`, `--filter-from`), with the same parser and pattern
syntax, but it reads the rules in a different way (owner, 2026-12-11).
`WalkFilter` tests them as rsync does during its walk: a directory is tested
on its own path when the walk reaches it, and a `-` match keeps the walk out
of it; a file is tested on its own path. A rule that matches a directory does
not decide the files below it. So the downstream shape works as written:

    + /<home>/<app>/<profiles>/profiles.ini
    + /<home>/<app>/<profiles>/*/prefs.js
    + */
    - /<home>/<app>/**

`+ */` lets the walk enter every directory, the `+` file rules keep the
settings files, and the closing `-` leaves out every other file.

Only `-` and `+` rules: `scan` removes no file, so `P` and `R` exit 1 before
the run header. The path given and a file named on the command line are not
tested. The rows already recorded under an excluded path are left in the
database and counted in the summary (owner, 2026-12-11), so a mistyped rule
cannot delete a tree of rows. `audit-db` does not remove them either, because
the files still exist; `remove-record --regex` removes them on purpose.

**What was ruled out.**

- *One matcher for both actions.* The ticket first asked for it. Under the
  #108 matcher the first rule that matches the file or any directory above it
  decides, so `+ */` matches every directory and keeps every file: the
  downstream rules would have indexed the whole application tree. The owner
  kept #108 unchanged for `report-duplicates`, whose `R /b/Disc2/` before
  `P VIDEO_RM/` example depends on rule order, and gave `scan` the rsync
  reading. The manual says the same rule file is read two ways.
- *Deleting the rows of excluded paths, as `--min-size` does.* A wrong rule
  would delete rows that come back only with a full rehash.

**Related issues:** #109, #108, #120
