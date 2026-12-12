"""move-tree (#137): rewrite the recorded paths of a tree that moved.

Owner decisions, 2026-12-11: only a report without --apply; last_verified is
kept; each new path is checked and every problem listed, but the rows move
anyway; a new path that is already recorded stops the move; scan_state and
runs stay as they are.
"""

import os
import shutil
from pathlib import Path

import pytest

from src import db
from src.db import store_file_info
from src.md5sum import hash_file
from src.move_tree import EXIT_PROBLEM, option_problem


def _rows(db_path):
    """{path: (md5sum, size, last_modified, last_verified)} of every row."""
    return {path: rest for path, *rest in db._read_all(
        db_path,
        "SELECT path, md5sum, size, last_modified, last_verified FROM files")}


def _set_verified(db_path, value):
    db.with_connection(
        db_path,
        lambda conn: conn.execute("UPDATE files SET last_verified = ?", (value,)),
        commit=True, description="set last_verified")


@pytest.fixture
def moved_tree(tmp_path, db_path):
    """`old/V` recorded and copied to `new/V` with its mtimes, plus a sibling
    `old/VX` that is not part of the tree. Returns (old, new)."""
    old, new = tmp_path / "old" / "V", tmp_path / "new" / "V"
    (old / "a").mkdir(parents=True)
    (old / "a" / "one.txt").write_bytes(b"one")
    (old / "it's, %_.txt").write_bytes(b"awkward name")
    sibling = tmp_path / "old" / "VX" / "three.txt"
    sibling.parent.mkdir()
    sibling.write_bytes(b"not in the tree")
    for path in (old / "a" / "one.txt", old / "it's, %_.txt", sibling):
        store_file_info(db_path, str(path), hash_file(str(path)))
    _set_verified(db_path, 1_700_000_000_000)
    new.parent.mkdir()
    shutil.copytree(old, new)          # copy2: the mtimes come along
    return str(old), str(new)


def _move(run_cli, db_path, old, new, *extra):
    return run_cli("--db-path", db_path, "move-tree", "--from", old,
                   "--to", new, *extra)


def test_without_apply_nothing_changes(run_cli, db_path, moved_tree):
    old, new = moved_tree
    before = _rows(db_path)

    result = _move(run_cli, db_path, old, new)

    assert result.exit_code == 0
    assert "rows to move  : 2" in result.stdout
    assert "DRY RUN: nothing was changed" in result.stdout
    assert _rows(db_path) == before


def test_apply_moves_only_the_tree_and_changes_only_the_path(run_cli, db_path,
                                                             moved_tree):
    old, new = moved_tree
    before = _rows(db_path)

    result = _move(run_cli, db_path, old, new, "--apply")

    assert result.exit_code == 0, result.stdout
    assert "moved         : 2 row(s)" in result.stdout
    after = _rows(db_path)
    expected = {(new + path[len(old):] if path.startswith(old + "/") else path):
                values for path, values in before.items()}
    assert after == expected
    # The sibling whose name starts with the same characters did not move.
    assert any("/old/VX/" in path for path in after)


def test_last_verified_is_kept(run_cli, db_path, moved_tree):
    """The trigger clears last_verified on a path change; the move puts the
    old value back, because the contents did not change."""
    old, new = moved_tree

    _move(run_cli, db_path, old, new, "--apply")

    assert {values[3] for values in _rows(db_path).values()} == {1_700_000_000_000}


def test_like_wildcards_in_the_prefix_match_only_themselves(run_cli, tmp_path,
                                                            db_path):
    """`_` and `%` are wildcards in LIKE (#96). `/x/V_` must not take `/x/VX`."""
    real = tmp_path / "V_" / "f"
    other = tmp_path / "VX" / "f"
    for path in (real, other):
        path.parent.mkdir()
        path.write_bytes(b"data")
        store_file_info(db_path, str(path), hash_file(str(path)))

    result = _move(run_cli, db_path, str(tmp_path / "V_"),
                   str(tmp_path / "moved"))

    assert "rows to move  : 1" in result.stdout


def test_a_recorded_new_path_stops_the_move(run_cli, db_path, moved_tree):
    old, new = moved_tree
    taken = os.path.join(new, "a", "one.txt")
    store_file_info(db_path, taken, hash_file(taken))
    before = _rows(db_path)

    dry = _move(run_cli, db_path, old, new)
    result = _move(run_cli, db_path, old, new, "--apply")

    assert dry.exit_code == EXIT_PROBLEM
    assert "STOPPED" in dry.stdout
    assert result.exit_code == EXIT_PROBLEM
    assert "conflicts     : 1 " in result.stdout
    assert f"already recorded: {taken}" in result.stdout
    assert "nothing was moved" in result.stdout
    assert _rows(db_path) == before


