"""#122 -- verify-db stops at a time budget or a signal, and the next run
continues with the oldest work.

The order: rows whose last verify failed, then rows never verified (by path),
then the oldest match. A run reads a row at most once. A run that stops early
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
    ensure_verify_state,
    initialize_db,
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


def _state(db_path: str) -> dict[str, tuple[int, str]]:
    conn = sqlite3.connect(db_path)
    try:
        return {path: (when, result) for path, when, result in conn.execute(
            "SELECT path, last_verified, last_result FROM verify_state")}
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

    unread = sorted(str(tree / name) for name in NAMES
                    if str(tree / name) not in first)
    oldest_first = sorted(first, key=lambda path: (state[path][0], path))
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
    """Keyset pages over three phases, with ties in time."""
    db_path = str(tmp_path / "x.db")
    initialize_db(db_path)
    conn = sqlite3.connect(db_path)
    with conn:
        conn.executemany(
            "INSERT INTO files (md5sum, size, last_modified, path) "
            "VALUES ('m', 1, 1, ?)", [(f"/p/{n:02}",) for n in range(11)])
    conn.close()
    ensure_verify_state(db_path)
    record_verify_results(db_path, [
        (f"/p/{n:02}", "m", "matched" if n % 2 else "unreadable", 200 - n // 2)
        for n in range(7)])

    # Times: 00 and 01 at 200, 02 and 03 at 199, 04 and 05 at 198, 06 at 197.
    # Oldest first, so the later paths come first within each outcome.
    rows = [path for path, _ in iter_verify_order(db_path, 1000,
                                                    page_size=2)]
    assert sorted(rows) == [f"/p/{n:02}" for n in range(11)]
    assert rows == ["/p/06", "/p/04", "/p/02", "/p/00",
                    "/p/07", "/p/08", "/p/09", "/p/10",
                    "/p/05", "/p/03", "/p/01"]
    assert [path for path, _ in iter_verify_order(db_path, 200,
                                                    page_size=2)] == [
        "/p/06", "/p/04", "/p/02", "/p/07", "/p/08", "/p/09", "/p/10",
        "/p/05", "/p/03"], \
        "a row verified at or after the run's start is left out"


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
    assert read == [str(tree / "f00")]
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
    corrupt_in_place(tree / "f00")
    monkeypatch.setattr(main_module, "RunControl",
                        lambda seconds: stepping_control(3))
    result = _verify(run_cli, db_path, "--max-runtime", "1h")
    assert "verify stopped" in result.stdout
    assert result.exit_code == 4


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
