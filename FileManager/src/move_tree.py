"""move-tree: move the recorded paths of a tree to another prefix (#137).

A tree of files moves to another volume with the same subtree below it, or a
mount point moves. The contents do not change, so the rows only need their
paths rewritten. The other way, `audit-db` and a new `scan`, removes the rows
and rehashes every file, which takes days for a large tree on mechanical
disks.

Owner decisions (2026-12-11, #137): only a report unless `--apply` is given;
`last_verified` is kept; each new path is checked with `lstat` and every
problem is listed, but the rows move anyway; `scan_state` and `runs` stay.
"""

import os
import stat

from src.db import move_tree, move_tree_conflicts, tree_rows
from src.utils import display_path

# Exit status when a conflict stopped the move or a new path did not check
# out. Part of the answer is not what the caller asked for, as with an
# incomplete scan.
EXIT_PROBLEM = 3

# How many conflicts and file problems are listed. The counts are always whole.
LISTED = 20


def option_problem(old, new):
    """An error message for --from and --to, or None."""
    for flag, value in (("--from", old), ("--to", new)):
        if not value:
            return "move-tree requires --from and --to"
        if (not value.startswith("/") or value == "/"
                or os.path.normpath(value) != value):
            return (f"{flag} must be an absolute path with no trailing /, "
                    f"no // and no . or .. part; got {value!r}")
    if old == new:
        return "--from and --to are the same path"
    if new.startswith(old + "/") or old.startswith(new + "/"):
        return "--from and --to must not be one inside the other"
    return None


def file_problem(path, size, last_modified):
    """Why the file at `path` is not the one recorded, or None.

    A regular file with the recorded size, and an mtime within 1 ms of the
    recorded one: the scan stores the mtime from a float, and `stat` truncates
    it (the same allowance as the removal script, #100). `lstat`, so a
    symlink is reported and never followed (#74).
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        return f"cannot check: {exc.strerror}"
    if not stat.S_ISREG(st.st_mode):
        return "not a regular file"
    if size is not None and st.st_size != size:
        return f"size {st.st_size}, recorded {size}"
    if (last_modified is not None
            and abs(int(st.st_mtime * 1000) - int(float(last_modified))) > 1):
        return "modification time differs from the recorded one"
    return None


def run_move_tree(db_path, old, new, apply, emit=print):
    """Report the move of the rows under `old`/ to `new`/, and with `apply`
    make it. Returns the exit status: 0, or EXIT_PROBLEM."""
    rows = tree_rows(db_path, old)
    emit(f"move-tree: {'APPLY' if apply else 'DRY RUN, nothing is changed'}")
    emit(f"  from : {display_path(old)}/")
    emit(f"  to   : {display_path(new)}/")
    emit(f"  rows to move  : {len(rows)}")
    if not rows:
        emit("  no recorded path starts with the --from path; nothing to move")
        return 0

    conflicts = move_tree_conflicts(db_path, old, new)
    problems = []
    for _row_id, path, size, last_modified in rows:
        moved = new + path[len(old):]
        why = file_problem(moved, size, last_modified)
        if why is not None:
            problems.append((moved, why))

    emit(f"  conflicts     : {len(conflicts)} new path(s) already recorded")
    emit(f"  file problems : {len(problems)} new path(s) missing or not the "
         f"recorded file")
    for path in conflicts[:LISTED]:
        emit(f"    already recorded: {display_path(path)}")
    for path, why in problems[:LISTED]:
        emit(f"    {why}: {display_path(path)}")
    if len(conflicts) > LISTED or len(problems) > LISTED:
        emit(f"    (the first {LISTED} of each are listed)")
    _, first_path, _, _ = rows[0]
    emit(f"  example       : {display_path(first_path)}")
    emit(f"               -> {display_path(new + first_path[len(old):])}")

    if conflicts:
        emit("  STOPPED: a moved path would replace a recorded one; nothing "
             "was moved")
        return EXIT_PROBLEM
    if not apply:
        emit("  DRY RUN: nothing was changed. Give --apply to move the rows.")
        return EXIT_PROBLEM if problems else 0

    count, conflicts = move_tree(db_path, old, new)
    if conflicts:
        emit(f"  STOPPED: {len(conflicts)} new path(s) were recorded during "
             f"the run; nothing was moved")
        return EXIT_PROBLEM
    emit(f"  moved         : {count} row(s); last_verified kept")
    if problems:
        emit("  The file problems above are recorded at their new paths. "
             "audit-db finds them.")
        return EXIT_PROBLEM
    return 0
