# src/db.py
import logging
import os
import pwd
import re
import sqlite3
import stat
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import TypedDict

from src.md5sum import compute_md5
from src.regular_files import (
    NotARegularFile, SkippedEntries, file_kind, require_regular_file,
    walk_regular_files,
)
from src.utils import display_path, get_file_mtime_in_ms

MAX_RETRIES = 10  # Define a global variable for the number of retries
RETRY_DELAY = 0.1  # Delay between retries in seconds

# Statuses written to the .processed_files.txt resume log. Only the first two
# are verdicts; UNREADABLE records that the question could not be answered, and
# is deliberately NOT treated as processed on a later run.
STATUS_UNIQUE = "unique"
STATUS_NOT_UNIQUE = "not_unique"
STATUS_UNREADABLE = "unreadable"
# Never written to the resume log: it answers nothing about uniqueness (#104).
STATUS_BELOW_MIN_SIZE = "below_min_size"
VERDICT_STATUSES = frozenset({STATUS_UNIQUE, STATUS_NOT_UNIQUE})


class UniquenessUnknown(Exception):
    """The file's uniqueness could not be determined.

    Raised rather than returned because there is no safe value to return. This
    function used to answer False here, and False means "not unique" -- the same
    answer as a file that genuinely has a copy elsewhere, which is how a file
    whose only fault was an I/O error ended up excluded from the keep list (#41).

    A sentinel return would be no better: `None` is falsy, so any caller writing
    `if is_file_unique(...)` would silently reproduce the same wrong answer.
    Raising makes the third outcome impossible to ignore by accident.
    """


def with_connection(db_path, work, *, commit=False, description="query"):
    """Open `db_path`, run `work(conn)`, close it, retrying while SQLite is locked.

    This is the only place in the project that calls `sqlite3.connect`, which is
    what #10 is about. Before it, the retry loop was copied into each writer and
    the readers had none at all -- so a report run alongside a scan raised
    `database is locked` instead of waiting, and any change to connection
    handling (a pragma, a timeout, a pool) had to be made in ten places or it
    was only half applied.

    Only "database is locked" is retried. Every other OperationalError is
    re-raised untouched: retrying a malformed statement ten times just delays
    the error by a second.

    Args:
        db_path (str): The path to the database file.
        work (callable): Given the open connection; its return value is returned.
            It must not return a cursor or any other lazy handle -- the
            connection is closed before this function returns.
        commit (bool): Commit before closing. Writers pass True.
        description (str): Named in the log line and in the final error.

    Returns:
        Whatever `work` returned.

    Raises:
        sqlite3.OperationalError: after MAX_RETRIES attempts all found the
            database locked.
    """
    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        conn = None
        try:
            conn = sqlite3.connect(db_path)
            result = work(conn)
            if commit:
                conn.commit()
            return result
        except sqlite3.OperationalError as e:
            if "database is locked" not in str(e):
                raise
            last_error = e
            logging.warning(
                f"Database is locked, retrying {description}... "
                f"({attempt}/{MAX_RETRIES})"
            )
            time.sleep(RETRY_DELAY)
        finally:
            if conn is not None:
                conn.close()
    raise sqlite3.OperationalError(
        f"Failed to {description} after {MAX_RETRIES} retries due to database "
        f"lock: {last_error}"
    )


def _read_all(db_path, sql, params=(), *, description="read"):
    """Every row of one read query, through `with_connection`."""
    def work(conn):
        return conn.execute(sql, params).fetchall()
    return with_connection(db_path, work, description=description)


def size_condition(min_size):
    """The SQL condition and parameters that keep rows of `min_size` bytes or
    more (#104, #105, #106).

    Every empty file has the same MD5, so without a floor every empty file is
    a "duplicate" of every other one. 0 applies no condition at all, so a run
    with `--min-size 0` reads exactly the rows it read before the option
    existed, NULL sizes included. Above 0, a row whose size is NULL is unknown
    and is left out: the reports that use this decide copies and deletions,
    and a file of unknown size must not be offered for either.

    Returns:
        tuple: (condition, params). The condition is '' or starts with AND.
    """
    if min_size > 0:
        return " AND COALESCE(size, -1) >= ?", (min_size,)
    return "", ()


def count_below_min_size(db_path, min_size, prefix=None):
    """How many recorded rows `size_condition(min_size)` leaves out, under
    `prefix` if one is given. 0 when `min_size` is 0.

    Printed by `report-duplicates`, so that a report which left files out says
    so rather than looking complete.
    """
    if min_size <= 0:
        return 0
    sql = "SELECT COUNT(*) FROM files WHERE COALESCE(size, -1) < ?"
    params: tuple = (min_size,)
    if prefix:
        sql += " AND path LIKE ?"
        params += (f"{prefix}%",)
    return _read_all(db_path, sql, params,
                     description="count rows below the minimum size")[0][0]


# -- schema version and migration (#121) ---------------------------------------
#
# The version is `PRAGMA user_version`. Version 0 is every database made
# before the version existed: `files`, and on a database used by `main`
# between PR #127 and PR #131, the `verify_state` table, `scan_state` and
# `runs`. Version 1 is the schema below.
#
# `initialize_db` runs before every action (owner decision, 2026-12-07). It
# brings an older database to SCHEMA_VERSION in one transaction, and it
# refuses a database it cannot migrate or does not know. Every other function
# here can then assume the current schema.
SCHEMA_VERSION = 1

FILES_SCHEMA = """
    CREATE TABLE IF NOT EXISTS files (
        id INTEGER PRIMARY KEY,
        md5sum TEXT,
        size INTEGER,
        last_modified INTEGER,
        path TEXT UNIQUE
    )
"""


class SchemaProblem(Exception):
    """The database cannot be used at its schema version. The message is for
    the operator, and names what blocks the run."""


def _table_exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                        "AND name = ?", (name,)).fetchone() is not None


def _migrate_to_1(conn):
    """Version 0 to 1: `last_verified` with its trigger and index (#121),
    `scan_state` (#123) and `runs` (#124).

    Each step can run twice without harm: a database from the branch of PR
    #131 already has the column, and one from `main` after PR #129 already
    has the tables. A `verify_state` table from `main` after PR #127 is copied
    into `last_verified` and dropped.
    """
    conn.execute(FILES_SCHEMA)
    columns = [row[1] for row in conn.execute("PRAGMA table_info(files)")]
    if 'last_verified' not in columns:
        conn.execute("ALTER TABLE files ADD COLUMN last_verified INTEGER")
    for statement in LAST_VERIFIED_SCHEMA + (SCAN_STATE_SCHEMA, RUNS_SCHEMA):
        conn.execute(statement)
    if _table_exists(conn, 'verify_state'):
        conn.execute(
            "UPDATE files SET last_verified = (SELECT CASE v.last_result "
            "WHEN 'matched' THEN v.last_verified ELSE ? END "
            "FROM verify_state v WHERE v.path = files.path) "
            "WHERE path IN (SELECT path FROM verify_state)", (VERIFY_FAILED,))
        for statement in ("DROP TRIGGER IF EXISTS verify_state_on_change",
                          "DROP TRIGGER IF EXISTS verify_state_on_delete",
                          "DROP INDEX IF EXISTS verify_state_order",
                          "DROP TABLE verify_state"):
            conn.execute(statement)


