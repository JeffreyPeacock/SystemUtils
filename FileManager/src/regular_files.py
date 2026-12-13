"""Which files this tool reads: regular files only, symlinks never followed (#74).

Every name `os.walk` lists under `files` used to be opened and hashed, and that
includes character and block devices, FIFOs, sockets and symlinks. A copy of
`/dev/random` never reaches end of file, so a worker read it for 36 hours; a
FIFO blocks `open()` until a writer appears, so that worker never returned at
all. A root backup made with `rsync -a` recreates both, so any backup volume
can hold them.

The rule is the owner's: **only regular files are read or recorded, and a
symlink is never followed** -- a symlink is skipped like any other entry that
is not a regular file, whatever it points at. Nothing else belongs in the
database.

A skip is not a failure, because nothing that should have been recorded was
missed. It is not silent either: every skipped path is logged, and the totals
are counted by kind so that the run's summary can report them.

This module is the one definition of that rule. Each walk goes through
`walk_regular_files`, and every hash goes through `require_regular_file` (in
`compute_md5`, which also re-checks the open descriptor, so a file replaced
between the check and the `open()` is still refused).
"""

from __future__ import annotations

import logging
import os
import re
import stat
import threading
from collections import Counter
from collections.abc import Iterator

from src.filter_rules import WalkFilter


def file_kind(mode: int) -> str:
    """Name the type of a file from its `st_mode`, for logs and summaries."""
    if stat.S_ISREG(mode):
        return "regular file"
    if stat.S_ISLNK(mode):
        return "symlink"
    if stat.S_ISDIR(mode):
        return "directory"
    if stat.S_ISCHR(mode):
        return "char device"
    if stat.S_ISBLK(mode):
        return "block device"
    if stat.S_ISFIFO(mode):
        return "fifo"
    if stat.S_ISSOCK(mode):
        return "socket"
    return "other"


class NotARegularFile(Exception):
    """Raised instead of opening a path that is not a regular file.

    Callers that count skips catch this separately from other exceptions: it
    is a decision not to read the path, not a failure to read it.
    """

    def __init__(self, path: str, kind: str) -> None:
        super().__init__(f"not a regular file ({kind}): {path}")
        self.path = path
        self.kind = kind


def require_regular_file(path: str) -> os.stat_result:
    """Return `os.lstat(path)`, or raise `NotARegularFile` if it is not one.

    `lstat`, not `stat`: a symlink is reported as a symlink and never followed.
    An `OSError` from `lstat` itself (a missing path, a directory that cannot be
    searched) propagates unchanged, because that is a failure to check and not
    a decision about the file.
    """
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise NotARegularFile(path, file_kind(st.st_mode))
    return st