def test_a_conflict_recorded_after_the_check_still_stops_the_move(db_path,
                                                                 moved_tree):
    """move_tree checks again inside its transaction."""
    old, new = moved_tree
    taken = os.path.join(new, "a", "one.txt")
    store_file_info(db_path, taken, hash_file(taken))
    before = _rows(db_path)

    count, conflicts = db.move_tree(db_path, old, new)

    assert (count, conflicts) == (0, [taken])
    assert _rows(db_path) == before


@pytest.mark.parametrize("change", ["missing", "size", "mtime", "symlink"])
def test_a_file_problem_is_listed_and_the_rows_still_move(run_cli, db_path,
                                                          moved_tree, change):
    old, new = moved_tree
    target = Path(new) / "a" / "one.txt"
    if change == "missing":
        target.unlink()
        why = "missing"
    elif change == "size":
        target.write_bytes(b"longer than before")
        why = "size 18, recorded 3"
    elif change == "mtime":
        os.utime(target, (1_600_000_000, 1_600_000_000))
        why = "modification time differs"
    else:
        target.unlink()
        target.symlink_to(Path(new) / "it's, %_.txt")
        why = "not a regular file"

    dry = _move(run_cli, db_path, old, new)
    applied = _move(run_cli, db_path, old, new, "--apply")

    assert dry.exit_code == EXIT_PROBLEM
    assert f"{why}" in dry.stdout and str(target) in dry.stdout
    assert applied.exit_code == EXIT_PROBLEM
    assert "moved         : 2 row(s)" in applied.stdout
    assert str(target) in _rows(db_path)


def test_no_rows_under_the_prefix_is_not_an_error(run_cli, tmp_path, db_path):
    result = _move(run_cli, db_path, str(tmp_path / "nothing"),
                   str(tmp_path / "else"))

    assert result.exit_code == 0
    assert "nothing to move" in result.stdout


@pytest.mark.parametrize("old,new", [
    ("/a/b/", "/c"), ("/a/b", "/c/"), ("a/b", "/c"), ("/", "/c"),
    ("/a//b", "/c"), ("/a/./b", "/c"), ("/a/../b", "/c"),
    ("/a/b", "/a/b"), ("/a/b", "/a/b/c"), ("/a/b/c", "/a/b"),
])
def test_option_problem_refuses_bad_prefixes(old, new):
    assert option_problem(old, new) is not None


def test_option_problem_accepts_two_separate_trees():
    assert option_problem("/mnt/old/tree", "/mnt/new/tree") is None


@pytest.mark.parametrize("args", [
    ["move-tree", "--from", "/a"],
    ["move-tree", "--to", "/a"],
    ["move-tree", "--from", "/a/", "--to", "/b"],
    ["report-duplicate-sizes", "--apply"],
    ["report-duplicate-sizes", "--from", "/a"],
    ["report-duplicate-sizes", "--to", "/a"],
])
def test_the_cli_refuses_bad_options(run_cli, db_path, args):
    result = run_cli("--db-path", db_path, *args)

    assert result.exit_code == 1
    assert "Error:" in result.stdout


@pytest.mark.skipif(os.geteuid() == 0, reason="root can search any directory")
def test_a_new_path_that_cannot_be_checked_is_listed(run_cli, db_path,
                                                     moved_tree):
    """An lstat error other than 'not found' is "cannot check", not
    "missing": the file may well be there."""
    old, new = moved_tree
    locked = Path(new) / "a"
    locked.chmod(0)
    try:
        result = _move(run_cli, db_path, old, new)
    finally:
        locked.chmod(0o755)

    assert result.exit_code == EXIT_PROBLEM
    assert "cannot check: Permission denied: " in result.stdout


def test_the_listing_stops_at_twenty_and_the_count_is_whole(run_cli, tmp_path,
                                                            db_path):
    old = tmp_path / "old"
    old.mkdir()
    for number in range(25):
        path = old / f"f{number:02}"
        path.write_bytes(b"data")
        store_file_info(db_path, str(path), hash_file(str(path)))

    result = _move(run_cli, db_path, str(old), str(tmp_path / "new"))

    assert "file problems : 25 " in result.stdout
    assert result.stdout.count("    missing: ") == 20
    assert "(the first 20 of each are listed)" in result.stdout


def test_a_conflict_that_appears_during_the_run_moves_nothing(
        run_cli, db_path, moved_tree, monkeypatch):
    """The first check found nothing, and the check inside the transaction
    found a recorded path: the run says so and exits 3."""
    from src import move_tree as move_tree_module
    old, new = moved_tree
    taken = os.path.join(new, "a", "one.txt")
    store_file_info(db_path, taken, hash_file(taken))
    monkeypatch.setattr(move_tree_module, "move_tree_conflicts",
                        lambda *_args: [])
    before = _rows(db_path)

    result = _move(run_cli, db_path, old, new, "--apply")

    assert result.exit_code == EXIT_PROBLEM
    assert "were recorded during the run; nothing was moved" in result.stdout
    assert _rows(db_path) == before