# MIGRATIONS[n] takes a database from version n - 1 to version n.
MIGRATIONS = {1: _migrate_to_1}


def _user_name(uid):
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def write_blockers(db_path):
    """Each condition that stops this process writing the database, in
    words. [] when none of them holds.

    SQLite writes the file itself and creates its journal in the same
    directory, so both must be writable, on a file system mounted for writes.
    """
    blockers = []
    uid = os.geteuid()
    user = f"user {_user_name(uid)} (uid {uid})"
    directory = os.path.dirname(os.path.abspath(db_path))
    if os.path.exists(db_path) and not os.access(
            db_path, os.W_OK, effective_ids=os.access in os.supports_effective_ids):
        info = os.stat(db_path)
        blockers.append(
            f"{user} cannot write {display_path(db_path)} (owner "
            f"{_user_name(info.st_uid)}, mode "
            f"{stat.S_IMODE(info.st_mode):04o})")
    if not os.access(directory, os.W_OK | os.X_OK,
                     effective_ids=os.access in os.supports_effective_ids):
        blockers.append(
            f"{user} cannot create files in {display_path(directory)} "
            f"(SQLite writes its journal there)")
    if os.statvfs(directory).f_flag & os.ST_RDONLY:
        blockers.append(
            f"{display_path(directory)} is on a read-only file system")
    return blockers


def initialize_db(db_path, announce=None):
    """Check the schema version of the database and migrate it, before any
    action reads or writes it (#121).

    A new database is created at SCHEMA_VERSION. A database at
    SCHEMA_VERSION is not written, so a report on a database its user cannot
    write still runs.

    Args:
        db_path (str): The path to the database file.
        announce (callable, optional): Given one line before a migration of an
            existing database and one after. Building the index of a large
            table takes time, and the operator must see why the run waits.

    Raises:
        SchemaProblem: the database is newer than this build knows, or it is
            older and this process cannot write it. Nothing was changed.
    """
    def read(conn):
        return (conn.execute("PRAGMA user_version").fetchone()[0],
                _table_exists(conn, 'files'))
    version, existing = with_connection(db_path, read,
                                        description="read the schema version")
    if version == SCHEMA_VERSION:
        return
    name = display_path(db_path)
    if version > SCHEMA_VERSION:
        raise SchemaProblem(
            f"database {name} is at schema version {version}, and this build "
            f"knows versions up to {SCHEMA_VERSION}.\n"
            f"A newer FileManager migrated it. Use a build that knows schema "
            f"version {version}.")
    needs = (f"database {name} is at schema version {version}, and this "
             f"build needs version {SCHEMA_VERSION}.")
    blockers = write_blockers(db_path)
    if blockers:
        raise SchemaProblem(
            needs + "\nThe migration must write to the database, and these "
            "conditions prevent that:\n"
            + "".join(f"  - {blocker}\n" for blocker in blockers)
            + "Run any FileManager action once as a user who can write both "
            "the database and its directory, then run this again.")

    def migrate(conn):
        conn.execute("BEGIN IMMEDIATE")
        for target in range(version + 1, SCHEMA_VERSION + 1):
            MIGRATIONS[target](conn)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    if existing and announce:
        announce(f"migrating database {name} from schema version {version} "
                 f"to {SCHEMA_VERSION}")
    try:
        with_connection(db_path, migrate, commit=True,
                        description="migrate the database schema")
    except sqlite3.OperationalError as exc:
        if "database is locked" in str(exc):
            raise
        raise SchemaProblem(
            needs + f"\nThe migration failed, and nothing was changed. "
            f"SQLite said: {exc}") from exc
    if existing and announce:
        announce(f"database {name} is now at schema version {SCHEMA_VERSION}")


def get_file_info(db_path, file_path):
    """
    Retrieve the size and last modified time of a file from the database.

    Args:
        db_path (str): The path to the database file.
        file_path (str): The path to the file.

    Returns:
        tuple: A tuple containing the size and last modified time of the file, or None if the file is not found.
    """
    rows = _read_all(
        db_path,
        "SELECT size, last_modified FROM files WHERE path = ?",
        (file_path,),
        description="read file info",
    )
    return rows[0] if rows else None

def get_all_files_info(db_path):
    """
    Retrieve all file information from the database.

    Args:
        db_path (str): The path to the database file.

    Returns:
        list: A list of tuples, each containing the file path, size, and last modified time.
    """
    return _read_all(
        db_path,
        "SELECT path, size, last_modified FROM files",
        description="read all file info",
    )

# How many rows `iter_recorded_checksums` reads per query (#68). At the measured
# ~253 bytes per (path, md5sum) row, a page is about 2.5 MB. Large enough that
# the per-query cost is small beside hashing the files, small enough that memory
# follows the page and not the database.
VERIFY_PAGE_SIZE = 10_000


def recorded_checksums_page(db_path, prefix=None, after=None,
                            limit=VERIFY_PAGE_SIZE):
    """At most `limit` (path, md5sum) rows ordered by path, after `after`.

    The read side of #50. `audit_db` and `scan` both decide what to do from
    (size, mtime) and never look at the stored checksum, so this is the only
    query that returns it in bulk -- verifying it is the one job a stored
    checksum exists for.

    One page per call, through `with_connection`, so no cursor outlives its
    connection (#68). Keyset pagination: the next page starts after the last
    path of this one. `path` is UNIQUE and the order is by path, so the pages
    neither overlap nor skip a row, and a row inserted while the pages are read
    is either in a later page or before the current position -- never read
    twice. OFFSET was not used: it rereads every earlier row for each page.

    Ordered by path so a prefix-scoped run covers a predictable subtree and two
    runs over the same prefix read in the same order.

    Args:
        db_path (str): The path to the database file.
        prefix (str, optional): Only rows whose path starts with this. The
            database may hold millions of rows across several volumes, and
            verifying all of them takes hours (#50).
        after (str, optional): Only rows whose path sorts after this one.
            None starts at the beginning.
        limit (int): The most rows to return.

    Returns:
        list: up to `limit` (path, md5sum) tuples, ordered by path. Fewer than
        `limit` means this was the last page.
    """
    where, params = [], []
    if prefix:
        where.append("path LIKE ?")
        params.append(f"{prefix}%")
    if after is not None:
        where.append("path > ?")
        params.append(after)
    clause = f" WHERE {' AND '.join(where)}" if where else " WHERE path IS NOT NULL"
    return _read_all(
        db_path,
        f"SELECT path, md5sum FROM files{clause} ORDER BY path LIMIT ?",
        (*params, limit),
        description="read a page of recorded checksums",
    )


def iter_recorded_checksums(db_path, prefix=None, page_size=VERIFY_PAGE_SIZE):
    """Every (path, md5sum) the database holds, one page in memory at a time.

    A generator, but not a lazy handle: each page is a complete
    `recorded_checksums_page` call, so the connection is closed before any row
    is yielded, and no connection is open between pages (#68). Before #68 the
    whole result set was read into one list -- about 1.31 GiB for /data --
    before the first file was hashed.

    A row with a NULL path cannot be paged by path, so those rows are read first
    in one query of their own. Nothing in this program writes one, but the
    schema allows it, and before #68 verify-db reported such a row as
    unreadable. Dropping it without a word would turn "could not check" into
    nothing at all. A prefix excludes them, as `LIKE` always did.

    Args:
        db_path (str): The path to the database file.
        prefix (str, optional): Only rows whose path starts with this.
        page_size (int): Rows per query.

    Yields:
        (path, md5sum) tuples, ordered by path after any NULL-path rows.
    """
    if not prefix:
        yield from _read_all(
            db_path,
            "SELECT path, md5sum FROM files WHERE path IS NULL",
            description="read recorded checksums with no path",
        )
    after = None
    while True:
        page = recorded_checksums_page(db_path, prefix, after, page_size)
        yield from page
        if len(page) < page_size:
            return
        after = page[-1][0]


