import datetime
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from queue import Queue

# No `sqlite3` import here on purpose. Every query in this module goes through
# src/db.py, which owns the schema, the connection and the lock-retry loop
# (#10). tests/test_db_owns_the_connection.py pins that.
from src.db import (
    VERIFY_FAILED,
    iter_verify_status,
    recent_runs,
    scan_walks,
    check_for_duplicates,
    count_duplicates_per_path,
    count_paths_with_prefix,
    duplicate_group_sizes,
    find_duplicates_under_prefix,
    find_duplicates_with_min_count,
    list_paths_with_prefix,
)
from src.file_ops import (
    BELOW_MIN_SIZE, REMOVED_BELOW_MIN_SIZE, SCAN_QUEUE_MAXSIZE, process_file,
)
from src.regular_files import NotARegularFile, SkippedEntries, walk_regular_files
from src.md5sum import compute_md5
from src.utils import display_path, get_files_with_md5
from src.version import TIME_FORMAT

def scan_dir_report(path, db_path, num_threads, min_size=0):
    """
    Scan a directory, process files concurrently, and report duplicates using a producer-consumer model.

    Args:
        path (str): The path to the directory.
        db_path (str): The path to the database file.
        num_threads (int): The number of threads to use for concurrent operations.
        min_size (int): A file smaller than this many bytes is not recorded and
            not reported, and recorded rows smaller than this are not listed as
            duplicates (#106). It goes to `process_file`, so the rows such a
            file had are deleted, as in `scan` (#105).

    Returns:
        bool: True if the walk finished, False if it stopped early (#75). The
            caller turns False into exit 3, because part of the tree was not
            scanned.
    """
    # Bounded for the same reason as file_ops.scan_dir (#67): the producer
    # blocks when the workers fall behind instead of queueing the whole tree.
    file_queue = Queue(maxsize=SCAN_QUEUE_MAXSIZE)
    # Entries that are not regular files: logged and counted, never read (#74).
    skipped = SkippedEntries()

    walk_failures = []
    below_min_size = []

    def producer():
        # Sentinels in `finally`, and the failure recorded: see the producer in
        # file_ops.scan_dir, which has the same two requirements (#75).
        try:
            for file_path in walk_regular_files(path, skipped):
                file_queue.put(file_path)
                logging.debug(f"Found file: {file_path}")
        except Exception as e:
            logging.exception(f"Walk of {path} stopped early: {e}")
            walk_failures.append(str(e))
        finally:
            for _ in range(num_threads):
                file_queue.put(None)  # Signal the consumers to stop

    def process_and_report(file_path):
        try:
            outcome = process_file(file_path, db_path, min_size)
            if outcome in (BELOW_MIN_SIZE, REMOVED_BELOW_MIN_SIZE):
                below_min_size.append(file_path)
                return
            md5sum = compute_md5(file_path)
            duplicates = check_for_duplicates(db_path, md5sum, min_size)
            if len(duplicates) > 1:
                logging.info(f"Duplicate found for {file_path}")
                print(f"Duplicate found for {file_path}:")
                for duplicate in duplicates:
                    print(duplicate[0])
                    logging.info(f"Duplicate: {duplicate[0]}")
        except NotARegularFile as e:
            skipped.record(e.path, e.kind)
        except Exception as e:
            logging.error(f"Error processing file {file_path}: {e}")
        finally:
            file_queue.task_done()

    def consumer():
        while True:
            file_path = file_queue.get()
            if file_path is None:
                # The sentinel is a queued task like any other, so it has to be
                # marked done. Without this, file_queue.join() below waits
                # forever on one unfinished task per worker and the action never
                # returns -- see the matching consumer in file_ops.scan_dir,
                # which has always done it.
                file_queue.task_done()
                break
            process_and_report(file_path)

    def start_producer():
        producer_thread = threading.Thread(target=producer)
        producer_thread.start()
        return producer_thread

    def start_consumers():
        with ThreadPoolExecutor(max_workers=num_threads) as executor:
            for _ in range(num_threads):
                executor.submit(consumer)

    producer_thread = start_producer()
    start_consumers()
    producer_thread.join()
    file_queue.join()
    not_regular = skipped.summary_line()
    if not_regular:
        logging.warning(not_regular)
    mounts = skipped.mount_line()
    if mounts:
        print(mounts)
    if min_size > 0:
        print(f"{len(below_min_size)} file(s) smaller than {min_size} bytes "
              f"(--min-size) were not recorded or reported")
    return not walk_failures

