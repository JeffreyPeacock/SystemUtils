import os
import stat
import sys

# Add the project root directory to the Python path
sys.path.append(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)

import datetime
import time
import io
import logging
import argparse
from collections.abc import Callable
from src.db import (
    AuditCounts, bytes_verified_since, clear_scan_checkpoint,
    count_below_min_size, count_rows_under, finish_run, start_run,
    save_scan_checkpoint, scan_checkpoint,
    SchemaProblem, initialize_db, audit_db, find_duplicate_groups, get_file_info,
    get_md5_by_path, iter_recorded_checksums, scan_and_report_unique_files,
    remove_record_by_path, remove_records_by_regex,
)
from src.filter_rules import (
    Classifier, RuleError, WalkFilter, has_protect_rule, parse_rules,
    rules_from_lines,
)
from src.file_ops import (
    scan, check_file, process_file, ScanTally, verify_db,
)
from src.reporting import (
    scan_dir_report, report_duplicate_sizes, duplicate_size_lines,
    report_prefix_count, compare_directories,
    # Hoisted out of the report-files-for-prefix arm to satisfy #54
    # requirement 7: the zip importer reopens the archive by its path, so an
    # import executed mid-run would read whatever .pyz is at that path *now*,
    # not the one the run started from. A 20-hour scan is long enough for the
    # file to be replaced under it.
    report_files_for_prefix,
    report_verify_status,
)
from src.removal import (
    NO_PREFIX_WARNING, FilterTally, ScriptTally, comment_path,
    filtered_groups, group_lines, script_closing, script_preamble,
)
from src.removed_log import audit_removed_log
from src.regular_files import MOUNT_TABLE, MountTable, cross_mounts, stay_on_filesystem
from src.move_tree import option_problem as move_tree_problem, run_move_tree
from src.run_control import (
    RunControl, format_duration, parse_duration, stop_on_signals,
)
from src.utils import display_path, report_settings
from src.version import NAME, TIME_FORMAT, describe, one_line

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)

