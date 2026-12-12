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
    UNCHANGED_FUNCTION,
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
    result = run_cli("--min-size", "0", "report-duplicates", "--db-path", db_path, *args)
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
                "if unchanged ", "  if unchanged ", f"    {RM} ", "  elif [ -e ",
                "    printf ", "    skipped=$((", "  fi",
                "  printf ", "  skipped=$((", "  exit 3")
    lines = result.stdout.splitlines()
    function = lines.index("unchanged() {")
    assert lines[function:function + len(UNCHANGED_FUNCTION)] == UNCHANGED_FUNCTION
    del lines[function:function + len(UNCHANGED_FUNCTION)]
    for line in lines:
        assert line == "" or line.startswith(commands), line


def test_a_database_directory_problem_is_a_comment(run_cli, tmp_path):
    """Exit 5 (#69) still prints its message, but as a comment."""
    missing = tmp_path / "absent" / "file_manager.db"
    result = run_cli("--min-size", "0", "report-duplicates", "--db-path", str(missing))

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


def test_the_script_ends_with_the_database_totals_as_comments(run_cli, tmp_path,
                                                             db_path):
    """#134: the last lines are report-duplicate-sizes for the whole
    database, each a comment. --prefix leaves the pair out of the script's
    groups, and the totals still count it, because they are the database's.
    The script still runs and exits 0."""
    keep, copy = _pair(tmp_path / "t", "a.bin", b"x" * 100)
    empty_a, empty_b = _pair(tmp_path / "e", "z.bin", b"")
    _record(db_path, keep, copy, empty_a, empty_b)

    result, script = _write_script(run_cli, tmp_path, db_path,
                                   "--prefix", str(tmp_path / "e"))

    lines = result.stdout.splitlines()
    assert lines[-6:] == [
        "#",
        "# report-duplicate-sizes, the whole database (no keep rule, filter, "
        "--prefix or --min-size):",
        "# duplicate groups : 2 (checksums held by two or more files)",
        "# duplicate copies : 2 (every file of a group but one)",
        "# reclaimable      : 100 bytes (0.00 MiB), if every copy is removed",
        "# empty copies     : 1 of the copies are empty files, 0 bytes "
        "(report-duplicates --min-size 1 leaves them out)",
    ]
    assert _run(script).returncode == 0


def test_min_duplicates_and_prefix_still_select_the_groups(run_cli, tmp_path,
                                                           db_path):
    keep, copy = _pair(tmp_path / "t", "pair.bin", b"pair")
    trio = _pair(tmp_path / "t", "trio.bin", b"trio")
    third = tmp_path / "t" / "third" / "trio.bin"
    third.parent.mkdir()
    third.write_bytes(b"trio")
    _record(db_path, keep, copy, *trio, third)

    at_three = run_cli("--min-size", "0", "report-duplicates", "--db-path", db_path,
                       "--min-duplicates", "3")
    under_keep = run_cli("--min-size", "0", "report-duplicates", "--db-path", db_path,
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
    """`[ -f ]` follows a symlink, and `stat` without `-L` reports the size and
    mtime of the link itself. So the files here are as long as the link's
    target path, and the link gets the recorded mtime: only `[ ! -L ]` stops
    the removal of the last copy."""
    a_keep, a_copy = _pair(tmp_path / "t", "a.bin", b"")
    length = len(os.fsencode(a_copy))
    for path in (a_keep, a_copy):
        path.write_bytes(b"z" * length)
    _record(db_path, a_keep, a_copy)
    _, script = _write_script(run_cli, tmp_path, db_path,
                              "--keep-path-prefix", str(a_keep.parent))
    recorded = os.stat(a_keep).st_mtime_ns
    a_keep.unlink()
    a_keep.symlink_to(a_copy)
    os.utime(a_keep, ns=(recorded, recorded), follow_symlinks=False)
    assert os.lstat(a_keep).st_size == length
    assert os.lstat(a_keep).st_mtime_ns == recorded

    ran = _run(script)

    assert a_copy.exists()
    assert ran.returncode == 3


# -- each copy is tested too (#100) -----------------------------------------


@pytest.fixture
def three_copies(tmp_path, db_path):
    """One group: keep/x.bin, and three copies, all with one old mtime."""
    root = tmp_path / "t"
    keep = root / "keep" / "x.bin"
    copies = [root / f"copy{i}" / "x.bin" for i in (1, 2, 3)]
    for path in (keep, *copies):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"same")
        os.utime(path, (1_600_000_000, 1_600_000_000))
    _record(db_path, keep, *copies)
    return keep, copies


