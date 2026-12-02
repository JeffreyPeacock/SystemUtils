"""`audit-db --removed-log`: remove the rows of the files a removal script removed (#91).

The script that `report-duplicates` prints removes each copy with
`/usr/bin/rm -fv`, so running it prints one line for each file removed:

    removed '/mnt/a/name (2).mp4'

The operator captures that output and gives it to `audit-db --removed-log`.
For each line, this module decodes the path, makes sure that the file is gone,
and removes its row. It walks nothing else, so it is quick where the full audit
walks every recorded path.

GNU `rm -v` does not always print `'<path>'`. It writes the name in bash
quoting, and the form depends on the name. Measured with coreutils 9.4 under
`LC_ALL=C`, which the script sets:

    removed 'T/plain.mp4'
    removed "T/it's.mp4"
    removed 'T/both'\\''and"q'
    removed 'T/nl'$'\\n''x'
    removed 'T/caf'$'\\303\\251''.mp4'
    removed 'T/bad'$'\\202'

So `shlex` is not enough: it does not read `$'...'`. `decode_shell_word` reads
every form above and returns the exact bytes.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass, field

from src.db import get_file_info, remove_record_by_path
from src.utils import is_valid_utf8

PREFIX = b'removed '

# The escapes of bash's $'...' that take no digits.
_SIMPLE_ESCAPES = {
    ord('a'): 0x07, ord('b'): 0x08, ord('e'): 0x1b, ord('E'): 0x1b,
    ord('f'): 0x0c, ord('n'): 0x0a, ord('r'): 0x0d, ord('t'): 0x09,
    ord('v'): 0x0b, ord('\\'): 0x5c, ord("'"): 0x27, ord('"'): 0x22,
    ord('?'): 0x3f,
}
_OCTAL = b'01234567'
_HEX = b'0123456789abcdefABCDEF'


def _dollar_quoted(word: bytes, i: int, out: bytearray) -> int:
    """Decode the body of `$'...'` from `word[i]`; return the index after
    the closing quote."""
    n = len(word)
    while i < n:
        c = word[i]
        if c == 0x27:
            return i + 1
        if c != 0x5c:
            out.append(c)
            i += 1
            continue
        i += 1
        if i >= n:
            break
        e = word[i]
        if e in _OCTAL:
            j = i
            while j < n and j < i + 3 and word[j] in _OCTAL:
                j += 1
            out.append(int(word[i:j], 8) & 0xff)
            i = j
        elif e == ord('x'):
            j = i + 1
            while j < n and j < i + 3 and word[j] in _HEX:
                j += 1
            if j == i + 1:
                raise ValueError("\\x with no hex digit")
            out.append(int(word[i + 1:j], 16))
            i = j
        elif e in _SIMPLE_ESCAPES:
            out.append(_SIMPLE_ESCAPES[e])
            i += 1
        else:
            raise ValueError(f"unknown escape \\{chr(e)} in $'...'")
    raise ValueError("unterminated $'...'")


def _double_quoted(word: bytes, i: int, out: bytearray) -> int:
    """Decode the body of `"..."` from `word[i]`; return the index after the
    closing quote. Inside double quotes a backslash escapes only $ ` " \\."""
    n = len(word)
    while i < n:
        c = word[i]
        if c == 0x22:
            return i + 1
        if c == 0x5c and i + 1 < n and word[i + 1] in b'$`"\\':
            out.append(word[i + 1])
            i += 2
            continue
        if c in b'$`':
            raise ValueError("expansion inside double quotes")
        out.append(c)
        i += 1
    raise ValueError('unterminated "..."')


