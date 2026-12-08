"""#122 -- verify-db stops at a time budget or a signal, and the next run
continues with the oldest work.

The order: rows whose last read failed (-1, by row id), then rows not yet
verified (NULL, by row id), then the oldest match. A run reads a row at most
once. A run that stops early
exits 6, unless a mismatch (4) or an unreadable file (3) wins.
"""

from __future__ import annotations

import itertools
import os
import signal
import sqlite3
import time
from pathlib import Path

import pytest

from src import file_ops, main as main_module
from src.db import (
    initialize_db,
    recent_runs,
    iter_verify_order,
    record_verify_results,
)
from src.file_ops import scan, verify_db
from src.run_control import (
    STOP_BUDGET,
    STOP_SIGNAL,
    RunControl,
    format_duration,
    parse_duration,
    stop_on_signals,
)

EXIT_PARTIAL = 6
NAMES = [f"f{n:02}" for n in range(12)]


def corrupt_in_place(path: Path) -> None:
    before = path.stat()
    path.write_bytes(bytes((b + 1) % 256 for b in path.read_bytes()))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


def stepping_control(checks: int) -> RunControl:
    """A control whose budget ends at its `checks`-th question. The clock
    moves one second each time it is read."""
    clock = itertools.count()
    return RunControl(checks, clock=lambda: next(clock))


