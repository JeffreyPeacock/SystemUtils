"""#123 -- scan stops at a time budget or a signal, and the next scan of the
same paths continues the walk where it stopped.

The walk is in a stable order: in each directory the files by name, then the
subdirectories by name. A stopped scan has read a run of files from the start
of that order with no gap, and the checkpoint is the last of them.
"""

from __future__ import annotations

import os
import signal
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from src import file_ops, main as main_module, regular_files
from src.db import initialize_db, scan_checkpoint
from src.file_ops import ScanTally
from src.regular_files import SkippedEntries, walk_key, walk_regular_files
from src.run_control import STOP_BUDGET, RunControl

EXIT_PARTIAL = 6

LAYOUT = ["b", "a/z", "a/y", "a/c/x", "a/c/w", "d/v", "d/e/u", "f/t", "z"]


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "tree"
    for rel in LAYOUT:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rel * 3)
    return root


@pytest.fixture
def db_path(tmp_path):
    path = str(tmp_path / "scan.db")
    initialize_db(path)
    return path


def full_order(root: Path) -> list[str]:
    return list(walk_regular_files(str(root), SkippedEntries()))


def recorded(db_path: str) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {path for (path,) in conn.execute("SELECT path FROM files")}
    finally:
        conn.close()


def tables(db_path: str) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {name for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        conn.close()


class StopAfter(RunControl):
    """A control that stops once `files` files have been processed."""

    def __init__(self, files: int):
        super().__init__(None)
        self.files = files
        self.done = 0

    @property
    def reason(self):
        return STOP_BUDGET if self.done >= self.files else None

    def describe(self):
        return "stopped at its time budget of 0s"


@pytest.fixture
def stop_after(monkeypatch):
    """A StopAfter control fed by every process_file call."""
    controls: list[StopAfter] = []
    real = file_ops.process_file

    def counting(path, db, min_size=0):
        result = real(path, db, min_size)
        for control in controls:
            control.done += 1
        return result

    monkeypatch.setattr(file_ops, "process_file", counting)

    def make(files: int) -> StopAfter:
        control = StopAfter(files)
        controls.append(control)
        return control

    return make


# -- the walk ----------------------------------------------------------------------


def test_the_walk_lists_files_before_subdirectories_by_name(tree):
    order = [os.path.relpath(p, tree) for p in full_order(tree)]
    assert order == ["b", "z", "a/y", "a/z", "a/c/w", "a/c/x", "d/v",
                     "d/e/u", "f/t"]
    keys = [walk_key(str(tree), str(tree / p)) for p in order]
    assert keys == sorted(keys)


def test_walk_key():
    assert walk_key("/t", "/t/a/b") == [(1, "a"), (0, "b")]
    assert walk_key("/t", "/t") is None
    assert walk_key("/t", "/u/a") is None


def test_a_resumed_walk_yields_exactly_the_files_after_the_checkpoint(tree):
    order = full_order(tree)
    for index, checkpoint in enumerate(order):
        resumed = list(walk_regular_files(str(tree), SkippedEntries(),
                                          checkpoint))
        assert resumed == order[index + 1:], checkpoint


def test_a_resumed_walk_does_not_enter_a_directory_before_the_checkpoint(
        tree, monkeypatch):
    roots = []
    real = os.walk

    def recording(top, *args, **kwargs):
        for entry in real(top, *args, **kwargs):
            roots.append(os.path.relpath(entry[0], tree))
            yield entry

    monkeypatch.setattr(regular_files.os, "walk", recording)
    list(walk_regular_files(str(tree), SkippedEntries(), str(tree / "d/v")))
    assert "a" not in roots and "a/c" not in roots
    assert {"d", "d/e", "f"} <= set(roots)


def test_a_checkpoint_outside_the_tree_is_not_used(tree):
    assert list(walk_regular_files(str(tree), SkippedEntries(),
                                   "/elsewhere/x")) == full_order(tree)


# -- the scan --------------------------------------------------------------------------


def scan_paths(db_path, paths, control=None):
    tally = ScanTally(0)
    main_module._scan_with_checkpoint([str(p) for p in paths], db_path, 1,
                                      tally, control or RunControl(None))
    return tally


def test_a_stopped_scan_reads_a_run_from_the_start_with_no_gap(
        tree, db_path, stop_after):
    order = full_order(tree)
    tally = scan_paths(db_path, [tree], stop_after(4))

    assert tally.stopped == STOP_BUDGET
    assert recorded(db_path) == set(order[:4])
    assert tally.last_taken == order[3]
    assert scan_checkpoint(db_path, str(tree)) == (0, order[3])


def test_the_next_scan_continues_and_then_starts_again_at_the_top(
        tree, db_path, stop_after):
    order = full_order(tree)
    scan_paths(db_path, [tree], stop_after(4))

    second = scan_paths(db_path, [tree])
    assert second.stopped is None
    assert second.hashed == len(order) - 4 and second.skipped == 0
    assert second.resumed_after == order[3]
    assert recorded(db_path) == set(order)
    assert scan_checkpoint(db_path, str(tree)) is None

    third = scan_paths(db_path, [tree])
    assert third.skipped == len(order), "a complete pass starts at the top"
    assert third.resumed_after is None


def test_another_set_of_paths_starts_at_the_top(tree, db_path, stop_after,
                                                tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "o").write_text("o")
    scan_paths(db_path, [tree], stop_after(4))

    tally = scan_paths(db_path, [tree, other])
    assert tally.resumed_after is None
    assert tally.skipped == 4
    assert tally.hashed == len(LAYOUT) - 4 + 1
    assert scan_checkpoint(db_path, str(tree)) == (0, full_order(tree)[3]), \
        "the checkpoint of the other list is kept"


def test_a_stop_in_the_second_path_resumes_in_the_second_path(
        tree, db_path, stop_after, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    for name in ("o1", "o2", "o3"):
        (other / name).write_text(name)
    key = f"{tree},{other}"
    scan_paths(db_path, [tree, other], stop_after(len(LAYOUT) + 1))
    assert scan_checkpoint(db_path, key) == (1, str(other / "o1"))

    tally = scan_paths(db_path, [tree, other])
    assert tally.hashed == 2 and tally.skipped == 0
    assert tally.resumed_after == str(other / "o1")


def test_a_stop_before_any_file_resumes_at_the_start(tree, db_path,
                                                     stop_after):
    tally = scan_paths(db_path, [tree], stop_after(0))
    assert recorded(db_path) == set()
    assert scan_checkpoint(db_path, str(tree)) == (0, None)
    assert "continues after the start of the walk" in "\n".join(
        tally.summary_lines())

    second = scan_paths(db_path, [tree])
    assert second.hashed == len(LAYOUT)
    assert second.resumed_after is None, "nothing was skipped"


def test_a_stop_between_file_paths_resumes_at_the_next_path(tree, db_path, stop_after):
    tally = scan_paths(db_path, [tree / "b", tree / "z"], stop_after(1))
    assert recorded(db_path) == {str(tree / "b")}
    assert scan_checkpoint(db_path, f"{tree / 'b'},{tree / 'z'}") == (
        1, None)
    assert tally.last_taken is None
    again = scan_paths(db_path, [tree / "b", tree / "z"])
    assert again.resumed_after == str(tree / "z")
    assert again.hashed == 1 and again.skipped == 0


def test_a_partial_scan_removes_no_row_it_did_not_reach(tree, db_path,
                                                        stop_after):
    """`f/t` is one byte, below the floor of 2, and last in the walk. A
    scan that stops before it must not delete its row."""
    (tree / "f" / "t").write_text("t")
    scan_paths(db_path, [tree])
    tally = ScanTally(2)
    main_module._scan_with_checkpoint([str(tree)], db_path, 1, tally,
                                      stop_after(3))
    assert str(tree / "f" / "t") in recorded(db_path)
    assert tally.removed_below_min_size == 0


def test_initialize_db_does_not_create_the_checkpoint_table(db_path):
    assert "scan_state" not in tables(db_path)


def test_a_complete_scan_creates_no_checkpoint_table(tree, db_path):
    scan_paths(db_path, [tree])
    assert "scan_state" not in tables(db_path)


# -- the command line ---------------------------------------------------------------


def _scan(run_cli, db_path, path, *args):
    return run_cli("--db-path", db_path, "--threads", "1", "--min-size", "0",
                   *args, "scan", str(path))


def test_a_budget_of_zero_exits_6_and_resumes_at_the_start(run_cli, tree,
                                                           db_path):
    result = _scan(run_cli, db_path, tree, "--max-runtime", "0s")
    assert result.exit_code == EXIT_PARTIAL
    assert "scan stopped at its time budget of 0s: 0 hashed" in result.stdout
    assert "continues after the start of the walk" in result.stdout

    again = _scan(run_cli, db_path, tree)
    assert again.exit_code == 0
    assert f"scan complete: {len(LAYOUT)} hashed" in again.stdout
    assert "resumed after" not in again.stdout


def test_a_failure_outranks_a_stop(run_cli, tree, db_path, tmp_path):
    result = run_cli("--db-path", db_path, "--threads", "1", "--min-size",
                     "0", "--max-runtime", "0s", "scan",
                     f"{tmp_path / 'missing'},{tree}")
    assert "scan stopped" in result.stdout
    assert result.exit_code == 3


def test_sigterm_stops_the_scan_with_no_gap(run_cli, tree, db_path,
                                            monkeypatch):
    before = signal.getsignal(signal.SIGTERM)
    real = file_ops.process_file
    calls = []

    def then_terminate(path, db, min_size=0):
        result = real(path, db, min_size)
        calls.append(path)
        if len(calls) == 2:
            os.kill(os.getpid(), signal.SIGTERM)
        return result

    monkeypatch.setattr(file_ops, "process_file", then_terminate)
    result = _scan(run_cli, db_path, tree)

    assert result.exit_code == EXIT_PARTIAL
    assert "scan stopped by SIGTERM" in result.stdout
    order = full_order(tree)
    assert recorded(db_path) == set(order[:len(calls)])
    assert len(calls) < len(order)
    assert signal.getsignal(signal.SIGTERM) is before


@pytest.mark.parametrize("stop", [5, 17, 33])
def test_four_workers_still_read_a_run_with_no_gap(tmp_path, stop_after,
                                                   stop):
    """Workers finish out of order, but they take files in queue order under
    one lock, so what was read is still a run from the start of the walk."""
    root = tmp_path / "many"
    for n in range(60):
        path = root / f"d{n % 4}" / f"f{n:02}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(n))
    db_path = str(tmp_path / "many.db")
    initialize_db(db_path)
    tally = ScanTally(0)
    main_module._scan_with_checkpoint([str(root)], db_path, 4, tally,
                                      stop_after(stop))
    order = full_order(root)
    got = recorded(db_path)
    assert got == set(order[:len(got)])
    assert tally.last_taken == order[len(got) - 1]


def test_the_walk_stops_when_the_scan_stops(tree, db_path, stop_after,
                                            monkeypatch):
    """Without the producer's check the workers would still leave every file
    unread, but the walk would go on to the end of the tree."""
    walked = []
    real = file_ops.walk_regular_files

    def counting(top, skipped, resume_after=None):
        for path in real(top, skipped, resume_after):
            walked.append(path)
            yield path

    monkeypatch.setattr(file_ops, "walk_regular_files", counting)
    scan_paths(db_path, [tree], stop_after(0))
    assert len(walked) <= 1


class SlowCheck(StopAfter):
    """The fifth check made by a worker takes 0.3 s, and its start and end
    are recorded."""

    def __init__(self, files: int):
        super().__init__(files)
        self.worker_calls = 0
        self.window = None

    @property
    def reason(self):
        if threading.current_thread().name.startswith("ThreadPool"):
            self.worker_calls += 1
            if self.worker_calls == 5:
                began = time.monotonic()
                time.sleep(0.3)
                self.window = (began, time.monotonic(),
                               threading.current_thread().name)
        return STOP_BUDGET if self.done >= self.files else None


def test_take_and_check_are_one_step(tmp_path, monkeypatch):
    """While one worker checks whether to read the file it took, no other
    worker takes a file. Otherwise a later file can be read while the earlier
    one is dropped: a gap that the checkpoint does not show."""
    root = tmp_path / "many"
    root.mkdir()
    for n in range(40):
        (root / f"f{n:02}").write_text(str(n))
    db_path = str(tmp_path / "many.db")
    initialize_db(db_path)
    takes = []

    class LoggedQueue(file_ops.Queue):
        def get(self, *args, **kwargs):
            item = super().get(*args, **kwargs)
            takes.append((time.monotonic(), threading.current_thread().name))
            return item

    monkeypatch.setattr(file_ops, "Queue", LoggedQueue)
    control = SlowCheck(20)
    real = file_ops.process_file

    def counting(path, db, min_size=0):
        result = real(path, db, min_size)
        control.done += 1
        return result

    monkeypatch.setattr(file_ops, "process_file", counting)
    main_module._scan_with_checkpoint([str(root)], db_path, 4, ScanTally(0),
                                      control)
    began, ended, name = control.window
    assert [t for t, who in takes if began < t < ended and who != name] == []


def test_the_summary_names_the_resume_point(run_cli, tree, db_path,
                                            stop_after, monkeypatch):
    control = stop_after(3)
    monkeypatch.setattr(main_module, "RunControl", lambda seconds: control)
    first = _scan(run_cli, db_path, tree, "--max-runtime", "1h")
    point = full_order(tree)[2]
    assert first.exit_code == EXIT_PARTIAL
    assert (f"the next scan of the same paths continues after {point}"
            in first.stdout)

    monkeypatch.setattr(main_module, "RunControl", RunControl)
    second = _scan(run_cli, db_path, tree)
    assert second.exit_code == 0
    assert (f"resumed after {point}; a file added before that point is "
            f"found by the next full pass") in second.stdout