# The outcomes of reading one row in `verify-db`. Only VERIFY_MATCHED is
# recorded as verified (#121).
VERIFY_MATCHED = 'matched'
VERIFY_MISMATCHED = 'mismatched'
VERIFY_UNREADABLE = 'unreadable'

# `last_verified` of a row whose last read failed: a mismatch or a file that
# could not be read. Below every time, so it is never taken for a match.
VERIFY_FAILED = -1

# The verify state is one column of `files` (#121), `last_verified`:
#   - a time in ms since the epoch: the last read matched the stored checksum;
#   - VERIFY_FAILED (-1): the last read did not match or could not read it;
#   - NULL: not yet verified, because the row was never read or it changed
#     after the read.
# State about a file belongs in the file's row (owner decision, 2026-12-07).
#
# The column is not part of the baseline that a verify tests. A verify never
# writes `md5sum`, `size`, `last_modified` or `path`: a verify that repaired a
# stored checksum would destroy the evidence and pass on its second run (#50).
#
# The migration to schema version 1 adds the column, the trigger and the index
# (`initialize_db`).
#
# The trigger keeps the state true when another action rewrites a row: the new
# checksum was never verified. It is in the schema, so every writer obeys it,
# including an older bundle, which knows nothing of the column, and any writer
# added later.
#
# The index orders the work of #122. It holds `last_verified` and the row id
# only, and the row id is the tie-break, so the path is not stored again.
LAST_VERIFIED_SCHEMA = (
    """
    CREATE TRIGGER IF NOT EXISTS last_verified_on_change
    AFTER UPDATE OF md5sum, size, last_modified, path ON files
    BEGIN
        UPDATE files SET last_verified = NULL WHERE id = NEW.id;
    END
    """,
    """
    CREATE INDEX IF NOT EXISTS files_last_verified
    ON files (last_verified)
    """,
)


def record_verify_results(db_path, results):
    """Record the outcome of each verified row, in one transaction (#121).

    Args:
        db_path (str): The path to the database file.
        results: (path, the checksum that was verified, outcome, time in ms
            since the epoch) tuples.

    A match sets `last_verified` to the time. Any other outcome sets it to
    VERIFY_FAILED, even if an earlier read matched.

    A row is written only if `files` still holds that path with the checksum
    that was verified. A scan that rehashed the file while it was being
    verified has already cleared the column through the trigger, and the
    verify must not record a pass for a checksum it did not read.

    Only `last_verified` is written. The baseline columns are not.
    """
    rows = [(when if outcome == VERIFY_MATCHED else VERIFY_FAILED, path, md5)
            for path, md5, outcome, when in results]

    def work(conn):
        conn.executemany(
            "UPDATE files SET last_verified = ? "
            "WHERE path = ? AND md5sum IS ?",
            rows,
        )
    with_connection(db_path, work, commit=True,
                    description=f"record {len(rows)} verify result(s)")


def _prefix_clause(prefix):
    """An SQL condition for rows under `prefix`, with its parameters."""
    if not prefix:
        return "", ()
    return " AND path LIKE ?", (f"{prefix}%",)


def _by_id_page(db_path, prefix, state, after, limit):
    """(id, path, md5sum) of rows whose `last_verified` is `state` (NULL when
    None), by id, after the id `after`."""
    clause, params = _prefix_clause(prefix)
    condition = ("last_verified IS NULL" if state is None
                 else "last_verified = ?")
    return _read_all(
        db_path,
        f"SELECT id, path, md5sum FROM files WHERE {condition} "
        "AND path IS NOT NULL AND id > ?" + clause + " ORDER BY id LIMIT ?",
        (*(() if state is None else (state,)), after, *params, limit),
        description="read a page of rows not verified",
    )


def _verified_page(db_path, prefix, before_ms, after, limit):
    """(id, path, md5sum, last_verified) of rows that matched before
    `before_ms`, oldest first, after the (last_verified, id) key `after`."""
    clause, params = _prefix_clause(prefix)
    return _read_all(
        db_path,
        "SELECT id, path, md5sum, last_verified FROM files "
        "WHERE last_verified >= 0 AND last_verified < ? "
        "AND (last_verified, id) > (?, ?)"
        + clause + " ORDER BY last_verified, id LIMIT ?",
        (before_ms, *after, *params, limit),
        description="read a page of verified rows",
    )


def iter_verify_order(db_path, before_ms, prefix=None,
                      page_size=VERIFY_PAGE_SIZE):
    """Every (path, md5sum) to verify, in the order of #122, a page at a time.

    1. Rows whose last read failed (VERIFY_FAILED), by row id: a failure
       stays first in line until a read matches.
    2. Rows not yet verified (NULL), by row id.
    3. Rows that matched, oldest first, ties by row id.

    A row that matched at `before_ms` or later is left out: this run already
    verified it. A row that fails in this run becomes VERIFY_FAILED after the
    run has passed that group, or within it at an id already passed. So a row
    is read at most once per run.

    Rows with a NULL path come
    before everything when no prefix is given, as in `iter_recorded_checksums`.
    """
    if not prefix:
        yield from _read_all(
            db_path,
            "SELECT path, md5sum FROM files WHERE path IS NULL",
            description="read recorded checksums with no path",
        )
    for state in (VERIFY_FAILED, None):
        after_id = 0
        while True:
            page = _by_id_page(db_path, prefix, state, after_id, page_size)
            yield from ((path, md5) for _, path, md5 in page)
            if len(page) < page_size:
                break
            after_id = page[-1][0]
    after_key = (-1, 0)
    while True:
        page = _verified_page(db_path, prefix, before_ms, after_key, page_size)
        yield from ((path, md5) for _, path, md5, _ in page)
        if len(page) < page_size:
            break
        after_key = (page[-1][3], page[-1][0])


def latest_match(db_path):
    """The largest `last_verified` of any row, or -1 when no row matched."""
    (latest,) = _read_all(
        db_path, "SELECT COALESCE(MAX(last_verified), ?) FROM files",
        (VERIFY_FAILED,), description="read the latest match")[0]
    return latest


def count_not_verified_since(db_path, since_ms, prefix=None):
    """The rows under `prefix` with no match recorded at `since_ms` or later.

    After a run that started at `since_ms`, this is the work left: rows not
    yet verified, rows whose last read failed, and rows that matched before
    the run (#122).
    """
    clause, params = _prefix_clause(prefix)
    (count,) = _read_all(
        db_path,
        "SELECT COUNT(*) FROM files WHERE path IS NOT NULL" + clause +
        " AND (last_verified IS NULL OR last_verified < ?)",
        (*params, since_ms),
        description="count the rows not verified since the run started",
    )[0]
    return count


