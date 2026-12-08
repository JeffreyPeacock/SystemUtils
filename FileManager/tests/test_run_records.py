"""#124 -- each run of scan and verify-db is recorded, and report-verify-status
says how much of a database was verified and when.

The report reads only the database. Its total line adds up the groups, so it
equals the rows and the bytes of the files table in scope.
"""

from __future__ import annotations

import os
import sqlite3

import pytest

from src import file_ops, main as main_module
from src.db import initialize_db, recent_runs, scan_checkpoint
from src.file_ops import ScanTally
from src.reporting import group_of, report_verify_status

NAMES = ["a/one", "a/two", "b/three", "b/c/four"]


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "tree"
    for rel in NAMES:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rel * 5)
    return root


@pytest.fixture
def db_path(tmp_path):
    path = str(tmp_path / "runs.db")
    initialize_db(path)
    return path


def _cli(run_cli, db_path, *args):
    return run_cli("--db-path", db_path, "--threads", "1", *args)


def _scan(run_cli, db_path, tree, *args):
    return _cli(run_cli, db_path, "--min-size", "0", *args, "scan", str(tree))


def _status(run_cli, db_path, *args):
    result = _cli(run_cli, db_path, *args, "report-verify-status")
    assert result.exit_code == 0, result.stdout
    return result.stdout


