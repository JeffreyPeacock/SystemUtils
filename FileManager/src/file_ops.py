import logging
import os
import stat
import threading
import time
from concurrent.futures import (
    ALL_COMPLETED, FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait,
)
from queue import Queue

from src.db import (
    store_file_info, check_for_duplicates, get_file_info,
    count_not_verified_since, count_paths_with_prefix, latest_match,
    iter_verify_order, record_verify_results,
)
# The module, not the name: tests/test_removal_function_names.py requires that
# no removal function is reachable as an attribute of this module (#7).
from src import db as _db
from src.md5sum import compute_md5, hash_file
from src.utils import display_path, is_valid_utf8, name_to_rename, shell_quoted
from src.regular_files import (
    ExcludedEntries, NotARegularFile, SkippedEntries, file_kind,
    require_regular_file,
    walk_regular_files,
)

# How many failed paths a summary prints before it gives a count instead. Every
# failure is logged individually regardless; this bounds only the final block,
# because a scan of millions of files on a failing disk should not bury the
# counts under its own error list.
MAX_FAILURES_LISTED = 20

# The most paths a scan's producer may hold queued ahead of its consumers (#67).
# The producer only reads metadata and the consumers hash contents, so on a
# baseline scan an unbounded queue grew to the whole tree -- about 0.63 GiB of
# path strings for 5.58M files -- before the first worker caught up. With a
# bound, `put()` blocks the producer instead, and memory follows the number of
# workers rather than the size of the tree.
#
# The bound is a memory budget, converted to a path count. A Queue limits
# items, not bytes, so the conversion uses the measured cost of one queued
# path: 122 bytes for a 67-character path, counting the str object and its
# deque slot (#67). A longer path costs about one byte more per character, so
# a tree of very long paths can go somewhat past the budget; it is a size to
# aim at, not a hard ceiling.
#
# Shutdown still works with the bound in place: the producer puts its one
# sentinel per worker after the last path, and the workers keep draining the
# queue until each has taken its sentinel, so those puts can block but always
# complete -- including when there are more workers than slots.
SCAN_QUEUE_MEMORY_BYTES = 8 * 1024 * 1024
BYTES_PER_QUEUED_PATH = 122
SCAN_QUEUE_MAXSIZE = SCAN_QUEUE_MEMORY_BYTES // BYTES_PER_QUEUED_PATH  # 68,759

# The most files verify-db has submitted to its pool and not yet collected, per
# worker (#68). Before #68 it submitted one future per recorded row before
# collecting any, so the futures grew with the database as the row list did.
# A few per worker keeps every worker busy while one result is collected.
VERIFY_IN_FLIGHT_PER_WORKER = 4

# How many verify results are written in one transaction (#121). One commit per
# file would cost about 9 ms each (#98), which is hours on millions of rows. A
# run that dies loses at most this many results, and those rows are verified
# again by the next run.
VERIFY_STATE_BATCH = 1000

# What `process_file` returns for a file smaller than `--min-size` (#105): not
# read, and either it had no row, or its row was deleted.
BELOW_MIN_SIZE = 'below_min_size'
REMOVED_BELOW_MIN_SIZE = 'removed_below_min_size'