def last_verified_of(db_path, path):
    """`last_verified` for `path`: ms since the epoch, VERIFY_FAILED, or None
    when the row is not yet verified or has no row."""
    rows = _read_all(db_path, "SELECT last_verified FROM files WHERE path = ?",
                     (path,), description="read last_verified")
    return rows[0][0] if rows else None


# Where a scan that stopped early resumes (#123), one row per exact list of
# scan paths: a scan given other paths does not use it. `top_index` is the
# position in that list of the path being walked, and `last_path` the last file
# taken there, or NULL for its start. A complete pass deletes the row.
SCAN_STATE_SCHEMA = """
    CREATE TABLE IF NOT EXISTS scan_state (
        paths TEXT PRIMARY KEY,
        top_index INTEGER NOT NULL,
        last_path TEXT,
        updated INTEGER NOT NULL
    )
"""


def _fs(path):
    """A path for a checkpoint or run column, as its exact bytes.

    sqlite3 cannot bind a `str` that holds a name that is not valid UTF-8
    (#82, #83), and a checkpoint or a run record must not stop a scan for
    that. These columns are not `files.path`, so bytes in them do not change
    how a path is recorded.
    """
    return None if path is None else os.fsencode(path)


def _unfs(value):
    """The inverse of `_fs`, for a value read back."""
    return os.fsdecode(value) if isinstance(value, bytes) else value


def scan_checkpoint(db_path, paths):
    """(top_index, last_path) where the scan of `paths` resumes, or None."""
    def work(conn):
        row = conn.execute(
            "SELECT top_index, last_path FROM scan_state WHERE paths = ?",
            (_fs(paths),)).fetchone()
        return None if row is None else (row[0], _unfs(row[1]))
    return with_connection(db_path, work, description="read scan checkpoint")


def save_scan_checkpoint(db_path, paths, top_index, last_path, when_ms):
    """Record where the scan of `paths` stopped (#123)."""
    def work(conn):
        conn.execute(
            "INSERT INTO scan_state (paths, top_index, last_path, updated) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(paths) DO UPDATE SET "
            "top_index = excluded.top_index, last_path = excluded.last_path, "
            "updated = excluded.updated",
            (_fs(paths), top_index, _fs(last_path), when_ms))
    with_connection(db_path, work, commit=True,
                    description="save scan checkpoint")


def clear_scan_checkpoint(db_path, paths):
    """Forget the checkpoint of `paths`: the walk reached its end."""
    def work(conn):
        conn.execute("DELETE FROM scan_state WHERE paths = ?", (_fs(paths),))
    with_connection(db_path, work, commit=True,
                    description="clear scan checkpoint")


# One row per run of `verify-db` or `scan` (#124), so the operator can ask
# later how much of a database was verified and when, without the log of each
# run. A row is written when the run starts and completed when it ends, so a
# run that died keeps a row with no end.
RUNS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS runs (
        id INTEGER PRIMARY KEY,
        action TEXT NOT NULL,
        scope TEXT NOT NULL,
        budget INTEGER,
        started INTEGER NOT NULL,
        ended INTEGER,
        ended_as TEXT,
        files_read INTEGER,
        bytes_read INTEGER,
        matched INTEGER,
        mismatched INTEGER,
        unreadable INTEGER,
        hashed INTEGER,
        skipped INTEGER,
        failed INTEGER,
        resume_after TEXT
    )