def usage():
    print("""
    File Manager Application

    Usage:
        main.py --version | --help
        main.py <action> <path> [--db-path <db_path>] [--threads <num_threads>]
        [--min-size <bytes>] [--prefix <prefix>] [--dirA <dirA>] [--dirB <dirB>] [--min-duplicates <min_duplicates>]
        [--exclude-prefix <exclude_prefix>] [--regex] [--dry-run]
        [--prune-missing-dirs] [--keep-path-prefix <prefix,...>]
        [--filter <rule>] [--exclude <pattern>] [--include <pattern>]
        [--filter-from <file>] [--removed-log <file>]
        [--from <prefix>] [--to <prefix>] [--apply] [--cross-mounts]

    Actions:
        scan                Scan a comma-separated list of directories or files.
        check-file          Check a file for duplicates.
        scan-dir-report     Scan a directory and report duplicates.
        report-duplicates   Report every duplicate group as a bash removal
                            script: for each group, one file to KEEP and one
                            `/usr/bin/rm -fv` line for each other copy. Redirect
                            stdout to a file, read the KEEP lines, then run it.
                            The rm lines of a group run only if the kept file
                            still has its recorded size. Use --keep-path-prefix
                            to choose which copy is kept.
        audit-db            Re-verify every recorded path. Drops rows for files
                            that no longer exist and rehashes those that changed.
                            Use --dry-run first: this action deletes rows.
                            With --removed-log, it checks only the files that
                            a removal script from report-duplicates removed.
        verify-db           Rehash recorded files and compare against the STORED
                            checksum, reporting every mismatch. This is the only
                            action that can detect silent corruption: scan and
                            audit-db both skip on (size, mtime), which is
                            unchanged by bit rot. Never writes to the database.
                            Scope a long run with --prefix. Exits 4 on a
                            mismatch.
        report-duplicate-sizes
                            Report how many duplicate copies are recorded
                            (every file of a group but one) and the bytes
                            removing them would reclaim. Applies no keep
                            rule, filter or --min-size.
        report-prefix-count Report the number of files that match a given prefix.
        report-verify-status
                            How much of the database was verified, and when:
                            for each directory at --depth (default 1), or
                            for --prefix, the rows, the bytes, the rows never
                            verified, the oldest and newest match, and the
                            open mismatches and unreadable files. Then each
                            list of scan paths with its last complete walk and
                            where an unfinished walk stopped, and the last
                            --runs (default 10) runs of scan and verify-db.
                            Reads only the database.
        remove-record       Remove the record for exactly the specified path.
                            With --regex, <path> is instead a regular expression
                            matched against the WHOLE path.
        move-tree           Move the recorded paths of a tree: every path under
                            --from/ starts with --to/ instead, and nothing
                            else in the row changes, so nothing is rehashed.
                            For a tree that moved to another volume, or a
                            mount point that moved. Only reports unless
                            --apply is given. Checks each new path (a regular
                            file with the recorded size and mtime) and lists
                            every problem, but moves the rows anyway. A new
                            path that is already recorded stops the move.
                            Keeps last_verified. Exits 3 on a conflict or a
                            file problem.
        compare-directories Compare two directories and report unique files.
        get-file-info       Get information of a file from the database.
        scan-unique-files   Scan a directory and report unique files.
        help                Show this help message. `-h`, `--help` and `-?`
                            do the same and also exit 0.

    Exit codes:
        0                   the action completed and read everything it was asked
                            to, or help was requested
        1                   a required argument was missing or invalid
        2                   argparse rejected the command line
        3                   scan, audit-db or verify-db completed but could not
                            read part of what it was asked to read. Some files
                            were recorded or checked and some were not; the
                            counts and the failed paths are on stdout.
                            move-tree: a new path is already recorded, so
                            nothing moved, or a new path is missing or not
                            the recorded file.
        4                   verify-db found a recorded file whose contents no
                            longer match its stored checksum. Not 3: 3 means
                            part of the answer is unknown, 4 means the answer is
                            known and bad.
        5                   the environment the run needs is not there: the
                            database's directory is missing, is not a
                            directory, cannot be written to create the
                            database, or cannot be checked; or the database's
                            schema version is newer than this build knows, or
                            older and cannot be migrated because this user
                            cannot write it. Nothing was read or recorded. The
                            message names the directory or each condition.
        6                   scan or verify-db stopped before it read its whole scope:
                            its --max-runtime ended, or SIGTERM or SIGINT
                            stopped it. What it read is recorded, and the next
                            run continues with the oldest work. 4 and 3 win
                            over 6.

    Options:
        --version           Print the commit this code was built from, the
                            build time and whether the tree was clean, then
                            exit 0. A bundle reports the values embedded when
                            it was built; a source checkout says so and reads
                            git live. Either way a question git cannot answer
                            prints CANNOT DETERMINE, never a placeholder. The
                            clean/dirty check covers FileManager/ only.
        --db-path           Path to the database file or directory.
        --min-size          REQUIRED for scan, check-file, scan-dir-report,
                            report-duplicates, scan-unique-files and
                            compare-directories, and refused by every other
                            action. A whole number of bytes, 0 or more. Every
                            empty file has the same checksum, so each of these
                            actions would otherwise treat every empty file as
                            a copy of every other one, and the removal script
                            of report-duplicates would delete all of them but
                            one. A file or row smaller than this is left out,
                            and the count left out is printed. scan also
                            deletes the row of a file it leaves out. 0 leaves
                            nothing out. There is no default: each run states
                            its choice.
        --threads           Number of threads to use for concurrent operations.
        --prefix            Prefix to match files (required for
                            report-prefix-count action). For verify-db it scopes
                            the run to recorded paths under that prefix --
                            verifying millions of files takes hours.
        --dirA              Path to the first directory for comparison (required for
                            compare-directories action).
        --dirB              Path to the second directory for comparison (required for
                            compare-directories action).
        --min-duplicates    Report only checksums held by at least this many files
                            (default: 2). Counts copies, not copies beyond the
                            first -- 2 means a file and one other like it.
        --exclude-prefix    Comma-separated list of prefixes to exclude paths from processing during audit-db.
        --regex             Treat remove-record's <path> as a regex matched against
                            the whole path. Without it the path is taken literally.
        --dry-run           audit-db only: report what would change, change nothing.
        --cross-mounts      scan, scan-dir-report, scan-unique-files and
                            compare-directories: enter the mount points below
                            the paths given. Without it a walk stays on the
                            filesystem of each path, lists every mount point
                            it did not enter, and reads /proc/self/mountinfo
                            to find them; a run that cannot read it exits 5.
        --from, --to        move-tree only: the old and the new path of the tree,
                            absolute, with no trailing /.
        --apply             move-tree only: move the rows. Without it,
                            move-tree only reports.
        --prune-missing-dirs
                            audit-db only: also remove rows whose parent directory
                            is gone. Off by default, because that is what an
                            unmounted volume looks like.
        --max-runtime       scan and verify-db: a time budget such as 5h, 90m,
                            1h30m or 45s. When it ends, the run takes no new
                            file, finishes the files it is reading, records
                            them and exits 6. Rows are read oldest work first:
                            rows whose last verify failed, then rows never
                            verified, then the oldest match. SIGTERM and SIGINT
                            stop a verify the same way, with or without it.
                            A scan that stops records where its walk stopped,
                            and the next scan of the same paths continues
                            there; the walk is in sorted order.
        --removed-log       audit-db only: read the output of a removal script
                            (the `removed '<path>'` lines of rm -v) from this
                            file, or from stdin for `-`. For each path that is
                            gone, remove its row. Walks nothing else. A line
                            that does not parse, or a file that still exists,
                            is a failure and exits 3.
        --keep-path-prefix  report-duplicates only: in each group, keep a file
                            under this directory and remove the others. Whole
                            path components: /mnt/a/01 does not match /mnt/a/010.
                            A comma-separated list is in priority order: the
                            first prefix that holds a file of the group decides.
                            Give the option once; a second one exits 1.
                            Without it, the script keeps the first path, or the
                            original name when the first path is a "(N)" copy,
                            and a warning is printed.
        --filter            report-duplicates and scan: one filter rule in rsync
                            syntax, a type, one space and a pattern. Can be
                            given more than once.
                            scan takes only - and + rules and tests them as
                            rsync does in its walk: a directory whose first
                            matching rule is - is not entered, and a file is
                            tested on its own path, so '+ */' enters every
                            directory without keeping its files. The rows of
                            excluded paths are left in the database.
                            report-duplicates: the first rule that matches a
                            file, or a directory above it, decides:
                              - PATTERN  the file is in no group, never removed
                              + PATTERN  the file is treated normally
                              P PATTERN  the file is protected: never removed,
                                         and it is a kept copy
                              R PATTERN  the file can be removed
                            If any rule is a P rule, a group keeps every
                            protected file and removes the others, and a group
                            with no protected file removes nothing. Patterns:
                            * and ? stay inside one name, ** crosses /, a
                            leading / anchors at the root, a trailing / matches
                            a directory. Cannot be used with --keep-path-prefix.
        --exclude           Same as --filter '- PATTERN'.
        --include           Same as --filter '+ PATTERN'.
        --filter-from       Read one rule per line from this file. Blank lines
                            and lines that start with # are ignored. The rules
                            keep their order with the other filter options.

    Examples:
        python main.py scan /path/to/dir1,/path/to/dir2 --db-path /path/to/db --threads 4 --min-size 1
        python main.py check-file /path/to/file --db-path /path/to/db --min-size 1
        python main.py scan-dir-report /path/to/dir --db-path /path/to/db --threads 4 --min-size 1
        python main.py audit-db --db-path /path/to/db --threads 4 --dry-run
        python main.py verify-db --db-path /path/to/db --threads 8
        python main.py verify-db --db-path /path/to/db --prefix /mnt/backup
        python main.py --db-path /path/to/db --prefix /mnt/backup --max-runtime 5h verify-db
        python main.py audit-db --db-path /path/to/db --threads 4 --exclude-prefix /exclude/path1,/exclude/path2
        bash remove.sh | python main.py audit-db --db-path /path/to/db --removed-log -
        python main.py report-duplicates --db-path /path/to/db --min-size 1 --keep-path-prefix /mnt/organized > remove.sh
        python main.py --db-path /path/to/db --min-size 1 --filter-from rules.txt report-duplicates > remove.sh
        python main.py report-duplicate-sizes --db-path /path/to/db
        python main.py report-prefix-count --db-path /path/to/db --prefix <prefix>
        python main.py --db-path /path/to/db --depth 2 report-verify-status
        python main.py remove-record /path/to/file --db-path /path/to/db
        python main.py remove-record '/path/to/dir/.*' --regex --db-path /path/to/db
        python main.py --db-path /path/to/db move-tree --from /mnt/old/tree --to /mnt/new/tree
        python main.py --db-path /path/to/db move-tree --from /mnt/old/tree --to /mnt/new/tree --apply
        python main.py compare-directories --dirA /path/to/dirA --dirB /path/to/dirB --min-size 1
        python main.py get-file-info /path/to/file --db-path /path/to/db
        python main.py scan-unique-files /path/to/dir --db-path /path/to/db --min-size 1
    """)