class ScanTally:
    """What a scan did, and what it could not do.

    A scan used to report nothing but a stream of per-file log lines and exit 0,
    so a run that could not read part of the tree was indistinguishable from a
    complete one -- and the database looks the same whether a file was absent
    from the tree or merely unreadable (#57). Counting is therefore not
    presentation: it is the only record that a gap exists.

    Mutated from every consumer thread, so each update takes the lock. The
    counts are read only after the workers have been joined.
    """

    def __init__(self, min_size=0, walk_filter=None):
        self._lock = threading.Lock()
        # `scan` filter rules (#109), carried here for the same reason as
        # min_size. What they left out is counted in `excluded`, and the
        # rows already recorded under it, which the scan leaves, in
        # `left_rows` (set by main after the walk).
        self.walk_filter = walk_filter
        self.excluded = ExcludedEntries()
        self.left_rows = None
        # `scan --min-size` (#105). Carried on the tally because the tally
        # already reaches every worker; 0 records every regular file.
        self.min_size = min_size
        self.hashed = 0
        self.skipped = 0
        # Files smaller than min_size: not read and not recorded. Not a
        # failure. A row that such a file already had is deleted, and counted
        # apart, because that is a change to the database.
        self.below_min_size = 0
        self.removed_below_min_size = 0
        self.failed = 0
        self.failures = []
        # Entries that are not regular files: skipped, logged and counted by
        # kind (#74). Not a failure -- nothing that belongs in the index was
        # missed -- so they do not change the exit status.
        self.not_regular = SkippedEntries()
        # #123: why the scan stopped early (a run_control STOP_* value) and
        # the words for it; the last file it took, in walk order; and where
        # this scan resumed, if it did.
        self.stopped = None
        self.stop_description = None
        self.last_taken = None
        self.resumed_after = None
        # #124: the bytes of the files hashed, for the run record.
        self.bytes_hashed = 0

    def record_bytes(self, size):
        with self._lock:
            self.bytes_hashed += size

    def note_stop(self, control):
        """Record that `control` stopped the scan, once."""
        with self._lock:
            if self.stopped is None:
                self.stopped = control.reason
                self.stop_description = control.describe()

    def record_hashed(self):
        with self._lock:
            self.hashed += 1

    def record_skipped(self):
        with self._lock:
            self.skipped += 1

    def record_failure(self, path, error):
        """Note that `path` could not be read, and why."""
        with self._lock:
            self.failed += 1
            self.failures.append((path, str(error)))

    def record_not_regular(self, path, kind):
        self.not_regular.record(path, kind)

    def record_outcome(self, outcome):
        if outcome == 'skipped':
            self.record_skipped()
        elif outcome in (BELOW_MIN_SIZE, REMOVED_BELOW_MIN_SIZE):
            with self._lock:
                self.below_min_size += 1
                if outcome == REMOVED_BELOW_MIN_SIZE:
                    self.removed_below_min_size += 1
        else:
            self.record_hashed()

    @property
    def checked(self):
        return self.hashed + self.skipped

    def summary_lines(self):
        """The report a human or a log reader sees, newest fact last."""
        state = (f"scan {self.stop_description}" if self.stopped
                 else "scan complete")
        lines = [
            f"{state}: {self.hashed} hashed, "
            f"{self.skipped} skipped unchanged, {self.failed} failed"
        ]
        if self.resumed_after is not None:
            lines.append(
                f"resumed after {display_path(self.resumed_after)}; a file "
                f"added before that point is found by the next full pass")
        if self.stopped:
            where = (display_path(self.last_taken) if self.last_taken
                     else "the start of the walk")
            lines.append(f"the next scan of the same paths continues after "
                         f"{where}")
        if self.min_size > 0:
            lines.append(
                f"skipped {self.below_min_size} below min size "
                f"({self.min_size} bytes), not read; "
                f"removed {self.removed_below_min_size} row(s) below min size"
            )
        if self.walk_filter is not None:
            lines.append(
                f"skipped {len(self.excluded.files)} excluded file(s) and "
                f"{len(self.excluded.directories)} excluded director(ies), "
                f"not read")
            if self.left_rows is not None:
                lines.append(
                    f"left {self.left_rows} recorded row(s) under excluded "
                    f"paths; scan does not delete them")
        not_regular = self.not_regular.summary_line()
        if not_regular:
            lines.append(not_regular)
        mounts = self.not_regular.mount_line()
        if mounts:
            lines.append(mounts)
        # A name that is not valid UTF-8 fails before it is read: neither print()
        # nor sqlite3 can encode it (#82, #83). The operator's fix is to rename
        # it, so those names get their own list, in a form `mv` accepts, and
        # are not mixed into the read failures. The list is never truncated:
        # it is the list of things to rename, and one directory stands for
        # every file under it.
        bad = [(path, error) for path, error in self.failures
               if not is_valid_utf8(path)]
        other = [(path, error) for path, error in self.failures
                 if is_valid_utf8(path)]
        if bad:
            files_under = {}
            for path, _ in bad:
                name = name_to_rename(path)
                files_under[name] = files_under.get(name, 0) + 1
            lines.append(
                f"names not valid UTF-8 ({len(files_under)}), so "
                f"{len(bad)} file(s) were not recorded; rename these to "
                f"record them:"
            )
            for name, count in files_under.items():
                lines.append(f"  {shell_quoted(name)}"
                             + (f"  ({count} files)" if count > 1 else ""))
        if other:
            shown = other[:MAX_FAILURES_LISTED]
            label = "other failures" if bad else "failed"
            lines.append(f"{label} ({len(other)}):")
            lines.extend(f"  {path}: {error}" for path, error in shown)
            remaining = len(other) - len(shown)
            if remaining:
                lines.append(
                    f"  ... and {remaining} more; every one is on an ERROR line "
                    f"in this run's log"
                )
        return lines


