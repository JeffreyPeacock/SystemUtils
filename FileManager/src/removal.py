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