class SkippedEntries:
    """Thread-safe count of the entries a run did not read, by kind."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.by_kind: Counter[str] = Counter()
        self.mount_points: list[str] = []

    def record(self, path: str, kind: str) -> None:
        logging.info(f"NOT REGULAR ({kind}), skipped: {path}")
        with self._lock:
            self.by_kind[kind] += 1

    def record_mount_point(self, path: str) -> None:
        """A directory below the walked path that is a mount point, not
        entered (#133)."""
        logging.info(f"MOUNT POINT, not entered: {path}")
        with self._lock:
            self.mount_points.append(path)

    def mount_line(self) -> str | None:
        """One line for a run summary, or None when no mount point was met."""
        with self._lock:
            if not self.mount_points:
                return None
            listed = ", ".join(self.mount_points)
            return (f"did not enter {len(self.mount_points)} mount point(s), "
                    f"another filesystem (--cross-mounts enters them): "
                    f"{listed}")

    def summary_line(self) -> str | None:
        """One line for a run summary, or None when nothing was skipped."""
        with self._lock:
            if not self.by_kind:
                return None
            total = sum(self.by_kind.values())
            kinds = ", ".join(f"{kind} {n}" for kind, n in sorted(self.by_kind.items()))
        return f"skipped {total} not regular file(s), not read: {kinds}"


MOUNT_TABLE = "/proc/self/mountinfo"


class MountTable:
    """The mount points of this process, from the kernel's mount table (#133).

    The owner chose the table over a change of `st_dev` (2026-12-11): each
    btrfs subvolume has its own device number without being a mount point,
    and `st_dev` misses a bind mount of the same filesystem. The table lists
    every mount point, bind mounts included. It is read once, so a mount made
    during the run is not seen.
    """

    def __init__(self, points: set[str]):
        self.points = points

    @classmethod
    def read(cls, path: str = MOUNT_TABLE) -> MountTable:
        """Raises OSError when the table cannot be read."""
        with open(path, "rb") as table:
            text = table.read()
        points = set()
        for line in text.splitlines():
            fields = line.split(b" ")
            if len(fields) > 4:
                # The kernel writes a space, tab, newline or backslash in a
                # path as a backslash and three octal digits.
                point = re.sub(rb"\\([0-7]{3})",
                               lambda m: bytes([int(m.group(1), 8)]),
                               fields[4])
                points.add(os.fsdecode(point))
        return cls(points)

    def is_mount_point(self, real_path: str) -> bool:
        return real_path in self.points


_mounts: dict[str, MountTable | None] = {"table": None}


def stay_on_filesystem(table: MountTable) -> None:
    """Every walk from now on does not enter a directory that `table` lists
    as a mount point. The default, with the table read at the first walk."""
    _mounts["table"] = table
    _mounts.pop("cross", None)


def cross_mounts() -> None:
    """Every walk from now on enters mount points (`--cross-mounts`)."""
    _mounts["cross"] = None


def _mount_table() -> MountTable | None:
    """The table the walks use, or None when they cross mount points."""
    if "cross" in _mounts:
        return None
    if _mounts["table"] is None:
        _mounts["table"] = MountTable.read()
    return _mounts["table"]


class ExcludedEntries:
    """What filter rules left out of a scan's walk (#109): the directories
    not entered and the files not read. The paths are kept so that the scan
    can count the rows already recorded under them, which it leaves."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.directories: list[str] = []
        self.files: list[str] = []

    def record_directory(self, path: str) -> None:
        logging.info(f"EXCLUDED by a filter rule, not entered: {path}")
        with self._lock:
            self.directories.append(path)

    def record_file(self, path: str) -> None:
        logging.debug(f"EXCLUDED by a filter rule, not read: {path}")
        with self._lock:
            self.files.append(path)


def walk_key(top: str, path: str) -> list[tuple[int, str]] | None:
    """The place of `path` in the order of `walk_regular_files(top)` (#123).

    The walk lists the files of a directory, by name, before its
    subdirectories, by name. So the key of a path below `top` is one
    (1, name) per directory and (0, name) for the file, and the walk yields
    paths in increasing key order. None when `path` is not below `top`.
    """
    relative = os.path.relpath(path, top)
    if relative == os.curdir or relative.split(os.sep)[0] == os.pardir:
        return None
    parts = relative.split(os.sep)
    return [(1, name) for name in parts[:-1]] + [(0, parts[-1])]


def walk_regular_files(top: str, skipped: SkippedEntries,
                       resume_after: str | None = None,
                       walk_filter: WalkFilter | None = None,
                       excluded: ExcludedEntries | None = None) -> Iterator[str]:
    """Yield every regular file under `top`, never following a symlink.

    Every other entry is passed to `skipped.record` -- including a symlink to a
    directory, which `os.walk` lists under `dirs` and does not descend into, so
    that it is counted rather than silently left out.

    A path whose `lstat` fails is still yielded. The walk cannot classify it,
    so the caller tries it and reports the error as a failure; dropping it
    here would turn "could not check" into "not there".

    The order is stable (#123): in each directory, the files by name, then
    the subdirectories by name. With `resume_after`, the walk yields only the
    files after that path in this order, and it does not enter a directory
    whose whole subtree comes before it. A `resume_after` that is not below
    `top` is not used.

    A directory below `top` that is a mount point is not entered and is
    passed to `skipped.record_mount_point`, unless `cross_mounts()` was
    called (#133). `top` itself is walked even when it is a mount point. The
    mount table holds real paths, so each directory is compared as the real
    path of `top` and its path below it: below `top` the walk follows no
    symlink, so that is its real path.

    With `walk_filter` (#109), a directory the rules exclude is not entered
    and a file they exclude is not read, and each is passed to `excluded`.
    `top` itself is not tested. A directory that a rule excludes and that is
    also a mount point is counted as excluded, because the rule names it.
    """
    if walk_filter is not None and excluded is None:
        raise ValueError("a walk_filter needs an ExcludedEntries to count into")
    table = _mount_table()
    real_top = os.path.realpath(top) if table is not None else top
    after = walk_key(top, resume_after) if resume_after else None
    for root, dirs, files in os.walk(top):
        dirs.sort()
        if after is not None:
            here = walk_key(top, os.path.join(root, '_'))
            depth = 0 if here is None else len(here) - 1
            prefix = [] if here is None else here[:-1]
            dirs[:] = [name for name in dirs
                       if not prefix + [(1, name)] < after[:depth + 1]]
        entered = []
        for name in dirs:
            path = os.path.join(root, name)
            if os.path.islink(path):
                skipped.record(path, "symlink")
            elif (walk_filter is not None and excluded is not None
                  and not walk_filter.enters(path)):
                excluded.record_directory(path)
            elif table is not None and table.is_mount_point(
                    os.path.join(real_top, os.path.relpath(path, top))):
                skipped.record_mount_point(path)
            else:
                entered.append(name)
        dirs[:] = entered
        for name in sorted(files):
            path = os.path.join(root, name)
            if after is not None:
                if (walk_key(top, path) or []) <= after:
                    continue
                after = None
            if (walk_filter is not None and excluded is not None
                    and not walk_filter.takes(path)):
                excluded.record_file(path)
                continue
            try:
                st = os.lstat(path)
            except OSError:
                yield path
                continue
            if stat.S_ISREG(st.st_mode):
                yield path
            else:
                skipped.record(path, file_kind(st.st_mode))
