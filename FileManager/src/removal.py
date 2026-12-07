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

from src.filter_rules import EXCLUDE, PROTECT, Classifier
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
                keep_prefixes: str | Sequence[str] | None = None,
                ) -> tuple[str, list[str]]:
    """(the path to keep, the paths to remove) for one duplicate group.

    With a keep prefix (#88), the file to keep is one under that prefix. When
    two or more are under it, `default_choice` picks one of them, and the others
    are removed with the rest of the group. When none is under it,
    `default_choice` applies to the whole group. Both decisions are the
    owner's, 2026-12-01.

    `keep_prefixes` is one prefix or a list of them in priority order (#110):
    the first prefix that holds a file of the group decides, and the later ones
    are not looked at. With one prefix the result is the same as before #110.
    A bare string is one prefix, not a sequence of one-character prefixes.

    The paths to remove keep the order of `paths`.
    """
    if isinstance(keep_prefixes, str):
        keep_prefixes = [keep_prefixes]
    pool: Sequence[str] = paths
    for prefix in keep_prefixes or ():
        if not prefix:
            continue
        under = [path for path in paths if is_under(path, prefix)]
        if under:
            pool = under
            break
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
    kept: int = 0
    to_remove: int = 0
    bytes_freed: int = 0


def _unchanged(path: str, size: int, mtime_ms: int) -> str:
    """The test that `path` is still the file the scan recorded."""
    return f"unchanged {shell_word(path)} {size} {mtime_ms}"


def group_lines(md5sum: str, rows: Sequence[tuple[str, int, int]],
                keep_prefixes: str | Sequence[str] | None,
                tally: ScriptTally,
                protected: Sequence[str] | None = None) -> list[str]:
    """The script lines for one duplicate group.

    `rows` are (path, recorded size, recorded mtime in ms), sorted by path
    (#86). The database can be weeks older than the disk, so every file is
    tested with `unchanged` (see `script_preamble`) before anything is removed:

    - The kept file (#90). If it is missing or changed, nothing in the group
      is removed: a kept file moved or deleted after the scan would otherwise
      leave no copy at all, and a kept file edited after the scan no longer
      holds the contents the copies hold.
    - Each copy (#100). A copy edited, appended to or replaced after the scan
      holds data that the checksum no longer describes, so it is skipped and
      the other copies of the group are still removed. A copy that is already
      gone is passed over without a message: there is nothing to protect, and
      a second run of the same script must not report every copy.

    Each skip prints a SKIPPED line on stderr and counts towards exit 3.
    Size and mtime do not prove the contents are the same, but a hash of every
    file would read the whole volume.

    `protected` is the list of files that P rules protect (#108). When it is
    given, every one of them is kept, the keep rule is not used, and each kept
    file is tested: if one fails, nothing in the group is removed.
    """
    recorded = {path: (size, mtime) for path, size, mtime in rows}
    paths = [path for path, _, _ in rows]
    if protected:
        keeps = list(protected)
        remove = [path for path in paths if path not in keeps]
    else:
        keep, remove = choose_keep(paths, keep_prefixes)
        keeps = [keep]
    tally.groups += 1
    tally.kept += len(keeps)
    tally.to_remove += len(remove)
    tally.bytes_freed += sum(recorded[path][0] for path in remove)
    tests = ' && '.join(_unchanged(keep, *recorded[keep]) for keep in keeps)
    lines = [f"#  MD5: {md5sum}"]
    lines += [f"#  KEEP: {comment_path(keep)}" for keep in keeps]
    lines.append(f"if {tests}; then")
    for path in remove:
        copy = shell_word(path)
        lines += [
            f"  if {_unchanged(path, *recorded[path])}; then",
            f"    {rm_line(path)}",
            f"  elif [ -e {copy} ] || [ -L {copy} ]; then",
            f"    printf 'SKIPPED: copy changed since the scan: %s\\n' {copy} >&2",
            "    skipped=$((skipped + 1))",
            "  fi",
        ]
    lines.append("else")
    for keep in keeps:
        report = (f"printf 'SKIPPED: kept file missing or changed: %s\\n' "
                  f"{shell_word(keep)} >&2")
        # With one kept file, the else branch means that file failed. With
        # more, name only the ones that failed.
        lines.append(f"  {report}" if len(keeps) == 1 else
                     f"  {_unchanged(keep, *recorded[keep])} || {report}")
    lines += [
        "  skipped=$((skipped + 1))",
        "fi",
        "",
    ]
    return lines


