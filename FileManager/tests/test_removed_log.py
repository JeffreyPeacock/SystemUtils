"""#91 -- audit-db reads the `rm -v` log of a removal script.

The operator runs the script from `report-duplicates` (#89), captures what
`rm -v` prints, and gives it to `audit-db --removed-log`. The rows of the files
that are gone must go, and every other row must stay.

The decoder is tested on the exact lines GNU coreutils 9.4 printed under
`LC_ALL=C` (measured 2026-12-01), and the whole path is tested end to end: a
real scan, a real script run by bash, and the log it printed.
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.db import store_file_info, with_connection
from src.md5sum import compute_md5, hash_file
from src.removed_log import audit_removed_log, decode_shell_word, parse_removed_line


def _paths(db_path: str) -> set[str]:
    def work(conn):
        return {row[0] for row in conn.execute("SELECT path FROM files")}
    return with_connection(db_path, work)


def _record(db_path: str, *paths: Path) -> None:
    for path in paths:
        store_file_info(db_path, str(path), hash_file(str(path)))


# -- the decoder ------------------------------------------------------------

# (the line rm -v printed, the name it removed), measured.
MEASURED = [
    (b"removed 'T/plain.mp4'", b"T/plain.mp4"),
    (b'''removed "T/it's.mp4"''', b"T/it's.mp4"),
    (b"""removed 'T/both'\\''and"q'""", b'T/both\'and"q'),
    (b"removed 'T/nl'$'\\n''x'", b"T/nl\nx"),
    (b"removed 'T/tab'$'\\t''x'", b"T/tab\tx"),
    (b"removed 'T/caf'$'\\303\\251''.mp4'", "T/café.mp4".encode()),
    (b"removed 'T/bad'$'\\202'", b"T/bad\x82"),
    (b"removed 'T/back\\slash'", b"T/back\\slash"),
    (b"removed 'T/dollar$x'", b"T/dollar$x"),
]


@pytest.mark.parametrize("line, name", MEASURED)
def test_each_measured_form_decodes_to_the_exact_bytes(line, name):
    assert parse_removed_line(line).encode("utf-8", "surrogateescape") == name


@pytest.mark.parametrize("word, name", [
    (b"$'\\x41\\x4a'", b"AJ"),
    (b"$'a\\\\b'", b"a\\b"),
    (b"$'\\''", b"'"),
    (b"$'\\0'", b"\x00"),
    (b'"a\\"b\\$c"', b'a"b$c'),
    (b'"a\\b"', b"a\\b"),
    (b"plain", b"plain"),
    (b"a\\ b", b"a b"),
])
def test_other_forms_bash_accepts(word, name):
    assert decode_shell_word(word) == name


@pytest.mark.parametrize("line", [
    b"rm: cannot remove 'x': Permission denied",
    b"removed directory 'T/d'",
    b"removed 'T/unterminated",
    b'removed "T/unterminated',
    b"removed $'T/unterminated",
    b"removed $'\\q'",
    b"removed $'ends in a backslash\\",
    b"removed $'\\xZZ'",
    b"removed two words",
    b"removed '$(touch x)'x$(y)",
    b"removed ''",
    b"removed 'trailing'\\",
    b'removed "a$b"',
])
def test_a_line_that_is_not_one_removed_path_is_refused(line):
    with pytest.raises(ValueError):
        parse_removed_line(line)


# -- the audit, in process --------------------------------------------------


@pytest.fixture
def removed_pair(tmp_path, db_path):
    """Two recorded files. `gone` has been deleted since; `kept` is there."""
    gone, kept = tmp_path / "gone.bin", tmp_path / "kept.bin"
    gone.write_bytes(b"g")
    kept.write_bytes(b"k")
    _record(db_path, gone, kept)
    gone.unlink()
    return gone, kept


def test_the_row_of_a_removed_file_goes_and_the_others_stay(db_path, removed_pair):
    gone, kept = removed_pair

    tally = audit_removed_log(db_path, [f"removed '{gone}'\n".encode()])

    assert (tally.removed, tally.failed) == (1, 0)
    assert _paths(db_path) == {str(kept)}


def test_dry_run_counts_and_removes_nothing(db_path, removed_pair):
    gone, kept = removed_pair

    tally = audit_removed_log(db_path, [f"removed '{gone}'".encode()], dry_run=True)

    assert tally.removed == 1
    assert _paths(db_path) == {str(gone), str(kept)}
    assert "would remove 1 row(s)" in tally.summary_lines()[0]


def test_a_file_that_still_exists_keeps_its_row_and_fails(db_path, removed_pair):
    _gone, kept = removed_pair

    tally = audit_removed_log(db_path, [f"removed '{kept}'".encode()])

    assert tally.failed == 1
    assert "still exists" in tally.failures[0][1]
    assert str(kept) in _paths(db_path)


def test_a_line_that_does_not_parse_fails_and_the_rest_still_run(db_path,
                                                                 removed_pair):
    gone, _kept = removed_pair

    tally = audit_removed_log(db_path, [
        f"removed '{gone}".encode(),          # unterminated: not this row
        b"",                                 # blank: not data
        f"removed '{gone}'".encode(),
    ])

    assert tally.lines == 2
    assert tally.failed == 1
    assert "cannot parse" in tally.failures[0][1]
    assert tally.removed == 1


