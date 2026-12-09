"""#98 -- one writer thread records a scan's rows, in batched transactions.

Before #98 every file cost two connections, and one commit, which was 9 ms a
file on an NVMe and did not run in parallel. Now the producer reads the stored
(size, mtime) of a directory in one query, the workers only hash, and one
writer thread commits WRITE_BATCH_ROWS rows at a time.

The ticket names the rules the change must keep. Each test here was run
against a copy of the code with its rule removed, and failed:

  1. A file counts as recorded only after its batch commits.
  2. If a batch fails, the failure names every file in it, and no row is
     counted that was not committed.
  3. The skip check does not open a connection for each file.
  4. The writer stops on a sentinel and commits the last batch, and a walk
     that stops early still ends the writer and the scan.
"""

from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from src import db, file_ops, scan_writer
from src.db import get_all_files_info, stored_file_info
from src.file_ops import ScanTally
from src.md5sum import hash_file

DIRS = 3
FILES_PER_DIR = 40
FILES = DIRS * FILES_PER_DIR


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "tree"
    for d in range(DIRS):
        sub = root / f"d{d}"
        sub.mkdir(parents=True)
        for f in range(FILES_PER_DIR):
            (sub / f"f{f:03d}.txt").write_text(f"dir {d} file {f}\n")
    return root


def _all_paths(root):
    return {str(p) for p in root.rglob("*") if p.is_file()}


def _recorded(db_path):
    return {row[0] for row in get_all_files_info(db_path)}


def _writer_threads():
    return [t for t in threading.enumerate() if t.name == "row-writer"]


@pytest.fixture
def small_batches(monkeypatch):
    """Batches of 10 rows, so the tree makes 12 of them."""
    monkeypatch.setattr(scan_writer, "WRITE_BATCH_ROWS", 10)
    return 10


@pytest.fixture
def connections(monkeypatch):
    """Count every sqlite3.connect made through db.py."""
    opened: list[str] = []
    real = sqlite3.connect

    def counting(*args, **kwargs):
        opened.append(args[0] if args else kwargs.get("database"))
        return real(*args, **kwargs)

    monkeypatch.setattr(db.sqlite3, "connect", counting)
    return opened


# -- rules 1 and 2: counted only after the commit, and named when it fails ------


def test_a_scan_records_every_file(db_path, tree, small_batches):
    tally = file_ops.scan(str(tree), db_path, 4)

    assert _recorded(db_path) == _all_paths(tree)
    assert (tally.hashed, tally.failed) == (FILES, 0)
    assert tally.bytes_hashed == sum(
        p.stat().st_size for p in tree.rglob("*") if p.is_file())


def test_a_failed_batch_counts_nothing_as_recorded(db_path, tree,
                                                   small_batches, monkeypatch):
    """Every batch fails: nothing is in the database, so nothing is hashed
    and every file is a failure. A count taken before the commit says
    FILES hashed here."""
    def refuse(*_):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(scan_writer, "record_scan_batch", refuse)
    tally = file_ops.scan(str(tree), db_path, 4)

    assert _recorded(db_path) == set()
    assert tally.hashed == 0
    assert tally.bytes_hashed == 0
    assert tally.failed == FILES
    assert {path for path, _ in tally.failures} == _all_paths(tree)
    assert all("disk I/O error" in error for _, error in tally.failures)


def test_a_failed_batch_names_every_file_in_it_and_no_other(
        db_path, tree, small_batches, monkeypatch):
    """The second batch fails. Its ten files are failures, by name; the
    files of every other batch are recorded and counted."""
    real = scan_writer.record_scan_batch
    batches: list[list[str]] = []

    def second_fails(path, stores, removals):
        batches.append([p for p, _ in stores])
        if len(batches) == 2:
            raise sqlite3.OperationalError("disk I/O error")
        return real(path, stores, removals)

    monkeypatch.setattr(scan_writer, "record_scan_batch", second_fails)
    tally = file_ops.scan(str(tree), db_path, 4)

    lost = set(batches[1])
    assert len(lost) == small_batches
    assert {path for path, _ in tally.failures} == lost
    assert tally.failed == len(lost)
    assert _recorded(db_path) == _all_paths(tree) - lost
    assert tally.hashed == FILES - len(lost)


def test_a_failed_batch_makes_the_scan_exit_3(run_cli, db_path, tree,
                                              monkeypatch):
    def refuse(*_):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(scan_writer, "record_scan_batch", refuse)
    result = run_cli("--db-path", db_path, "--min-size", "0", "scan",
                     str(tree))

    assert result.exit_code == 3
    assert f"0 hashed, 0 skipped unchanged, {FILES} failed" in result.stdout


def test_a_row_below_min_size_is_counted_removed_only_after_the_commit(
        db_path, tmp_path, monkeypatch):
    small = tmp_path / "small.txt"
    small.write_text("x")
    file_ops.scan(str(small), db_path, 1)
    assert _recorded(db_path) == {str(small)}

    def refuse(*_):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(scan_writer, "record_scan_batch", refuse)
    tally = file_ops.scan(str(small), db_path, 1, ScanTally(min_size=10))

    assert _recorded(db_path) == {str(small)}
    assert tally.removed_below_min_size == 0
    assert [path for path, _ in tally.failures] == [str(small)]

    monkeypatch.undo()
    tally = file_ops.scan(str(small), db_path, 1, ScanTally(min_size=10))
    assert _recorded(db_path) == set()
    assert (tally.below_min_size, tally.removed_below_min_size) == (1, 1)


# -- rule 3: no connection for each file -----------------------------------------