def _origin(flag):
    """Was this flag given on the command line, or is its value a default?

    Printed alongside each setting so a log distinguishes "configured to 4"
    from "defaulted to 4". A value that merely looks right is not evidence it
    was set -- see docs/Development-Principles.md section 2.
    """
    return 'set' if any(
        arg == flag or arg.startswith(flag + '=') for arg in sys.argv[1:]
    ) else 'default'


def get_file_info_action(db_path, file_path):
    """Print what the database holds for one path.

    The checksum comes from `get_md5_by_path`, not from `get_file_info`.
    This used to read `file_info[2]`, but `get_file_info` selects only
    (size, last_modified), so the action raised IndexError for every path that
    was actually in the database -- it had never worked (#21).

    Widening `get_file_info` to three columns would have been the other fix and
    was rejected: its second caller is `process_file`, which unpacks a 2-tuple
    on the skip-check hot path, and that path is the thing that makes rescanning
    a large tree cheap. A one-off diagnostic does not get to reshape it for the
    sake of one query.
    """
    file_info = get_file_info(db_path, file_path)
    if file_info:
        size, last_modified = file_info
        print(f"File: {file_path}")
        print(f"Size: {size}")
        print(f"Last Modified: {last_modified}")
        print(f"MD5: {get_md5_by_path(db_path, file_path)}")
    else:
        print(f"No information found for file: {file_path}")

# The conventional ways to ask for help. Checked against the command line
# directly rather than registered with argparse, for two reasons that both have
# to hold at once (#58):
#
#   * the help text is `usage()`, which documents the actions, the options, the
#     exit codes and worked examples. argparse's generated help has none of that.
#   * `action` is a required positional, so `main.py --help` with nothing else
#     would fail the missing-argument check before argparse looked at the flag.
#
# `-?` is included because it is conventional, with the caveat that `?` is a
# shell glob character: it needs quoting as `'-?'` in some shells.
HELP_FLAGS = ('-h', '--help', '-?')

# Checked the same way and for the same reasons as HELP_FLAGS: `action` is a
# required positional, so `main.py --version` alone would fail the
# missing-argument check before argparse ever saw the flag (#62).
#
# Deliberately NOT argparse's `action='version'`. That route would raise
# SystemExit(0) through the handler below -- which works as of #58 -- but it
# would also mean two mechanisms answering two conventional flags in two
# different places. One is easier to keep true. CLAUDE.md predicted the
# argparse route; this supersedes it.
#
# `-V` is not accepted. #54's installer reads `--version`, and the long form is
# the only one specified; adding a short alias nobody asked for is one more
# string to keep documented.
VERSION_FLAGS = ('--version',)


# An action that ran to completion but could not read part of what it was asked
# to read. Distinct from 1 (bad argument) and 2 (argparse rejection), both of
# which mean nothing was recorded at all. See main()'s docstring and #57.
EXIT_INCOMPLETE = 3

# verify-db found a recorded file whose contents no longer match the stored
# checksum. Deliberately NOT 3: 3 means part of the answer is unknown, while
# this means the answer is known and bad. Conflating "could not check" with
# "checked and found corruption" is the mistake this whole area of the code
# keeps being fixed for (#50, and #41 before it).
EXIT_MISMATCH = 4

# The environment the run needs is not there, so nothing was read or recorded
# (#69). Deliberately NOT 1: 1 means the operator typed something invalid, and
# a well-formed --db-path whose directory has not been created is not that.
# Before #69 this case exited 1 only because 1 is Python's status for an
# uncaught exception -- the code never chose it. Also a database whose schema
# version this build cannot use: newer than it knows, or older and not
# writable by this user, so it cannot be migrated (#121).
EXIT_ENVIRONMENT = 5

# A run that stopped before it read its whole scope, at its --max-runtime or on
# SIGTERM or SIGINT (#122). Not 0: a partial run is not a pass. Not 3: 3 means
# a file could not be read, and here every file that was taken was read.
# A mismatch (4) and an unreadable file (3) win over it.
EXIT_PARTIAL = 6

# The actions that take --max-runtime (#122).
MAX_RUNTIME_ACTIONS = ('scan', 'verify-db')

# The actions that compare checksums, and so treat every empty file as a copy
# of every other one (#104, #105, #106). Each requires --min-size, with no
# default, so that each run states its choice; every other action refuses it,
# because an option that is accepted and ignored looks as if it had an effect.
MIN_SIZE_ACTIONS = (
    'scan', 'check-file', 'scan-dir-report', 'report-duplicates',
    'scan-unique-files', 'compare-directories',
)


def _parse_min_size(action, value):
    """The --min-size value for `action` as an int, or an error message.

    Returns:
        tuple: (min_size, None) or (None, message). min_size is None for an
            action that does not take the option.
    """
    if action not in MIN_SIZE_ACTIONS:
        if value is not None:
            return None, (f"--min-size does not apply to {action}; it applies "
                          f"to {', '.join(MIN_SIZE_ACTIONS)}")
        return None, None
    if value is None:
        return None, (f"--min-size is required for {action}: a whole number of "
                      f"bytes. 0 includes empty files, 1 leaves them out")
    if not value.isascii() or not value.isdigit():
        return None, (f"--min-size must be a whole number of bytes, 0 or more; "
                      f"got {value!r}")
    return int(value), None


def _report_option_problem(args):
    """An error message for --depth or --runs, or None (#124)."""
    for flag, value in (('--depth', args.depth), ('--runs', args.runs)):
        if value is None:
            continue
        if args.action != 'report-verify-status':
            return f"{flag} applies only to report-verify-status"
        if value < 1:
            return f"{flag} must be 1 or more; got {value}"
    return None


