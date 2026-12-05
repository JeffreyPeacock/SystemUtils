"""#104, #105, #106 -- every action that compares checksums requires --min-size.

Every empty file has the same MD5, d41d8cd98f00b204e9800998ecf8427e. So without
a floor, each action that compares checksums treats every empty file as a copy
of every other one, and the removal script of report-duplicates deletes all of
them but one: `__init__.py`, `.gitkeep`, lock files, marker files.

Each "without the floor" test below shows the problem with `--min-size 0`, so
that the test beside it, which shows the fix, is known to test something. The
removal script is run with bash on real files, because the claim is about which
files are gone afterwards.
"""

from __future__ import annotations

import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

from src.main import MIN_SIZE_ACTIONS

EMPTY_MD5 = "d41d8cd98f00b204e9800998ecf8427e"


def _rows(db_path: str) -> dict[str, tuple[int, str]]:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        return {path: (size, md5) for path, size, md5 in
                conn.execute("SELECT path, size, md5sum FROM files")}


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """Two empty marker files and two files with the same contents."""
    root = tmp_path / "tree"
    for rel in ("a/__init__.py", "b/.gitkeep"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(b"")
    for rel in ("a/movie.bin", "b/movie.bin"):
        (root / rel).write_bytes(b"same contents\n")
    return root


# -- the option is required, and refused where it does not apply ------------

@pytest.mark.parametrize("action", MIN_SIZE_ACTIONS)
def test_each_action_that_compares_checksums_requires_it(run_cli, db_path, tree, action):
    args = (["--dirA", str(tree / "a"), "--dirB", str(tree / "b")]
            if action == "compare-directories" else [str(tree)])
    result = run_cli("--db-path", db_path, action, *args)
    assert result.exit_code == 1
    assert f"--min-size is required for {action}" in result.stdout
    # Refused before anything ran: the run header was not printed.
    assert "FileManager run" not in result.stdout


def test_a_scan_without_it_records_nothing(run_cli, db_path, tree):
    assert run_cli("--db-path", db_path, "scan", str(tree)).exit_code == 1
    assert not Path(db_path).exists() or _rows(db_path) == {}


@pytest.mark.parametrize("value", ["-1", "1.5", "abc", "", "１"])
def test_a_value_that_is_not_a_whole_number_of_bytes_exits_1(run_cli, db_path, tree, value):
    result = run_cli("--db-path", db_path, "--min-size", value, "scan", str(tree))
    assert result.exit_code == 1
    assert "--min-size must be a whole number of bytes" in result.stdout


@pytest.mark.parametrize("action", ["report-duplicate-sizes", "audit-db", "verify-db"])
def test_an_action_that_does_not_take_it_refuses_it(run_cli, db_path, action):
    result = run_cli("--db-path", db_path, "--min-size", "1", action)
    assert result.exit_code == 1
    assert f"--min-size does not apply to {action}" in result.stdout


def test_the_usage_text_names_the_option(run_cli):
    # The deployment wrapper looks for this name in the help to decide whether
    # the installed bundle takes the option.
    assert "--min-size" in run_cli("--help").stdout


def test_the_header_prints_the_value(run_cli, db_path, tree):
    result = run_cli("--db-path", db_path, "--min-size", "1", "scan", str(tree))
    assert "min-size : 1 bytes (set)" in result.stdout
    assert "\nthreads : " in result.stdout, "the other header lines keep their columns"


# -- report-duplicates (#104) ------------------------------------------------

def _script(run_cli, tmp_path: Path, db_path: str, min_size: str, *args: str) -> Path:
    result = run_cli("--db-path", db_path, "--min-size", min_size,
                     "report-duplicates", *args)
    assert result.exit_code == 0, result.stdout
    script = tmp_path / f"remove-{min_size}.sh"
    script.write_text(result.stdout, encoding="utf-8")
    return script


def _bash(script: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(script)], capture_output=True, text=True,
                          check=False)


def test_without_the_floor_the_script_deletes_an_empty_marker_file(run_cli, tmp_path, db_path, tree):
    assert run_cli("--db-path", db_path, "--min-size", "0", "scan", str(tree)).exit_code == 0
    _bash(_script(run_cli, tmp_path, db_path, "0"))
    empties = [tree / "a/__init__.py", tree / "b/.gitkeep"]
    assert sum(p.exists() for p in empties) == 1, "the problem this option exists for"


@pytest.mark.parametrize("prefix", [[], ["--prefix", "/"]])
def test_with_the_floor_the_script_keeps_every_empty_file(run_cli, tmp_path, db_path, tree, prefix):
    assert run_cli("--db-path", db_path, "--min-size", "0", "scan", str(tree)).exit_code == 0
    script = _script(run_cli, tmp_path, db_path, "1", *prefix)
    text = script.read_text()
    assert EMPTY_MD5 not in text
    assert ("# min-size : 1 bytes; 2 recorded file(s) smaller than that are "
            "in no group") in text
    _bash(script)
    assert (tree / "a/__init__.py").exists() and (tree / "b/.gitkeep").exists()
    # The real duplicate is still removed: the floor left out only the empties.
    assert [(tree / "a/movie.bin").exists(), (tree / "b/movie.bin").exists()].count(True) == 1


