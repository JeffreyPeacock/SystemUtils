"""#121 -- verify-db records when each row was last verified, and the outcome.

The state is a table of its own, `verify_state`, written only by `verify-db`.
The baseline in `files` (md5sum, size, last_modified) is never written by a
verify. Triggers clear a row's state when `scan` or `audit-db` rewrites the row,
and remove it when any action removes the row.
"""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

import pytest

from src import file_ops
from src.db import (
    audit_db,
    ensure_verify_state,
    initialize_db,
    record_verify_results,
    remove_record_by_path,
    verify_state_of,
)
from src.file_ops import process_file, scan, verify_db


def _rows(db_path: str, sql: str) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _baseline(db_path: str) -> list[tuple]:
    return _rows(db_path, "SELECT id, md5sum, size, last_modified, path "
                          "FROM files ORDER BY path")


def _tables(db_path: str) -> set[str]:
    return {name for (name,) in _rows(
        db_path, "SELECT name FROM sqlite_master WHERE type IN "
                 "('table', 'trigger')")}


def corrupt_in_place(path: Path) -> None:
    """New contents, the same size and mtime: what bit rot looks like."""
    before = path.stat()
    path.write_bytes(bytes((b + 1) % 256 for b in path.read_bytes()))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


@pytest.fixture
def scanned(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    for name in ("a.txt", "b.txt", "c.txt"):
        (tree / name).write_text(name * 4)
    db_path = str(tmp_path / "verify.db")
    initialize_db(db_path)
    scan(str(tree), db_path, 2)
    return tree, db_path


# -- the baseline is not written ------------------------------------------------


def test_a_mismatch_does_not_change_the_baseline(scanned):
    tree, db_path = scanned
    before = _baseline(db_path)
    corrupt_in_place(tree / "b.txt")

    assert verify_db(db_path, 2).mismatched == 1
    assert _baseline(db_path) == before


def test_initialize_db_does_not_create_the_state_table(tmp_path):
    """Every action runs initialize_db, and a report on a database its user
    cannot write must still run. Only verify-db creates the table."""
    db_path = str(tmp_path / "x.db")
    initialize_db(db_path)
    assert "verify_state" not in _tables(db_path)


# -- the three outcomes ------------------------------------------------------------


def test_each_outcome_is_recorded_with_its_time(scanned):
    tree, db_path = scanned
    corrupt_in_place(tree / "b.txt")
    (tree / "c.txt").unlink()

    started = int(time.time() * 1000)
    verify_db(db_path, 2)
    finished = int(time.time() * 1000)

    outcomes = {}
    for name in ("a.txt", "b.txt", "c.txt"):
        when, outcome = verify_state_of(db_path, str(tree / name))
        assert started <= when <= finished
        outcomes[name] = outcome
    assert outcomes == {"a.txt": "matched", "b.txt": "mismatched",
                        "c.txt": "unreadable"}


def test_a_second_verify_updates_the_state(scanned):
    tree, db_path = scanned
    verify_db(db_path, 2)
    first, _ = verify_state_of(db_path, str(tree / "a.txt"))
    time.sleep(0.01)
    corrupt_in_place(tree / "a.txt")
    verify_db(db_path, 2)
    second, outcome = verify_state_of(db_path, str(tree / "a.txt"))
    assert second > first
    assert outcome == "mismatched"


def test_a_database_without_the_state_table_verifies(scanned):
    """An existing database: every row counts as never verified."""
    tree, db_path = scanned
    assert "verify_state" not in _tables(db_path)
    assert verify_state_of(db_path, str(tree / "a.txt")) is None

    assert verify_db(db_path, 2).matched == 3
    assert {"verify_state", "verify_state_on_delete",
            "verify_state_on_change"} <= _tables(db_path)
    assert verify_state_of(db_path, str(tree / "a.txt"))[1] == "matched"


# -- other actions clear the state -----------------------------------------------


def test_a_scan_that_rehashes_a_file_clears_its_state(scanned):
    tree, db_path = scanned
    verify_db(db_path, 2)
    (tree / "a.txt").write_text("changed")

    scan(str(tree), db_path, 2)

    assert verify_state_of(db_path, str(tree / "a.txt")) is None
    assert verify_state_of(db_path, str(tree / "b.txt"))[1] == "matched", \
        "a scan that skips an unchanged file keeps its state"


def test_audit_db_that_removes_a_row_removes_its_state(scanned):
    tree, db_path = scanned
    verify_db(db_path, 2)
    (tree / "a.txt").unlink()

    audit_db(db_path, 2, process_file)

    assert _rows(db_path, "SELECT path FROM verify_state ORDER BY path") == [
        (str(tree / "b.txt"),), (str(tree / "c.txt"),)]


def test_audit_db_that_rehashes_a_changed_file_clears_its_state(scanned):
    tree, db_path = scanned
    verify_db(db_path, 2)
    (tree / "a.txt").write_text("changed")

    audit_db(db_path, 2, process_file)

    assert verify_state_of(db_path, str(tree / "a.txt")) is None


def test_remove_record_removes_the_state(scanned):
    tree, db_path = scanned
    verify_db(db_path, 2)
    remove_record_by_path(db_path, str(tree / "a.txt"))
    assert verify_state_of(db_path, str(tree / "a.txt")) is None


# -- the write ------------------------------------------------------------------------


def test_a_result_for_a_checksum_the_row_no_longer_holds_is_not_written(
        scanned):
    """A scan rehashed the file while it was being verified: the verify read
    the old checksum and must not record a pass for the new one."""
    tree, db_path = scanned
    ensure_verify_state(db_path)
    path = str(tree / "a.txt")
    record_verify_results(db_path, [(path, "0" * 32, "matched", 1),
                                    (str(tree / "gone"), None, "matched", 1)])
    assert _rows(db_path, "SELECT * FROM verify_state") == []


def test_the_results_are_written_in_one_transaction(scanned, monkeypatch):
    tree, db_path = scanned
    for n in range(50):
        (tree / f"n{n}").write_text(str(n))
    scan(str(tree), db_path, 2)
    calls = []
    real = file_ops.record_verify_results
    monkeypatch.setattr(file_ops, "record_verify_results",
                        lambda db, results: (calls.append(len(results)),
                                             real(db, results)))
    verify_db(db_path, 4)
    assert calls == [53]


def test_a_full_batch_is_written_before_the_run_ends(scanned, monkeypatch):
    tree, db_path = scanned
    for n in range(17):
        (tree / f"n{n}").write_text(str(n))
    scan(str(tree), db_path, 2)
    calls = []
    real = file_ops.record_verify_results
    monkeypatch.setattr(file_ops, "VERIFY_STATE_BATCH", 2)
    monkeypatch.setattr(file_ops, "record_verify_results",
                        lambda db, results: (calls.append(len(results)),
                                             real(db, results)))
    verify_db(db_path, 1)
    assert len(calls) >= 2
    assert sum(calls) == 20


def test_the_finished_results_are_written_when_the_run_fails(scanned,
                                                             monkeypatch):
    tree, db_path = scanned
    real = file_ops.iter_verify_order

    def two_then_fail(db, before_ms, prefix=None):
        rows = real(db, before_ms, prefix)
        yield next(rows)
        yield next(rows)
        raise RuntimeError("the read stopped")

    monkeypatch.setattr(file_ops, "iter_verify_order", two_then_fail)
    with pytest.raises(RuntimeError):
        verify_db(db_path, 1)
    assert len(_rows(db_path, "SELECT path FROM verify_state")) == 2


def test_a_row_with_no_path_gets_no_state(scanned):
    """The schema allows a NULL path. verify-db reports such a row as
    unreadable, and there is no path to record its state under."""
    tree, db_path = scanned
    ensure_verify_state(db_path)
    record_verify_results(db_path, [(None, None, "unreadable", 1)])
    assert _rows(db_path, "SELECT * FROM verify_state") == []