def test_a_scan_opens_no_connection_for_each_file(db_path, tree, connections):
    """One read for each directory and one write for each batch. Before #98
    it was two for each file: 240 for this tree, and 120 on a rescan."""
    first = file_ops.scan(str(tree), db_path, 4)
    on_first = len(connections)
    connections.clear()
    rescan = file_ops.scan(str(tree), db_path, 4)

    assert first.hashed == FILES and rescan.skipped == FILES
    # A directory read each, and the batches the 1 s limit cuts.
    assert on_first <= DIRS + 5
    # A rescan writes nothing.
    assert len(connections) == DIRS


def test_a_directory_larger_than_a_lookup_takes_more_than_one(
        db_path, tree, connections, monkeypatch):
    monkeypatch.setattr(file_ops, "LOOKUP_BATCH", 15)
    file_ops.scan(str(tree), db_path, 4)
    connections.clear()

    tally = file_ops.scan(str(tree), db_path, 4)

    assert tally.skipped == FILES
    assert len(connections) == DIRS * 3    # 40 files: 15 + 15 + 10


def test_a_failed_lookup_fails_the_files_of_that_directory(db_path, tree,
                                                           monkeypatch):
    real = file_ops.stored_file_info
    broken = str(tree / "d1")

    def fail_one_dir(path, paths):
        if paths and paths[0].startswith(broken):
            raise sqlite3.OperationalError("disk I/O error")
        return real(path, paths)

    monkeypatch.setattr(file_ops, "stored_file_info", fail_one_dir)
    tally = file_ops.scan(str(tree), db_path, 4)

    in_d1 = {p for p in _all_paths(tree) if p.startswith(broken)}
    assert {path for path, _ in tally.failures} == in_d1
    assert _recorded(db_path) == _all_paths(tree) - in_d1


def test_stored_file_info_reads_only_the_paths_asked(db_path, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_text("a")
    b.write_text("bb")
    db.store_file_info(db_path, str(a), hash_file(str(a)))
    db.store_file_info(db_path, str(b), hash_file(str(b)))

    found = stored_file_info(db_path, [str(a), str(tmp_path / "none")])

    assert set(found) == {str(a)}
    assert found[str(a)][0] == 1


def test_stored_file_info_reads_past_one_chunk(db_path, tmp_path,
                                               monkeypatch):
    monkeypatch.setattr(db, "STORED_INFO_CHUNK", 3)
    paths = []
    for i in range(7):
        p = tmp_path / f"f{i}"
        p.write_text(str(i))
        db.store_file_info(db_path, str(p), hash_file(str(p)))
        paths.append(str(p))

    assert set(stored_file_info(db_path, paths)) == set(paths)


# -- rule 4: the sentinel, the last batch, and a walk that stops ------------------


def test_the_last_batch_is_committed_and_the_writer_ends(db_path, tree):
    """Fewer files than one batch: only the sentinel commits them."""
    tally = file_ops.scan(str(tree), db_path, 4)

    assert _recorded(db_path) == _all_paths(tree)
    assert tally.hashed == FILES
    assert _writer_threads() == []


def test_a_walk_that_stops_early_ends_the_writer_and_records_what_it_read(
        db_path, tree, small_batches, monkeypatch):
    """The walk raises after 25 files. The scan returns, the 25 files are in
    the database, including the five of the batch that was not full, and the
    writer thread is gone. Without the writer's sentinel this test hangs,
    and pytest-timeout reports it."""
    real = file_ops.walk_regular_files
    walked: list[str] = []

    def broken(top, skipped, resume_after=None):
        for path in real(top, skipped, resume_after):
            if len(walked) == 25:
                raise OSError("the disk went away")
            walked.append(path)
            yield path

    monkeypatch.setattr(file_ops, "walk_regular_files", broken)
    tally = file_ops.scan(str(tree), db_path, 4)

    assert _recorded(db_path) == set(walked)
    assert tally.hashed == 25
    assert [path for path, _ in tally.failures] == [str(tree)]
    assert _writer_threads() == []


def test_the_writer_commits_a_batch_after_the_time_limit(db_path, tmp_path):
    """A batch that does not fill is committed after batch_seconds, while
    the writer is still running."""
    f = tmp_path / "one.txt"
    f.write_text("one")
    tally = ScanTally()
    with scan_writer.RowWriter(db_path, tally, batch_seconds=0.05) as writer:
        writer.store(str(f), hash_file(str(f)))
        deadline = time.monotonic() + 5
        while tally.hashed == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert tally.hashed == 1, "the batch was not committed in 5 s"
        assert _recorded(db_path) == {str(f)}
        assert writer.batches == 1
    assert writer.batches == 1


def test_the_writer_commits_a_full_batch_at_once(db_path, tmp_path):
    tally = ScanTally()
    files = []
    for i in range(5):
        f = tmp_path / f"f{i}"
        f.write_text(str(i))
        files.append(f)
    with scan_writer.RowWriter(db_path, tally, batch_rows=2,
                               batch_seconds=3600) as writer:
        for f in files:
            writer.store(str(f), hash_file(str(f)))
    # 2 + 2 by size, and the last 1 by the sentinel.
    assert writer.batches == 3
    assert tally.hashed == 5


# -- process_file, for audit-db and scan-dir-report ---------------------------------


def test_process_file_still_removes_a_row_below_min_size_at_once(db_path,
                                                                 tmp_path):
    """`scan` no longer calls process_file, but `scan-dir-report` does, with
    a floor. It writes in its own transaction, with no writer."""
    small = tmp_path / "small.txt"
    small.write_text("x")
    assert file_ops.process_file(str(small), db_path) == "hashed"
    assert _recorded(db_path) == {str(small)}

    outcome = file_ops.process_file(str(small), db_path, 10)

    assert outcome == file_ops.REMOVED_BELOW_MIN_SIZE
    assert _recorded(db_path) == set()
    assert _writer_threads() == []