def decode_shell_word(word: bytes) -> bytes:
    """The bytes that bash makes of one word written in `rm -v`'s quoting.

    Raises ValueError for anything that is not one word made of quoted parts
    and plain characters: whitespace or an expansion outside quotes, an
    unterminated quote, or an unknown escape. A line that does not decode is
    a failure, never a skip (#91).
    """
    out = bytearray()
    i, n = 0, len(word)
    while i < n:
        c = word[i]
        if word.startswith(b"$'", i):
            i = _dollar_quoted(word, i + 2, out)
        elif c == 0x27:
            end = word.find(b"'", i + 1)
            if end < 0:
                raise ValueError("unterminated '...'")
            out += word[i + 1:end]
            i = end + 1
        elif c == 0x22:
            i = _double_quoted(word, i + 1, out)
        elif c == 0x5c:
            if i + 1 >= n:
                raise ValueError("backslash at the end of the line")
            out.append(word[i + 1])
            i += 2
        elif c in b' \t\n$`;&|<>()*?[]{}~#':
            raise ValueError(f"unquoted {chr(c)!r}")
        else:
            out.append(c)
            i += 1
    if not out:
        raise ValueError("empty path")
    return bytes(out)


def parse_removed_line(line: bytes) -> str:
    """The path in one `removed <path>` line of `rm -v`, as Python names it.

    The bytes are decoded with `surrogateescape`, as Python decodes a file
    name, so the path is the same str that `os.walk` gave the scan.
    """
    if not line.startswith(PREFIX):
        raise ValueError("does not start with 'removed '")
    raw = decode_shell_word(line[len(PREFIX):])
    return raw.decode('utf-8', 'surrogateescape')


@dataclass
class RemovedLogTally:
    """What `audit-db --removed-log` found, for its summary."""

    dry_run: bool = False
    lines: int = 0
    removed: int = 0
    not_recorded: int = 0
    failures: list[tuple[str, str]] = field(default_factory=list)

    @property
    def failed(self) -> int:
        return len(self.failures)

    def summary_lines(self) -> list[str]:
        verb = 'would remove' if self.dry_run else 'removed'
        lines = [
            f"removed-log audit complete: {self.lines} line(s), "
            f"{verb} {self.removed} row(s), "
            f"not recorded {self.not_recorded}, failed {self.failed}"
        ]
        if self.failures:
            lines.append(f"failed ({self.failed}):")
            for text, message in self.failures[:20]:
                lines.append(f"  {text}: {message}")
            if self.failed > 20:
                lines.append(f"  ... and {self.failed - 20} more")
        return lines


def _shown(line: bytes) -> str:
    """A log line as it can be printed: its bytes, escaped where needed."""
    return repr(line)[2:-1]


def audit_removed_log(db_path: str, lines: Iterable[bytes],
                      dry_run: bool = False) -> RemovedLogTally:
    """Remove the row of each file that the log says `rm` removed.

    For each line:

    1. A line that does not parse is a failure. Its row, if it has one, stays.
    2. `lstat` the path. FileNotFoundError or NotADirectoryError: the file is
       gone, so its row is removed. Any other error: a failure, and the row
       stays, as in the full audit (#74). The file still exists: a failure,
       and the row stays, because the log said it was removed.
    3. A path with no row is counted as not recorded. That is not a failure:
       the same log given twice finds every row already gone.

    An empty line is not data and is passed over. With `dry_run`, rows are
    counted and not removed.
    """
    tally = RemovedLogTally(dry_run=dry_run)
    for line in lines:
        line = line.rstrip(b'\r\n')
        if not line:
            continue
        tally.lines += 1
        try:
            path = parse_removed_line(line)
        except ValueError as exc:
            tally.failures.append((_shown(line), f"cannot parse: {exc}"))
            continue
        try:
            os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError as exc:
            tally.failures.append((_shown(line), f"cannot check: {exc}"))
            continue
        else:
            tally.failures.append((_shown(line), "still exists; row kept"))
            continue
        # sqlite3 cannot bind a name that is not valid UTF-8, so no such row
        # can exist (#83).
        if not is_valid_utf8(path) or get_file_info(db_path, path) is None:
            tally.not_recorded += 1
        elif dry_run:
            tally.removed += 1
        else:
            tally.removed += remove_record_by_path(db_path, path)
    return tally
