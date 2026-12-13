"""Walks stay on the filesystem of each path given (#133).

Owner decisions, 2026-12-11: a mount point is found in the mount table
(/proc/self/mountinfo), not by a change of device number; `--cross-mounts`
enters mount points; every walk gets the default. A test cannot mount, so the
table is replaced with one that lists a directory of the test tree.
"""

import pytest

from src import db, regular_files
from src.filter_rules import WalkFilter, parse_rules
from src.regular_files import (
    ExcludedEntries, MountTable, SkippedEntries, cross_mounts, stay_on_filesystem,
    walk_regular_files,
)


@pytest.fixture(autouse=True)
def restore_the_mount_policy():
    saved = dict(regular_files._mounts)
    yield
    regular_files._mounts.clear()
    regular_files._mounts.update(saved)


@pytest.fixture
def tree(tmp_path):
    """`top/here.txt` on the walked filesystem and `top/mnt/there.txt` below a
    directory the fake table lists as a mount point."""
    top = tmp_path / "top"
    (top / "mnt").mkdir(parents=True)
    (top / "here.txt").write_bytes(b"here")
    (top / "mnt" / "there.txt").write_bytes(b"there")
    return top


@pytest.fixture
def fake_table(monkeypatch, tree):
    """MountTable.read returns a table that lists `top/mnt`."""
    table = MountTable({str(tree / "mnt"), "/"})
    monkeypatch.setattr(MountTable, "read", classmethod(lambda cls, *a: table))
    return table


def _walk(top):
    skipped = SkippedEntries()
    return {str(p) for p in walk_regular_files(str(top), skipped)}, skipped


def test_the_table_is_read_with_the_kernel_escapes(tmp_path):
    table = tmp_path / "mountinfo"
    table.write_bytes(
        b"28 34 0:25 / /sys rw,nosuid shared:7 - sysfs sysfs rw\n"
        b"90 34 8:1 / /mnt/with\\040space rw - ext4 /dev/sdb1 rw\n"
        b"91 34 8:2 / /mnt/back\\134slash rw - ext4 /dev/sdc1 rw\n"
        b"\n"
        b"too short\n")

    points = MountTable.read(str(table)).points

    assert points == {"/sys", "/mnt/with space", "/mnt/back\\slash"}


def test_a_mount_point_below_the_path_is_not_entered(tree):
    stay_on_filesystem(MountTable({str(tree / "mnt")}))

    walked, skipped = _walk(tree)

    assert walked == {str(tree / "here.txt")}
    assert skipped.mount_points == [str(tree / "mnt")]
    assert skipped.mount_line().startswith(
        "did not enter 1 mount point(s), another filesystem (--cross-mounts "
        "enters them): ")


def test_cross_mounts_enters_it(tree):
    stay_on_filesystem(MountTable({str(tree / "mnt")}))
    cross_mounts()

    walked, skipped = _walk(tree)

    assert str(tree / "mnt" / "there.txt") in walked
    assert skipped.mount_line() is None


def test_the_path_given_is_walked_even_when_it_is_a_mount_point(tree):
    stay_on_filesystem(MountTable({str(tree / "mnt")}))

    walked, _ = _walk(tree / "mnt")

    assert walked == {str(tree / "mnt" / "there.txt")}


def test_a_path_given_through_a_symlink_is_compared_as_its_real_path(tree):
    """The table holds real paths; the walk names directories by the path
    it was given."""
    link = tree.parent / "link"
    link.symlink_to(tree)
    stay_on_filesystem(MountTable({str(tree / "mnt")}))

    walked, skipped = _walk(link)

    assert walked == {str(link / "here.txt")}
    assert skipped.mount_points == [str(link / "mnt")]


def test_without_a_policy_the_walk_reads_the_table_itself(tree, fake_table):
    regular_files._mounts.clear()
    regular_files._mounts["table"] = None

    walked, _ = _walk(tree)

    assert walked == {str(tree / "here.txt")}


def _recorded(db_path):
    return {path for (path,) in db._read_all(db_path, "SELECT path FROM files")}


def test_scan_does_not_record_across_a_mount_point(run_cli, db_path, tree,
                                                   fake_table):
    result = run_cli("--min-size", "0", "--db-path", db_path, "scan", str(tree))

    assert result.exit_code == 0, result.stdout
    assert _recorded(db_path) == {str(tree / "here.txt")}
    assert f"did not enter 1 mount point(s)" in result.stdout
    assert str(tree / "mnt") in result.stdout


def test_scan_with_cross_mounts_records_it(run_cli, db_path, tree, fake_table):
    result = run_cli("--min-size", "0", "--cross-mounts", "--db-path", db_path,
                     "scan", str(tree))

    assert result.exit_code == 0, result.stdout
    assert str(tree / "mnt" / "there.txt") in _recorded(db_path)


@pytest.mark.parametrize("action", ["scan-dir-report", "scan-unique-files"])
def test_the_other_walks_list_the_mount_point(run_cli, db_path, tree,
                                              fake_table, action):
    result = run_cli("--min-size", "0", "--db-path", db_path, action, str(tree))

    assert "did not enter 1 mount point(s)" in result.stdout


def test_compare_directories_lists_the_mount_point(run_cli, db_path, tree,
                                                   tmp_path, fake_table):
    other = tmp_path / "other"
    other.mkdir()
    result = run_cli("--min-size", "0", "--db-path", db_path,
                     "compare-directories", "--dirA", str(tree),
                     "--dirB", str(other))

    assert "did not enter 1 mount point(s)" in result.stdout


def test_a_table_that_cannot_be_read_exits_5(run_cli, db_path, tree,
                                             monkeypatch):
    def unreadable(cls, *args):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(MountTable, "read", classmethod(unreadable))

    result = run_cli("--min-size", "0", "--db-path", db_path, "scan", str(tree))
    crossing = run_cli("--min-size", "0", "--cross-mounts", "--db-path",
                       db_path, "scan", str(tree))

    assert result.exit_code == 5
    assert "Error: cannot read the mount table /proc/self/mountinfo" in result.stdout
    assert _recorded(db_path) == {str(tree / "here.txt"),
                                  str(tree / "mnt" / "there.txt")}
    assert crossing.exit_code == 0


def test_cross_mounts_on_an_action_that_does_not_walk_exits_1(run_cli,
                                                              db_path):
    result = run_cli("--cross-mounts", "--db-path", db_path, "verify-db")

    assert result.exit_code == 1
    assert "--cross-mounts applies only to" in result.stdout


def test_a_mount_point_a_filter_rule_excludes_is_counted_as_excluded(tree):
    """The rule names the directory, so the scan counts its recorded rows
    (#109) instead of listing it as a mount point (merge of #109 and #133)."""
    stay_on_filesystem(MountTable({str(tree / "mnt")}))
    skipped, excluded = SkippedEntries(), ExcludedEntries()

    walked = set(walk_regular_files(
        str(tree), skipped, walk_filter=WalkFilter(parse_rules(["- mnt/"])),
        excluded=excluded))

    assert walked == {str(tree / "here.txt")}
    assert excluded.directories == [str(tree / "mnt")]
    assert skipped.mount_points == []