@dataclass
class FilterTally:
    """What the filter rules did to the groups (#108), for the header."""

    rule_counts: list[int]
    too_few_left: int = 0
    no_protected_copy: int = 0
    all_protected: int = 0


Row = tuple[str, int, int]


def filtered_groups(groups: dict[str, list[Row]], classifier: Classifier,
                    protect_mode: bool, tally: FilterTally,
                    ) -> list[tuple[str, list[Row], list[str] | None]]:
    """The groups that the removal script acts on, after the rules (#108).

    Each item is (md5sum, rows, protected). An excluded file (`-`) leaves its
    group, and a group with fewer than two files left is dropped.

    `protected` is None when no rule is a P rule: the keep rule of #87 then
    applies (owner, 2026-12-06). Otherwise it is the list of protected files,
    and a group is dropped when it has none, or when every file is protected.
    """
    out: list[tuple[str, list[Row], list[str] | None]] = []
    for md5sum, rows in groups.items():
        kinds = {row[0]: classifier.kind(row[0]) for row in rows}
        left = [row for row in rows if kinds[row[0]] != EXCLUDE]
        if len(left) < 2:
            if len(left) < len(rows):
                tally.too_few_left += 1
            continue
        rows = left
        if not protect_mode:
            out.append((md5sum, rows, None))
            continue
        protected = [row[0] for row in rows if kinds[row[0]] == PROTECT]
        if not protected:
            tally.no_protected_copy += 1
        elif len(protected) == len(rows):
            tally.all_protected += 1
        else:
            out.append((md5sum, rows, protected))
    return out


# `unchanged PATH SIZE MTIME_MS` succeeds only if PATH is a regular file, not a
# symlink (`[ -f ]` follows one), with the recorded size and mtime (#90, #100).
# The scan stores the mtime as int(st_mtime * 1000), from a float, and GNU
# `stat -c %.3Y` truncates the nanoseconds, so the two can differ by 1 ms for
# the same file (measured with coreutils 9.4: .123999999 is stored as 124 and
# printed as .123). A difference of up to 1 ms is therefore the same mtime.
# Anything that fails, including `stat` itself, is "changed": a skip, never a
# removal.
UNCHANGED_FUNCTION = [
    'unchanged() {',
    '  [ -f "$1" ] && [ ! -L "$1" ] || return 1',
    '  local size mtime',
    '  read -r size mtime < <(stat -c \'%s %.3Y\' -- "$1") || return 1',
    '  mtime=${mtime/./}',
    '  [ "$size" = "$2" ] && (( 10#$mtime - $3 <= 1 && $3 - 10#$mtime <= 1 ))',
    '}',
]


def script_preamble() -> list[str]:
    """The first lines of the script, before the run header.

    `LC_ALL=C` makes `rm -v` print the English word `removed` and one known
    quoting form on every machine, so `audit-db` can read the output (#91).
    """
    return ['#!/bin/bash', 'export LC_ALL=C', 'skipped=0', *UNCHANGED_FUNCTION]


NO_PREFIX_WARNING = (
    "WARNING: no --keep-path-prefix given. In each group the script keeps the "
    "first path, or the original name when the first path is a '(N)' copy. "
    "Read the KEEP lines before you run it."
)


def script_closing(tally: ScriptTally) -> list[str]:
    """The summary, as comments, and the exit status of the script.

    The script exits 3 if it skipped a group or a copy, so a caller sees it
    (#90, #100).
    """
    return [
        f"# groups: {tally.groups}, files kept: {tally.kept}, "
        f"files to remove: {tally.to_remove}, "
        f"bytes freed: {tally.bytes_freed}",
        'if [ "$skipped" -ne 0 ]; then',
        "  printf 'SKIPPED %d: a kept file or a copy is missing or changed "
        "since the scan\\n' \"$skipped\" >&2",
        f"  exit {SKIPPED_EXIT}",
        "fi",
    ]