# The actions that walk a tree (#133). Each stays on the filesystem of each
# path it is given unless --cross-mounts is given.
WALK_ACTIONS = ('scan', 'scan-dir-report', 'scan-unique-files',
                'compare-directories')


def _move_tree_option_problem(args):
    """An error message for --from, --to and --apply, or None (#137).

    Refused by every other action: an option that is accepted and ignored
    looks as if it had an effect.
    """
    if args.action != 'move-tree':
        for flag, given in (('--from', args.from_prefix is not None),
                            ('--to', args.to_prefix is not None),
                            ('--apply', args.apply)):
            if given:
                return f"{flag} applies only to move-tree"
        return None
    return move_tree_problem(args.from_prefix, args.to_prefix)


def _ended_as(tally):
    """How a run ended, for its record (#124)."""
    return tally.stopped or 'complete'


def _parse_max_runtime(action, value):
    """The --max-runtime value in seconds, or an error message (#122).

    Returns:
        tuple: (seconds, None) or (None, message). seconds is None when the
            option was not given.
    """
    if value is None:
        return None, None
    if action not in MAX_RUNTIME_ACTIONS:
        return None, (f"--max-runtime does not apply to {action}; it applies "
                      f"to {', '.join(MAX_RUNTIME_ACTIONS)}")
    try:
        return parse_duration(value), None
    except ValueError as exc:
        return None, f"--max-runtime: {exc}"


def _parse_keep_prefixes(values):
    """The --keep-path-prefix list in priority order, or an error message (#110).

    Args:
        values: what argparse collected, one string per --keep-path-prefix
            given, or None.

    Returns:
        tuple: (prefixes, None) or (None, message). prefixes is an empty list
            when the option was not given.
    """
    if values is None:
        return [], None
    if len(values) > 1:
        return None, (f"--keep-path-prefix is given {len(values)} times. Give "
                      f"it once, with the prefixes separated by commas, in "
                      f"priority order")
    prefixes = values[0].split(',')
    for prefix in prefixes:
        if not prefix:
            return None, (f"--keep-path-prefix has an empty prefix: "
                          f"{values[0]!r}")
        if prefix != prefix.strip():
            return None, (f"--keep-path-prefix has a prefix that starts or ends "
                          f"with a space: {prefix!r}")
    return prefixes, None


def _tagged(kind: str) -> Callable[[str], tuple[str, str]]:
    """An argparse `type` that keeps which filter option gave the value."""
    def tag(value: str) -> tuple[str, str]:
        return kind, value
    return tag


def _parse_filters(action, entries, keep_prefixes):
    """The filter rules in the order given, or an error message (#108).

    Args:
        action: the action of this run.
        entries: what argparse collected for --filter, --exclude, --include
            and --filter-from, as (kind, value) in the order given, or None.
        keep_prefixes: the parsed --keep-path-prefix list.

    Returns:
        tuple: (rules, None) or (None, message). rules is an empty list when
            no filter option was given.
    """
    if not entries:
        return [], None
    if action not in ('report-duplicates', 'scan'):
        return None, (f"the filter options (--filter, --exclude, --include, "
                      f"--filter-from) apply only to report-duplicates and "
                      f"scan, not to {action}")
    if keep_prefixes and action == 'report-duplicates':
        return None, ("--keep-path-prefix cannot be used with a filter rule: "
                      "the two choose the kept file in different ways. Use "
                      "'P PREFIX/' instead")
    texts = []
    for kind, value in entries:
        if kind == 'file':
            try:
                with open(value, encoding='utf-8',
                          errors='surrogateescape') as handle:
                    texts.extend(rules_from_lines(handle))
            except OSError as exc:
                return None, f"cannot read --filter-from {value!r}: {exc}"
        elif kind == 'rule':
            texts.append(value)
        else:
            texts.append(f"{kind} {value}")
    try:
        rules = parse_rules(texts)
        if action == 'scan':
            WalkFilter(rules)       # refuses P and R rules (#109)
        return rules, None
    except RuleError as exc:
        return None, str(exc)


def _database_directory_problem(db_path):
    """Why the database cannot be opened where `db_path` puts it, or None.

    Checked before `initialize_db`, which would otherwise die inside sqlite3
    with `unable to open database file` and a traceback that names no
    directory (#69). Each outcome gets its own message, because each has a
    different fix:

      * the directory does not exist -> create it. **It is never created
        here**: where the index lives is an operational decision, and a typo in
        a path must not invent a directory.
      * it exists but is not a directory.
      * the database file does not exist yet and the directory cannot be
        written, so the file cannot be created there. A permission problem is
        not a missing directory.
      * the directory could not be checked at all -- an ancestor that cannot
        be searched, for example. That is reported as itself, not folded into
        "does not exist", which is what `os.path.isdir` would have answered.

    Writability is checked only when the file must be created. An existing
    database in a read-only directory can still be read by the report actions,
    and refusing that would break a run that works today.
    """
    directory = os.path.abspath(os.path.dirname(db_path) or '.')
    try:
        mode = os.stat(directory).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return (f"database directory does not exist: {directory}\n"
                f"Create it first (mkdir -p {directory}). "
                f"FileManager does not create it.")
    except OSError as exc:
        return f"cannot check database directory {directory}: {exc}"
    if not stat.S_ISDIR(mode):
        return f"database directory is not a directory: {directory}"
    if (not os.path.exists(db_path)
            and not os.access(directory, os.W_OK | os.X_OK)):
        return (f"database directory is not writable by uid {os.geteuid()}, "
                f"so the database cannot be created there: {directory}")
    return None