@pytest.fixture
def scanned(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    for name in NAMES:
        (tree / name).write_text(name * 3)
    db_path = str(tmp_path / "verify.db")
    initialize_db(db_path)
    scan(str(tree), db_path, 2)
    return tree, db_path


@pytest.fixture
def read_order(monkeypatch):
    """The paths verify_one_recording was called with, in order."""
    order: list[str] = []
    real = file_ops.verify_one_recording

    def recording(path, stored, tally):
        order.append(path)
        return real(path, stored, tally)

    monkeypatch.setattr(file_ops, "verify_one_recording", recording)
    return order


def _state(db_path: str) -> dict[str, int]:
    """last_verified of each row read: a time, or -1 for a failure."""
    conn = sqlite3.connect(db_path)
    try:
        return dict(conn.execute(
            "SELECT path, last_verified FROM files "
            "WHERE last_verified IS NOT NULL"))
    finally:
        conn.close()


def _ids(db_path: str) -> dict[str, int]:
    conn = sqlite3.connect(db_path)
    try:
        return {path: id_ for id_, path in conn.execute(
            "SELECT id, path FROM files")}
    finally:
        conn.close()


# -- durations and the control ----------------------------------------------------


@pytest.mark.parametrize("text,seconds", [("5h", 18000), ("90m", 5400),
                                          ("1h30m", 5400), ("45s", 45),
                                          ("0s", 0), ("1h0m5s", 3605)])
def test_parse_duration(text, seconds):
    assert parse_duration(text) == seconds


@pytest.mark.parametrize("text", ["", "5", "5x", "-1h", "1m1h", "h", "1.5h"])
def test_a_bad_duration_is_refused(text):
    with pytest.raises(ValueError, match="not a duration"):
        parse_duration(text)


@pytest.mark.parametrize("seconds,text", [(0, "0s"), (45, "45s"),
                                          (5400, "1h30m"), (3605, "1h5s")])
def test_format_duration(seconds, text):
    assert format_duration(seconds) == text


def test_a_control_without_a_budget_never_stops():
    control = RunControl(None, clock=itertools.count().__next__)
    assert control.reason is None
    assert control.describe() == "complete"


def test_a_control_stops_when_its_budget_ends():
    control = stepping_control(3)
    assert [control.reason for _ in range(3)] == [None, None, STOP_BUDGET]
    assert control.describe() == "stopped at its time budget of 3s"


def test_a_signal_stops_the_control_and_restores_the_handlers():
    before = signal.getsignal(signal.SIGTERM)
    control = RunControl(None)
    with stop_on_signals(control):
        assert signal.getsignal(signal.SIGTERM) is not before
        os.kill(os.getpid(), signal.SIGTERM)
        assert control.reason == STOP_SIGNAL
        assert signal.getsignal(signal.SIGTERM) is before, \
            "a second signal must act as before the run"
    assert signal.getsignal(signal.SIGTERM) is before
    assert control.describe() == "stopped by SIGTERM"


# -- the order -----------------------------------------------------------------------


def test_a_budget_stops_the_run_part_way(scanned, read_order):
    tree, db_path = scanned
    tally = verify_db(db_path, 1, control=stepping_control(4))

    assert tally.stopped == STOP_BUDGET
    assert 1 <= tally.checked < len(NAMES)
    assert tally.unreadable == 0, "a cancelled file is not unreadable"
    assert len(_state(db_path)) == tally.checked == len(read_order)
    assert tally.remaining == len(NAMES) - tally.checked


def test_the_next_run_starts_with_the_rows_the_first_did_not_read(
        scanned, read_order):
    tree, db_path = scanned
    verify_db(db_path, 1, control=stepping_control(4))
    first = list(read_order)
    state = _state(db_path)
    read_order.clear()

    tally = verify_db(db_path, 1)

    ids = _ids(db_path)
    unread = sorted((str(tree / name) for name in NAMES
                     if str(tree / name) not in first), key=ids.__getitem__)
    oldest_first = sorted(first, key=lambda path: (state[path], ids[path]))
    assert read_order == unread + oldest_first
    assert tally.stopped is None
    assert tally.remaining == 0


def test_a_budget_longer_than_the_scope_verifies_everything(scanned):
    _, db_path = scanned
    tally = verify_db(db_path, 2, control=stepping_control(10_000))
    assert tally.stopped is None
    assert tally.matched == len(NAMES)
    assert tally.remaining == 0


def test_a_failed_row_comes_first(scanned, read_order):
    tree, db_path = scanned
    verify_db(db_path, 1)
    corrupt_in_place(tree / "f07")
    verify_db(db_path, 1)
    read_order.clear()

    verify_db(db_path, 1)
    assert read_order[0] == str(tree / "f07")


def test_a_row_never_verified_comes_before_an_old_match(scanned, read_order):
    tree, db_path = scanned
    verify_db(db_path, 1)
    (tree / "new").write_text("new")
    scan(str(tree), db_path, 1)
    read_order.clear()

    verify_db(db_path, 1)
    assert read_order[0] == str(tree / "new")


def test_a_run_reads_each_row_once_across_pages(tmp_path):
    """Keyset pages over both phases, with ties in time."""
    db_path = str(tmp_path / "x.db")
    initialize_db(db_path)
    conn = sqlite3.connect(db_path)
    with conn:
        conn.executemany(
            "INSERT INTO files (md5sum, size, last_modified, path) "
            "VALUES ('m', 1, 1, ?)", [(f"/p/{n:02}",) for n in range(11)])
    conn.close()
    record_verify_results(db_path, [
        (f"/p/{n:02}", "m", "matched" if n % 2 else "unreadable", 200 - n // 4)
        for n in range(1, 10)])

    # Failed: 02, 04, 06, 08. Not yet verified: 00 and 10. Matched: 01 and 03
    # at 200, 05 and 07 at 199, 09 at 198. Ids are the insert order here.
    rows = [path for path, _ in iter_verify_order(db_path, 1000,
                                                    page_size=2)]
    assert rows == ["/p/02", "/p/04", "/p/06", "/p/08", "/p/00", "/p/10",
                    "/p/09", "/p/05", "/p/07", "/p/01", "/p/03"]
    assert [path for path, _ in iter_verify_order(db_path, 200,
                                                    page_size=2)] == \
        rows[:-2], "a row verified at or after the run's start is left out"


@pytest.mark.parametrize("second_run_at", [1_000_000.0, 999_000.0],
                         ids=["same millisecond", "clock set back"])
def test_a_run_reads_every_row_whatever_the_clock_says(
        scanned, monkeypatch, second_run_at):
    """A run leaves out the rows matched at or after its start. A run that
    starts in the millisecond the last one ended, or after the clock was set
    back, must still read every row once (CI found this on a fast runner)."""
    _, db_path = scanned
    monkeypatch.setattr(file_ops.time, "time", lambda: 1_000_000.0)
    verify_db(db_path, 2)
    monkeypatch.setattr(file_ops.time, "time", lambda: second_run_at)

    tally = verify_db(db_path, 2)

    assert tally.checked == tally.matched == len(NAMES)
    assert tally.remaining == 0
    assert tally.started_ms == 1_000_000_001
    assert set(_state(db_path).values()) == {1_000_000_001}


def test_a_row_with_no_path_is_read_once(tmp_path):
    """A NULL path is never verified, so it is NULL in last_verified too. It
    is read first, by a query of its own, and not again by row id."""
    db_path = str(tmp_path / "x.db")
    initialize_db(db_path)
    conn = sqlite3.connect(db_path)
    with conn:
        conn.executemany(
            "INSERT INTO files (md5sum, size, last_modified, path) "
            "VALUES ('m', 1, 1, ?)", [(None,), ("/p/a",)])
    conn.close()
    assert [path for path, _ in iter_verify_order(db_path, 1000)] == \
        [None, "/p/a"]


def test_a_stop_cancels_the_files_not_yet_started(scanned, monkeypatch):
    """One thread, and a slow hash: when the budget ends, one file is being
    read and the others wait in the pool. Only the one being read is read."""
    tree, db_path = scanned
    real = file_ops.verify_one_recording
    read = []

    def slow(path, stored, tally):
        read.append(path)
        time.sleep(0.3)
        return real(path, stored, tally)

    monkeypatch.setattr(file_ops, "verify_one_recording", slow)
    tally = verify_db(db_path, 1, control=stepping_control(4))
    ids = _ids(db_path)
    assert read == [min(ids, key=ids.__getitem__)]
    assert tally.checked == 1


def test_rows_matched_before_the_run_count_as_remaining(scanned):
    _, db_path = scanned
    verify_db(db_path, 2)
    tally = verify_db(db_path, 2, control=stepping_control(1))
    assert tally.checked == 0
    assert tally.remaining == len(NAMES)


def test_a_prefix_scopes_the_remaining_count(scanned):
    tree, db_path = scanned
    tally = verify_db(db_path, 1, prefix=str(tree / "f0"))
    assert tally.matched == 10
    assert tally.remaining == 0


# -- the command line ------------------------------------------------------------------


def _verify(run_cli, db_path, *args):
    return run_cli("--db-path", db_path, "--threads", "1", *args, "verify-db")


def test_a_budget_of_zero_reads_nothing_and_exits_6(run_cli, scanned):
    _, db_path = scanned
    result = _verify(run_cli, db_path, "--max-runtime", "0s")
    assert result.exit_code == EXIT_PARTIAL
    assert ("verify stopped at its time budget of 0s: checked 0"
            in result.stdout)
    assert f"{len(NAMES)} row(s) in scope have no match" in result.stdout
    assert "max_runtime = 0s  (set)" in result.stdout


def test_a_complete_run_with_a_budget_exits_0(run_cli, scanned):
    _, db_path = scanned
    result = _verify(run_cli, db_path, "--max-runtime", "1h")
    assert result.exit_code == 0
    assert "verify complete: checked 12" in result.stdout
    assert "0 row(s) in scope have no match" in result.stdout


def test_a_mismatch_outranks_a_stop(run_cli, scanned, monkeypatch):
    tree, db_path = scanned
    # The first row read: rows not verified are read by row id, and the scan's
    # workers insert in no fixed order.
    ids = _ids(db_path)
    corrupt_in_place(Path(min(ids, key=ids.__getitem__)))
    monkeypatch.setattr(main_module, "RunControl",
                        lambda seconds: stepping_control(3))
    result = _verify(run_cli, db_path, "--max-runtime", "1h")
    assert "verify stopped" in result.stdout
    assert result.exit_code == 4


def test_the_bytes_of_a_run_are_the_rows_it_matched(run_cli, scanned,
                                                    monkeypatch):
    """A run stopped part way, in the millisecond the last full run ended:
    its bytes are the rows it read, not the rows the last run read."""
    _, db_path = scanned
    monkeypatch.setattr(file_ops.time, "time", lambda: 1_000_000.0)
    verify_db(db_path, 2)
    monkeypatch.setattr(main_module, "RunControl",
                        lambda seconds: stepping_control(3))

    result = _verify(run_cli, db_path, "--max-runtime", "1h")

    assert result.exit_code == EXIT_PARTIAL
    run = recent_runs(db_path, 1)[0]
    conn = sqlite3.connect(db_path)
    try:
        (size,) = conn.execute(
            "SELECT SUM(size) FROM files WHERE last_verified = ?",
            (1_000_000_001,)).fetchone()
    finally:
        conn.close()
    assert 0 < run["files_read"] < len(NAMES)
    assert run["bytes_read"] == size


def test_sigterm_stops_the_run_and_keeps_what_it_finished(
        run_cli, scanned, monkeypatch):
    tree, db_path = scanned
    before = signal.getsignal(signal.SIGTERM)
    real = file_ops.verify_one_recording
    calls = []

    def then_terminate(path, stored, tally):
        outcome = real(path, stored, tally)
        calls.append(path)
        if len(calls) == 1:
            os.kill(os.getpid(), signal.SIGTERM)
        return outcome

    monkeypatch.setattr(file_ops, "verify_one_recording", then_terminate)
    result = _verify(run_cli, db_path)

    assert result.exit_code == EXIT_PARTIAL
    assert "verify stopped by SIGTERM" in result.stdout
    assert set(_state(db_path)) == set(calls)
    assert len(calls) < len(NAMES)
    assert signal.getsignal(signal.SIGTERM) is before


@pytest.mark.parametrize("value", ["5", "1.5h", "abc"])
def test_a_bad_max_runtime_exits_1(run_cli, scanned, value):
    _, db_path = scanned
    result = _verify(run_cli, db_path, "--max-runtime", value)
    assert result.exit_code == 1
    assert "--max-runtime:" in result.stdout


def test_max_runtime_on_another_action_exits_1(run_cli, scanned):
    _, db_path = scanned
    result = run_cli("--db-path", db_path, "--max-runtime", "1h", "audit-db")
    assert result.exit_code == 1
    assert "--max-runtime does not apply to audit-db" in result.stdout