def report_duplicates(db_path, min_duplicates=2):
    duplicates = find_duplicates_with_min_count(db_path, min_duplicates)
    if duplicates:
        return duplicates
    else:
        return {}

def report_files_with_more_than_1_duplicate(db_path):
    """
    Report files that have more than 1 duplicate.

    Args:
        db_path (str): The path to the database file.
    """
    results = count_duplicates_per_path(db_path)

    if results:
        print("Files with more than 1 duplicate:")
        for path, duplicate_count in results:
            print(f"{path} - {duplicate_count} duplicates")
    else:
        print("No files with more than 1 duplicate found.")


def report_duplicate_sizes(db_path):
    """
    Report how many redundant copies the database holds, and the space that
    removing them would reclaim.

    A group is the set of files that share one checksum. Removing every file
    of a group but one keeps the content, so the copies of a group are its
    count less one, and the bytes are its size times that (#4: the total was
    once halved, which is exact only for a pair). The report applies no keep
    rule, filter or --min-size: it is the upper bound of what a removal script
    from `report-duplicates` can remove.

    Empty files are counted as copies and add no bytes. Every empty file has
    the same checksum, and `report-duplicates --min-size 1` leaves them out,
    so the report gives their number on its own line. A copy with no recorded
    size is counted, and its bytes cannot be: the report says how many, rather
    than add nothing for them without a word.

    Args:
        db_path (str): The path to the database file.
    """
    for line in duplicate_size_lines(db_path):
        print(line)


def duplicate_size_lines(db_path):
    """The lines of `report_duplicate_sizes`, for that action and for the end
    of the removal script, which prints each one as a comment (#134)."""
    groups = duplicate_group_sizes(db_path)
    if not groups:
        return ["No duplicate files found."]

    copies = sum(count - 1 for _size, count in groups)
    empty = sum(count - 1 for size, count in groups if size == 0)
    unknown = sum(count - 1 for size, count in groups if size is None)
    reclaimable = sum(size * (count - 1) for size, count in groups
                      if size is not None)

    lines = [
        f"duplicate groups : {len(groups):,} "
        f"(checksums held by two or more files)",
        f"duplicate copies : {copies:,} (every file of a group but one)",
        f"reclaimable      : {reclaimable:,} bytes ({_binary_size(reclaimable)}), "
        f"if every copy is removed",
        f"empty copies     : {empty:,} of the copies are empty files, 0 bytes "
        f"(report-duplicates --min-size 1 leaves them out)",
    ]
    if unknown:
        lines.append(f"size unknown     : {unknown:,} of the copies have no "
                     f"recorded size; their bytes are not in the total")
    return lines


def _binary_size(size):
    """`size` bytes in the largest of MiB, GiB and TiB that is 1 or more,
    MiB below that. The units are powers of 1024, so they are named so."""
    for unit, power in (("TiB", 4), ("GiB", 3)):
        if size >= 1024 ** power:
            return f"{size / 1024 ** power:.2f} {unit}"
    return f"{size / 1024 ** 2:.2f} MiB"


def report_prefix_count(db_path, prefix):
    """
    Count the number of files that match the given prefix.

    Args:
        db_path (str): The path to the database file.
        prefix (str): The prefix to match files.
    """
    count = count_paths_with_prefix(db_path, prefix)

    print(f"Number of files that match the prefix '{prefix}': {count}")


def compare_directories(dirA, dirB, min_size=0):
    """Compare two directories and report unique files in each.

    A file smaller than `min_size` bytes in either tree is not compared (#104).
    Every empty file has the same checksum, so without it an empty file in
    dirA is not "unique to dirA" whenever dirB holds any empty file, and a copy
    decided from that list leaves it behind. The count left out is printed, so
    the lists do not look complete when they are not.
    """
    below_A = []
    below_B = []
    files_md5_A = get_files_with_md5(dirA, min_size, below_A)
    files_md5_B = get_files_with_md5(dirB, min_size, below_B)

    unique_to_A = {file for file, md5 in files_md5_A.items() if md5 not in files_md5_B.values()}
    unique_to_B = {file for file, md5 in files_md5_B.items() if md5 not in files_md5_A.values()}

    print("Files unique to dirA:")
    for file in unique_to_A:
        print(file)

    print("\nFiles unique to dirB:")
    for file in unique_to_B:
        print(file)

    if min_size > 0:
        print(f"\nNot compared, smaller than {min_size} bytes (--min-size): "
              f"{len(below_A)} in dirA, {len(below_B)} in dirB")

