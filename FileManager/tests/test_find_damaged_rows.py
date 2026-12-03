"""scripts/find_damaged_rows.py -- the audit for rows damaged by #97.

The damage is made in the #97 order: `compute_md5` hashes the file, the file
changes, and `_store_as_before_97` reads the size and mtime by path, as
`store_file_info` did before #97, and stores them with the old checksum.

ctime cannot be set, so a file that must lie outside the window is made first,
and the window starts more than the script's one-second margin later.
"""

from __future__ import annotations

import datetime
import hashlib
import importlib.util
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from src.db import store_file_info, with_connection
from src.md5sum import FileHash, compute_md5, hash_file
from src.utils import get_file_mtime_in_ms

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "find_damaged_rows.py"
OLD = time.time() - 86400


def _load():
    spec = importlib.util.spec_from_file_location("find_damaged_rows", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fdr = _load()


def _now() -> str:
    return datetime.datetime.now().astimezone().isoformat()


def _write(path: Path, data: str, mtime: float = OLD) -> None:
    path.write_text(data)
    os.utime(path, (mtime, mtime))


def _store_as_before_97(db_path: str, path: Path, md5: str) -> None:
    """Store a row as the code before #97 did: size and mtime read by path,
    after the hash, not from the file that was hashed."""
    store_file_info(db_path, str(path),
                    FileHash(md5, os.path.getsize(path), get_file_mtime_in_ms(str(path))))


def _run(db_path: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-I", str(SCRIPT), "--db", db_path, *args],
                          capture_output=True, text=True, check=False)


def _lines(result) -> dict[str, str]:
    """{file name: the fields before the path}, for the listed rows."""
    out = {}
    for line in result.stdout.splitlines():
        if line.startswith("#"):
            continue
        *fields, path = line.split("\t")
        out[Path(path).name] = " ".join(fields)
    return out


@pytest.fixture
def damaged_tree(tmp_path, db_path):
    """Five recorded files, and the window of the run that recorded them.

    clean        not changed, made before the window
    inplace      appended to between its hash and its store
    replaced     renamed over between its hash and its store, old mtime kept
    chmodded     as inplace, then a chmod after the run moved its ctime
    hashedafter  replaced in the window, but before its hash: a correct row
    """
    t = tmp_path / "t"
    t.mkdir()
    for name in ("clean", "inplace", "replaced", "chmodded", "hashedafter"):
        _write(t / name, f"{name} v1")
    time.sleep(1.2)
    start = _now()

    store_file_info(db_path, str(t / "clean"), hash_file(str(t / "clean")))
    for name in ("inplace", "chmodded"):
        md5 = compute_md5(str(t / name))
        with open(t / name, "a") as handle:
            handle.write(" v2")
        _store_as_before_97(db_path, t / name, md5)
    md5 = compute_md5(str(t / "replaced"))
    _write(t / "replaced.tmp", "replaced v2", OLD - 50)
    os.rename(t / "replaced.tmp", t / "replaced")
    _store_as_before_97(db_path, t / "replaced", md5)
    _write(t / "hashedafter.tmp", "hashedafter v2", OLD - 50)
    os.rename(t / "hashedafter.tmp", t / "hashedafter")
    store_file_info(db_path, str(t / "hashedafter"),
                    hash_file(str(t / "hashedafter")))

    end = _now()
    time.sleep(1.2)
    os.chmod(t / "chmodded", 0o600)
    return t, ["--window", start, end]


def test_each_case_is_flagged_by_the_test_that_can_see_it(db_path, damaged_tree):
    _t, window = damaged_tree

    result = _run(db_path, *window)

    assert result.returncode == 0, result.stderr
    assert _lines(result) == {"inplace": "AB", "replaced": "B",
                              "chmodded": "A", "hashedafter": "B"}
    assert result.stdout.splitlines()[-1].startswith("# rows 5, gone 0, flagged 4")


def test_rehash_finds_exactly_the_damaged_rows_and_exits_4(db_path, damaged_tree):
    _t, window = damaged_tree

    result = _run(db_path, *window, "--rehash")

    assert result.returncode == 4, result.stderr
    assert _lines(result) == {"inplace": "DAMAGED AB", "replaced": "DAMAGED B",
                              "chmodded": "DAMAGED A", "hashedafter": "OK B"}
    assert "(damaged 3, ok 1, changed 0)" in result.stdout


def test_a_file_changed_after_its_row_is_changed_not_damaged(db_path, damaged_tree):
    t, window = damaged_tree
    _write(t / "inplace", "inplace v3, longer", time.time())

    result = _run(db_path, *window, "--rehash")

    assert _lines(result)["inplace"] == "CHANGED A"


def test_a_window_that_misses_the_run_flags_nothing(db_path, damaged_tree):
    _t, _window = damaged_tree

    result = _run(db_path, "--window", "2020-01-01T00:00:00+00:00",
                  "2020-01-02T00:00:00+00:00", "--rehash")

    assert result.returncode == 0
    assert _lines(result) == {}


def test_the_database_is_not_written(db_path, damaged_tree):
    _t, window = damaged_tree
    before = Path(db_path).read_bytes()
    os.chmod(db_path, 0o444)
    try:
        result = _run(db_path, *window, "--rehash")
    finally:
        os.chmod(db_path, 0o644)

    assert result.returncode == 4, result.stderr
    assert Path(db_path).read_bytes() == before


def test_a_gone_file_is_counted_not_listed(db_path, tmp_path):
    gone = tmp_path / "gone"
    _write(gone, "x")
    store_file_info(db_path, str(gone), hash_file(str(gone)))
    gone.unlink()

    result = _run(db_path, "--window", "2020-01-01T00:00:00+00:00", _now())

    assert result.returncode == 0
    assert "gone 1, flagged 0" in result.stdout


@pytest.mark.skipif(os.geteuid() == 0, reason="root can search any directory")
def test_a_path_that_cannot_be_checked_exits_3(db_path, tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    inside = locked / "f"
    _write(inside, "x")
    store_file_info(db_path, str(inside), hash_file(str(inside)))
    locked.chmod(0)
    try:
        result = _run(db_path, "--window", "2020-01-01T00:00:00+00:00", _now())
    finally:
        locked.chmod(0o700)

    assert result.returncode == 3
    assert result.stdout.startswith("CANNOT CHECK\t" + str(inside))


def test_a_null_path_row_is_counted_and_exits_3(db_path):
    def work(conn):
        conn.execute("INSERT INTO files (md5sum, size, last_modified, path) "
                     "VALUES ('x', 1, 1, NULL)")
    with_connection(db_path, work, commit=True)

    result = _run(db_path, "--window", "2020-01-01T00:00:00+00:00", _now())

    assert result.returncode == 3
    assert "NULL-path rows not checked 1" in result.stdout


@pytest.mark.parametrize("window", [
    ["2026-11-20T18:00:11", "2026-11-20T19:00:00"],                 # no zone
    ["2026-11-20T19:00:00-07:00", "2026-11-20T18:00:00-07:00"],     # end first
    ["yesterday", "today"],
])
def test_a_bad_window_exits_1(db_path, window):
    result = _run(db_path, "--window", *window)

    assert result.returncode == 1
    assert "bad --window" in result.stderr


def test_a_database_that_cannot_be_read_exits_1(tmp_path):
    result = _run(str(tmp_path / "absent.db"), "--window", _now(), _now())

    assert result.returncode == 1
    assert "cannot read the database" in result.stderr


def test_a_file_that_is_not_a_database_exits_1(tmp_path):
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"not sqlite" * 100)

    result = _run(str(junk), "--window", _now(), _now())

    assert result.returncode == 1
    assert "cannot read the database" in result.stderr


def test_rows_past_one_page_are_all_read(db_path, tmp_path, monkeypatch, capsys):
    def work(conn):
        conn.executemany(
            "INSERT INTO files (md5sum, size, last_modified, path) VALUES (?,?,?,?)",
            [("x", 1, 1, str(tmp_path / f"absent-{i:03}")) for i in range(25)])
    with_connection(db_path, work, commit=True)
    monkeypatch.setattr(fdr, "PAGE_SIZE", 10)

    assert fdr.main(["--db", db_path, "--window", _now(), _now()]) == 0
    assert "# rows 25, gone 25" in capsys.readouterr().out


def test_the_mtime_form_is_the_scans_form(tmp_path):
    """A different form would flag nothing in Test B, or everything."""
    path = tmp_path / "f"
    path.write_text("x")
    os.utime(path, ns=(1_700_000_000_123_999_999, 1_700_000_000_123_999_999))

    assert fdr.mtime_ms(os.lstat(path)) == get_file_mtime_in_ms(str(path))


def test_a_path_with_a_control_character_is_printed_as_one_word():
    assert fdr.shown("/a/nl\nx") == "$'/a/nl\\x0ax'"
    assert fdr.shown("/a/plain") == "/a/plain"


def test_md5_of_matches_the_scans_checksum_and_refuses_a_symlink(tmp_path):
    path = tmp_path / "f"
    path.write_bytes(os.urandom(3 << 20))
    link = tmp_path / "link"
    link.symlink_to(path)

    assert fdr.md5_of(str(path)) == compute_md5(str(path))
    assert fdr.md5_of(str(path)) == hashlib.md5(path.read_bytes()).hexdigest()
    with pytest.raises(OSError):
        fdr.md5_of(str(link))


def test_the_script_runs_with_the_system_python_in_isolated_mode():
    """It is run as root with /usr/bin/python3 -I, outside the repository."""
    assert SCRIPT.read_text().startswith("#!/usr/bin/python3 -I\n")
    assert os.access(SCRIPT, os.X_OK)
    result = subprocess.run(["/usr/bin/python3", "-I", str(SCRIPT), "--help"],
                            capture_output=True, text=True, check=False, cwd="/")
    assert result.returncode == 0, result.stderr


def test_a_stale_row_changed_in_the_window_is_not_test_b(db_path, tmp_path):
    """Its size and mtime differ from the row, so the next scan hashes it
    again: it is not a #97 row, though its ctime is inside the window."""
    stale = tmp_path / "stale"
    _write(stale, "v1")
    store_file_info(db_path, str(stale), hash_file(str(stale)))
    time.sleep(1.2)
    start = _now()
    _write(stale, "v2, longer", OLD - 50)

    result = _run(db_path, "--window", start, _now())

    assert result.returncode == 0
    assert _lines(result) == {}


def test_each_window_is_widened_by_one_second(db_path, tmp_path):
    """A run header has one-second resolution, so a change half a second
    before the printed start is still inside the run."""
    there = tmp_path / "there"
    _write(there, "x")
    start = "2026-11-20T18:00:11-07:00"
    stored = fdr.to_ms(start) - 500

    def work(conn):
        conn.execute("INSERT INTO files (md5sum, size, last_modified, path) "
                     "VALUES ('x', 1, ?, ?)", (stored, str(there)))
    with_connection(db_path, work, commit=True)

    result = _run(db_path, "--window", start, "2026-11-20T19:00:00-07:00")

    assert _lines(result) == {"there": "A"}
