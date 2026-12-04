"""#97 -- a row's checksum, size and mtime describe the same version of the file.

Before #97, `store_file_info` read the size and mtime by path after the hash.
A file that changed during the read was stored with a checksum of other
contents and a matching (size, mtime), and every later scan skipped it.

Each test here changes the file at a known point during the read: the MD5
object's first `update()` call runs the change, so the file has been opened and
`fstat`ed, and part of it read, when the change happens.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from src import md5sum
from src.db import get_file_info, get_md5_by_path
from src.file_ops import process_file
from src.md5sum import FileChangedWhileHashed, FileHash, hash_file
from src.utils import get_file_mtime_in_ms

OLD = 1_600_000_000
# The fixture patches hashlib.md5 for every module, this one included.
REAL_MD5 = hashlib.md5


@pytest.fixture
def during_read(monkeypatch):
    """Run `change()` once, during the read of the next file hashed."""
    def arm(change):
        real = REAL_MD5
        fired = []

        class Hasher:
            def __init__(self):
                self._h = real()

            def update(self, data):
                if not fired:
                    fired.append(True)
                    change()
                self._h.update(data)

            def hexdigest(self):
                return self._h.hexdigest()

        monkeypatch.setattr(md5sum.hashlib, "md5", Hasher)
        return fired
    return arm


def _file(path: Path, data: bytes, mtime: float = OLD) -> Path:
    path.write_bytes(data)
    os.utime(path, (mtime, mtime))
    return path


def _md5(data: bytes) -> str:
    return REAL_MD5(data).hexdigest()


# -- hash_file ---------------------------------------------------------------


def test_the_size_and_mtime_are_the_files_in_the_stored_form(tmp_path):
    path = _file(tmp_path / "f", b"x" * 10_000)
    os.utime(path, ns=(1_700_000_000_123_999_999, 1_700_000_000_123_999_999))

    hashed = hash_file(str(path))

    assert hashed == FileHash(_md5(b"x" * 10_000), 10_000,
                              get_file_mtime_in_ms(str(path)))


def test_a_write_in_place_during_the_read_raises(tmp_path, during_read):
    path = _file(tmp_path / "f", b"v1" * 5000)

    def append():
        with open(path, "ab") as handle:
            handle.write(b"v2")
    fired = during_read(append)

    with pytest.raises(FileChangedWhileHashed) as caught:
        hash_file(str(path))
    assert fired
    assert isinstance(caught.value, OSError)
    assert "changed while it was read" in str(caught.value)


def test_a_write_with_the_mtime_put_back_is_still_caught(tmp_path, during_read):
    """Same size, same mtime: only the ctime shows the write."""
    path = _file(tmp_path / "f", b"a" * 10_000)

    def overwrite_and_restore():
        with open(path, "r+b") as handle:
            handle.write(b"b" * 10_000)
        os.utime(path, (OLD, OLD))
    during_read(overwrite_and_restore)

    with pytest.raises(FileChangedWhileHashed):
        hash_file(str(path))


def test_a_rename_over_the_path_hashes_the_old_version_whole(tmp_path, during_read):
    """The descriptor keeps the old file, so the checksum, size and mtime all
    describe it. Nothing is wrong: the next scan finds a new file there."""
    old_data = b"old" * 5000
    path = _file(tmp_path / "f", old_data)
    new = _file(tmp_path / "new", b"new, longer" * 5000, OLD - 50)
    during_read(lambda: os.rename(new, path))

    hashed = hash_file(str(path))

    assert hashed == FileHash(_md5(old_data), len(old_data), OLD * 1000)


# -- process_file: the row ---------------------------------------------------


def test_a_file_changed_during_the_read_is_not_recorded(tmp_path, db_path,
                                                        during_read):
    path = _file(tmp_path / "f", b"v1" * 5000)

    def append():
        with open(path, "ab") as handle:
            handle.write(b"v2")
    during_read(append)

    with pytest.raises(FileChangedWhileHashed):
        process_file(str(path), db_path)
    assert get_file_info(db_path, str(path)) is None


def test_after_a_rename_the_row_describes_one_version_and_the_next_scan_fixes_it(
        tmp_path, db_path, during_read):
    old_data, new_data = b"old" * 5000, b"new, longer" * 5000
    path = _file(tmp_path / "f", old_data)
    new = _file(tmp_path / "new", new_data, OLD - 50)
    during_read(lambda: os.rename(new, path))

    assert process_file(str(path), db_path) == "hashed"
    assert get_file_info(db_path, str(path)) == (len(old_data), OLD * 1000)
    assert get_md5_by_path(db_path, str(path)) == _md5(old_data)

    assert process_file(str(path), db_path) == "hashed"
    assert get_file_info(db_path, str(path)) == (len(new_data), (OLD - 50) * 1000)
    assert get_md5_by_path(db_path, str(path)) == _md5(new_data)


# -- the actions -------------------------------------------------------------


def test_scan_lists_a_file_changed_during_the_read_and_exits_3(
        tmp_path, db_path, run_cli, during_read):
    tree = tmp_path / "tree"
    tree.mkdir()
    path = _file(tree / "f", b"v1" * 5000)

    def append():
        with open(path, "ab") as handle:
            handle.write(b"v2")
    during_read(append)

    result = run_cli("--threads", "1", "--db-path", db_path, "--min-size", "0", "scan", str(tree))

    assert result.exit_code == 3, result.stdout
    assert "scan complete: 0 hashed, 0 skipped unchanged, 1 failed" in result.stdout
    assert "changed while it was read" in result.stdout
    assert get_file_info(db_path, str(path)) is None


def test_verify_db_counts_a_file_changed_during_the_read_as_unreadable(
        tmp_path, db_path, run_cli, during_read):
    """Not a mismatch: a checksum of no version is not evidence of corruption."""
    path = _file(tmp_path / "f", b"v1" * 5000)
    process_file(str(path), db_path)

    def append():
        with open(path, "ab") as handle:
            handle.write(b"v2")
    during_read(append)

    result = run_cli("--threads", "1", "--db-path", db_path, "verify-db")

    assert result.exit_code == 3, result.stdout
    assert "0 MISMATCHED" in result.stdout
