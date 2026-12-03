import hashlib
import os
import stat
from typing import NamedTuple

from src.regular_files import NotARegularFile, file_kind, require_regular_file


class FileHash(NamedTuple):
    """A checksum with the size and mtime of the file it was read from (#97).

    All three come from the same open descriptor, so they describe the same
    version of the file. `mtime_ms` has the form the database stores and the
    skip check compares: `int(st_mtime * 1000)`, as `get_file_mtime_in_ms`
    computes it. A different form would make every recorded file look changed.
    """

    md5: str
    size: int
    mtime_ms: int


class FileChangedWhileHashed(OSError):
    """The file changed while it was read, so the checksum describes no version.

    An OSError, so every caller that counts a read error as a failure counts
    this one too. Nothing is recorded, and the next scan reads the file again.
    """

    def __init__(self, path):
        super().__init__(
            f"{path}: changed while it was read; not recorded, "
            f"the next scan reads it again"
        )
        self.path = path


def _changed(before, after):
    """Whether the file changed between two `fstat`s of one descriptor.

    A change of size or mtime is a write. A change of ctime alone is a write
    whose mtime was set back (`touch -r`), unless the file has no link left:
    a rename over the path, or a delete, unlinks the old file and changes its
    ctime, but nothing wrote to it, so its checksum still holds.
    """
    if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
        return True
    return after.st_ctime_ns != before.st_ctime_ns and after.st_nlink > 0


def hash_file(file_path):
    """
    Compute the MD5 checksum of a regular file, with its size and mtime.

    Refuses anything else with `NotARegularFile`, before opening it (#74). The
    path is opened with `O_NOFOLLOW`, so a symlink is refused even if one
    replaced the file after the check, and with `O_NONBLOCK`, so a FIFO that
    replaced it cannot block the `open()`. The descriptor is then checked with
    `fstat`, so the file that is read is the file that was checked. On Linux,
    `O_NONBLOCK` has no effect on reads from a regular file.

    The size and mtime come from that `fstat`, before the first read, and never
    from the path (#97). Before #97 they were read by path after the hash, so a
    file changed during the read was stored with a checksum of its old
    contents and the size and mtime of the new version, and every later scan
    skipped it. After the last read the descriptor is checked again: if the
    size or mtime changed, the file changed while it was read, and
    `FileChangedWhileHashed` is raised instead of a checksum of no version.
    The ctime is checked too, because a program can set the mtime back after a
    write but cannot set the ctime (see `_changed`).

    A file renamed over the path during the read does not raise: the
    descriptor keeps the old file, so the checksum, size and mtime all describe
    that old version, and the next scan sees a different file at the path.

    Args:
        file_path (str): The path to the file.

    Returns:
        FileHash: the checksum, size and mtime of the version that was read.
    """
    require_regular_file(file_path)
    fd = os.open(file_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as f:
        before = os.fstat(f.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise NotARegularFile(file_path, file_kind(before.st_mode))
        hash_md5 = hashlib.md5()
        for chunk in iter(lambda: f.read(4096), b""):
            hash_md5.update(chunk)
        if _changed(before, os.fstat(f.fileno())):
            raise FileChangedWhileHashed(file_path)
    return FileHash(hash_md5.hexdigest(), before.st_size,
                    int(before.st_mtime * 1000))


def compute_md5(file_path):
    """The MD5 checksum of a regular file, as a hexadecimal string.

    `hash_file` without the size and mtime, so it refuses what `hash_file`
    refuses and raises `FileChangedWhileHashed` the same way.
    """
    return hash_file(file_path).md5
