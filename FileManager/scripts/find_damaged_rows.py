#!/usr/bin/python3 -I
"""List the rows that the #97 bug may have damaged. Reads the database only.

The bug: `store_file_info` read a file's size and mtime by path after the hash,
not from the file that was hashed. If the file changed while it was hashed,
the row holds a checksum of the old contents (or of a mix of old and new) with
the size and mtime of the new version. Every later `scan` and `audit-db` sees
a matching (size, mtime) and skips the file, so the row stays wrong.

Such a file changed while a run was hashing it. So, given the time window of
every run that stored checksums, one pass with one `lstat` for each row finds
the candidates (agreed on #97, comments 7366154766 and 7366176415):

  B  the current ctime is inside a window, and the current size and mtime
     equal the row. A program cannot set ctime, so this finds both a write in
     place and a file replaced by a rename with an old mtime kept (rsync,
     `cp -p`, tar).
  A  the stored mtime is inside a window. It adds the rows whose metadata
     changed again after the run (`chmod`, `chown`), which moved the ctime.

With --rehash, each flagged file is hashed again:

  DAMAGED  the checksum differs, and the size and mtime still equal the row
  OK       the checksum matches
  CHANGED  the size or mtime differ from the row now: the next scan fixes it

Repair a DAMAGED row with `remove-record <path>`, then `scan <path>`. A scan
alone skips the file, because its size and mtime match.

Standard library only, and it imports nothing from `src/`, so a copy runs as
root on its own. It opens the database with `mode=ro` and writes only stdout.

Usage:

    find_damaged_rows.py --db DB --window START END [--window ...] [--rehash]

START and END are ISO 8601 times with a zone, for example
2026-11-20T18:00:11-07:00. Give one --window for each run of `scan`,
`audit-db` or `scan-dir-report` against DB. Each window is widened by one
second at each end, because a run header has one-second resolution.

Output, one line for each row that is listed, fields separated by a tab:

    A|B|AB  <path>                    without --rehash
    DAMAGED|OK|CHANGED  A|B|AB  <path>  with --rehash
    CANNOT CHECK  <path>  <error>

and a last line that starts with `#` and gives the counts. A path that holds
a control character is printed as a bash $'...' string.

Exit: 0 nothing damaged, 4 a damaged row, 3 a row that could not be checked
(and nothing damaged), 1 a bad argument or a database that cannot be read.
These follow `verify-db`.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import os
import sqlite3
import stat
import sys

PAGE_SIZE = 10_000
MARGIN_MS = 1000


def to_ms(text: str) -> int:
    """An ISO 8601 time with a zone, as milliseconds since the epoch."""
    moment = datetime.datetime.fromisoformat(text)
    if moment.tzinfo is None:
        raise ValueError(f"time has no zone: {text}")
    return int(moment.timestamp() * 1000)


def mtime_ms(st: os.stat_result) -> int:
    """The mtime in the form the scan stores: `get_file_mtime_in_ms`."""
    return int(st.st_mtime * 1000)


def inside(value: int, windows: list[tuple[int, int]]) -> bool:
    return any(low <= value <= high for low, high in windows)


def flags(size: int, stored_ms: int, st: os.stat_result,
          windows: list[tuple[int, int]]) -> tuple[str, bool]:
    """('A', 'B', 'AB' or '', whether the file still has the row's size and mtime)."""
    same = st.st_size == size and mtime_ms(st) == stored_ms
    found = "A" if inside(stored_ms, windows) else ""
    if same and inside(int(st.st_ctime * 1000), windows):
        found += "B"
    return found, same


def md5_of(path: str) -> str:
    """The MD5 of a regular file, read without following a symlink."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError(f"not a regular file: {path}")
        digest = hashlib.md5()
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
        return digest.hexdigest()


def shown(path: str) -> str:
    """`path` for one output line: a $'...' string if it holds a control character."""
    if not any(ord(c) < 0x20 or ord(c) == 0x7f for c in path):
        return path
    raw = path.encode("utf-8", "surrogateescape")
    body = "".join(chr(b) if 0x20 <= b < 0x7f and b not in (0x27, 0x5c)
                   else f"\\x{b:02x}" for b in raw)
    return f"$'{body}'"


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="List the rows that the #97 bug may have damaged.")
    parser.add_argument("--db", required=True)
    parser.add_argument("--window", nargs=2, action="append", required=True,
                        metavar=("START", "END"))
    parser.add_argument("--rehash", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        windows = [(to_ms(start) - MARGIN_MS, to_ms(end) + MARGIN_MS)
                   for start, end in args.window]
    except ValueError as exc:
        print(f"bad --window: {exc}", file=sys.stderr)
        return 1
    if any(low > high for low, high in windows):
        print("bad --window: END is before START", file=sys.stderr)
        return 1
    if not os.path.isfile(args.db):
        print(f"cannot read the database: {args.db}", file=sys.stderr)
        return 1

    def out(*fields: str) -> None:
        print("\t".join(fields), flush=True)

    counts = dict.fromkeys(
        ("rows", "gone", "flagged", "cannot", "DAMAGED", "OK", "CHANGED"), 0)
    try:
        conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
        null_paths = conn.execute(
            "SELECT count(*) FROM files WHERE path IS NULL").fetchone()[0]
        last = ""
        while True:
            rows = conn.execute(
                "SELECT path, size, last_modified, md5sum FROM files "
                "WHERE path > ? ORDER BY path LIMIT ?", (last, PAGE_SIZE)).fetchall()
            if not rows:
                break
            last = rows[-1][0]
            for path, size, last_modified, stored in rows:
                counts["rows"] += 1
                try:
                    st = os.lstat(path)
                except (FileNotFoundError, NotADirectoryError):
                    counts["gone"] += 1          # audit-db removes such rows
                    continue
                except OSError as exc:
                    counts["cannot"] += 1
                    out("CANNOT CHECK", shown(path), str(exc))
                    continue
                found, same = flags(size, int(float(last_modified)), st, windows)
                if not found:
                    continue
                counts["flagged"] += 1
                if not args.rehash:
                    out(found, shown(path))
                    continue
                if not same:
                    verdict = "CHANGED"
                else:
                    try:
                        verdict = "OK" if md5_of(path) == stored else "DAMAGED"
                    except OSError as exc:
                        counts["cannot"] += 1
                        out("CANNOT CHECK", shown(path), str(exc))
                        continue
                counts[verdict] += 1
                out(verdict, found, shown(path))
        conn.close()
    except sqlite3.Error as exc:
        print(f"cannot read the database {args.db}: {exc}", file=sys.stderr)
        return 1

    verdicts = (f" (damaged {counts['DAMAGED']}, ok {counts['OK']}, "
                f"changed {counts['CHANGED']})") if args.rehash else ""
    print(f"# rows {counts['rows']}, gone {counts['gone']}, "
          f"flagged {counts['flagged']}{verdicts}, "
          f"cannot check {counts['cannot']}, "
          f"NULL-path rows not checked {null_paths}", flush=True)
    if counts["DAMAGED"]:
        return 4
    if counts["cannot"] or null_paths:
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