def _print_run_header(action, paths, db_path, threads, comment=False,
                      min_size=None):
    """Print what this run is, before it does anything (#54 requirement 10).

    On **stdout**, for the same reason the scan counts are (#57): a scheduled
    scan runs with `2>/dev/null` to suppress the per-file logging, and a header
    that vanishes under the one redirection every scheduled run uses is not a
    header. All the per-file diagnostics stay on stderr.

    **The zone is the requirement, not decoration.** Output is read from a log
    days later, and a bare clock time here has already been read against the
    wrong zone. `TIME_FORMAT` is shared with the build stamp so the two cannot
    drift apart.

    This replaces a `logging.info` line that carried the action, paths, database
    and thread count but went to stderr, had no version, and whose `asctime`
    had no zone. Nothing grepped it -- checked across the wrappers and tests
    before removing it.

    `help` and `--version` do not reach here: they are questions about the tool
    rather than runs of it, and the build verifies `--version` by grepping its
    output, which a header would sit in front of.

    With `comment`, every line starts with `#`, because the stdout of
    `report-duplicates` is a bash script (#89).
    """
    lead = '# ' if comment else ''
    started = datetime.datetime.now().astimezone().strftime(TIME_FORMAT)
    fields = [
        ('started', started),
        ('version', one_line()),
        ('action', action),
        ('paths', display_path(paths) if paths else '(none given)'),
        ('db', display_path(db_path)),
        ('threads', str(threads)),
    ]
    # The width comes from the fields every run has, so that the header lines
    # keep their columns whether or not this action takes --min-size.
    width = max(len(label) for label, _ in fields)
    if min_size is not None:
        # Always 'set': the option is required wherever it applies (#104).
        fields.append(('min-size', f'{min_size} bytes (set)'))
    print(f'{lead}{NAME} run')
    for label, value in fields:
        print(f'{lead}{label.ljust(width)} : {value}')
    print(lead.rstrip())


def _print_removal_script(db_path, min_duplicates, prefix, keep_prefixes,
                          min_size, rules=()):
    """The body of the removal script that `report-duplicates` prints (#89).

    The whole of stdout is a bash script: the preamble and the commented run
    header come first, from `main()`. Every line here is a comment, a blank
    line, or a command. The owner folded this into `report-duplicates` on
    purpose (2026-12-01): it is still the report, in a form that helps the
    operator remove the copies.
    """
    groups = find_duplicate_groups(db_path, min_duplicates, prefix, min_size)
    protect_mode = has_protect_rule(rules)
    work: list[tuple[str, list[tuple[str, int, int]], list[str] | None]] = [
        (md5sum, rows, None) for md5sum, rows in groups.items()]
    if rules:
        classifier = Classifier(rules)
        filters = FilterTally([0] * len(rules))
        work = filtered_groups(groups, classifier, protect_mode, filters)
        # Every recorded file, so a count of 0 means the rule matches nothing
        # in the database, not only nothing in a group (owner, 2026-12-06).
        for path, _ in iter_recorded_checksums(db_path):
            if path is not None:
                index = classifier.first_index(path)
                if index is not None:
                    filters.rule_counts[index] += 1
    print(f"# Found {len(groups)} duplicates")
    # A report that left files out says how many (#104).
    print(f"# min-size : {min_size} bytes; "
          f"{count_below_min_size(db_path, min_size, prefix)} recorded "
          f"file(s) smaller than that are in no group")
    # One line per prefix, in priority order (#110). One prefix gives the
    # same line as before #110.
    if rules:
        _print_filter_header(rules, filters, protect_mode)
    if protect_mode:
        print("# keep rule : every file that a P rule protects; a group with "
              "no protected file removes nothing")
    else:
        for keep_prefix in keep_prefixes or [None]:
            print("# keep-path-prefix : "
                  + (comment_path(keep_prefix) if keep_prefix
                     else "(none given)"))
        if keep_prefixes and len(keep_prefixes) > 1:
            print("# keep-path-prefix order: in each group, the first prefix "
                  "that holds a file of the group chooses the file to keep")
        if not keep_prefixes:
            print(f"# {NO_PREFIX_WARNING}")
            print(NO_PREFIX_WARNING, file=sys.stderr)
    print()
    tally = ScriptTally()
    for md5sum, rows, protected in work:
        # --min-duplicates 1 hands single files to this loop. A group of one
        # has nothing to remove.
        if len(rows) > 1:
            for line in group_lines(md5sum, rows, keep_prefixes, tally,
                                    protected):
                print(line)
    for line in script_closing(tally):
        print(line)
    # The whole database, as report-duplicate-sizes gives it (#134). Comments,
    # after the last command, so running the script cannot reach them.
    print("#")
    print("# report-duplicate-sizes, the whole database (no keep rule, filter, "
          "--prefix or --min-size):")
    for line in duplicate_size_lines(db_path):
        print(f"# {line}")


def _print_filter_header(rules, filters, protect_mode):
    """The filter rules and what they did, as comments (#108).

    Each rule shows how many recorded files it decided. A 0 is how a typing
    error in a path shows.
    """
    for number, (rule, count) in enumerate(zip(rules, filters.rule_counts),
                                           start=1):
        print(f"# filter rule {number} : {comment_path(rule.text)}  "
              f"(decides {count} recorded file(s))")
    print(f"# groups left with fewer than 2 files by - rules: "
          f"{filters.too_few_left}")
    if protect_mode:
        print(f"# groups with no protected copy, nothing removed: "
              f"{filters.no_protected_copy}")
        print(f"# groups in which every file is protected: "
              f"{filters.all_protected}")


def _audit_removed_log(db_path, args):
    """`audit-db --removed-log`: the rows of the files a removal script
    removed, and nothing else (#91).

    The full audit's own options do not apply, so combining them is refused
    rather than ignored: an operator who gave --exclude-prefix expects it to
    have an effect.
    """
    if args.exclude_prefix or args.prune_missing_dirs:
        print("Error: --removed-log cannot be combined with --exclude-prefix "
              "or --prune-missing-dirs")
        return 1
    report_settings('audit-db', [
        ('db_path', db_path, _origin('--db-path')),
        ('removed_log', args.removed_log, _origin('--removed-log')),
        ('dry_run', args.dry_run, _origin('--dry-run')),
    ])
    if args.removed_log == '-':
        tally = audit_removed_log(db_path, sys.stdin.buffer, args.dry_run)
    else:
        try:
            handle = open(args.removed_log, 'rb')
        except OSError as exc:
            print(f"Error: cannot read the removed log: {exc}")
            return 1
        with handle:
            tally = audit_removed_log(db_path, handle, args.dry_run)
    print()
    for line in tally.summary_lines():
        print(line)
    return EXIT_INCOMPLETE if tally.failed else 0


def _print_verify_summary(tally):
    """The verify report, on stdout beside the other run results (#50)."""
    print()
    for line in tally.summary_lines():
        print(line)