def test_a_row_of_unknown_size_is_in_no_group_above_zero(run_cli, tmp_path, db_path, tree):
    assert run_cli("--db-path", db_path, "--min-size", "0", "scan", str(tree)).exit_code == 0
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("UPDATE files SET size = NULL WHERE path LIKE '%movie.bin'")
    assert "movie.bin" not in _script(run_cli, tmp_path, db_path, "1").read_text()


# -- scan (#105) -------------------------------------------------------------

def test_scan_does_not_record_a_file_below_the_floor(run_cli, db_path, tree):
    result = run_cli("--db-path", db_path, "--min-size", "1", "scan", str(tree))
    assert result.exit_code == 0
    assert set(_rows(db_path)) == {str(tree / "a/movie.bin"), str(tree / "b/movie.bin")}
    assert ("skipped 2 below min size (1 bytes), not read; "
            "removed 0 row(s) below min size") in result.stdout


def test_scan_with_zero_records_an_empty_file(run_cli, db_path, tree):
    result = run_cli("--db-path", db_path, "--min-size", "0", "scan", str(tree))
    assert _rows(db_path)[str(tree / "a/__init__.py")] == (0, EMPTY_MD5)
    assert "below min size" not in result.stdout


def test_scan_deletes_the_row_of_a_file_now_below_the_floor(run_cli, db_path, tree):
    assert run_cli("--db-path", db_path, "--min-size", "0", "scan", str(tree)).exit_code == 0
    assert len(_rows(db_path)) == 4
    # One file that shrank: its row would keep a checksum it no longer has.
    (tree / "b/movie.bin").write_bytes(b"x")
    result = run_cli("--db-path", db_path, "--min-size", "2", "scan", str(tree))
    assert result.exit_code == 0
    assert set(_rows(db_path)) == {str(tree / "a/movie.bin")}
    assert ("skipped 3 below min size (2 bytes), not read; "
            "removed 3 row(s) below min size") in result.stdout


def test_scan_keeps_a_row_at_the_floor(run_cli, db_path, tree):
    size = len(b"same contents\n")
    assert run_cli("--db-path", db_path, "--min-size", "0", "scan", str(tree)).exit_code == 0
    run_cli("--db-path", db_path, "--min-size", str(size), "scan", str(tree))
    assert str(tree / "a/movie.bin") in _rows(db_path)


# -- scan-unique-files and compare-directories (#104) -------------------------

def test_scan_unique_files_leaves_an_empty_file_out_of_both_lists(run_cli, db_path, tree, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / ".nomedia").write_bytes(b"")
    assert run_cli("--db-path", db_path, "--min-size", "0", "scan", str(tree)).exit_code == 0

    run_cli("--db-path", db_path, "--min-size", "0", "scan-unique-files", str(source))
    log = (source / ".processed_files.txt").read_text()
    assert f"{source / '.nomedia'}\tnot_unique" in log, "without the floor: 'has a copy'"

    (source / ".processed_files.txt").unlink()
    result = run_cli("--db-path", db_path, "--min-size", "1", "scan-unique-files", str(source))
    assert result.exit_code == 0
    assert ".nomedia" not in (source / ".processed_files.txt").read_text()
    assert ("1 file(s) smaller than 1 bytes (--min-size) were not checked "
            "and are in neither list") in result.stdout


def test_a_recorded_empty_row_does_not_make_a_file_not_unique(db_path, tree):
    from src.db import is_file_unique, store_file_info
    from src.md5sum import hash_file
    empty = tree / "a/__init__.py"
    store_file_info(db_path, str(tree / "b/.gitkeep"), hash_file(str(tree / "b/.gitkeep")))
    assert is_file_unique(str(empty), db_path, 0) is False
    assert is_file_unique(str(empty), db_path, 1) is True


def test_compare_directories_leaves_empty_files_out(run_cli, db_path, tree):
    (tree / "a/only-in-a.txt").write_bytes(b"a\n")
    args = ("--dirA", str(tree / "a"), "--dirB", str(tree / "b"))
    without = run_cli("--db-path", db_path, "--min-size", "0", "compare-directories", *args)
    unique_a = without.stdout.split("Files unique to dirB:")[0]
    assert "__init__.py" not in unique_a, "without the floor: the empty file has a 'copy' in dirB"

    result = run_cli("--db-path", db_path, "--min-size", "1", "compare-directories", *args)
    assert result.exit_code == 0
    assert "__init__.py" not in result.stdout and ".gitkeep" not in result.stdout
    assert "only-in-a.txt" in result.stdout
    assert ("Not compared, smaller than 1 bytes (--min-size): "
            "1 in dirA, 1 in dirB") in result.stdout


