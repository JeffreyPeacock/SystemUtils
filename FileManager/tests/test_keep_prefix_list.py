"""#110 -- --keep-path-prefix takes a list in priority order, and only once.

Before #110 the option was an argparse `store` option: given twice, the second
value replaced the first and the run exited 0. Now a second option exits 1
before the run header, and one option takes a comma-separated list. For each
group, the first prefix in the list that holds a file of the group chooses the
file to keep.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from src.db import store_file_info
from src.md5sum import hash_file
from src.removal import choose_keep

V = "/mnt/v"


# -- the rule ---------------------------------------------------------------


def test_the_first_prefix_that_holds_a_file_decides():
    group = [f"{V}/a/x", f"{V}/b/x", f"{V}/c/x"]
    keep, remove = choose_keep(group, [f"{V}/c", f"{V}/b"])
    assert keep == f"{V}/c/x"
    assert remove == [f"{V}/a/x", f"{V}/b/x"]


def test_a_later_prefix_decides_when_the_first_holds_nothing():
    group = [f"{V}/a/x", f"{V}/b/x", f"{V}/c/x"]
    keep, remove = choose_keep(group, ["/mnt/elsewhere", f"{V}/b"])
    assert keep == f"{V}/b/x"
    assert remove == [f"{V}/a/x", f"{V}/c/x"]


def test_a_group_under_no_prefix_gets_the_default_rule():
    group = [f"{V}/a/x", f"{V}/b/x"]
    assert choose_keep(group, ["/mnt/p", "/mnt/q"]) == choose_keep(group)


def test_a_later_prefix_is_not_looked_at_once_one_decides():
    """Two files under the first prefix: the default rule picks one of them,
    and the copy under the second prefix is removed."""
    group = [f"{V}/a/x", f"{V}/a/y", f"{V}/b/x"]
    keep, remove = choose_keep(group, [f"{V}/a", f"{V}/b"])
    assert keep == f"{V}/a/x"
    assert remove == [f"{V}/a/y", f"{V}/b/x"]


def test_a_string_is_one_prefix_not_a_list_of_characters():
    """Iterating a str gives one-character prefixes, and "/" is under every
    absolute path: the first path would win whatever the prefix."""
    group = [f"{V}/a/x", f"{V}/b/x"]
    assert choose_keep(group, f"{V}/b")[0] == f"{V}/b/x"


# -- the command line -------------------------------------------------------


def _report(run_cli, db_path: str, *args: str):
    return run_cli("--min-size", "0", "report-duplicates", "--db-path", db_path,
                   *args)


def test_the_option_given_twice_exits_1_and_prints_no_script(run_cli, db_path):
    result = _report(run_cli, db_path, "--keep-path-prefix", "/first",
                     "--keep-path-prefix", "/second")
    assert result.exit_code == 1
    assert "--keep-path-prefix is given 2 times" in result.stdout
    assert "#!/bin/bash" not in result.stdout


@pytest.mark.parametrize("value", [",/a", "/a,", "/a,,/b", ""])
def test_an_empty_prefix_exits_1(run_cli, db_path, value):
    result = _report(run_cli, db_path, "--keep-path-prefix", value)
    assert result.exit_code == 1
    assert "--keep-path-prefix has an empty prefix" in result.stdout
    assert "#!/bin/bash" not in result.stdout


@pytest.mark.parametrize("value", ["/a, /b", "/a ,/b", " /a"])
def test_a_prefix_with_a_space_at_either_end_exits_1(run_cli, db_path, value):
    result = _report(run_cli, db_path, "--keep-path-prefix", value)
    assert result.exit_code == 1
    assert "starts or ends with a space" in result.stdout


def test_one_prefix_gives_the_header_line_it_gave_before(run_cli, db_path):
    result = _report(run_cli, db_path, "--keep-path-prefix", "/a")
    assert result.exit_code == 0
    lines = [l for l in result.stdout.splitlines() if "keep-path-prefix" in l]
    assert lines == ["# keep-path-prefix : /a"]


def test_the_header_lists_each_prefix_in_order(run_cli, db_path):
    result = _report(run_cli, db_path, "--keep-path-prefix", "/b,/a")
    assert result.exit_code == 0
    lines = [l for l in result.stdout.splitlines() if "keep-path-prefix" in l]
    assert lines[:2] == ["# keep-path-prefix : /b", "# keep-path-prefix : /a"]
    assert lines[2].startswith("# keep-path-prefix order:")


def test_the_script_keeps_by_priority_when_bash_runs_it(run_cli, tmp_path,
                                                         db_path):
    """Group one has copies under first/, second/ and other/; group two under
    second/ and other/ only. bash must leave first/one and second/two."""
    root = tmp_path / "t"
    files = {}
    for name, payload in (("one", b"1" * 10), ("two", b"2" * 10)):
        dirs = ("first", "second", "other") if name == "one" else ("second", "other")
        for d in dirs:
            path = root / d / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
            files[(d, name)] = path
            store_file_info(db_path, str(path), hash_file(str(path)))

    result = _report(run_cli, db_path, "--keep-path-prefix",
                     f"{root / 'first'},{root / 'second'}")
    assert result.exit_code == 0
    script = tmp_path / "remove.sh"
    script.write_text(result.stdout, encoding="utf-8")
    run = subprocess.run(["bash", str(script)], capture_output=True, text=True,
                         check=False)
    assert run.returncode == 0, run.stderr

    left = {key for key, path in files.items() if path.exists()}
    assert left == {("first", "one"), ("second", "two")}