def _files_totals(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT COUNT(*), SUM(size) FROM files").fetchone()
    finally:
        conn.close()


# -- the grouping ---------------------------------------------------------------


@pytest.mark.parametrize("path,depth,group", [
    ("/mnt/a/b/f", 1, "/mnt"),
    ("/mnt/a/b/f", 2, "/mnt/a"),
    ("/mnt/a/b/f", 9, "/mnt/a/b"),
    ("/f", 1, "/"),
    ("rel/x/f", 1, "rel"),
    ("f", 1, "."),
    (None, 1, "(no path)"),
])
def test_group_of(path, depth, group):
    assert group_of(path, depth) == group


# -- no runs ----------------------------------------------------------------------


def test_a_database_with_no_runs(run_cli, db_path, tree):
    from src.file_ops import scan
    scan(str(tree), db_path, 1)
    out = _status(run_cli, db_path)
    rows, size = _files_totals(db_path)
    assert (f"  total: {rows} rows, {size} bytes, {rows} not yet verified, "
            f"0 failed; oldest match never, newest match never") in out
    assert "no scan recorded" in out
    assert "no run recorded" in out


# -- a complete run, and one stopped at its budget -------------------------------


def test_one_complete_verify_run(run_cli, db_path, tree):
    _scan(run_cli, db_path, tree)
    assert _cli(run_cli, db_path, "verify-db").exit_code == 0

    runs = recent_runs(db_path, 10)
    verify = runs[0]
    rows, size = _files_totals(db_path)
    assert verify["action"] == "verify-db"
    assert verify["ended_as"] == "complete"
    assert verify["files_read"] == rows == verify["matched"]
    assert verify["bytes_read"] == size
    assert verify["mismatched"] == verify["unreadable"] == 0
    assert verify["ended"] >= verify["started"]

    out = _status(run_cli, db_path)
    assert (f"  total: {rows} rows, {size} bytes, 0 not yet verified, "
            f"0 failed;") in out
    assert "oldest match never" not in out
    assert "last 2 run(s):" in out
    assert "verify-db (every row)" in out and "(complete)" in out


def test_one_verify_run_stopped_at_its_budget(run_cli, db_path, tree):
    _scan(run_cli, db_path, tree)
    result = _cli(run_cli, db_path, "--max-runtime", "0s", "verify-db")
    assert result.exit_code == 6

    verify = recent_runs(db_path, 1)[0]
    assert verify["ended_as"] == "time budget"
    assert verify["budget"] == 0
    assert verify["files_read"] == 0
    out = _status(run_cli, db_path)
    assert "(time budget, budget 0s)" in out


def test_a_scan_records_its_runs_and_walks(run_cli, db_path, tree,
                                           monkeypatch):
    first = _scan(run_cli, db_path, tree, "--max-runtime", "0s")
    assert first.exit_code == 6
    out = _status(run_cli, db_path)
    assert f"  {tree}: last complete walk never; unfinished walk stopped " in out
    assert "in path 1, after the start" in out

    assert _scan(run_cli, db_path, tree).exit_code == 0
    scans = [run for run in recent_runs(db_path, 10)
             if run["action"] == "scan"]
    assert [run["ended_as"] for run in scans] == ["complete", "time budget"]
    rows, size = _files_totals(db_path)
    assert scans[0]["hashed"] == rows and scans[0]["bytes_read"] == size
    assert scans[0]["scope"] == str(tree)
    out = _status(run_cli, db_path)
    assert f"  {tree}: last complete walk " in out
    assert "unfinished walk" not in out


def test_a_stopped_scan_records_where_it_resumes(run_cli, db_path, tree,
                                                 monkeypatch):
    real = file_ops.process_file
    from src.run_control import STOP_BUDGET, RunControl

    class AfterOne(RunControl):
        done = 0

        @property
        def reason(self):
            return STOP_BUDGET if AfterOne.done >= 1 else None

    def counting(path, db, min_size=0):
        result = real(path, db, min_size)
        AfterOne.done += 1
        return result

    monkeypatch.setattr(file_ops, "process_file", counting)
    monkeypatch.setattr(main_module, "RunControl", AfterOne)
    _scan(run_cli, db_path, tree, "--max-runtime", "1h")
    run = recent_runs(db_path, 1)[0]
    assert run["resume_after"] == str(tree / "a" / "one")
    assert "resumes after" in _status(run_cli, db_path)


def test_a_run_that_fails_is_recorded_as_an_error(run_cli, db_path, tree,
                                                  monkeypatch):
    _scan(run_cli, db_path, tree)

    def broken(*args, **kwargs):
        raise RuntimeError("the verify broke")

    monkeypatch.setattr(main_module, "verify_db", broken)
    with pytest.raises(RuntimeError):
        _cli(run_cli, db_path, "verify-db")
    assert recent_runs(db_path, 1)[0]["ended_as"] == "error"
    out = _status(run_cli, db_path)
    line = [l for l in out.splitlines() if " verify-db " in l][0]
    assert line.endswith("(error)"), "no counts are listed for a run that failed"


def test_a_scan_that_fails_is_recorded_as_an_error(run_cli, db_path, tree,
                                                   monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("the scan broke")

    monkeypatch.setattr(main_module, "_scan_with_checkpoint", broken)
    with pytest.raises(RuntimeError):
        _scan(run_cli, db_path, tree)
    assert recent_runs(db_path, 1)[0]["ended_as"] == "error"


# -- the totals and the groups ----------------------------------------------------------


def test_the_totals_equal_the_files_table(run_cli, db_path, tree):
    _scan(run_cli, db_path, tree)
    (tree / "a" / "two").write_text("changed in place, same length"[:10])
    _cli(run_cli, db_path, "verify-db")
    rows, size = _files_totals(db_path)
    out = _status(run_cli, db_path, "--depth", "9")
    assert f"  total: {rows} rows, {size} bytes" in out
    assert f"  {tree / 'a'}: 2 rows" in out
    assert f"  {tree / 'b'}: 1 rows" in out
    assert f"  {tree / 'b' / 'c'}: 1 rows" in out


def test_mismatched_and_unreadable_files_are_counted_as_failed(run_cli,
                                                               db_path, tree):
    _scan(run_cli, db_path, tree)
    before = (tree / "a" / "one").stat()
    (tree / "a" / "one").write_text("A/ONE" * 5)
    os.utime(tree / "a" / "one", ns=(before.st_atime_ns, before.st_mtime_ns))
    (tree / "b" / "three").unlink()
    _cli(run_cli, db_path, "verify-db")
    out = _status(run_cli, db_path)
    rows, size = _files_totals(db_path)
    assert (f"  total: {rows} rows, {size} bytes, 0 not yet verified, "
            f"2 failed;") in out
    run = recent_runs(db_path, 1)[0]
    assert (run["matched"], run["mismatched"], run["unreadable"]) == (2, 1, 1)
    conn = sqlite3.connect(db_path)
    try:
        (matched_bytes,) = conn.execute(
            "SELECT SUM(size) FROM files "
            "WHERE last_verified > 0").fetchone()
    finally:
        conn.close()
    assert 0 < matched_bytes < size
    assert run["bytes_read"] == matched_bytes, \
        "bytes_read counts the rows that matched"


def test_a_prefix_is_one_group(run_cli, db_path, tree):
    _scan(run_cli, db_path, tree)
    out = _status(run_cli, db_path, "--prefix", str(tree / "b"))
    assert f"verify status of {tree / 'b'}:" in out
    assert f"  {tree / 'b'}: 2 rows" in out
    assert "  total: 2 rows" in out


def test_runs_limits_the_list(run_cli, db_path, tree):
    for _ in range(3):
        _scan(run_cli, db_path, tree)
    out = _status(run_cli, db_path, "--runs", "2")
    assert "last 2 run(s):" in out


def test_the_report_reads_only_the_database(run_cli, db_path, tree):
    """No table is created and no row is written by the report."""
    _scan(run_cli, db_path, tree)
    conn = sqlite3.connect(db_path)
    try:
        before = conn.execute("SELECT name FROM sqlite_master").fetchall()
        rows = conn.execute("SELECT * FROM runs").fetchall()
    finally:
        conn.close()
    _status(run_cli, db_path)
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT name FROM sqlite_master").fetchall() == before
        assert conn.execute("SELECT * FROM runs").fetchall() == rows
    finally:
        conn.close()


# -- the options -------------------------------------------------------------------------


@pytest.mark.parametrize("flag", ["--depth", "--runs"])
def test_report_options_on_another_action_exit_1(run_cli, db_path, flag):
    result = _cli(run_cli, db_path, flag, "2", "audit-db")
    assert result.exit_code == 1
    assert f"{flag} applies only to report-verify-status" in result.stdout


@pytest.mark.parametrize("flag", ["--depth", "--runs"])
def test_report_options_below_one_exit_1(run_cli, db_path, flag):
    result = _cli(run_cli, db_path, flag, "0", "report-verify-status")
    assert result.exit_code == 1
    assert f"{flag} must be 1 or more" in result.stdout


# -- a name that is not valid UTF-8 -------------------------------------------------------


def test_a_checkpoint_and_a_run_keep_a_name_that_is_not_utf8(tmp_path,
                                                             db_path,
                                                             monkeypatch):
    """sqlite3 cannot bind such a name as text, so the checkpoint and the run
    record store the bytes. The scan stops after the first file, whose name
    is not valid UTF-8, and the next scan resumes after it."""
    root = tmp_path / os.fsdecode(b"dir\x82")
    root.mkdir()
    first = os.fsdecode(os.fsencode(str(root)) + b"/a\x82")
    with open(first, "w") as handle:
        handle.write("a")
    (root / "b").write_text("b")

    from src.run_control import STOP_BUDGET, RunControl

    class AfterOne(RunControl):
        @property
        def reason(self):
            return STOP_BUDGET if self.taken else None

    real = file_ops._scan_one

    def taking(path, db, tally):
        real(path, db, tally)
        control.taken = True

    monkeypatch.setattr(file_ops, "_scan_one", taking)
    control = AfterOne(None)
    control.taken = False
    tally = ScanTally(0)
    main_module._scan_with_checkpoint([str(root)], db_path, 1, tally, control)
    assert tally.stopped == STOP_BUDGET
    assert scan_checkpoint(db_path, str(root)) == (0, first)


def test_a_run_counts_only_the_bytes_it_verified(run_cli, db_path, tree):
    _scan(run_cli, db_path, tree)
    _cli(run_cli, db_path, "verify-db")
    _cli(run_cli, db_path, "--max-runtime", "0s", "verify-db")
    assert recent_runs(db_path, 1)[0]["bytes_read"] == 0


def test_the_oldest_match_ignores_an_older_failure(db_path):
    from src.db import ensure_verify_state, record_verify_results
    from src.reporting import _when
    conn = sqlite3.connect(db_path)
    with conn:
        conn.executemany(
            "INSERT INTO files (md5sum, size, last_modified, path) "
            "VALUES ('m', 1, 1, ?)", [("/g/a",), ("/g/b",)])
    conn.close()
    ensure_verify_state(db_path)
    record_verify_results(db_path, [("/g/a", "m", "matched", 200_000),
                                    ("/g/b", "m", "unreadable", 100_000)])
    lines = report_verify_status(db_path)
    assert (f"  /g: 2 rows, 2 bytes, 0 not yet verified, 1 failed; oldest "
            f"match {_when(200_000)}, newest match {_when(200_000)}") in lines


@pytest.mark.parametrize("prefix", [None, "/p"])
def test_the_status_reads_every_row_across_pages(db_path, prefix):
    from src.db import iter_verify_status
    conn = sqlite3.connect(db_path)
    with conn:
        conn.executemany(
            "INSERT INTO files (md5sum, size, last_modified, path) "
            "VALUES ('m', 1, 1, ?)", [(f"/p/{n:02}",) for n in range(7)])
    conn.close()
    rows = [path for path, _, _ in iter_verify_status(db_path, prefix,
                                                       page_size=2)]
    assert rows == [f"/p/{n:02}" for n in range(7)]