# -- check-file and scan-dir-report (#106) -----------------------------------

def test_check_file_does_not_check_a_file_below_the_floor(run_cli, db_path, tree):
    assert run_cli("--db-path", db_path, "--min-size", "0", "scan", str(tree)).exit_code == 0
    empty = str(tree / "a/__init__.py")
    without = run_cli("--db-path", db_path, "--min-size", "0", "check-file", empty)
    assert str(tree / "b/.gitkeep") in without.stdout, "without the floor: every empty file listed"

    result = run_cli("--db-path", db_path, "--min-size", "1", "check-file", empty)
    assert result.exit_code == 0
    assert f"Not checked: {empty} is 0 bytes, smaller than --min-size 1" in result.stdout
    assert ".gitkeep" not in result.stdout


def test_check_file_does_not_list_a_recorded_row_below_the_floor(run_cli, db_path, tree):
    assert run_cli("--db-path", db_path, "--min-size", "0", "scan", str(tree)).exit_code == 0
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("UPDATE files SET size = 1 WHERE path LIKE '%b/movie.bin'")
    result = run_cli("--db-path", db_path, "--min-size", "2", "check-file",
                     str(tree / "a/movie.bin"))
    assert "b/movie.bin" not in result.stdout


def test_scan_dir_report_does_not_report_empty_files(run_cli, db_path, tree):
    without = run_cli("--db-path", db_path, "--min-size", "0", "scan-dir-report", str(tree))
    assert "Duplicate found for " + str(tree / "a/__init__.py") in without.stdout \
        or "Duplicate found for " + str(tree / "b/.gitkeep") in without.stdout, \
        "without the floor: the empty files are reported"

    Path(db_path).unlink()
    result = run_cli("--db-path", db_path, "--min-size", "1", "scan-dir-report", str(tree))
    assert result.exit_code == 0
    assert "__init__.py" not in result.stdout and ".gitkeep" not in result.stdout
    assert ("2 file(s) smaller than 1 bytes (--min-size) were not recorded "
            "or reported") in result.stdout
    assert str(tree / "a/__init__.py") not in _rows(db_path)


# -- the wrappers in this repo (#105) -----------------------------------------

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("wrapper", ["fm-scan-Video.sh", "fm-scan-unique.sh"])
def test_a_wrapper_passes_the_option(wrapper):
    assert '--min-size "$FM_MIN_SIZE"' in (ROOT / wrapper).read_text()


def _video_wrapper_copy(tmp_path: Path) -> Path:
    """fm-scan-Video.sh and fm-common.sh in a directory of their own, so the
    checkout's gitignored fm-local.sh is not read."""
    home = tmp_path / "wrappers"
    home.mkdir()
    for name in ("fm-scan-Video.sh", "fm-common.sh"):
        (home / name).write_text((ROOT / name).read_text())
    return home


def _run_video_wrapper(home: Path, tmp_path: Path, **extra: str):
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
           "FM_DB": str(tmp_path / "x.db"), **extra}
    return subprocess.run(["bash", str(home / "fm-scan-Video.sh")],
                          capture_output=True, text=True, env=env, check=False)


def test_the_video_wrapper_has_no_directories_of_its_own(tmp_path):
    """The repository is public, so the list of trees is not in it."""
    home = _video_wrapper_copy(tmp_path)
    result = _run_video_wrapper(home, tmp_path, FM_MIN_SIZE="0")
    assert result.returncode == 1
    assert "set FM_VIDEO_DIRS" in result.stderr
    assert not (tmp_path / "x.db").exists()


def test_the_video_wrapper_reads_fm_local(tmp_path):
    """fm-local.sh supplies the list. FM_MIN_SIZE is left unset, so the run
    stops at the next check, after it printed the list it read."""
    home = _video_wrapper_copy(tmp_path)
    (home / "fm-local.sh").write_text('FM_VIDEO_DIRS="${FM_VIDEO_DIRS:-/x/Video}"\n')
    result = _run_video_wrapper(home, tmp_path)
    assert "video dirs : /x/Video" in result.stdout
    assert "set FM_MIN_SIZE" in result.stderr
    assert result.returncode == 1


def test_a_wrapper_refuses_to_run_without_a_value(tmp_path):
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
           "FM_DB": str(tmp_path / "x.db")}
    result = subprocess.run(["bash", str(ROOT / "fm-scan-unique.sh"), str(tmp_path)],
                            capture_output=True, text=True, env=env, check=False)
    assert result.returncode == 1
    assert "set FM_MIN_SIZE" in result.stderr
    assert not (tmp_path / "x.db").exists()