def scan(path, db_path, num_threads, tally=None, control=None,
         resume_after=None):
    """Scan one directory or file, recording outcomes into `tally`.

    Returns:
        ScanTally: the tally passed in, or a fresh one. Callers must read
            `tally.failed` -- a scan that could not read part of the tree
            returns normally, and the exit status is the caller's job (#57).

    `control` and `resume_after` are #123: the scan stops when `control`
    says so, and a directory walk starts after `resume_after`.
    """
    tally = tally if tally is not None else ScanTally()
    # lstat, not isdir/isfile: those follow a symlink, and a symlink is never
    # followed (#74) -- not even one named on the command line.
    try:
        mode = os.lstat(path).st_mode
    except OSError:
        mode = None
    if mode is not None and stat.S_ISDIR(mode):
        scan_dir(path, db_path, num_threads, tally, control, resume_after)
    elif mode is not None and stat.S_ISREG(mode):
        if control is not None and control.reason:
            tally.note_stop(control)
            return tally
        scan_file(path, db_path, tally)
        tally.last_taken = path
    elif mode is None:
        # Not a warning. A path given on the command line that is neither a
        # file nor a directory means the scan did not cover what it was asked
        # to cover, which is the same kind of gap as an unreadable file.
        logging.error(f"Invalid path: {path}")
        tally.record_failure(path, "not a file or directory")
    else:
        # A failure, not a skip, for the same reason: the operator named this
        # path, and the scan did not cover it.
        kind = file_kind(mode)
        logging.error(f"Not scanned: {path} is a {kind}, not a regular file or directory")
        tally.record_failure(path, f"not a regular file or directory ({kind})")
    return tally


def _scan_one(file_path, db_path, tally):
    """Scan one path into `tally`: hashed, skipped, not regular, or failed."""
    try:
        outcome = process_file(file_path, db_path, tally.min_size)
        tally.record_outcome(outcome)
        if outcome == 'hashed':
            # The size stored with the checksum, from the descriptor that
            # was hashed (#97), for the run record (#124).
            info = get_file_info(db_path, file_path)
            if info:
                tally.record_bytes(info[0] or 0)
    except NotARegularFile as e:
        tally.record_not_regular(e.path, e.kind)
    except Exception as e:
        logging.error(f"Error processing file {file_path}: {e}")
        tally.record_failure(file_path, e)


def scan_file(path, db_path, tally=None):
    tally = tally if tally is not None else ScanTally()
    _scan_one(path, db_path, tally)
    return tally

def scan_dir(path, db_path, num_threads, tally=None, control=None,
             resume_after=None):
    """Scan the tree under `path`, with one producer walking it and
    `num_threads` workers reading the files.

    With `control` (#123), the scan stops when it says so: the producer puts
    no more paths, and a worker that takes a path after the stop leaves it
    unread. A worker takes a path and decides whether to read it under one
    lock, so the files read are always a run from the start of the walk
    order with no gap, and `tally.last_taken` is the last of them. The next
    scan resumes after that path.
    """
    tally = tally if tally is not None else ScanTally()
    file_queue = Queue(maxsize=SCAN_QUEUE_MAXSIZE)
    take_lock = threading.Lock()

    def producer():
        # Only regular files reach the queue; every other entry is counted
        # into the tally by the walk itself (#74).
        #
        # The sentinels go in `finally` so that every worker exits whatever
        # the walk does; without them each worker waits in get() forever and
        # the scan never returns (#75). That alone would hide the failure --
        # the scan would return normally after walking part of the tree and
        # report it as complete -- so the stopped walk is also recorded as a
        # failure, which makes `scan` exit 3 (#57).
        try:
            for file_path in walk_regular_files(path, tally.not_regular,
                                                resume_after,
                                                tally.walk_filter,
                                                tally.excluded):
                if control is not None and control.reason:
                    tally.note_stop(control)
                    break
                file_queue.put(file_path)
                logging.debug(f"Found file: {file_path}")
        except Exception as e:
            logging.exception(f"Walk of {path} stopped early: {e}")
            tally.record_failure(path, f"walk stopped early: {e}")
        finally:
            for _ in range(num_threads):
                file_queue.put("")  # Signal the consumers to stop

    def consumer():
        while True:
            with take_lock:
                file_path = file_queue.get()
                take = file_path != "" and (control is None
                                            or not control.reason)
                if take:
                    tally.last_taken = file_path
            if file_path == "":
                logging.debug(f"Consumer {threading.current_thread().name} exiting")
                file_queue.task_done()  # Mark the stop signal as done
                # DO NOT DO THIS:  file_queue.put("")  # Signal the next consumer to stop
                break
            if not take:
                # Taken after the stop: left unread, and after last_taken.
                tally.note_stop(control)
                file_queue.task_done()
                continue
            try:
                _scan_one(file_path, db_path, tally)
            finally:
                file_queue.task_done()

    producer_thread = threading.Thread(target=producer)
    producer_thread.start()

    with ThreadPoolExecutor(max_workers=num_threads) as executor:
        for _ in range(num_threads):
            executor.submit(consumer)

    producer_thread.join()
    logging.debug(f"Items remaining in queue: {file_queue.qsize()}")
    file_queue.join()
    logging.debug("All tasks completed.")
    return tally