def _script(run_cli, tmp_path, db_path, keep):
    return _write_script(run_cli, tmp_path, db_path,
                         "--keep-path-prefix", str(keep.parent))[1]


@pytest.mark.parametrize("change", ["new size", "new size, old mtime",
                                    "new mtime", "symlink"])
def test_a_copy_changed_since_the_scan_is_kept_and_the_others_go(
        run_cli, tmp_path, db_path, three_copies, change):
    keep, (first, changed, last) = three_copies
    script = _script(run_cli, tmp_path, db_path, keep)
    if change == "new size":
        changed.write_bytes(b"new data, longer")
    elif change == "new size, old mtime":                 # touch -r, rsync -t
        changed.write_bytes(b"new data, longer")
        os.utime(changed, (1_600_000_000, 1_600_000_000))
    elif change == "new mtime":
        changed.write_bytes(b"diff")                      # same size
    else:
        changed.unlink()
        changed.symlink_to(keep)

    ran = _run(script)

    assert os.path.lexists(changed), "a changed copy must not be removed"
    if change != "symlink":
        assert changed.read_bytes() != b"same"
    assert not first.exists() and not last.exists()
    assert keep.exists()
    assert f"SKIPPED: copy changed since the scan: {changed}" in ran.stderr
    assert ran.returncode == 3
    assert sorted(ran.stdout.splitlines()) == sorted(
        [f"removed '{first}'", f"removed '{last}'"])


def test_a_kept_file_with_a_new_mtime_removes_nothing_in_its_group(
        run_cli, tmp_path, db_path, three_copies):
    """Same size, new contents: the copies hold the only old version."""
    keep, copies = three_copies
    script = _script(run_cli, tmp_path, db_path, keep)
    keep.write_bytes(b"edit")

    ran = _run(script)

    assert all(copy.exists() for copy in copies)
    assert f"SKIPPED: kept file missing or changed: {keep}" in ran.stderr
    assert ran.returncode == 3
    assert ran.stdout == ""


def test_a_copy_already_gone_is_passed_over_and_a_second_run_is_quiet(
        run_cli, tmp_path, db_path, three_copies):
    keep, (first, gone, last) = three_copies
    script = _script(run_cli, tmp_path, db_path, keep)
    gone.unlink()

    ran = _run(script)
    again = _run(script)

    assert ran.returncode == 0, ran.stderr
    assert ran.stderr == ""
    assert not first.exists() and not last.exists()
    assert (again.returncode, again.stdout, again.stderr) == (0, "", "")


def test_an_mtime_the_scan_rounded_up_is_still_the_same_file(run_cli, tmp_path,
                                                            db_path):
    """The scan stores int(st_mtime * 1000) from a float: .123999999 becomes
    124. `stat -c %.3Y` truncates it to .123. The copy must still go."""
    keep, copy = _pair(tmp_path / "t", "r.bin", b"r")
    ns = 1_700_000_000_123_999_999
    for path in (keep, copy):
        os.utime(path, ns=(ns, ns))
    _record(db_path, keep, copy)
    stored = find_duplicate_groups(db_path)
    assert {mtime for rows in stored.values() for _p, _s, mtime in rows} == {
        1_700_000_000_124}
    script = _script(run_cli, tmp_path, db_path, keep)

    ran = _run(script)

    assert ran.returncode == 0, ran.stderr
    assert not copy.exists()


def test_an_mtime_two_milliseconds_off_is_a_change(run_cli, tmp_path, db_path,
                                                   three_copies):
    keep, (first, moved, last) = three_copies
    script = _script(run_cli, tmp_path, db_path, keep)
    os.utime(moved, ns=(1_600_000_000_002_000_000, 1_600_000_000_002_000_000))

    ran = _run(script)

    assert moved.exists()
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


def test_find_duplicate_groups_carries_sizes_and_mtimes_in_path_order(db_path,
                                                                     tmp_path):
    keep, copy = _pair(tmp_path / "t", "s.bin", b"12345")
    for path in (keep, copy):
        os.utime(path, (1_600_000_000.5, 1_600_000_000.5))
    _record(db_path, keep, copy)

    groups = find_duplicate_groups(db_path)
    under = find_duplicate_groups(db_path, prefix=str(tmp_path / "t"))

    # copy/ sorts before keep/
    expected = [(str(copy), 5, 1_600_000_000_500), (str(keep), 5, 1_600_000_000_500)]
    assert list(groups.values()) == [expected]
    assert list(under.values()) == [expected]
    assert os.path.getsize(keep) == 5
