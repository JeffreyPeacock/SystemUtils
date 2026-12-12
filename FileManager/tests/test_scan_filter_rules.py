"""scan with rsync exclude and include rules (#109).

Owner decisions, 2026-12-11: scan tests the rules as rsync does in its walk
(a directory on its own path, not entered when its first matching rule is -;
a file on its own path), which is not how the removal script reads them
(#108). The rows of excluded paths are left in the database and counted.
"""


import pytest

from src import db
from src.db import store_file_info
from src.filter_rules import (
    Classifier, RuleError, WalkFilter, parse_rules,
)
from src.md5sum import hash_file
from src.regular_files import ExcludedEntries, SkippedEntries, walk_regular_files


def _recorded(db_path):
    return {path for (path,) in db._read_all(db_path, "SELECT path FROM files")}


def _scan(run_cli, db_path, top, *rules):
    args = []
    for rule in rules:
        args += ["--filter", rule]
    return run_cli("--min-size", "0", "--db-path", db_path, *args, "scan",
                   str(top))


@pytest.fixture
def app_tree(tmp_path):
    """An application tree where only the settings files are wanted, beside
    a directory the rules do not touch."""
    home = tmp_path / "home"
    files = {
        "app/profiles/profiles.ini": b"ini",
        "app/profiles/p1/prefs.js": b"prefs",
        "app/profiles/p1/storage/blob": b"changes all day",
        "app/profiles/p1/cache2/entry": b"cache",
        "app/profiles/p1/other.db": b"state",
        "docs/keep.txt": b"keep",
    }
    for name, data in files.items():
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return home


def test_the_settings_only_shape_records_only_the_settings(run_cli, db_path,
                                                           app_tree):
    """The downstream rules on #109: '+' file rules, '+ */' so the walk
    enters every directory, and a closing '-' for the rest of the tree."""
    app = app_tree / "app"
    result = _scan(run_cli, db_path, app_tree,
                   f"+ {app}/profiles/profiles.ini",
                   f"+ {app}/profiles/*/prefs.js",
                   "+ */",
                   f"- {app}/**")

    assert result.exit_code == 0, result.stdout
    assert _recorded(db_path) == {
        str(app / "profiles/profiles.ini"),
        str(app / "profiles/p1/prefs.js"),
        str(app_tree / "docs/keep.txt"),
    }
    assert ("skipped 3 excluded file(s) and 0 excluded director(ies)"
            in result.stdout)


def test_the_removal_script_rules_read_plus_dir_differently():
    """The same rules mean something else to report-duplicates (#108): there
    '+ */' matches every directory above a file, so it decides every file."""
    rules = parse_rules(["+ /t/keep.txt", "+ */", "- /t/**"])

    assert Classifier(rules).kind("/t/sub/other.db") == "+"
    assert WalkFilter(rules).takes("/t/sub/other.db") is False


def test_an_excluded_directory_is_never_entered(app_tree):
    """Nothing below an excluded directory is listed or tested."""
    asked = []

    class Spy(WalkFilter):
        def enters(self, directory):
            asked.append(directory)
            return super().enters(directory)

        def takes(self, path):
            asked.append(path)
            return super().takes(path)

    excluded = ExcludedEntries()
    walked = list(walk_regular_files(str(app_tree), SkippedEntries(),
                                     walk_filter=Spy(parse_rules(["- p1/"])),
                                     excluded=excluded))

    p1 = str(app_tree / "app/profiles/p1")
    assert excluded.directories == [p1]
    assert not [path for path in asked + walked if path.startswith(p1 + "/")]


def test_an_excluded_file_is_not_read_and_is_counted(run_cli, db_path,
                                                     app_tree):
    result = _scan(run_cli, db_path, app_tree, "- *.db")

    assert str(app_tree / "app/profiles/p1/other.db") not in _recorded(db_path)
    assert len(_recorded(db_path)) == 5
    assert "skipped 1 excluded file(s)" in result.stdout


def test_an_include_after_an_excluded_directory_does_not_bring_a_file_back(
        run_cli, db_path, app_tree):
    """As in rsync: the walk never enters storage/, so '+ blob' is never
    tested against storage/blob."""
    _scan(run_cli, db_path, app_tree, "- storage/", "+ blob")

    assert str(app_tree / "app/profiles/p1/storage/blob") not in _recorded(db_path)


def test_the_top_of_the_walk_is_not_tested(run_cli, db_path, app_tree):
    """The path the operator gave is walked even when a rule matches it."""
    _scan(run_cli, db_path, app_tree / "docs", "- docs/")

    assert str(app_tree / "docs/keep.txt") in _recorded(db_path)


def test_rows_under_excluded_paths_are_left_and_counted(run_cli, db_path,
                                                        app_tree):
    """Owner, 2026-12-11: the scan does not delete them."""
    _scan(run_cli, db_path, app_tree)
    before = _recorded(db_path)

    result = _scan(run_cli, db_path, app_tree, "- storage/", "- *.db")

    assert _recorded(db_path) == before
    assert ("left 2 recorded row(s) under excluded paths; scan does not "
            "delete them") in result.stdout


def test_a_sibling_with_a_longer_name_is_not_under_an_excluded_directory(
        db_path, tmp_path):
    """The count matches a directory on its path and '/', not LIKE."""
    for name in ("a/x", "ab/x", "a_/x"):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"x")
        store_file_info(db_path, str(path), hash_file(str(path)))

    assert db.count_rows_under(db_path, [str(tmp_path / "a")], []) == 1


def test_the_files_count_reaches_past_one_query(db_path, tmp_path):
    paths = []
    for number in range(db.COUNT_CHUNK + 3):
        path = tmp_path / f"f{number}"
        path.write_bytes(b"x")
        store_file_info(db_path, str(path), hash_file(str(path)))
        paths.append(str(path))

    assert db.count_rows_under(db_path, [], paths) == db.COUNT_CHUNK + 3


@pytest.mark.parametrize("rule", ["P /x/", "R /x/"])
def test_a_protect_or_risk_rule_on_scan_exits_1_before_the_header(
        run_cli, db_path, tmp_path, rule):
    result = _scan(run_cli, db_path, tmp_path, rule)

    assert result.exit_code == 1
    assert result.stdout.startswith("Error: scan takes only - and + rules")


def test_walk_filter_refuses_protect_and_risk_rules():
    with pytest.raises(RuleError):
        WalkFilter(parse_rules(["- a/", "P b/"]))


def test_a_walk_filter_needs_somewhere_to_count(tmp_path):
    with pytest.raises(ValueError):
        list(walk_regular_files(str(tmp_path), SkippedEntries(),
                                walk_filter=WalkFilter([])))


def test_without_rules_the_summary_has_no_filter_lines(run_cli, db_path,
                                                       app_tree):
    result = _scan(run_cli, db_path, app_tree)

    assert "excluded" not in result.stdout
    assert len(_recorded(db_path)) == 6


def test_a_summary_before_the_rows_are_counted_says_nothing_about_them():
    """left_rows is set after the walk. A summary made before then gives the
    excluded counts and no number of rows it does not have."""
    from src.file_ops import ScanTally
    lines = ScanTally(0, WalkFilter([])).summary_lines()

    assert any("excluded file(s)" in line for line in lines)
    assert not any("recorded row(s) under excluded" in line for line in lines)
