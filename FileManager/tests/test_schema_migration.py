"""#121 -- the schema check and migration that runs before every action.

`initialize_db` reads `PRAGMA user_version`. A database at SCHEMA_VERSION is
not written. An older one is migrated in one transaction. A newer one, or an
older one that this user cannot write, stops the run with exit 5 and a message
that names each condition (owner decisions, 2026-12-07).
"""

from __future__ import annotations

import os
import pwd
import sqlite3
from collections import namedtuple

import pytest

from src import db
from src.db import (
    SCHEMA_VERSION,
    SchemaProblem,
    initialize_db,
    write_blockers,
)

EXIT_ENVIRONMENT = 5

as_root = pytest.mark.skipif(
    os.geteuid() == 0, reason="root passes every permission check"
)

FILES_V0 = """
    CREATE TABLE files (
        id INTEGER PRIMARY KEY,
        md5sum TEXT,
        size INTEGER,
        last_modified INTEGER,
        path TEXT UNIQUE
    )
"""


def _execute(db_path: str, *statements: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        for statement in statements:
            conn.execute(statement)
        conn.commit()
    finally:
        conn.close()


def _query(db_path: str, sql: str) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _version(db_path: str) -> int:
    return _query(db_path, "PRAGMA user_version")[0][0]


def _objects(db_path: str) -> set[str]:
    return {name for (name,) in _query(db_path,
                                       "SELECT name FROM sqlite_master")}


def _columns(db_path: str) -> list[str]:
    return [row[1] for row in _query(db_path, "PRAGMA table_info(files)")]


CURRENT = {"files", "scan_state", "runs", "last_verified_on_change",
           "files_last_verified"}


@pytest.fixture
def legacy(tmp_path):
    """A database made by a bundle before the schema version existed."""
    db_path = str(tmp_path / "legacy.db")
    _execute(db_path, FILES_V0,
             "INSERT INTO files (md5sum, size, last_modified, path) "
             "VALUES ('m1', 10, 1000, '/d/a'), ('m2', 20, 2000, '/d/b')")
    return db_path


def _cli(run_cli, db_path, *args):
    return run_cli("--db-path", db_path, *args)


# -- a new database and the current version ----------------------------------------


def test_a_new_database_is_created_at_the_current_version(tmp_path):
    db_path = str(tmp_path / "new.db")
    lines = []
    initialize_db(db_path, announce=lines.append)
    assert _version(db_path) == SCHEMA_VERSION == 1
    assert CURRENT <= _objects(db_path)
    assert "last_verified" in _columns(db_path)
    assert lines == [], "creating a database is not a migration"


@as_root
def test_a_current_database_is_not_written(legacy, tmp_path, run_cli):
    """A report on a database its user cannot write still runs."""
    initialize_db(legacy)
    os.chmod(legacy, 0o444)
    os.chmod(tmp_path, 0o555)
    try:
        initialize_db(legacy)
        result = _cli(run_cli, legacy, "report-duplicate-sizes")
    finally:
        os.chmod(tmp_path, 0o755)
        os.chmod(legacy, 0o644)
    assert result.exit_code == 0, result.stdout + result.stderr


# -- migrating version 0 ----------------------------------------------------------------


def test_a_legacy_database_is_migrated_and_keeps_its_rows(legacy):
    lines = []
    initialize_db(legacy, announce=lines.append)
    assert _version(legacy) == 1
    assert CURRENT <= _objects(legacy)
    assert _query(legacy, "SELECT md5sum, size, last_modified, path, "
                          "last_verified FROM files ORDER BY id") == [
        ("m1", 10, 1000, "/d/a", None), ("m2", 20, 2000, "/d/b", None)]
    assert lines == [
        f"migrating database {legacy} from schema version 0 to 1",
        f"database {legacy} is now at schema version 1"]


def test_the_command_line_prints_the_migration(legacy, run_cli):
    result = _cli(run_cli, legacy, "report-duplicate-sizes")
    assert result.exit_code == 0
    assert (f"migrating database {legacy} from schema version 0 to 1\n"
            f"database {legacy} is now at schema version 1\n") in result.stdout


def test_a_database_with_the_verify_state_table_is_migrated(legacy):
    """`main` held the verify_state table between PR #127 and PR #131. Its
    state is copied into last_verified, and the table, its triggers and its
    index are dropped. scan_state and runs keep their rows."""
    _execute(
        legacy,
        "INSERT INTO files (md5sum, size, last_modified, path) "
        "VALUES ('m3', 30, 3000, '/d/c'), ('m4', 40, 4000, '/d/e')",
        "CREATE TABLE verify_state (path TEXT PRIMARY KEY, "
        "last_verified INTEGER NOT NULL, last_result TEXT NOT NULL)",
        "CREATE INDEX verify_state_order ON verify_state "
        "(last_result, last_verified, path)",
        "CREATE TRIGGER verify_state_on_delete AFTER DELETE ON files "
        "BEGIN DELETE FROM verify_state WHERE path = OLD.path; END",
        "CREATE TRIGGER verify_state_on_change AFTER UPDATE OF md5sum ON "
        "files BEGIN DELETE FROM verify_state WHERE path = OLD.path; END",
        "INSERT INTO verify_state VALUES ('/d/a', 500, 'matched'), "
        "('/d/b', 600, 'mismatched'), ('/d/c', 700, 'unreadable'), "
        "('/gone', 800, 'matched')",
        db.SCAN_STATE_SCHEMA, db.RUNS_SCHEMA,
        "INSERT INTO scan_state VALUES ('/d', 0, NULL, 1)",
        "INSERT INTO runs (action, scope, started) VALUES ('scan', '/d', 1)",
    )
    initialize_db(legacy)

    assert _query(legacy, "SELECT path, last_verified FROM files "
                          "ORDER BY id") == [
        ("/d/a", 500), ("/d/b", -1), ("/d/c", -1), ("/d/e", None)]
    assert not {"verify_state", "verify_state_order", "verify_state_on_delete",
                "verify_state_on_change"} & _objects(legacy)
    assert _query(legacy, "SELECT COUNT(*) FROM scan_state") == [(1,)]
    assert _query(legacy, "SELECT COUNT(*) FROM runs") == [(1,)]


def test_a_database_that_already_has_the_column_is_migrated(legacy):
    """A database used with the first commit of PR #131: the column, its
    trigger and its index exist, and the version is still 0."""
    _execute(legacy, "ALTER TABLE files ADD COLUMN last_verified INTEGER",
             *db.LAST_VERIFIED_SCHEMA,
             "UPDATE files SET last_verified = 900 WHERE path = '/d/a'")
    initialize_db(legacy)
    assert _version(legacy) == 1
    assert _columns(legacy).count("last_verified") == 1
    assert _query(legacy, "SELECT last_verified FROM files ORDER BY id") == [
        (900,), (None,)]


def test_a_failed_migration_changes_nothing(legacy, monkeypatch):
    def half_then_fail(conn):
        conn.execute("ALTER TABLE files ADD COLUMN last_verified INTEGER")
        conn.execute(db.RUNS_SCHEMA)
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setitem(db.MIGRATIONS, 1, half_then_fail)
    with pytest.raises(SchemaProblem, match="nothing was changed. SQLite "
                                            "said: disk I/O error"):
        initialize_db(legacy)
    assert _version(legacy) == 0
    assert "last_verified" not in _columns(legacy)
    assert "runs" not in _objects(legacy)


def test_a_locked_database_is_not_reported_as_a_schema_problem(
        legacy, monkeypatch):
    """A lock is retried by with_connection, and the lock error is raised as
    it is: it says nothing about the schema."""
    def locked(conn):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setitem(db.MIGRATIONS, 1, locked)
    monkeypatch.setattr(db, "RETRY_DELAY", 0)
    with pytest.raises(sqlite3.OperationalError, match="database lock"):
        initialize_db(legacy)


# -- refusing -----------------------------------------------------------------------------


def test_a_newer_database_is_refused(legacy, run_cli):
    _execute(legacy, "PRAGMA user_version = 2")
    before = _query(legacy, "SELECT * FROM files")
    result = _cli(run_cli, legacy, "report-duplicate-sizes")
    assert result.exit_code == EXIT_ENVIRONMENT
    assert (f"Error: database {legacy} is at schema version 2, and this "
            f"build knows versions up to 1.\n") in result.stdout
    assert "Use a build that knows schema version 2." in result.stdout
    assert _version(legacy) == 2
    assert _query(legacy, "SELECT * FROM files") == before


@as_root
def test_a_read_only_file_is_refused_and_named(legacy, run_cli):
    os.chmod(legacy, 0o444)
    try:
        result = _cli(run_cli, legacy, "report-duplicate-sizes")
    finally:
        os.chmod(legacy, 0o644)
    uid = os.geteuid()
    assert result.exit_code == EXIT_ENVIRONMENT
    assert (f"Error: database {legacy} is at schema version 0, and this "
            f"build needs version 1.\n"
            f"The migration must write to the database, and these conditions "
            f"prevent that:\n"
            f"  - user {db._user_name(uid)} (uid {uid}) cannot write {legacy} "
            f"(owner {db._user_name(uid)}, mode 0444)\n"
            f"Run any FileManager action once as a user who can write both "
            f"the database and its directory, then run this again.\n"
            ) in result.stdout
    assert _version(legacy) == 0


@as_root
def test_a_read_only_directory_is_refused_and_named(legacy, tmp_path,
                                                    run_cli):
    os.chmod(tmp_path, 0o555)
    try:
        result = _cli(run_cli, legacy, "report-duplicate-sizes")
    finally:
        os.chmod(tmp_path, 0o755)
    assert result.exit_code == EXIT_ENVIRONMENT
    assert (f"cannot create files in {tmp_path} (SQLite writes its journal "
            f"there)") in result.stdout
    assert "cannot write" not in result.stdout, "only true conditions"
    assert _version(legacy) == 0


def test_a_read_only_file_system_is_named(legacy, monkeypatch):
    real = os.statvfs
    Flags = namedtuple("Flags", "f_flag")
    monkeypatch.setattr(os, "statvfs", lambda path: Flags(
        real(path).f_flag | os.ST_RDONLY))
    assert write_blockers(legacy) == [
        f"{os.path.dirname(legacy)} is on a read-only file system"]


def test_a_writable_database_has_no_blockers(legacy):
    assert write_blockers(legacy) == []


@as_root
def test_sqlite_refusing_the_write_is_quoted(legacy, monkeypatch):
    """No condition FileManager checks holds, and SQLite still refuses: its
    message is printed as it is."""
    os.chmod(legacy, 0o444)
    monkeypatch.setattr(db, "write_blockers", lambda path: [])
    try:
        with pytest.raises(SchemaProblem) as caught:
            initialize_db(legacy)
    finally:
        os.chmod(legacy, 0o644)
    assert str(caught.value).endswith(
        "SQLite said: attempt to write a readonly database")
    assert _version(legacy) == 0


def test_every_line_of_a_schema_error_is_a_comment_in_a_script(legacy,
                                                               run_cli):
    """report-duplicates prints a bash script (#89)."""
    _execute(legacy, "PRAGMA user_version = 2")
    result = _cli(run_cli, legacy, "--min-size", "1", "report-duplicates")
    assert result.exit_code == EXIT_ENVIRONMENT
    error = result.stdout[result.stdout.index("# Error: database"):]
    assert error.strip()
    assert all(line.startswith("# ") for line in error.splitlines())


def test_an_owner_with_no_user_name_is_shown_as_its_uid():
    """A file can belong to a uid that has no entry in the password database,
    for example on a disk moved from another machine."""
    uid = 2 ** 31 - 3
    with pytest.raises(KeyError):
        pwd.getpwuid(uid)
    assert db._user_name(uid) == str(uid)