def process_file(file_path, db_path, min_size=0):
    """Record one regular file, hashing it only if (size, mtime) changed.

    Raises `NotARegularFile` for anything else (#74). The check comes first,
    before the skip check: a symlink recorded by an older version would
    otherwise match its stored (size, mtime) through the link and be reported
    as 'skipped' rather than refused.

    A file smaller than `min_size` bytes is not read and not recorded (#105).
    If it already has a row, the row is deleted: the file was recorded by a
    scan without the floor, or it shrank, and a row left behind keeps a
    checksum the file no longer has, which `audit-db` keeps (the file exists)
    and `report-duplicates` reports. The size test comes before any read. A
    file that grows past the floor after the test is recorded by the next
    scan; one that shrinks below it during the hash fails the descriptor
    check in `hash_file` (#97).

    Returns:
        str: 'skipped', 'hashed', BELOW_MIN_SIZE or REMOVED_BELOW_MIN_SIZE.
    """
    require_regular_file(file_path)
    size = os.path.getsize(file_path)
    if size < min_size:
        if get_file_info(db_path, file_path):
            _db.remove_record_by_path(db_path, file_path)
            logging.info(f"REMOVED, below min size: {file_path}")
            return REMOVED_BELOW_MIN_SIZE
        logging.debug(f"BELOW MIN SIZE: {file_path}")
        return BELOW_MIN_SIZE
    last_modified = int(os.path.getmtime(file_path) * 1000)  # Multiply by 1000 and convert to integer
    file_info = get_file_info(db_path, file_path)

    if file_info:
        db_size, db_last_modified = file_info
        db_last_modified = int(float(db_last_modified))  # Convert to integer for comparison
        if db_size == size and db_last_modified == last_modified:
            logging.debug(f"SKIPPED: {file_path} ")
            print(".", end="", flush=True)
            return 'skipped'

    start_time = time.time()
    hashed = hash_file(file_path)
    end_time = time.time()
    duration_ms = int((end_time - start_time) * 1000)

    store_file_info(db_path, file_path, hashed)
    logging.info(f"PROCESSED: {file_path}")
    return 'hashed'


def process_files_concurrently(file_paths, db_path, num_threads, tally=None):
    tally = tally if tally is not None else ScanTally()
    with ThreadPoolExecutor(max_workers=num_threads) as executor:
        futures = {executor.submit(process_file, file_path, db_path): file_path for file_path in file_paths}
        for future in as_completed(futures):
            file_path = futures[future]
            try:
                tally.record_outcome(future.result())
            except NotARegularFile as e:
                tally.record_not_regular(e.path, e.kind)
            except Exception as e:
                logging.error(f"Error processing file {file_path}: {e}")
                tally.record_failure(file_path, e)
    return tally


def check_file(path, db_path, min_size=0):
    """Print every recorded path sharing `path`'s checksum.

    A file smaller than `min_size` bytes is not checked, and recorded rows
    smaller than that are not listed (#106): every empty file has the same
    checksum, so an empty file would list every empty file in the database.

    Returns:
        bool: False if `path` is not a regular file and was not read (#74),
            True otherwise.
    """
    try:
        size = require_regular_file(path).st_size
        if size < min_size:
            print(f"Not checked: {path} is {size} bytes, smaller than "
                  f"--min-size {min_size}")
            return True
        md5sum = compute_md5(path)
    except NotARegularFile as e:
        logging.error(f"Not checked: {e}")
        return False
    duplicates = check_for_duplicates(db_path, md5sum, min_size)
    if duplicates:
        logging.info(f"Duplicate found for {path}")
        print(f"Duplicate found for {path}:")
        for duplicate in duplicates:
            print(duplicate[0])
            logging.info(f"Duplicate: {duplicate[0]}")
    return True