def test_a_path_with_no_row_is_counted_not_failed(db_path, tmp_path):
    tally = audit_removed_log(db_path, [
        f"removed '{tmp_path / 'never-recorded'}'".encode(),
        b"removed 'T/bad'$'\\202'",            # cannot be a row (#83)
    ])

    assert (tally.not_recorded, tally.failed) == (2, 0)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can search any directory")
def test_a_path_that_cannot_be_checked_keeps_its_row(db_path, tmp_path):
    """Not a deletion: the same rule as the full audit (#74)."""
    locked = tmp_path / "locked"
    locked.mkdir()
    inside = locked / "f.bin"
    inside.write_bytes(b"f")
    _record(db_path, inside)
    locked.chmod(0)
    try:
        tally = audit_removed_log(db_path, [f"removed '{inside}'".encode()])
    finally:
        locked.chmod(0o700)

    assert tally.failed == 1
    assert "cannot check" in tally.failures[0][1]
    assert str(inside) in _paths(db_path)


def test_more_than_twenty_failures_are_summarised():
    tally = audit_removed_log("unused.db", [b"junk"] * 25)
    lines = tally.summary_lines()
    assert "  ... and 5 more" in lines
    assert len(lines) == 1 + 1 + 20 + 1


# -- end to end: scan, report, run the script, read its log ------------------


NAMES = ["it's.mp4", "name (2).mp4", "nl\nx.mp4", "café.mp4",
         'q"uote.mp4', "back\\slash.mp4"]


@pytest.fixture
def ran_script(run_cli, tmp_path, db_path):
    """Pairs under keep/ and copy/, recorded, reported with keep/ as the
    prefix, and the script run by bash. Returns (keeps, copies, log)."""
    root = tmp_path / "t"
    keeps, copies = [], []
    for name in NAMES:
        for side, out in (("keep", keeps), ("copy", copies)):
            path = root / side / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"same " + name.encode())
            out.append(path)
    _record(db_path, *keeps, *copies)

    report = run_cli("--min-size", "0", "report-duplicates", "--db-path", db_path,
                     "--keep-path-prefix", str(root / "keep"))
    script = tmp_path / "remove.sh"
    script.write_text(report.stdout, encoding="utf-8")
    ran = subprocess.run(["bash", str(script)], capture_output=True, check=False)
    assert ran.returncode == 0, ran.stderr
    log = tmp_path / "removed.log"
    log.write_bytes(ran.stdout)
    return keeps, copies, log


def test_the_log_of_a_real_script_removes_exactly_those_rows(run_cli, db_path,
                                                             ran_script):
    keeps, copies, log = ran_script
    assert not any(path.exists() for path in copies)

    result = run_cli("audit-db", "--db-path", db_path, "--removed-log", str(log))

    assert result.exit_code == 0, result.stdout
    assert _paths(db_path) == {str(path) for path in keeps}
    assert (f"removed-log audit complete: {len(NAMES)} line(s), "
            f"removed {len(NAMES)} row(s), not recorded 0, failed 0") in result.stdout


def test_the_same_log_twice_finds_nothing_left_and_passes(run_cli, db_path,
                                                          ran_script):
    _keeps, _copies, log = ran_script
    run_cli("audit-db", "--db-path", db_path, "--removed-log", str(log))

    again = run_cli("audit-db", "--db-path", db_path, "--removed-log", str(log))

    assert again.exit_code == 0
    assert f"not recorded {len(NAMES)}" in again.stdout


def test_the_log_can_come_from_stdin(run_cli, db_path, ran_script, monkeypatch):
    keeps, _copies, log = ran_script

    class Stdin:
        buffer = io.BytesIO(log.read_bytes())

    monkeypatch.setattr(sys, "stdin", Stdin)
    result = run_cli("audit-db", "--db-path", db_path, "--removed-log", "-")

    assert result.exit_code == 0
    assert _paths(db_path) == {str(path) for path in keeps}


def test_a_file_still_present_exits_3(run_cli, db_path, tmp_path):
    there = tmp_path / "there.bin"
    there.write_bytes(b"x")
    _record(db_path, there)
    log = tmp_path / "removed.log"
    log.write_bytes(f"removed '{there}'\n".encode())

    result = run_cli("audit-db", "--db-path", db_path, "--removed-log", str(log))

    assert result.exit_code == 3
    assert "still exists" in result.stdout
    assert str(there) in _paths(db_path)


def test_settings_are_printed_before_the_work(run_cli, db_path, tmp_path):
    log = tmp_path / "removed.log"
    log.write_bytes(b"")

    result = run_cli("audit-db", "--db-path", db_path, "--removed-log", str(log),
                     "--dry-run")

    assert result.exit_code == 0
    assert "removed_log" in result.stdout
    assert "would remove 0 row(s)" in result.stdout


@pytest.mark.parametrize("extra", [["--exclude-prefix", "/x"],
                                   ["--prune-missing-dirs"]])
def test_the_full_audit_options_are_refused_with_it(run_cli, db_path, tmp_path,
                                                    extra):
    result = run_cli("audit-db", "--db-path", db_path,
                     "--removed-log", str(tmp_path / "log"), *extra)

    assert result.exit_code == 1
    assert "cannot be combined" in result.stdout


def test_a_log_that_cannot_be_read_exits_1(run_cli, db_path, tmp_path):
    result = run_cli("audit-db", "--db-path", db_path,
                     "--removed-log", str(tmp_path / "absent.log"))

    assert result.exit_code == 1
    assert "cannot read the removed log" in result.stdout