def _scan_with_checkpoint(paths, db_path, threads, tally, control):
    """Scan `paths` in order, from where the last scan of the same list
    stopped (#123).

    The checkpoint belongs to the exact list of paths, so a scan given other
    paths starts at the top. A scan that stops records the path it was
    walking and the last file it took. One that reaches the end of the last
    path deletes the checkpoint, and the next scan starts at the top.
    """
    key = ','.join(paths)
    checkpoint = scan_checkpoint(db_path, key)
    start_index, resume_after = checkpoint if checkpoint else (0, None)
    # Nothing was skipped when the checkpoint is the start of the first path.
    if checkpoint and (resume_after or start_index):
        tally.resumed_after = resume_after or paths[start_index]
    for index in range(start_index, len(paths)):
        tally.last_taken = None
        scan(paths[index], db_path, threads, tally, control,
             resume_after if index == start_index else None)
        if tally.stopped:
            # Nothing taken: resume where this path's walk began.
            last = tally.last_taken or (resume_after if index == start_index
                                        else None)
            save_scan_checkpoint(db_path, key, index, last,
                                 int(time.time() * 1000))
            tally.last_taken = last
            return
    clear_scan_checkpoint(db_path, key)


def _print_scan_summary(tally):
    """Print the scan's counts to stdout, where a log reader will find them.

    stdout, not the logging stream: the counts are the result of the run, not a
    diagnostic, and they have to survive `2>/dev/null`. The leading newline is
    load-bearing -- `process_file` writes a bare "." to stdout per skipped file,
    so without it the summary lands at the end of a long line of dots.
    """
    print()
    for line in tally.summary_lines():
        print(line)


def _print_audit_summary(counts: AuditCounts) -> None:
    """The same, for audit-db. It logs its own INFO summary as well; this is the
    copy that reaches stdout and names what could not be read."""
    print()
    print(
        f"audit complete: checked {counts['checked']}, "
        f"removed {counts['removed']}, reprocessed {counts['reprocessed']}, "
        f"skipped {counts['skipped']}, suspect {counts['suspect']}, "
        f"not regular {counts['not_regular']}, failed {counts['failed']}"
    )
    failures = counts.get('failures') or []
    if failures:
        print(f"failed ({counts['failed']}):")
        for path, message in failures[:20]:
            print(f"  {display_path(path)}: {message}")
        if len(failures) > 20:
            print(f"  ... and {len(failures) - 20} more; each is on an ERROR line in the log")


