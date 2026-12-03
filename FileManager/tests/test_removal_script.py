"""#89 and #90 -- report-duplicates prints a bash removal script.

The whole of stdout is a script: `report-duplicates > remove.sh` gives a file
that bash runs. Each group keeps one file (the rule of #87 and #88) and removes
the others with `/usr/bin/rm -fv`, so the run prints `removed '<path>'` for each
file, which `audit-db` reads back (#91). The `rm` lines of a group run only if
the kept file is still there with its recorded size (#90).

These tests run the script with bash against real files, because the claim is
about what bash does with it: which files are gone afterwards, and which are
not. A test that only compared the text would pass a script that bash reads
differently.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from src.db import find_duplicate_groups, store_file_info
from src.md5sum import compute_md5, hash_file
from src.removal import (
    NO_PREFIX_WARNING,
    RM,
    comment_path,
    rm_line,
    shell_word,
)


def _record(db_path: str, *paths: Path) -> None:
    for path in paths:
        store_file_info(db_path, str(path), hash_file(str(path)))


def _left_and_right(tree) -> list[Path]:
    """The files of `dup_tree` in left/ and right/. Not volatile/: its two
    files have the same contents, which would add a group outside both."""
    return [*tree.unique, *(p for pair in tree.duplicated for p in pair)]


def _pair(root: Path, name: str, payload: bytes) -> tuple[Path, Path]:
    """`root/keep/<name>` and `root/copy/<name>`, with the same contents."""
    keep, copy = root / "keep" / name, root / "copy" / name
    for path in (keep, copy):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    return keep, copy


def _write_script(run_cli, tmp_path: Path, db_path: str, *args: str):
    """Run report-duplicates and write its stdout to a file, as an operator
    would with `> remove.sh`. Returns (the CLI result, the script path)."""
    result = run_cli("report-duplicates", "--db-path", db_path, *args)
    assert result.exit_code == 0
    script = tmp_path / "remove.sh"
    script.write_text(result.stdout, encoding="utf-8")
    return result, script


def _run(script: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(script)], capture_output=True,
                          text=True, errors="surrogateescape", check=False)


# -- the shape of stdout ----------------------------------------------------


def test_stdout_is_a_script_bash_accepts(run_cli, tmp_path, db_path, dup_tree):
    _record(db_path, *_left_and_right(dup_tree))
    result, script = _write_script(run_cli, tmp_path, db_path,
                                   "--keep-path-prefix", str(dup_tree.left))

    lines = result.stdout.splitlines()
    assert lines[:3] == ["#!/bin/bash", "export LC_ALL=C", "skipped=0"]
    assert subprocess.run(["bash", "-n", str(script)], check=False).returncode == 0


def test_the_run_header_and_the_count_are_comments(run_cli, tmp_path, db_path,
                                                    dup_tree):
    """#54 requirement 10 prints a header before every action. Here each line of
    it must be a comment, or bash runs `FileManager` as a command."""
    _record(db_path, *_left_and_right(dup_tree))
    result, _ = _write_script(run_cli, tmp_path, db_path,
                              "--keep-path-prefix", str(dup_tree.left))

    assert "# FileManager run" in result.stdout
    assert "# action  : report-duplicates" in result.stdout
    assert f"# Found {len(dup_tree.duplicated)} duplicates" in result.stdout
    for line in result.stdout.splitlines():
        assert not line.startswith(("FileManager", "started", "Found")), line


def test_every_line_is_a_comment_a_blank_or_a_known_command(run_cli, tmp_path,
                                                            db_path, dup_tree):
    _record(db_path, *_left_and_right(dup_tree))
    result, _ = _write_script(run_cli, tmp_path, db_path,
                              "--keep-path-prefix", str(dup_tree.left))

    commands = ("#", "export LC_ALL=C", "skipped=0", "if [", "else", "fi",
                f"  {RM} ", "  printf ", "  skipped=$((", "  exit 3")
    for line in result.stdout.splitlines():
        assert line == "" or line.startswith(commands), line


def test_a_database_directory_problem_is_a_comment(run_cli, tmp_path):
    """Exit 5 (#69) still prints its message, but as a comment."""
    missing = tmp_path / "absent" / "file_manager.db"
    result = run_cli("report-duplicates", "--db-path", str(missing))

    assert result.exit_code == 5
    assert "# Error: database directory does not exist" in result.stdout


# -- running it -------------------------------------------------------------


def test_running_it_removes_exactly_the_copies(run_cli, tmp_path, db_path,
                                               dup_tree):
    _record(db_path, *_left_and_right(dup_tree))
    _, script = _write_script(run_cli, tmp_path, db_path,
                              "--keep-path-prefix", str(dup_tree.right))
    before = set(_left_and_right(dup_tree))

    ran = _run(script)

    assert ran.returncode == 0, ran.stderr
    removed = {left for left, _right in dup_tree.duplicated}
    assert {p for p in before if p.exists()} == before - removed
    assert sorted(ran.stdout.splitlines()) == sorted(
        f"removed '{p}'" for p in removed)
    assert ran.stderr == ""


def test_without_a_prefix_it_warns_and_keeps_the_first_path(run_cli, tmp_path,
                                                            db_path, dup_tree):
    _record(db_path, *_left_and_right(dup_tree))
    result, script = _write_script(run_cli, tmp_path, db_path)

    assert NO_PREFIX_WARNING in result.stderr
    assert f"# {NO_PREFIX_WARNING}" in result.stdout
    assert "# keep-path-prefix : (none given)" in result.stdout

    assert _run(script).returncode == 0
    for left, right in dup_tree.duplicated:
        assert left.exists(), "left/ sorts before right/, so it is kept"
        assert not right.exists()


@pytest.mark.parametrize("name", [
    "it's.mp4",
    "name (2).mp4",
    "nl\nx.mp4",
    "café.mp4",
    "-leading dash.mp4",
    "$HOME and `cmd`.mp4",
])
def test_an_awkward_name_reaches_rm_as_its_exact_bytes(run_cli, tmp_path,
                                                       db_path, name):
    keep, copy = _pair(tmp_path / "t", name, b"same " + name.encode())
    bystander = tmp_path / "t" / "copy" / "bystander.mp4"
    bystander.write_bytes(b"not a duplicate")
    _record(db_path, keep, copy, bystander)
    _, script = _write_script(run_cli, tmp_path, db_path,
                              "--keep-path-prefix", str(keep.parent))

    ran = _run(script)

    assert ran.returncode == 0, ran.stderr
    assert keep.exists()
    assert not copy.exists()
    assert bystander.exists()
    assert "command not found" not in ran.stderr
    assert ran.stdout.startswith("removed "), ran.stdout


def test_a_newline_in_the_kept_name_cannot_end_the_comment(run_cli, tmp_path,
                                                           db_path):
    """Otherwise the rest of the name is a line of its own, and bash runs it."""
    keep, copy = _pair(tmp_path / "t", "a\ntouch pwned", b"x")
    _record(db_path, keep, copy)
    result, script = _write_script(run_cli, tmp_path, db_path,
                                   "--keep-path-prefix", str(keep.parent))

    for line in result.stdout.splitlines():
        assert not line.startswith("touch pwned"), line
    assert f"#  KEEP: {comment_path(str(keep))}" in result.stdout
    ran = subprocess.run(["bash", str(script)], cwd=tmp_path,
                         capture_output=True, check=False)
    assert ran.returncode == 0
    assert not (tmp_path / "pwned").exists()


def test_the_summary_counts_the_groups_and_the_bytes(run_cli, tmp_path, db_path):
    a_keep, a_copy = _pair(tmp_path / "t", "a.bin", b"x" * 100)
    b_keep, b_copy = _pair(tmp_path / "t", "b.bin", b"y" * 7)
    extra = tmp_path / "t" / "other" / "b.bin"
    extra.parent.mkdir()
    extra.write_bytes(b"y" * 7)
    _record(db_path, a_keep, a_copy, b_keep, b_copy, extra)

    result, _ = _write_script(run_cli, tmp_path, db_path,
                              "--keep-path-prefix", str(a_keep.parent))

    assert ("# groups: 2, files kept: 2, files to remove: 3, "
            "bytes freed: 114") in result.stdout


def test_min_duplicates_and_prefix_still_select_the_groups(run_cli, tmp_path,
                                                           db_path):
    keep, copy = _pair(tmp_path / "t", "pair.bin", b"pair")
    trio = _pair(tmp_path / "t", "trio.bin", b"trio")
    third = tmp_path / "t" / "third" / "trio.bin"
    third.parent.mkdir()
    third.write_bytes(b"trio")
    _record(db_path, keep, copy, *trio, third)

    at_three = run_cli("report-duplicates", "--db-path", db_path,
                       "--min-duplicates", "3")
    under_keep = run_cli("report-duplicates", "--db-path", db_path,
                         "--prefix", str(tmp_path / "t" / "keep"))

    assert "pair.bin" not in at_three.stdout
    assert "trio.bin" in at_three.stdout
    assert "# Found 0 duplicates" in under_keep.stdout


# -- the guard (#90) --------------------------------------------------------


@pytest.fixture
def two_groups(tmp_path, db_path):
    """Two groups, each with its kept file under keep/. Returns the four paths."""
    a_keep, a_copy = _pair(tmp_path / "t", "a.bin", b"aaaa")
    b_keep, b_copy = _pair(tmp_path / "t", "b.bin", b"bbbb")
    _record(db_path, a_keep, a_copy, b_keep, b_copy)
    return a_keep, a_copy, b_keep, b_copy


def test_a_kept_file_gone_since_the_scan_removes_nothing_in_its_group(
        run_cli, tmp_path, db_path, two_groups):
    a_keep, a_copy, b_keep, b_copy = two_groups
    _, script = _write_script(run_cli, tmp_path, db_path,
                              "--keep-path-prefix", str(a_keep.parent))
    a_keep.unlink()

    ran = _run(script)

    assert a_copy.exists(), "the last copy of a.bin must survive"
    assert not b_copy.exists(), "the other group still runs"
    assert b_keep.exists()
    assert f"SKIPPED: kept file missing or changed: {a_keep}" in ran.stderr
    assert ran.returncode == 3
    assert ran.stdout.splitlines() == [f"removed '{b_copy}'"]


def test_a_kept_file_with_a_new_size_removes_nothing_in_its_group(
        run_cli, tmp_path, db_path, two_groups):
    a_keep, a_copy, _b_keep, b_copy = two_groups
    _, script = _write_script(run_cli, tmp_path, db_path,
                              "--keep-path-prefix", str(a_keep.parent))
    a_keep.write_bytes(b"changed after the scan")

    ran = _run(script)

    assert a_copy.exists()
    assert not b_copy.exists()
    assert ran.returncode == 3


def test_a_kept_file_replaced_by_a_symlink_removes_nothing(run_cli, tmp_path,
                                                          db_path):
    """`[ -f ]` follows a symlink, and `stat` without `-L` reports the size of
    the link itself: the length of its target. So the files here are exactly
    that long, and only `[ ! -L ]` stops the removal of the last copy."""
    a_keep, a_copy = _pair(tmp_path / "t", "a.bin", b"")
    length = len(os.fsencode(a_copy))
    for path in (a_keep, a_copy):
        path.write_bytes(b"z" * length)
    _record(db_path, a_keep, a_copy)
    _, script = _write_script(run_cli, tmp_path, db_path,
                              "--keep-path-prefix", str(a_keep.parent))
    a_keep.unlink()
    a_keep.symlink_to(a_copy)
    assert os.lstat(a_keep).st_size == length

    ran = _run(script)

    assert a_copy.exists()
    assert ran.returncode == 3


# -- the pieces -------------------------------------------------------------


@pytest.mark.parametrize("path, word", [
    ("/a/b c", "'/a/b c'"),
    ("/a/it's", "'/a/it'\\''s'"),
    ("/a/nl\nx", "$'/a/nl\\x0ax'"),
])
def test_shell_word(path, word):
    assert shell_word(path) == word


def test_a_path_that_starts_with_a_dash_gets_a_separator():
    assert rm_line("-x") == f"{RM} -- '-x'"
    assert rm_line("/x") == f"{RM} '/x'"


def test_find_duplicate_groups_carries_sizes_in_path_order(db_path, tmp_path):
    keep, copy = _pair(tmp_path / "t", "s.bin", b"12345")
    _record(db_path, keep, copy)

    groups = find_duplicate_groups(db_path)
    under = find_duplicate_groups(db_path, prefix=str(tmp_path / "t"))

    expected = [(str(copy), 5), (str(keep), 5)]   # copy/ sorts before keep/
    assert list(groups.values()) == [expected]
    assert list(under.values()) == [expected]
    assert os.path.getsize(keep) == 5