"""

# The counts a run can record, in the order of the table.
RUN_COUNTS = ('files_read', 'bytes_read', 'matched', 'mismatched',
              'unreadable', 'hashed', 'skipped', 'failed', 'resume_after')


def start_run(db_path, action, scope, budget, started_ms):
    """Record that a run started, and return its id (#124).

    Args:
        scope (str): what the run reads: the prefix of a verify, '' for
            every row, or the comma-separated paths of a scan.
        budget (int | None): the --max-runtime in seconds.
    """
    def work(conn):
        return conn.execute(
            "INSERT INTO runs (action, scope, budget, started) "
            "VALUES (?, ?, ?, ?)",
            (action, _fs(scope), budget, started_ms)).lastrowid
    return with_connection(db_path, work, commit=True,
                           description="record the start of a run")


def finish_run(db_path, run_id, ended_ms, ended_as, counts):
    """Complete the row of a run: how it ended and what it read (#124).

    `ended_as` is 'complete', 'time budget', 'signal' or 'error'. `counts`
    holds any of RUN_COUNTS.
    """
    names = [name for name in RUN_COUNTS if name in counts]
    assignments = ''.join(f", {name} = ?" for name in names)

    def work(conn):
        conn.execute(
            f"UPDATE runs SET ended = ?, ended_as = ?{assignments} "
            "WHERE id = ?",
            (ended_ms, ended_as,
             *(_fs(counts[name]) if name == 'resume_after' else counts[name]
               for name in names), run_id))
    with_connection(db_path, work, commit=True,
                    description="record the end of a run")


def bytes_verified_since(db_path, since_ms, prefix=None):
    """The recorded size of the rows that matched at `since_ms` or later.
    VERIFY_FAILED is below every time, so a failed row is not counted.
    """
    clause, params = _prefix_clause(prefix)
    (total,) = _read_all(
        db_path,
        "SELECT COALESCE(SUM(size), 0) FROM files WHERE last_verified >= ?"
        + clause, (since_ms, *params),
        description="add up bytes verified")[0]
    return total


def recent_runs(db_path, limit):
    """The last `limit` runs, newest first, as dicts."""
    def work(conn):
        cursor = conn.execute(
            "SELECT * FROM runs ORDER BY started DESC, id DESC LIMIT ?",
            (limit,))
        names = [column[0] for column in cursor.description]
        runs = [dict(zip(names, row)) for row in cursor.fetchall()]
        for run in runs:
            run['scope'] = _unfs(run['scope'])
            run['resume_after'] = _unfs(run['resume_after'])
        return runs
    return with_connection(db_path, work, description="read recent runs")


def scan_walks(db_path):
    """For each list of scan paths: (paths, ended of the last complete walk
    or None, the unfinished walk's (top_index, last_path, updated) or None).

    A complete walk is a scan run that ended 'complete'. The unfinished walk
    is the `scan_state` checkpoint (#123).
    """
    def work(conn):
        complete = {_unfs(scope): ended for scope, ended in conn.execute(
            "SELECT scope, MAX(ended) FROM runs WHERE action = 'scan' "
            "AND ended_as = 'complete' GROUP BY scope")}
        unfinished = {_unfs(paths): (index, _unfs(last), updated) for
                      paths, index, last, updated in conn.execute(
                          "SELECT paths, top_index, last_path, updated "
                          "FROM scan_state")}
        return [(paths, complete.get(paths), unfinished.get(paths))
                for paths in sorted(set(complete) | set(unfinished))]
    return with_connection(db_path, work, description="read scan walks")


def verify_status_page(db_path, prefix, after, limit=VERIFY_PAGE_SIZE):
    """(path, size, last_verified) for up to `limit` rows by path, after the
    path `after` (#124)."""
    def work(conn):
        clause, params = _prefix_clause(prefix)
        if after is not None:
            clause += " AND path > ?"
            params += (after,)
        return conn.execute(
            "SELECT path, size, last_verified FROM files"
            " WHERE path IS NOT NULL" + clause +
            " ORDER BY path LIMIT ?", (*params, limit)).fetchall()
    return with_connection(db_path, work,
                           description="read a page of verify status")


def iter_verify_status(db_path, prefix=None, page_size=VERIFY_PAGE_SIZE):
    """Every row's (path, size, last_verified), a page at a time, ordered by
    path. Rows with a NULL path come first, with no prefix."""
    if not prefix:
        yield from _read_all(
            db_path, "SELECT path, size, NULL FROM files "
                     "WHERE path IS NULL",
            description="read rows with no path")
    after = None
    while True:
        page = verify_status_page(db_path, prefix, after, page_size)
        yield from page
        if len(page) < page_size:
            return
        after = page[-1][0]


def store_file_info(db_path, path, hashed):
    """
    Store or update the information of a file in the database.

    The size and mtime are the ones `hash_file` read from the open descriptor,
    with the checksum (#97). Nothing is read by path here: before #97 the size
    and mtime were read by path after the hash, so a file that changed during
    the read was stored with a checksum of other contents and a matching
    (size, mtime), and every later scan skipped it.

    Args:
        db_path (str): The path to the database file.
        path (str): The path to the file.
        hashed (FileHash): The checksum, size and mtime from `hash_file`.
    """
    def work(conn):
        conn.execute('''
            INSERT INTO files (path, md5sum, size, last_modified) VALUES (?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET md5sum=excluded.md5sum, size=excluded.size, last_modified=excluded.last_modified
        ''', (path, hashed.md5, hashed.size, hashed.mtime_ms))

    with_connection(db_path, work, commit=True,
                    description=f"store file info for {path}")

def remove_record_by_path(db_path, file_path):
    """
    Remove the record for exactly this path. Not a pattern.

    Named for what it does. It was `remove_record`, which is also what the
    regex-based removal in file_ops.py was called, so a reader grepping the
    name found the wrong definition about half the time (#7).

    Args:
        db_path (str): The path to the database file.
        file_path (str): The path to the file.

    Returns:
        int: The number of records deleted -- 0 or 1, since path is UNIQUE.
    """
    def work(conn):
        return conn.execute("DELETE FROM files WHERE path = ?", (file_path,)).rowcount

    return with_connection(db_path, work, commit=True,
                           description=f"remove the record for {file_path}")


def remove_records_by_regex(db_path, regex_pattern):
    """
    Remove records whose path matches the regex pattern, in full.

    The match is `re.fullmatch`, so the pattern must describe the WHOLE path.
    This used to be `re.match`, which anchors at the start of the string but
    not at the end -- so the literal path `/a/b` also deleted `/a/bc` and
    everything under `/a/b-old/`, silently (#1). To delete a subtree, say so
    explicitly: `/a/b/.*`.

    Args:
        db_path (str): The path to the database file.
        regex_pattern (str): The regex pattern to match file paths.

    Returns:
        int: The number of records deleted.
    """
    def work(conn):
        all_paths = conn.execute("SELECT path FROM files").fetchall()
        matching_paths = [path[0] for path in all_paths
                          if re.fullmatch(regex_pattern, path[0])]
        if matching_paths:
            conn.executemany("DELETE FROM files WHERE path = ?",
                             [(path,) for path in matching_paths])
        return len(matching_paths)

    return with_connection(db_path, work, commit=True,
                           description=f"remove records matching '{regex_pattern}'")


# The rows of a tree: the path starts with the prefix and then "/" (#137).
# substr, not LIKE: `_` and `%` are wildcards in LIKE and it ignores case (#96).
# The "/" keeps `/a/Video` from matching `/a/VideoX`.
_UNDER = "substr(path, 1, ?) = ?"


def _under(prefix):
    return (len(prefix) + 1, prefix + "/")


def tree_rows(db_path, prefix):
    """(id, path, size, last_modified) of every row under `prefix`/ (#137)."""
    return _read_all(
        db_path,
        f"SELECT id, path, size, last_modified FROM files WHERE {_UNDER} "
        "ORDER BY path",
        _under(prefix), description=f"read the rows under {prefix}")


def _move_conflicts(conn, old, new):
    """The new paths of a move that are already recorded."""
    return [path for (path,) in conn.execute(
        f"SELECT moved.path FROM files AS a "
        f"JOIN files AS moved ON moved.path = ? || substr(a.path, ?) "
        f"WHERE substr(a.path, 1, ?) = ? ORDER BY moved.path",
        (new, len(old) + 1) + _under(old))]


def move_tree_conflicts(db_path, old, new):
    """The paths that `move_tree(db_path, old, new)` would write and that are
    already recorded, in path order. `path` is UNIQUE, so any one of them
    stops the move (#137)."""
    return with_connection(
        db_path, lambda conn: _move_conflicts(conn, old, new),
        description=f"look for conflicts under {new}")


def move_tree(db_path, old, new):
    """Replace the leading `old` of every path under `old`/ with `new`, in one
    transaction, and change nothing else in the row (#137).

    The schema trigger `last_verified_on_change` sets `last_verified` to NULL
    when `path` changes. A move does not change the contents, so the old value
    is written back after the move (owner, 2026-12-11). An update of
    `last_verified` alone does not fire the trigger.

    The conflict check runs again inside the transaction, so a row recorded
    since the caller's own check cannot make the move fail halfway.

    Returns:
        tuple: (number of rows moved, the conflicting paths). When there is a
            conflict, nothing is moved and the number is 0.
    """
    def work(conn):
        conn.execute("BEGIN IMMEDIATE")
        conflicts = _move_conflicts(conn, old, new)
        if conflicts:
            conn.rollback()
            return 0, conflicts
        kept = conn.execute(
            f"SELECT id, last_verified FROM files WHERE {_UNDER} "
            "AND last_verified IS NOT NULL", _under(old)).fetchall()
        moved = conn.execute(
            f"UPDATE files SET path = ? || substr(path, ?) WHERE {_UNDER}",
            (new, len(old) + 1) + _under(old)).rowcount
        conn.executemany("UPDATE files SET last_verified = ? WHERE id = ?",
                         [(value, row_id) for row_id, value in kept])
        return moved, []

    return with_connection(db_path, work, commit=True,
                           description=f"move the rows under {old} to {new}")


# Paths per IN query: under SQLite's default limit of variables.
COUNT_CHUNK = 500


def count_rows_under(db_path, directories, files):
    """How many recorded rows lie under `directories` or are `files` (#109).

    A scan with filter rules does not enter an excluded directory and does
    not read an excluded file, and it leaves their rows (owner, 2026-12-11).
    This counts those rows so the summary can say so. A directory matches on
    its path and "/", not LIKE (#96).
    """
    def work(conn):
        total = 0
        for directory in directories:
            total += conn.execute(
                "SELECT COUNT(*) FROM files WHERE substr(path, 1, ?) = ?",
                (len(directory) + 1, directory + "/")).fetchone()[0]
        for start in range(0, len(files), COUNT_CHUNK):
            chunk = files[start:start + COUNT_CHUNK]
            total += conn.execute(
                f"SELECT COUNT(*) FROM files WHERE path IN "
                f"({','.join('?' * len(chunk))})", chunk).fetchone()[0]
        return total
    return with_connection(db_path, work,
                           description="count the rows under excluded paths")


def get_md5_by_path(db_path, file_path):
    """
    Retrieve the MD5 checksum of a file from the database.

    Args:
        db_path (str): The path to the database file.
        file_path (str): The path to the file.

    Returns:
        str: The MD5 checksum of the file, or None if the file is not found.
    """
    rows = _read_all(
        db_path,
        "SELECT md5sum FROM files WHERE path = ?",
        (file_path,),
        description="read a checksum",
    )
    return rows[0][0] if rows else None

def check_for_duplicates(db_path, md5sum, min_size=0):
    """
    Check for duplicate files in the database based on the MD5 checksum.

    Args:
        db_path (str): The path to the database file.
        md5sum (str): The MD5 checksum to check for duplicates.
        min_size (int): Leave out rows smaller than this many bytes
            (`size_condition`).

    Returns:
        list: A list of file paths that have the same MD5 checksum.
    """
    condition, params = size_condition(min_size)
    return _read_all(
        db_path,
        "SELECT path FROM files WHERE md5sum = ?" + condition,
        (md5sum,) + params,
        description="check for duplicates",
    )

def find_duplicates_with_min_count(db_path, min_count=2):
    """
    Find checksums held by at least `min_count` files.

    `min_count` counts COPIES, not copies beyond the first: 2 means "a file and
    at least one other like it", which is the smallest thing worth calling a
    duplicate. The default is therefore 2, and it reports what the old default
    of 1 reported, because the comparison used to be `>` (#6). Under that,
    `--min-duplicates 3` returned groups of four -- the flag was off by one at
    every value except where the two readings happen to coincide.

    Args:
        db_path (str): The path to the database file.
        min_count (int): The minimum number of files sharing a checksum.

    Returns:
        dict: keys are MD5 checksums, values are lists of paths sharing it.
            Each list is sorted by path, in byte order, and callers may rely on
            that: the removal script keeps "the first file in the group" (#86).
            SQLite's default BINARY collation compares the stored UTF-8 bytes,
            and every stored path is valid UTF-8 (#83), so this is also the
            order Python's `sorted()` gives the same strings.
    """
    # One row per (checksum, path), rather than GROUP_CONCAT joined server-side.
    #
    # This used to select GROUP_CONCAT(path) and split the result on ",". A
    # comma is legal in a filename and common in a media library -- this tool's
    # stated use case -- so any such path was torn into fragments: the group
    # reported names that do not exist and omitted the real one (#5). SQLite
    # offers no way to escape the separator, and no delimiter is safe against
    # arbitrary paths, so the grouping is done in Python instead.
    rows = _read_all(
        db_path,
        '''
        SELECT md5sum, path FROM files
        WHERE md5sum IN (
            SELECT md5sum FROM files
            GROUP BY md5sum HAVING COUNT(*) >= ?
        )
        ORDER BY md5sum, path
        ''',
        (min_count,),
        description="find duplicates",
    )

    duplicates: dict[str, list[str]] = {}
    for md5sum, path in rows:
        duplicates.setdefault(md5sum, []).append(path)
    return duplicates


def count_duplicates_per_path(db_path):
    """(path, count) for every path whose checksum is shared with another file.

    Args:
        db_path (str): The path to the database file.

    Returns:
        list: (path, duplicate_count) tuples.
    """
    return _read_all(
        db_path,
        '''
        SELECT path, COUNT(*) as duplicate_count FROM files
        WHERE md5sum IN (
            SELECT md5sum FROM files
            GROUP BY md5sum HAVING COUNT(*) > 1
        )
        GROUP BY path
        ''',
        description="count duplicates per path",
    )


def duplicate_group_sizes(db_path):
    """One (size, count) row per duplicated checksum.

    MIN(size) rather than size: files sharing an MD5 have the same length, so
    the aggregate picks the one value the group has. It is NULL only when no
    row of the group has a recorded size.

    A row with no checksum is in no group. GROUP BY puts every NULL md5sum in
    one group, which counted rows that were never hashed as copies of each
    other. The removal script never grouped them (`md5sum IN (...)` is never
    true for NULL), so the two reports disagreed.

    Args:
        db_path (str): The path to the database file.

    Returns:
        list: (size, count) tuples, one per checksum held by two or more files.
    """
    return _read_all(
        db_path,
        '''
        SELECT MIN(size), COUNT(*) FROM files
        WHERE md5sum IS NOT NULL
        GROUP BY md5sum HAVING COUNT(*) > 1
        ''',
        description="read duplicate group sizes",
    )


def count_paths_with_prefix(db_path, prefix):
    """How many recorded paths start with `prefix`.

    Args:
        db_path (str): The path to the database file.
        prefix (str): The leading portion of the path to match.

    Returns:
        int: The number of matching rows.
    """
    rows = _read_all(
        db_path,
        "SELECT COUNT(*) FROM files WHERE path LIKE ?",
        (f"{prefix}%",),
        description="count paths with a prefix",
    )
    return rows[0][0]


def list_paths_with_prefix(db_path, prefix):
    """Every recorded path starting with `prefix`.

    Args:
        db_path (str): The path to the database file.
        prefix (str): The leading portion of the path to match.

    Returns:
        list: The matching paths.
    """
    rows = _read_all(
        db_path,
        "SELECT path FROM files WHERE path LIKE ?",
        (f"{prefix}%",),
        description="list paths with a prefix",
    )
    return [row[0] for row in rows]


def find_duplicates_under_prefix(db_path, prefix):
    """Checksums held by more than one path, restricted to paths under `prefix`.

    The grouping is done here rather than in SQL for the same reason as
    `find_duplicates_with_min_count`: a comma is legal in a filename, so
    GROUP_CONCAT cannot be split back apart safely (#5).

    Args:
        db_path (str): The path to the database file.
        prefix (str): The leading portion of the path to match.

    Returns:
        dict: keys are MD5 checksums, values are lists of paths sharing it,
            each sorted by path in byte order, as `find_duplicates_with_min_count`
            guarantees (#86).
    """
    rows = _read_all(
        db_path,
        "SELECT md5sum, path FROM files WHERE path LIKE ? ORDER BY md5sum, path",
        (f"{prefix}%",),
        description="find duplicates under a prefix",
    )
    md5_to_paths: dict[str, list[str]] = {}
    for md5sum, path in rows:
        md5_to_paths.setdefault(md5sum, []).append(path)
    return {md5sum: paths for md5sum, paths in md5_to_paths.items() if len(paths) > 1}


def find_duplicate_groups(db_path, min_count=2, prefix=None, min_size=0):
    """Duplicate groups with the recorded size and mtime of each path, for the
    removal script (#89, #90, #100).

    The same groups as `find_duplicates_with_min_count` (no `prefix`) or
    `find_duplicates_under_prefix` (with `prefix`, where `min_count` is not
    applied and a group needs two paths under the prefix), in the same order:
    by checksum, then by path in byte order (#86). The script tests every file
    against its recorded size and mtime before it removes a copy, and the
    summary adds up the bytes the removal frees.

    Args:
        db_path (str): The path to the database file.
        min_count (int): The minimum number of files sharing a checksum.
        prefix (str | None): Restrict the groups to paths under this prefix.
        min_size (int): Leave out every row smaller than this many bytes,
            before the groups are formed (#104). Every empty file has the same
            checksum, so without it the removal script deletes every empty
            file but one.

    Returns:
        dict: keys are MD5 checksums, values are lists of
            (path, size, mtime in ms), the mtime in the stored form.
    """
    condition, size_params = size_condition(min_size)
    if prefix:
        rows = _read_all(
            db_path,
            "SELECT md5sum, path, size, last_modified FROM files "
            "WHERE path LIKE ?" + condition + " "
            "ORDER BY md5sum, path",
            (f"{prefix}%",) + size_params,
            description="find duplicate groups under a prefix",
        )
        minimum = 2
    else:
        rows = _read_all(
            db_path,
            '''
            SELECT md5sum, path, size, last_modified FROM files
            WHERE md5sum IN (
                SELECT md5sum FROM files WHERE 1 = 1''' + condition + '''
                GROUP BY md5sum HAVING COUNT(*) >= ?
            )''' + condition + '''
            ORDER BY md5sum, path
            ''',
            size_params + (min_count,) + size_params,
            description="find duplicate groups",
        )
        minimum = 1
    groups: dict[str, list[tuple[str, int, int]]] = {}
    for md5sum, path, size, last_modified in rows:
        groups.setdefault(md5sum, []).append(
            (path, size, int(float(last_modified))))
    return {md5sum: members for md5sum, members in groups.items()
            if len(members) >= minimum}


def looks_like_a_missing_volume(file_path):
    """True when this path is absent AND so is the directory that held it.

    Distinguishes the two ways a recorded path can stop existing:

      a deleted FILE       leaves its parent directory in place
      a missing VOLUME     takes the whole tree with it

    That difference is the only signal available without recording mount points
    at scan time, and it is a reliable one: `rm foo.txt` cannot remove the
    directory `foo.txt` lived in, whereas a volume that failed to mount leaves
    nothing beneath its mount point. Treating the second case as "the file was
    deleted" is what empties thousands of rows in one pass (#2).
    """
    parent = os.path.dirname(file_path)
    return not os.path.exists(file_path) and not os.path.isdir(parent)


class AuditCounts(TypedDict):
    """What an audit did, and what it could not read.

    A TypedDict rather than `dict[str, Any]` (#60) because the values are
    genuinely heterogeneous -- six counters and a list of failures -- and `Any`
    switches off checking for every caller rather than describing the shape.
    `src/main.py` is not on the `check_untyped_defs` opt-out list, so it only
    typechecked before this because `audit_db` returned `Any` out of an
    unchecked module: a precise type here is what lets the caller be checked at
    all.

    **`failed` is the field a caller must read.** An audit that could not read
    part of the tree returns normally; turning that into an exit status is the
    caller's job (#57).
    """

    checked: int
    removed: int
    reprocessed: int
    skipped: int
    suspect: int
    not_regular: int
    failed: int
    failures: list[tuple[str, str]]


def audit_db(db_path, num_threads, process_file, exclude_prefix=None,
             dry_run=False, prune_missing_dirs=False):
    """
    Audit the database for file changes and reprocess files if necessary.

    Args:
        db_path (str): The path to the database file.
        num_threads (int): The number of threads to use for concurrent operations.
        process_file (function): The function to process a file.
        exclude_prefix (list, optional): A list of prefixes to exclude paths from processing.
        dry_run (bool): Report what would change and modify nothing.
        prune_missing_dirs (bool): Also remove rows whose parent directory is
            gone. Off by default -- see `looks_like_a_missing_volume`.

    Returns:
        AuditCounts: counts keyed 'removed', 'reprocessed', 'skipped',
            'suspect', 'not_regular', 'checked', 'failed', plus 'failures' as
            a list of (path, message). 'not_regular' counts rows removed
            because the path is no longer a regular file (#74); they are not
            also counted in 'removed'.
            On a dry run 'removed' and 'reprocessed' are what *would* have
            happened. **The caller must read 'failed'** -- an audit that could
            not read part of the tree returns normally, and turning that into an
            exit status is the caller's job (#57).
    """
    batch_size = 100
    processed_files_count = 0
    # Every key is declared, including 'failures', so the literal satisfies a
    # total TypedDict rather than being filled in later and typed `Any` to hide
    # the gap. #57 added 'failures' to a dict mypy had inferred as
    # dict[str, int]; the error went unreported because `src.db` was on the
    # check_untyped_defs opt-out list, which is how an opt-out comes to hide a
    # new fault instead of a known one (#60, #61).
    counts: AuditCounts = {'removed': 0, 'reprocessed': 0, 'skipped': 0,
                           'suspect': 0, 'not_regular': 0, 'checked': 0,
                           'failed': 0, 'failures': []}
    suspect_paths = []
    failures: list[tuple[str, str]] = []

    def process_file_info(file_info):
        nonlocal processed_files_count
        file_path, db_size, db_last_modified = file_info
        counts['checked'] += 1

        # Skip files with any of the specified prefixes
        if exclude_prefix and any(file_path.startswith(prefix) for prefix in exclude_prefix):
            logging.info(f"SKIPPED: {file_path} (Matches exclude prefix)")
            counts['skipped'] += 1
            return

        # lstat, not os.path.exists (#74). exists() follows a symlink, so a
        # recorded symlink looked like the file it pointed at. It also returns
        # False for *any* error -- a directory the auditor cannot search
        # included -- so a row for a file that is still there was removed as
        # deleted. Only "no such path" counts as missing now; any other error
        # propagates and is counted as a failure, and the row is kept.
        try:
            mode = os.lstat(file_path).st_mode
        except (FileNotFoundError, NotADirectoryError):
            mode = None

        if mode is not None and not stat.S_ISREG(mode):
            # Only regular files belong in the database. Such a row was made
            # by a version that followed symlinks, or the path has since been
            # replaced. It is removed like a deleted file, with the same
            # --dry-run guard, and counted separately.
            kind = file_kind(mode)
            counts['not_regular'] += 1
            if dry_run:
                logging.info(f"WOULD REMOVE: {file_path} (not a regular file: {kind})")
            else:
                logging.info(f"REMOVED: {file_path} (not a regular file: {kind})")
                remove_record_by_path(db_path, file_path)
        elif mode is None:
            if looks_like_a_missing_volume(file_path) and not prune_missing_dirs:
                logging.warning(
                    f"SUSPECT: {file_path} (its directory is missing too -- "
                    f"unmounted volume? row kept)"
                )
                counts['suspect'] += 1
                suspect_paths.append(file_path)
                return
            counts['removed'] += 1
            if dry_run:
                logging.info(f"WOULD REMOVE: {file_path} (File no longer exists)")
            else:
                logging.info(f"REMOVED: {file_path} (File no longer exists)")
                remove_record_by_path(db_path, file_path)
        else:
            size = os.path.getsize(file_path)
            last_modified = get_file_mtime_in_ms(file_path)
            if size != db_size or last_modified != db_last_modified:
                counts['reprocessed'] += 1
                if dry_run:
                    logging.info(f"WOULD REPROCESS: {file_path} (Size or last modified time changed)")
                else:
                    logging.info(f"REPROCESSING: {file_path} (Size or last modified time changed)")
                    process_file(file_path, db_path)
        processed_files_count += 1

    def work(conn):
        cursor = conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")  # Enable WAL mode
        cursor.execute("SELECT path, size, last_modified FROM files")

        with ThreadPoolExecutor(max_workers=num_threads) as executor:
            while True:
                batch = cursor.fetchmany(batch_size)
                if not batch:
                    break
                # Keyed by path, so a failure can name the row it was
                # auditing. It used to be a bare list, and the error line said
                # only "Error processing file info", which is not something
                # anyone can act on (#57).
                futures = {executor.submit(process_file_info, file_info): file_info[0]
                           for file_info in batch}
                for future in as_completed(futures):
                    file_path = futures[future]
                    try:
                        future.result()
                    except Exception as e:
                        logging.error(f"Error auditing {file_path}: {e}")
                        counts['failed'] += 1
                        failures.append((file_path, str(e)))

    with_connection(db_path, work, description="audit the database")

    # This summary used to sit after the `raise` above, so it never ran and the
    # total was never reported.
    verb = 'would remove' if dry_run else 'removed'
    logging.info(
        f"AUDIT {'(dry run) ' if dry_run else ''}checked {counts['checked']}: "
        f"{verb} {counts['removed']}, reprocessed {counts['reprocessed']}, "
        f"skipped {counts['skipped']}, suspect {counts['suspect']}, "
        f"not regular {counts['not_regular']}, failed {counts['failed']}"
    )
    counts['failures'] = failures
    if suspect_paths:
        logging.warning(
            f"{len(suspect_paths)} row(s) kept because their directory is also "
            f"missing -- check whether a volume failed to mount. Re-run with "
            f"--prune-missing-dirs to remove them anyway."
        )
        for path in suspect_paths[:10]:
            logging.warning(f"  SUSPECT: {path}")
        if len(suspect_paths) > 10:
            logging.warning(f"  ... and {len(suspect_paths) - 10} more")
    return counts


def scan_and_report_unique_files(directory, db_path, num_threads=4, min_size=0):
    """
    Optimized: Scan a directory and report unique files based on their MD5 checksum using multiple threads.
    Persists processed file paths and their uniqueness status in a temporary file to skip reprocessing.

    Args:
        directory (str): The directory to scan.
        db_path (str): The path to the database file.
        num_threads (int): The number of threads to use for concurrent processing.
        min_size (int): A file smaller than this many bytes is in neither list
            and is not written to the resume log, and a recorded row smaller
            than this does not make a file "not unique" (#104). Every empty
            file has the same checksum, so without it an empty marker file is
            reported as having a copy elsewhere.

    Returns:
        list: A list of unique file paths. Files that could not be read are not
            in it, and are not counted as duplicates either -- they are logged
            as `unreadable` and retried on the next run.
    """
    if not os.path.isdir(directory):
        raise ValueError(f"Invalid directory: {directory}")

    temp_file_path = os.path.join(directory, ".processed_files.txt")
    processed_files = {}
    answered = set()

    # Load already processed files and their statuses from the temp file
    if os.path.exists(temp_file_path):
        print(f"Temp file: {temp_file_path}")
        with open(temp_file_path, "r") as temp_file:
            for line in temp_file:
                file_path, status = line.strip().split("\t")
                processed_files[file_path] = status
                # Only a verdict counts as answered. An `unreadable` row records
                # that the question was asked and could not be answered, so the
                # next run asks again -- a permission or a mount usually differs
                # between runs, and skipping forever would make one bad read
                # permanent (#41).
                if status in VERDICT_STATUSES:
                    answered.add(file_path)
        print("Previously processed files:")
        for file_path, status in processed_files.items():
            print(f"{file_path}\t{status}")

    unique_files = []
    unreadable_files = []
    below_min_size = []

    def process_file(file_path):
        if file_path in answered:
            return None, None
        try:
            if min_size > 0 and os.lstat(file_path).st_size < min_size:
                return file_path, STATUS_BELOW_MIN_SIZE
            is_unique = is_file_unique(file_path, db_path, min_size)
        except UniquenessUnknown as e:
            # Recorded, not silently dropped and not called a duplicate.
            logging.warning(f"UNREADABLE: {file_path} ({e})")
            return file_path, STATUS_UNREADABLE
        except Exception as e:
            logging.error(f"Error processing file {file_path}: {e}")
            return None, None
        return file_path, STATUS_UNIQUE if is_unique else STATUS_NOT_UNIQUE

    # Collect every regular file; anything else is logged and counted (#74).
    skipped = SkippedEntries()
    file_paths = list(walk_regular_files(directory, skipped))

    # Process files using ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=num_threads) as executor:
        future_to_file = {executor.submit(process_file, file_path): file_path for file_path in file_paths}

        with open(temp_file_path, "a+") as temp_file:  # Open in append mode
            for future in as_completed(future_to_file):
                file_path, status = future.result()
                if status == STATUS_BELOW_MIN_SIZE:
                    # Not a verdict and not written to the resume log: the
                    # next run with a lower --min-size must ask again.
                    below_min_size.append(file_path)
                elif file_path and status:
                    processed_files[file_path] = status
                    if status == STATUS_UNIQUE:
                        unique_files.append(file_path)
                        print(f"Unique file found: {file_path}")
                    elif status == STATUS_UNREADABLE:
                        unreadable_files.append(file_path)
                    temp_file.write(f"{file_path}\t{status}\n")
                    temp_file.flush()  # Ensure data is written to disk immediately
                    # print(".", end="", flush=True)  # Indicate progress
                    # print(f"Processed: {file_path} - {status}")

    print()  # Move to the next line after processing
    logging.info(f"Unique files found: {len(unique_files)}")
    if min_size > 0:
        # stdout, beside the list: a list that left files out says so.
        print(f"{len(below_min_size)} file(s) smaller than {min_size} bytes "
              f"(--min-size) were not checked and are in neither list")
    not_regular = skipped.summary_line()
    if not_regular:
        logging.warning(f"{not_regular} -- in neither list")
    mounts = skipped.mount_line()
    if mounts:
        print(f"{mounts} -- in neither list")
    if unreadable_files:
        # Said out loud, because the answer for these files is "we do not know"
        # and the caller is about to treat the returned list as complete.
        logging.warning(
            f"{len(unreadable_files)} file(s) could not be read and are in "
            f"NEITHER list -- they are not known to be unique and not known to "
            f"be duplicates. Recorded as '{STATUS_UNREADABLE}' and retried next "
            f"run."
        )
        for path in unreadable_files[:10]:
            logging.warning(f"  UNREADABLE: {path}")
        if len(unreadable_files) > 10:
            logging.warning(f"  ... and {len(unreadable_files) - 10} more")
    return unique_files


def is_file_unique(file_path, db_path, min_size=0):
    """
    Check if a file is unique by comparing its MD5 checksum with the database.

    Args:
        file_path (str): The path to the file to check.
        db_path (str): The path to the database file.

    Returns:
        bool: True if no other recorded file shares its checksum, False if one
            does.

    Raises:
        ValueError: if `file_path` is not a regular file, or cannot be
            examined. A symlink is not followed (#74).
        UniquenessUnknown: if the checksum or the lookup failed, so neither
            answer is available. Never returns False for this case -- see #41.
    """
    try:
        require_regular_file(file_path)
    except (NotARegularFile, OSError) as e:
        raise ValueError(f"Invalid file path: {file_path} ({e})") from e

    try:
        md5sum = compute_md5(file_path)
        duplicates = check_for_duplicates(db_path, md5sum, min_size)
    except Exception as e:
        logging.error(f"Cannot determine uniqueness of {file_path}: {e}")
        raise UniquenessUnknown(
            f"cannot determine whether {file_path} is unique: {e}"
        ) from e
    return len(duplicates) == 0  # Unique if no duplicates are found