def main():
    """Run one CLI action.

    Returns:
        int: 0 on success, 1 when an argument is missing or invalid, 2 when
            argparse itself rejected the command line, 3 when the action ran to
            completion but could not read part of what it was asked to read.
            `main.py` used to `return` from every one of these branches, which
            exits 0 -- so an invalid invocation was indistinguishable from
            success to any caller checking $?, including the fm-*.sh wrappers
            running under set -e (#23).

            3 is separate from 1 and 2 on purpose: a caller needs to tell a bad
            command line, which recorded nothing, from a scan that recorded most
            of a tree and skipped the rest. Both are failures; only one leaves a
            partial index behind (#57).

            4 is verify-db finding a stored checksum that no longer matches the
            file (#50), and it is separate from 3 for the same kind of reason:
            3 says part of the answer is unknown, 4 says the answer is known and
            bad. A mismatch outranks an unreadable file when both happen.

            5 is an environment the run needs and does not have: the
            database's directory is missing, unwritable or uncheckable (#69),
            or its schema cannot be used or migrated (#121). Nothing was read
            or recorded. Not 1, because the argument was well
            formed.
    """
    # No print may end a run (#82). A file name that is not valid UTF-8 holds
    # surrogates, and in a UTF-8 locale stdout encodes in strict mode, so one
    # such name in a summary raised UnicodeEncodeError after a three-day scan
    # had finished -- and the run exited 1, not 3. The summaries and the
    # header print such names with `display_path`. This covers every other
    # print. stderr already uses backslashreplace, so the log never crashed.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors='backslashreplace')

    parser = argparse.ArgumentParser(
        description='File Manager Application', add_help=False
    )
    parser.add_argument(
        'action',
        choices=[
            'scan', 'check-file', 'scan-dir-report', 'report-duplicates',
            'audit-db', 'verify-db',
            'report-duplicate-sizes', 'report-prefix-count',
            'report-files-for-prefix', 'report-verify-status',
            'remove-record', 'move-tree', 'compare-directories',
            'get-file-info', 'scan-unique-files', 'help'
        ],
        help='Action to perform'
    )

    parser.add_argument(
        'path', nargs='?', help='Comma-separated list of paths to directories or files'
    )
    parser.add_argument('--db-path', help='Path to the database file or directory')
    parser.add_argument('--prefix', help='Prefix to match files')
    parser.add_argument(
        '--threads', type=int, default=4,
        help='Number of threads to use for concurrent operations'
    )
    parser.add_argument(
        '--min-duplicates', type=int, default=2,
        help='Report only checksums held by at least this many files (default: 2)'
    )
    parser.add_argument(
        '--min-size',
        help='Leave out files smaller than this many bytes; required for the '
             'actions that compare checksums'
    )
    parser.add_argument(
        '--dirA', help='Path to the first directory for comparison'
    )
    parser.add_argument(
        '--dirB', help='Path to the second directory for comparison'
    )
    parser.add_argument(
        '--dry-run', action='store_true',
        help='audit-db only: report what would change without changing it'
    )
    parser.add_argument(
        '--prune-missing-dirs', action='store_true',
        help='audit-db only: also remove rows whose parent directory is missing'
    )
    parser.add_argument(
        '--depth', type=int,
        help='report-verify-status only: group by this many directory levels'
    )
    parser.add_argument(
        '--runs', type=int,
        help='report-verify-status only: how many recent runs to list'
    )
    parser.add_argument(
        '--max-runtime',
        help='scan and verify-db: stop after this long, such as 5h or 90m'
    )
    parser.add_argument(
        '--removed-log',
        help="audit-db only: the output of a removal script, or - for stdin"
    )
    # append, not store: with store a second --keep-path-prefix replaced the
    # first without a word (#110). _parse_keep_prefixes refuses the repeat.
    parser.add_argument(
        '--keep-path-prefix', action='append',
        help='report-duplicates only: keep the copy under these directories, '
             'comma-separated, in priority order'
    )
    # One list, in the order given, for all four filter options (#108): the
    # first rule that matches wins, so their order across options matters.
    for flag, kind in (('--filter', 'rule'), ('--exclude', '-'),
                       ('--include', '+'), ('--filter-from', 'file')):
        parser.add_argument(
            flag, dest='filters', action='append',
            type=_tagged(kind),
            help='report-duplicates only: a filter rule (#108); see help')
    parser.add_argument(
        '--regex', action='store_true',
        help="Treat remove-record's path as a regex matched against the whole path"
    )
    parser.add_argument(
        '--from', dest='from_prefix',
        help='move-tree only: the path of the tree as it is recorded')
    parser.add_argument(
        '--to', dest='to_prefix',
        help='move-tree only: the path the tree has now')
    parser.add_argument(
        '--cross-mounts', action='store_true',
        help='walks only: enter the mount points below the paths given')
    parser.add_argument(
        '--apply', action='store_true',
        help='move-tree only: move the rows; without it move-tree only reports')
    # Add the --exclude-prefix argument to the parser
    parser.add_argument(
        '--exclude-prefix',
        help='Comma-separated list of prefixes to exclude paths from processing during audit-db'
    )

    # Before parsing: see HELP_FLAGS. Asking for help is not an error, and it
    # must work with no action given.
    if any(arg in HELP_FLAGS for arg in sys.argv[1:]):
        usage()
        return 0

    # Likewise before parsing. Help wins if both are given: a caller asking
    # both questions at once is asking how to use the tool.
    if any(arg in VERSION_FLAGS for arg in sys.argv[1:]):
        for line in describe():
            print(line)
        return 0

    try:
        args = parser.parse_args()
    except SystemExit as exc:
        # Respect the code argparse chose instead of flattening every exit to 2.
        # Returning 2 unconditionally meant a SystemExit(0) -- which is what
        # argparse raises for its own --help, and will raise for the --version
        # action in #54 -- was reported as a rejection. Same shape as #23, where
        # every branch `return`ed and so exited 0 whatever had happened.
        # `exc.code` is compared directly. It can be an int, a string or None;
        # only an int 0 means success, and neither a string nor None equals 0,
        # so both land on the rejection path without a type check. A type check
        # was tried here and removed: it could not be made to change any
        # observable behaviour, and a guard that cannot fail is noise.
        if exc.code == 0:
            return 0
        usage()
        return 2

    if args.action == 'help':
        usage()
        return 0

    if args.action in ['scan', 'check-file', 'scan-dir-report', 'remove-record', 'get-file-info'] and not args.path:
        print("Error: <path> argument is required for this action")
        usage()
        return 1

    if args.action == 'report-prefix-count' and not args.prefix:
        print("Error: --prefix argument is required for report-prefix-count action")
        usage()
        return 1

    if args.action == 'compare-directories' and (not args.dirA or not args.dirB):
        print("Error: --dirA and --dirB arguments are required for compare-directories action")
        usage()
        return 1

    min_size, problem = _parse_min_size(args.action, args.min_size)
    if problem:
        print(f"Error: {problem}")
        usage()
        return 1

    problem = _report_option_problem(args)
    if problem:
        print(f"Error: {problem}")
        usage()
        return 1

    if args.cross_mounts and args.action not in WALK_ACTIONS:
        print(f"Error: --cross-mounts applies only to "
              f"{', '.join(WALK_ACTIONS)}")
        usage()
        return 1

    problem = _move_tree_option_problem(args)
    if problem:
        print(f"Error: {problem}")
        usage()
        return 1

    max_runtime, problem = _parse_max_runtime(args.action, args.max_runtime)
    if problem:
        print(f"Error: {problem}")
        usage()
        return 1

    keep_prefixes, problem = _parse_keep_prefixes(args.keep_path_prefix)
    if problem:
        print(f"Error: {problem}")
        usage()
        return 1

    rules, problem = _parse_filters(args.action, args.filters, keep_prefixes)
    if problem:
        print(f"Error: {problem}")
        usage()
        return 1

    db_path = args.db_path if args.db_path else 'file_manager.db'
    if os.path.isdir(db_path):
        db_path = os.path.join(db_path, 'file_manager.db')

    # The stdout of report-duplicates is a bash script (#89), so the shebang
    # goes ahead of the header, and every line that is not a command is a
    # comment.
    script = args.action == 'report-duplicates'
    if script:
        for line in script_preamble():
            print(line)

    # Before initialize_db, which creates the file: the header describes a run
    # that is about to touch something, so it goes out before the first effect.
    _print_run_header(args.action, args.path, db_path, args.threads,
                      comment=script, min_size=min_size)

    # After the header, so the log shows which database was meant; before
    # initialize_db, which is the first thing that would fail (#69).
    problem = _database_directory_problem(db_path)
    if problem is not None:
        print(f"{'# ' if script else ''}Error: {problem}")
        return EXIT_ENVIRONMENT

    # Before any action reads or writes the database (#121): bring it to the
    # schema this build uses, or stop. Every line is a comment in a script.
    try:
        initialize_db(db_path, announce=lambda line: print(
            f"{'# ' if script else ''}{line}", flush=True))
    except SchemaProblem as exc:
        for number, line in enumerate(str(exc).splitlines()):
            print(f"{'# ' if script else ''}{'Error: ' if number == 0 else ''}"
                  f"{line}")
        return EXIT_ENVIRONMENT

    # #133: a walk that cannot read the mount table cannot tell a mount point
    # from a directory, so it does not start. Read once, for every walk.
    if args.action in WALK_ACTIONS:
        if args.cross_mounts:
            cross_mounts()
        else:
            try:
                stay_on_filesystem(MountTable.read())
            except OSError as exc:
                print(f"Error: cannot read the mount table {MOUNT_TABLE}: "
                      f"{exc}. Without it a walk cannot find the mount points "
                      f"it must not enter. --cross-mounts walks without it.")
                return EXIT_ENVIRONMENT

    if args.action == 'scan':
        paths = [path.strip() for path in args.path.split(',')] if args.path else []
        # One tally across every path in the comma-separated list: the caller
        # asked for one scan, so one answer about whether it was complete.
        # #109: scan reads the rules as rsync's walk does, not as the removal
        # script does (owner, 2026-12-11).
        tally = ScanTally(min_size, WalkFilter(rules) if rules else None)
        for number, rule in enumerate(rules, start=1):
            print(f"filter rule {number} : {display_path(rule.text)}")
        control = RunControl(max_runtime)
        started = int(time.time() * 1000)
        run_id = start_run(db_path, 'scan', ','.join(paths), max_runtime,
                           started)
        try:
            with stop_on_signals(control):
                _scan_with_checkpoint(paths, db_path, args.threads, tally,
                                      control)
            if tally.walk_filter is not None:
                tally.left_rows = count_rows_under(
                    db_path, tally.excluded.directories, tally.excluded.files)
        except BaseException:
            finish_run(db_path, run_id, int(time.time() * 1000), 'error', {})
            raise
        finish_run(db_path, run_id, int(time.time() * 1000), _ended_as(tally), {
            'files_read': tally.hashed + tally.skipped,
            'bytes_read': tally.bytes_hashed,
            'hashed': tally.hashed, 'skipped': tally.skipped,
            'failed': tally.failed,
            'resume_after': tally.last_taken if tally.stopped else None,
        })
        _print_scan_summary(tally)
        if tally.failed:
            return EXIT_INCOMPLETE
        if tally.stopped:
            return EXIT_PARTIAL
    elif args.action == 'check-file':
        # A path that is not a regular file is an invalid argument (#74).
        if not check_file(args.path, db_path, min_size):
            return 1
    elif args.action == 'scan-dir-report':
        # False means the walk stopped early and part of the tree was not
        # scanned: the same partial result as an incomplete scan (#75).
        if not scan_dir_report(args.path, db_path, args.threads, min_size):
            return EXIT_INCOMPLETE
    elif args.action == 'report-duplicates':
        _print_removal_script(db_path, args.min_duplicates, args.prefix,
                              keep_prefixes, min_size, rules)

    elif args.action == 'audit-db' and args.removed_log:
        return _audit_removed_log(db_path, args)
    elif args.action == 'audit-db':
        exclude_prefixes = args.exclude_prefix.split(',') if args.exclude_prefix else None
        # State what this run was configured to do before it does any of it --
        # audit-db deletes rows, and the settings that governed a past run are
        # not recoverable afterwards. docs/Development-Principles.md section 2.
        report_settings('audit-db', [
            ('db_path', db_path, _origin('--db-path')),
            ('threads', args.threads, _origin('--threads')),
            ('exclude_prefix', exclude_prefixes, _origin('--exclude-prefix')),
            ('dry_run', args.dry_run, _origin('--dry-run')),
            ('prune_missing_dirs', args.prune_missing_dirs, _origin('--prune-missing-dirs')),
        ])
        counts = audit_db(db_path, args.threads, process_file,
                           exclude_prefix=exclude_prefixes,
                           dry_run=args.dry_run,
                           prune_missing_dirs=args.prune_missing_dirs)
        _print_audit_summary(counts)
        if counts['failed']:
            return EXIT_INCOMPLETE
    elif args.action == 'verify-db':
        report_settings('verify-db', [
            ('db_path', db_path, _origin('--db-path')),
            ('threads', args.threads, _origin('--threads')),
            ('prefix', args.prefix or '(every recorded path)',
             _origin('--prefix')),
            ('max_runtime', format_duration(max_runtime)
             if max_runtime is not None else '(none)',
             _origin('--max-runtime')),
        ])
        control = RunControl(max_runtime)
        started = int(time.time() * 1000)
        run_id = start_run(db_path, 'verify-db', args.prefix or '',
                           max_runtime, started)
        try:
            with stop_on_signals(control):
                tally = verify_db(db_path, args.threads, args.prefix,
                                  control=control)
        except BaseException:
            finish_run(db_path, run_id, int(time.time() * 1000), 'error', {})
            raise
        finish_run(db_path, run_id, int(time.time() * 1000), _ended_as(tally), {
            'files_read': tally.checked,
            'bytes_read': bytes_verified_since(db_path, tally.started_ms,
                                               args.prefix),
            'matched': tally.matched, 'mismatched': tally.mismatched,
            'unreadable': tally.unreadable,
        })
        _print_verify_summary(tally)
        # A mismatch outranks an unreadable file. Both are failures, but one
        # is a definite wrong answer already in the database and the other is
        # a gap still to be checked. Both outrank a stop (#122).
        if tally.mismatched:
            return EXIT_MISMATCH
        if tally.unreadable:
            return EXIT_INCOMPLETE
        if tally.stopped:
            return EXIT_PARTIAL
    elif args.action == 'report-duplicate-sizes':
        report_duplicate_sizes(db_path)
    elif args.action == 'report-prefix-count':
        report_prefix_count(db_path, args.prefix)
    elif args.action == 'report-verify-status':
        for line in report_verify_status(db_path, args.prefix,
                                         args.depth or 1, args.runs or 10):
            print(line)
    elif args.action == 'remove-record':
        # Literal by default. The regex form is opt-in because this action's
        # argument looks like a path, and a path silently interpreted as a
        # pattern is how #1 deleted siblings.
        if args.regex:
            count = remove_records_by_regex(db_path, args.path)
            print(f"{count} record(s) matching the pattern '{args.path}' "
                  f"have been removed from the database.")
        else:
            count = remove_record_by_path(db_path, args.path)
            if count:
                print(f"Removed the record for '{args.path}'.")
            else:
                print(f"No record found for '{args.path}'. Nothing removed.")
    elif args.action == 'move-tree':
        report_settings('move-tree', [
            ('db_path', db_path, _origin('--db-path')),
            ('from', args.from_prefix, 'set'),
            ('to', args.to_prefix, 'set'),
            ('apply', args.apply, _origin('--apply')),
        ])
        return run_move_tree(db_path, args.from_prefix, args.to_prefix,
                             args.apply)
    elif args.action == 'compare-directories':
        compare_directories(args.dirA, args.dirB, min_size)
    elif args.action == 'get-file-info':
        get_file_info_action(db_path, args.path)
    elif args.action == 'scan-unique-files':
        unique_files = scan_and_report_unique_files(args.path, db_path,
                                                    args.threads, min_size)
        print(f"Unique files:\n" + "\n".join(unique_files))

    # In main(), add:
    elif args.action == 'report-files-for-prefix':
        if not args.prefix:
            print("Error: --prefix argument is required for report-files-for-prefix action")
            usage()
            return 1
        files = report_files_for_prefix(db_path, args.prefix)
        print(f"Files with prefix '{args.prefix}':")
        for f in files:
            print(f)

    return 0


if __name__ == "__main__":
    sys.exit(main())