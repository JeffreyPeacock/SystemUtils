"""Which file of a duplicate group to keep, and which to remove (#85).

`report-duplicates` writes a removal script: for each group of files with the
same checksum it names one file to keep and removes the others. This module
holds the rule that chooses the file to keep. It is a pure function of the
paths, with no database and no file system access, so every case of the rule
is tested without either.

The paths of a group arrive sorted by path in byte order (#86), so "the first
file" means the same file on every run.
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass

from src.utils import is_valid_utf8, shell_quoted

# A name that a file manager or a browser gives to a second copy:
# `<stem> (N).<suffix>` or `<stem>(N).<suffix>` (#87). Decisions taken when the
# owner moved #87 to Ready without settling them:
#
#   * N is one or more digits. The owner's text says `([0-9])`, one digit, but
#     a file manager also writes `(10)`.
#   * The space before `(` is optional: the owner's examples show both forms.
#   * The suffix is everything after `(N)`, and it is either empty or starts
#     with `.`. So `name (1).tar.gz` is a copy of `name.tar.gz`, and
#     `name (1)` is a copy of `name`.
#   * The stem is not empty, so `(1).mp4` is not a copy of `.mp4`.
#
# Matching is exact and case-sensitive: `.MP4` is not `.mp4`.
COPY_NAME = re.compile(r'(?P<stem>.+?) ?\(\d+\)(?P<suffix>(?:\..*)?)', re.DOTALL)


def original_name(name: str) -> str | None:
    """The name that `name` is a copy of, or None when it is not a copy name.

    `name` is a base name, without its directory.
    """
    match = COPY_NAME.fullmatch(name)
    if match is None:
        return None
    return match['stem'] + match['suffix']


def default_choice(paths: Sequence[str]) -> str:
    """The file to keep when no keep prefix decides it (#87).

    The first path. But if the first path has a copy name, `<stem> (N).<suffix>`,
    and the group holds a file named `<stem>.<suffix>`, keep that file. The
    original name can be in any directory of the group. If more than one file
    has it, the first of them is kept.

    Only the first path is examined for a copy name, as the owner's rule says.
    When the first path is not a copy name, it is the original or a different
    name, and it is kept.
    """
    if not paths:
        raise ValueError("a duplicate group has at least one path")
    first = paths[0]
    wanted = original_name(os.path.basename(first))
    if wanted is not None:
        for path in paths:
            if os.path.basename(path) == wanted:
                return path
    return first


def is_under(path: str, prefix: str) -> bool:
    """True when `path` is `prefix` or lies inside the directory `prefix`.

    Whole path components, not a string prefix (#88): `/mnt/a/01` does not
    match `/mnt/a/010/x`, which is a different volume. A trailing `/` on the
    prefix makes no difference.
    """
    base = prefix.rstrip('/')
    return path == base or path.startswith(base + '/')


def choose_keep(paths: Sequence[str],
                keep_prefix: str | None = None) -> tuple[str, list[str]]:
    """(the path to keep, the paths to remove) for one duplicate group.

    With `keep_prefix` (#88), the file to keep is one under that prefix. When
    two or more are under it, `default_choice` picks one of them, and the others
    are removed with the rest of the group. When none is under it,
    `default_choice` applies to the whole group. Both decisions are the
    owner's, 2026-12-01.

    The paths to remove keep the order of `paths`.
    """
    pool: Sequence[str] = paths
    if keep_prefix:
        under = [path for path in paths if is_under(path, keep_prefix)]
        if under:
            pool = under
    keep = default_choice(pool)
    return keep, [path for path in paths if path != keep]


# -- the removal script (#89, #90) -------------------------------------------

# The remove command, in the owner's form (2026-12-01). The full path avoids an
# alias or a shell function named `rm`. `-v` prints `removed '<path>'` for each
# file removed, and `audit-db` reads that output back (#91). `-f` makes a file
# that is already gone print nothing, so the output lists only what this run
# removed.
RM = '/usr/bin/rm -fv'

SKIPPED_EXIT = 3


def _plain(path: str) -> bool:
    """True when `path` can be written between single quotes, or in a comment,
    exactly as it is: valid UTF-8 (#82) and no control character. A newline in
    a comment would end the comment, and the rest of the name would run as a
    command."""
    return is_valid_utf8(path) and not any(
        ord(char) < 0x20 or ord(char) == 0x7f for char in path)


def shell_word(path: str) -> str:
    """`path` as one bash word that holds its exact bytes.

    Single quotes, as the owner's example writes them, with a `'` in the name
    written as `'\\''`. A name that is not plain uses the `$'...'` form of
    `utils.shell_quoted` (#82).
    """
    if _plain(path):
        return "'" + path.replace("'", "'\\''") + "'"
    return shell_quoted(path)


def comment_path(path: str) -> str:
    """`path` for a `#` line: as it is when plain, else `$'...'`."""
    return path if _plain(path) else shell_quoted(path)


def rm_line(path: str) -> str:
    """One remove command. A path that starts with `-` gets `--`, so that rm
    does not read it as an option. A recorded path is absolute unless the scan
    was given a relative one, so this is rare."""
    separator = ' --' if path.startswith('-') else ''
    return f"{RM}{separator} {shell_word(path)}"


@dataclass
class ScriptTally:
    """What the script will do, for its closing summary."""

    groups: int = 0
    to_remove: int = 0
    bytes_freed: int = 0


def group_lines(md5sum: str, rows: Sequence[tuple[str, int]],
                keep_prefix: str | None, tally: ScriptTally) -> list[str]:
    """The script lines for one duplicate group.

    `rows` are (path, recorded size), sorted by path (#86). The `rm` lines run
    only if the kept file is still a regular file, not a symlink, with the size
    the database recorded (#90). The database can be weeks older than the
    disk: without this test, a kept file that was moved or deleted after the
    last scan would leave no copy at all. Size does not prove the contents are
    the same, but a hash of every kept file would read the whole volume.
    """
    sizes = dict(rows)
    keep, remove = choose_keep([path for path, _ in rows], keep_prefix)
    tally.groups += 1
    tally.to_remove += len(remove)
    tally.bytes_freed += sum(sizes[path] for path in remove)
    kept = shell_word(keep)
    lines = [
        f"#  MD5: {md5sum}",
        f"#  KEEP: {comment_path(keep)}",
        f'if [ -f {kept} ] && [ ! -L {kept} ] '
        f'&& [ "$(stat -c %s -- {kept})" = {sizes[keep]} ]; then',
    ]
    lines += [f"  {rm_line(path)}" for path in remove]
    lines += [
        "else",
        f"  printf 'SKIPPED: kept file missing or changed: %s\\n' {kept} >&2",
        "  skipped=$((skipped + 1))",
        "fi",
        "",
    ]
    return lines


def script_preamble() -> list[str]:
    """The first lines of the script, before the run header.

    `LC_ALL=C` makes `rm -v` print the English word `removed` and one known
    quoting form on every machine, so `audit-db` can read the output (#91).
    """
    return ['#!/bin/bash', 'export LC_ALL=C', 'skipped=0']


NO_PREFIX_WARNING = (
    "WARNING: no --keep-path-prefix given. In each group the script keeps the "
    "first path, or the original name when the first path is a '(N)' copy. "
    "Read the KEEP lines before you run it."
)


def script_closing(tally: ScriptTally) -> list[str]:
    """The summary, as comments, and the exit status of the script.

    The script exits 3 if any group was skipped, so a caller sees it (#90).
    """
    return [
        f"# groups: {tally.groups}, files kept: {tally.groups}, "
        f"files to remove: {tally.to_remove}, "
        f"bytes freed: {tally.bytes_freed}",
        'if [ "$skipped" -ne 0 ]; then',
        "  printf 'SKIPPED %d group(s): the kept file is missing or changed "
        "since the scan\\n' \"$skipped\" >&2",
        f"  exit {SKIPPED_EXIT}",
        "fi",
    ]
