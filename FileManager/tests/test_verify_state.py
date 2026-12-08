"""#121 -- verify-db records when each row was last verified.

The state is one column of `files`, `last_verified`: the time of the last read
that matched, -1 when the last read failed, or NULL when not yet verified. Only `verify-db` adds the column and writes it. The
baseline (md5sum, size, last_modified, path) is never written by a verify. A
trigger clears the column when `scan` or `audit-db` rewrites the row.
"""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

import pytest

from src import file_ops
from src.db import (
    VERIFY_FAILED,
    audit_db,
    ensure_verify_state,
    initialize_db,
    last_verified_of,
    record_verify_results,
)
from src.file_ops import process_file, scan, verify_db


def _rows(db_path: str, sql: str, params: tuple = ()) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _baseline(db_path: str) -> list[tuple]:
    return _rows(db_path, "SELECT id, md5sum, size, last_modified, path "
                          "FROM files ORDER BY path")


def _schema(db_path: str) -> set[str]:
    return {name for (name,) in _rows(
        db_path, "SELECT name FROM sqlite_master")}


def _columns(db_path: str) -> list[str]:
    return [row[1] for row in _rows(db_path, "PRAGMA table_info(files)")]


def _verified(db_path: str) -> int:
    """The rows whose last read matched."""
    return _rows(db_path, "SELECT COUNT(*) FROM files "
                          "WHERE last_verified > 0")[0][0]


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


def test_initialize_db_does_not_add_the_column(tmp_path):
    """Every action runs initialize_db, and a report on a database its user
    cannot write must still run. Only verify-db adds the column."""
    db_path = str(tmp_path / "x.db")
    initialize_db(db_path)
    assert "last_verified" not in _columns(db_path)
    assert "last_verified_on_change" not in _schema(db_path)


# -- the outcomes ------------------------------------------------------------------


def test_a_failure_is_minus_one_and_only_a_match_is_a_time(scanned):
    tree, db_path = scanned
    corrupt_in_place(tree / "b.txt")
    (tree / "c.txt").unlink()

    started = int(time.time() * 1000)
    verify_db(db_path, 2)
    finished = int(time.time() * 1000)

    when = last_verified_of(db_path, str(tree / "a.txt"))
    assert started <= when <= finished
    assert VERIFY_FAILED == -1
    assert last_verified_of(db_path, str(tree / "b.txt")) == -1, "mismatch"
    assert last_verified_of(db_path, str(tree / "c.txt")) == -1, "unreadable"


def test_a_failed_read_replaces_an_earlier_match(scanned):
    """A row that matched once and then fails is not verified any more."""
    tree, db_path = scanned
    verify_db(db_path, 2)
    assert last_verified_of(db_path, str(tree / "a.txt")) is not None
    corrupt_in_place(tree / "a.txt")
    (tree / "b.txt").unlink()

    verify_db(db_path, 2)

    assert last_verified_of(db_path, str(tree / "a.txt")) == -1
    assert last_verified_of(db_path, str(tree / "b.txt")) == -1


def test_a_rewrite_of_a_failed_row_makes_it_not_yet_verified(scanned):
    """New contents were never read: NULL, not -1."""
    tree, db_path = scanned
    (tree / "a.txt").unlink()
    verify_db(db_path, 2)
    assert last_verified_of(db_path, str(tree / "a.txt")) == -1
    (tree / "a.txt").write_text("back again")

    scan(str(tree), db_path, 2)

    assert last_verified_of(db_path, str(tree / "a.txt")) is None


def test_a_second_match_moves_the_time_forward(scanned):
    tree, db_path = scanned
    verify_db(db_path, 2)
    first = last_verified_of(db_path, str(tree / "a.txt"))
    time.sleep(0.01)
    verify_db(db_path, 2)
    assert last_verified_of(db_path, str(tree / "a.txt")) > first


def test_a_database_without_the_column_verifies(scanned):
    """An existing database: every row counts as never verified."""
    tree, db_path = scanned
    assert "last_verified" not in _columns(db_path)
    assert last_verified_of(db_path, str(tree / "a.txt")) is None

    assert verify_db(db_path, 2).matched == 3
    assert "last_verified" in _columns(db_path)
    assert {"last_verified_on_change", "files_last_verified"} <= \
        _schema(db_path)
    assert last_verified_of(db_path, str(tree / "a.txt")) is not None


def test_adding_the_column_twice_is_harmless(scanned):
    _, db_path = scanned
    ensure_verify_state(db_path)
    ensure_verify_state(db_path)
    assert _columns(db_path).count("last_verified") == 1


def test_the_order_queries_use_the_index(scanned):
    """The index holds last_verified and the row id, not the path, and the
    order of #122 reads through it rather than sorting the table."""
    _, db_path = scanned
    ensure_verify_state(db_path)
    plans = [" ".join(row[3] for row in _rows(db_path, "EXPLAIN QUERY PLAN "
                                              + sql, params))
             for sql, params in (
        ("SELECT id FROM files WHERE last_verified IS NULL "
         "AND path IS NOT NULL AND id > ? ORDER BY id LIMIT 10", (0,)),
        ("SELECT id FROM files WHERE last_verified = ? "
         "AND path IS NOT NULL AND id > ? ORDER BY id LIMIT 10", (-1, 0)),
        ("SELECT id FROM files WHERE last_verified >= 0 "
         "AND last_verified < ? AND (last_verified, id) > (?, ?) "
         "ORDER BY last_verified, id LIMIT 10", (9, -1, 0)),
    )]
    for plan in plans:
        assert "files_last_verified" in plan, plan
        assert "TEMP B-TREE" not in plan, plan
    assert [row[2] for row in _rows(
        db_path, "PRAGMA index_info(files_last_verified)")] == ["last_verified"]


# -- other actions clear the state -----------------------------------------------


def test_a_scan_that_rehashes_a_file_clears_its_state(scanned):
    tree, db_path = scanned
    verify_db(db_path, 2)
    (tree / "a.txt").write_text("changed")

    scan(str(tree), db_path, 2)

    assert last_verified_of(db_path, str(tree / "a.txt")) is None
    assert last_verified_of(db_path, str(tree / "b.txt")) is not None, \
        "a scan that skips an unchanged file keeps its state"


def test_audit_db_that_rehashes_a_changed_file_clears_its_state(scanned):
    tree, db_path = scanned
    verify_db(db_path, 2)
    (tree / "a.txt").write_text("changed")

    audit_db(db_path, 2, process_file)

    assert last_verified_of(db_path, str(tree / "a.txt")) is None


@pytest.mark.parametrize("column, value", [
    ("md5sum", "'0'"), ("size", "size + 1"),
    ("last_modified", "last_modified + 1"), ("path", "path || '.moved'")])
def test_any_writer_that_changes_the_baseline_clears_the_state(
        scanned, column, value):
    """The trigger is in the schema, so a writer that is not this code, such
    as an older bundle, also clears the column."""
    tree, db_path = scanned
    verify_db(db_path, 2)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(f"UPDATE files SET {column} = {value} WHERE path = ?",
                     (str(tree / "a.txt"),))
        conn.commit()
    finally:
        conn.close()
    assert _verified(db_path) == 2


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
    assert _verified(db_path) == 0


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
    assert _verified(db_path) == 2


def test_a_row_with_no_path_gets_no_state(scanned):
    """The schema allows a NULL path. verify-db reports such a row as
    unreadable, and there is no path to record its state under."""
    tree, db_path = scanned
    ensure_verify_state(db_path)
    record_verify_results(db_path, [(None, None, "matched", 1)])
    assert _verified(db_path) == 0