# Record removal lives in src/db.py: `remove_record_by_path` for one exact path,
# `remove_records_by_regex` for a pattern matched against the whole path. Two
# thin wrappers used to sit here whose only job was to print the count, and one
# of them was called `remove_record` -- the same name as db.py's exact-path
# function, but with regex behaviour (#7). main.py prints the count now.


class VerifyTally:
    """What a verify found: matches, mismatches, and files it could not read.

    Three outcomes, never two (#50). A file that could not be read is **not a
    pass**: the stored checksum is still unverified, and calling that "fine"
    recreates the exact failure the ticket is about. Same reasoning as
    `UniquenessUnknown` (#41) and the scan's failed count (#57).

    `mismatches` holds (path, stored, actual) so the report names both
    checksums. The stored row is **never** overwritten -- a verify that
    rewrote the baseline on a mismatch would destroy the evidence and pass
    the second time it ran, which is worse than not verifying at all.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.matched = 0
        self.mismatched = 0
        self.unreadable = 0
        self.mismatches = []
        self.failures = []
        # #122: why the run stopped early (a run_control STOP_* value) and the
        # words for it, or None for a run that read its whole scope.
        self.stopped = None
        self.stop_description = None
        # #122: rows in scope with no match recorded since the run started.
        self.remaining = None
        # The time the run counts as its start, in ms (`verify_db`).
        self.started_ms = None

    def record_match(self):
        with self._lock:
            self.matched += 1

    def record_mismatch(self, path, stored, actual):
        with self._lock:
            self.mismatched += 1
            self.mismatches.append((path, stored, actual))

    def record_unreadable(self, path, error):
        with self._lock:
            self.unreadable += 1
            self.failures.append((path, str(error)))

    @property
    def checked(self):
        return self.matched + self.mismatched + self.unreadable

    def summary_lines(self):
        """The report, for stdout. Mismatches first: they are the finding."""
        state = (f"verify {self.stop_description}" if self.stopped
                 else "verify complete")
        lines = [
            f"{state}: checked {self.checked}, "
            f"{self.matched} matched, {self.mismatched} MISMATCHED, "
            f"{self.unreadable} unreadable"
        ]
        if self.remaining is not None:
            lines.append(f"{self.remaining} row(s) in scope have no match "
                         f"recorded since this run started")
        if self.mismatches:
            lines.append(f"MISMATCHED ({self.mismatched}):")
            for path, stored, actual in self.mismatches[:MAX_FAILURES_LISTED]:
                lines.append(f"  {display_path(path)}")
                lines.append(f"    stored {stored}")
                lines.append(f"    actual {actual}")
            if self.mismatched > MAX_FAILURES_LISTED:
                lines.append(
                    f"  ... and {self.mismatched - MAX_FAILURES_LISTED} more; "
                    f"each is on an ERROR line in the log"
                )
        if self.failures:
            lines.append(f"unreadable ({self.unreadable}):")
            for path, message in self.failures[:MAX_FAILURES_LISTED]:
                lines.append(f"  {display_path(path)}: {message}")
            if self.unreadable > MAX_FAILURES_LISTED:
                lines.append(
                    f"  ... and {self.unreadable - MAX_FAILURES_LISTED} more; "
                    f"each is on an ERROR line in the log"
                )
        return lines


def verify_one_recording(path, stored_md5, tally):
    """Rehash one recorded file and compare with what the database holds.

    Unconditional: no (size, mtime) shortcut, because that shortcut is the
    whole defect in #50. Bit rot, a bad sector and a failing cable all rewrite
    bytes without touching either, so the files whose contents are in question
    are exactly the ones a metadata comparison skips.
    """
    try:
        actual = compute_md5(path)
    except NotARegularFile as e:
        # Never opened. The row should not be in the database at all (#74), but
        # verify never writes, so it is reported as not verified -- which is
        # what it is -- and audit-db is named as the action that removes it.
        message = f"not a regular file ({e.kind}); audit-db removes the row"
        logging.error(f"VERIFY unreadable {path}: {message}")
        tally.record_unreadable(path, message)
        return 'unreadable'
    except Exception as e:
        logging.error(f"VERIFY unreadable {path}: {e}")
        tally.record_unreadable(path, e)
        return 'unreadable'

    if actual == stored_md5:
        tally.record_match()
        return 'matched'

    logging.error(
        f"VERIFY MISMATCH {path}: stored {stored_md5}, actual {actual}"
    )
    tally.record_mismatch(path, stored_md5, actual)
    return 'mismatched'


def verify_db(db_path, num_threads=4, prefix=None, tally=None, control=None):
    """Rehash recorded files and compare against the stored checksums (#50).

    Read-only with respect to the baseline. No row of `files` is updated,
    removed or rewritten: the stored checksum is the baseline being tested, and
    a verify that "repaired" it would be a no-op on its second run and would
    have destroyed the only evidence of corruption on its first.

    The one write is the verify state (#121): the `last_verified` column of
    each row read, the time for a match and -1 (VERIFY_FAILED) for any other
    outcome, in batches of VERIFY_STATE_BATCH rows. The results of the files finished
    before an exception are still written.

    Args:
        db_path (str): The path to the database file.
        num_threads (int): Width of the hashing pool.
        prefix (str, optional): Verify only recorded paths under this prefix.
            Verifying everything takes hours at the sizes this is used on, so
            scoping is how a run is made to fit (#50).
        tally (VerifyTally, optional): Accumulate into an existing tally.
        control (RunControl, optional): Asked before each new file whether
            the run must stop (#122). On a stop, the files not yet started
            are cancelled, the files being read are finished and recorded,
            and `tally.stopped` says why.

    The rows are read oldest work first (#122): rows whose last read failed,
    then rows not yet verified, then the oldest match
    (`db.iter_verify_order`). Repeated runs
    with a time budget therefore cover every row in scope.

    Returns:
        VerifyTally: the counts and the findings.
    """
    tally = VerifyTally() if tally is None else tally

    # A count, not the rows: the rows are read a page at a time below (#68).
    # It is for the log only. A scan running at the same time can change the
    # number before the pages are read, and the summary counts what was
    # actually checked.
    logging.info(
        f"VERIFY {count_paths_with_prefix(db_path, prefix or '')} "
        f"recorded path(s)" + (f" under {prefix}" if prefix else "")
    )

    # The run reads each row at most once because a row matched at or after
    # `started_ms` is left out, and the times are whole milliseconds. So the
    # start is after every time already recorded, even when the last run ended
    # in this millisecond or the clock was set back, and every time this run
    # records is at or after the start.
    started_ms = max(int(time.time() * 1000), latest_match(db_path) + 1)
    tally.started_ms = started_ms
    in_flight = {}
    pending = []

    def flush():
        if pending:
            record_verify_results(db_path, pending)
            pending.clear()

    def collect(return_when):
        done, _ = wait(in_flight, return_when=return_when)
        for future in done:
            path, stored = in_flight.pop(future)
            if future.cancelled():
                # Never started: not read, so not a result of any kind.
                continue
            try:
                outcome = future.result()
            except Exception as e:
                # verify_one_recording catches read errors itself, so reaching
                # here means something else broke -- it is still not a pass.
                logging.error(f"VERIFY failed {path}: {e}")
                tally.record_unreadable(path, e)
                outcome = 'unreadable'
            pending.append((path, stored, outcome,
                            max(int(time.time() * 1000), started_ms)))
        if len(pending) >= VERIFY_STATE_BATCH:
            flush()

    limit = max(1, num_threads) * VERIFY_IN_FLIGHT_PER_WORKER
    try:
        with ThreadPoolExecutor(max_workers=num_threads) as executor:
            for path, stored in iter_verify_order(db_path, started_ms, prefix):
                if len(in_flight) >= limit:
                    collect(FIRST_COMPLETED)
                if control is not None and control.reason:
                    tally.stopped = control.reason
                    tally.stop_description = control.describe()
                    logging.info(f"VERIFY {tally.stop_description}")
                    for future in in_flight:
                        future.cancel()
                    break
                in_flight[executor.submit(verify_one_recording, path, stored,
                                          tally)] = (path, stored)
            collect(ALL_COMPLETED)
    finally:
        # After an exception the executor has finished the files in flight,
        # and their results are still worth keeping.
        if in_flight:
            collect(ALL_COMPLETED)
        flush()

    tally.remaining = count_not_verified_since(db_path, started_ms, prefix)
    return tally