def report_files_for_prefix(db_path, prefix):
    return list_paths_with_prefix(db_path, prefix)

def report_duplicates_for_prefix(db_path, prefix):
    return find_duplicates_under_prefix(db_path, prefix)


# -- report-verify-status (#124) ------------------------------------------------


def _when(ms):
    """A time in ms since the epoch, in local time with its zone, or 'never'."""
    if ms is None:
        return "never"
    return (datetime.datetime.fromtimestamp(ms / 1000).astimezone()
            .strftime(TIME_FORMAT))


def group_of(path, depth):
    """The directory of `path` that the report groups it under: its first
    `depth` directory components, or its own directory when it has fewer."""
    if path is None:
        return "(no path)"
    parts = path.split('/')
    directory = parts[:-1]
    if path.startswith('/'):
        kept = directory[:depth + 1]
        return '/'.join(kept) or '/'
    return '/'.join(directory[:depth]) or '.'


class _Group:
    """The counts of one group of rows."""

    def __init__(self):
        self.rows = 0
        self.bytes = 0
        self.not_yet = 0
        self.failed = 0
        self.oldest = None
        self.newest = None

    def add(self, size, when):
        self.rows += 1
        self.bytes += size or 0
        if when is None:
            self.not_yet += 1
            return
        if when == VERIFY_FAILED:
            self.failed += 1
            return
        self.oldest = when if self.oldest is None else min(self.oldest, when)
        self.newest = when if self.newest is None else max(self.newest, when)

    def merge(self, other):
        for name in ('rows', 'bytes', 'not_yet', 'failed'):
            setattr(self, name, getattr(self, name) + getattr(other, name))
        for when in (other.oldest, other.newest):
            if when is not None:
                self.oldest = when if self.oldest is None else min(
                    self.oldest, when)
                self.newest = when if self.newest is None else max(
                    self.newest, when)

    def line(self, name):
        return (f"  {name}: {self.rows} rows, {self.bytes} bytes, "
                f"{self.not_yet} not yet verified, {self.failed} failed; "
                f"oldest match {_when(self.oldest)}, newest match "
                f"{_when(self.newest)}")


def _run_line(run):
    counts = ', '.join(
        f"{name.replace('_', ' ')} {run[name]}" for name in
        ('files_read', 'bytes_read', 'matched', 'mismatched', 'unreadable',
         'hashed', 'skipped', 'failed') if run[name] is not None)
    budget = (f", budget {run['budget']}s" if run['budget'] is not None
              else "")
    ended = run['ended_as'] or "did not finish"
    scope = display_path(run['scope']) if run['scope'] else "(every row)"
    line = (f"  #{run['id']} {run['action']} {scope}: started "
            f"{_when(run['started'])}, ended {_when(run['ended'])} "
            f"({ended}{budget})")
    if counts:
        line += f"; {counts}"
    if run['resume_after']:
        line += f"; resumes after {display_path(run['resume_after'])}"
    return line


def report_verify_status(db_path, prefix=None, depth=1, runs=10):
    """How much of the database was verified, and when; the scan walks; and
    the last runs (#124). Reads only the database.

    The rows are grouped by their first `depth` directory components, or
    taken as one group under `prefix`. The total line adds up every group,
    so it equals the rows and the bytes of the files table in scope.

    Returns:
        list[str]: the report lines.
    """
    groups = {}
    for path, size, when in iter_verify_status(db_path, prefix):
        name = prefix if prefix else group_of(path, depth)
        groups.setdefault(name, _Group()).add(size, when)
    total = _Group()
    lines = [f"verify status of {display_path(prefix) if prefix else 'every row'}"
             + ("" if prefix else f", grouped at depth {depth}") + ":"]
    for name in sorted(groups):
        lines.append(groups[name].line(display_path(name)))
        total.merge(groups[name])
    lines.append(total.line("total"))

    lines.append("scan walks:")
    walks = scan_walks(db_path)
    if not walks:
        lines.append("  no scan recorded")
    for paths, complete, unfinished in walks:
        line = (f"  {display_path(paths)}: last complete walk "
                f"{_when(complete)}")
        if unfinished:
            index, last, updated = unfinished
            where = display_path(last) if last else "the start"
            line += (f"; unfinished walk stopped {_when(updated)} in path "
                     f"{index + 1}, after {where}")
        lines.append(line)

    recent = recent_runs(db_path, runs)
    lines.append(f"last {len(recent)} run(s):" if recent
                 else "no run recorded")
    lines.extend(_run_line(run) for run in recent)
    return lines

