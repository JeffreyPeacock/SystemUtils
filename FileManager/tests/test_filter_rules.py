"""#108 -- report-duplicates takes filter rules in rsync syntax.

`-` leaves a file out of every group, `+` treats it normally, `P` protects it
and makes it a kept copy, `R` makes it removable. The first rule that matches
the file, or a directory above it, decides. If any rule is a P rule, a group
keeps every protected file and removes the rest, and a group with no protected
file removes nothing. Without a P rule the keep rule of #87 applies (owner,
2026-12-06).
"""

from __future__ import annotations

import random
import sqlite3
import subprocess
from pathlib import Path

import pytest

from src.db import store_file_info
from src.filter_rules import (
    Classifier,
    Rule,
    RuleError,
    has_protect_rule,
    parse_rules,
    rules_from_lines,
)
from src.md5sum import hash_file
from src.removal import FilterTally, filtered_groups


def kind(rules: list[str], path: str) -> str | None:
    return Classifier(parse_rules(rules)).kind(path)


# -- parsing -----------------------------------------------------------------


@pytest.mark.parametrize("text", ["X foo", "Pfoo", "p foo", "-", "exclude foo",
                                  ""])
def test_an_unknown_rule_type_is_refused(text):
    with pytest.raises(RuleError, match="unknown rule"):
        Rule.parse(text)


@pytest.mark.parametrize("text", ["P ", "- ", "P /"])
def test_an_empty_pattern_is_refused(text):
    with pytest.raises(RuleError, match="empty pattern"):
        Rule.parse(text)


def test_a_rules_file_skips_blank_and_comment_lines_and_keeps_spaces():
    lines = ["# a comment\n", "\n", "   \n", "P /a/\r\n", "- name \n"]
    assert rules_from_lines(lines) == ["P /a/", "- name "]


def test_has_protect_rule():
    assert has_protect_rule(parse_rules(["- a", "P b"]))
    assert not has_protect_rule(parse_rules(["- a", "+ b", "R c"]))


# -- the four types and the first-match order ----------------------------------


@pytest.mark.parametrize("rule,expected", [("- x", "-"), ("+ x", "+"),
                                           ("P x", "P"), ("R x", "R")])
def test_each_type_decides_a_matching_file(rule, expected):
    assert kind([rule], "/m/x") == expected


def test_a_file_no_rule_matches_has_no_type():
    assert kind(["P y"], "/m/x") is None


def test_the_first_matching_rule_wins():
    rules = ["+ *.IFO", "- VIDEO_TS/"]
    assert kind(rules, "/m/VIDEO_TS/VTS_01_0.IFO") == "+"
    assert kind(rules, "/m/VIDEO_TS/VTS_01_0.BUP") == "-"


def test_an_earlier_directory_rule_beats_a_later_deeper_one():
    """The owner's example: the R line comes first, so it wins for Disc2,
    though `VIDEO_RM/` names a directory below it. rsync would test the
    deeper rule only after the walk reached it; here the rule order decides."""
    rules = ["R /b/REVIEW/Disc2/", "P VIDEO_RM/"]
    assert kind(rules, "/b/REVIEW/Disc2/VIDEO_RM/x.IFO") == "R"
    assert kind(rules, "/c/VIDEO_RM/x.IFO") == "P"


def test_a_later_file_rule_loses_to_an_earlier_directory_rule():
    assert kind(["- /m/d/", "P *.IFO"], "/m/d/x.IFO") == "-"


# -- the pattern forms ---------------------------------------------------------


@pytest.mark.parametrize("pattern,path,expected", [
    # one name at any depth
    ("x.IFO", "/a/b/x.IFO", True),
    ("x.IFO", "/a/b/yx.IFO", False),
    # * and ? stay inside one name
    ("/m/*/x", "/m/a/x", True),
    ("/m/*/x", "/m/a/b/x", False),
    ("VTS_0?_0.IFO", "/m/VTS_01_0.IFO", True),
    ("VTS_0?_0.IFO", "/m/VTS_011_0.IFO", False),
    # ** crosses /
    ("/m/**/x", "/m/a/b/x", True),
    ("/m/**", "/m/a/b/x", True),
    # a leading / anchors at the root
    ("/Disc/x", "/Disc/x", True),
    ("/Disc/x", "/m/Disc/x", False),
    # an inner / matches the end of the path at a name boundary
    ("Video/Disc/", "/m/Video/Disc/x", True),
    ("Video/Disc/", "/m/MyVideo/Disc/x", False),
    # a trailing / matches a directory, not a file, and not a longer name
    ("VIDEO_TS/", "/m/VIDEO_TS/x", True),
    ("VIDEO_TS/", "/m/VIDEO_TS2/x", False),
    ("x/", "/m/x", False),
    # no trailing / matches a file and a directory
    ("x", "/m/x/y", True),
    # character classes
    ("[ab].IFO", "/m/a.IFO", True),
    ("[ab].IFO", "/m/c.IFO", False),
    ("[!ab].IFO", "/m/c.IFO", True),
    ("[!ab].IFO", "/m/a.IFO", False),
    ("[]].IFO", "/m/].IFO", True),
    ("x[.IFO", "/m/x[.IFO", True),
    # a backslash makes the next character literal
    (r"a\*b", "/m/a*b", True),
    (r"a\*b", "/m/axb", False),
    # case-sensitive, as in rsync
    ("VIDEO_TS/", "/m/video_ts/x", False),
])
def test_pattern_forms(pattern, path, expected):
    assert (kind([f"- {pattern}"], path) == "-") is expected


def test_the_cache_gives_the_same_answer_as_no_cache():
    """The directory cache is the only shortcut in the classifier. Compare it,
    with a cache of one entry, against a direct test of every rule."""
    rules = parse_rules(["R /r/a/", "P b/", "- *.t", "+ c", "P /r/**/d/",
                         "- a/b/"])
    generator = random.Random(108)
    names = ["a", "b", "c", "d", "e.t", "f"]
    paths = sorted("/r/" + "/".join(generator.choice(names)
                                    for _ in range(generator.randint(1, 5)))
                   for _ in range(500))

    def direct(path: str) -> str | None:
        parts = path.split("/")
        directories = ["/".join(parts[:i]) for i in range(2, len(parts))]
        for rule in rules:
            if rule.matches_file(path) or any(rule.matches_directory(d)
                                              for d in directories):
                return rule.kind
        return None

    classifier = Classifier(rules, cache_size=1)
    assert [classifier.kind(p) for p in paths] == [direct(p) for p in paths]


# -- the groups ------------------------------------------------------------------


def _row(path: str) -> tuple[str, int, int]:
    return (path, 1, 1)


def _filter(rules: list[str], groups: dict):
    parsed = parse_rules(rules)
    tally = FilterTally([0] * len(parsed))
    out = filtered_groups(groups, Classifier(parsed), has_protect_rule(parsed),
                          tally)
    return out, tally


def test_a_group_with_no_protected_copy_removes_nothing():
    out, tally = _filter(["P /keep/"], {"m": [_row("/a/x"), _row("/b/x")]})
    assert out == []
    assert tally.no_protected_copy == 1


def test_a_group_in_which_every_file_is_protected_removes_nothing():
    out, tally = _filter(["P VIDEO_TS/"], {"m": [_row("/a/VIDEO_TS/x.IFO"),
                                                 _row("/a/VIDEO_TS/x.BUP")]})
    assert out == []
    assert tally.all_protected == 1


def test_a_group_keeps_every_protected_file():
    rows = [_row("/a/x"), _row("/k/x"), _row("/k/y")]
    out, _ = _filter(["P /k/"], {"m": rows})
    assert out == [("m", rows, ["/k/x", "/k/y"])]


def test_an_excluded_file_leaves_the_group():
    rows = [_row("/a/x"), _row("/k/x"), _row("/skip/x")]
    out, _ = _filter(["- /skip/", "P /k/"], {"m": rows})
    assert out == [("m", rows[:2], ["/k/x"])]


def test_a_group_left_with_one_file_is_dropped_and_counted():
    out, tally = _filter(["- /skip/"], {"m": [_row("/a/x"), _row("/skip/x")],
                                        "n": [_row("/one")]})
    assert out == []
    assert tally.too_few_left == 1


def test_without_a_p_rule_the_old_keep_rule_applies():
    rows = [_row("/a/x"), _row("/b/x")]
    out, tally = _filter(["- /skip/"], {"m": rows})
    assert out == [("m", rows, None)]
    assert tally.no_protected_copy == 0


# -- the command line ----------------------------------------------------------


def _report(run_cli, db_path: str, *args: str):
    return run_cli("--min-size", "0", *args, "report-duplicates", "--db-path",
                   db_path)


@pytest.mark.parametrize("action", ["audit-db", "verify-db", "scan"])
def test_a_filter_option_on_another_action_exits_1(run_cli, db_path, tmp_path,
                                                   action):
    args = ["--exclude", "x", action, "--db-path", db_path]
    if action == "scan":
        args = ["--min-size", "0", *args, str(tmp_path)]
    result = run_cli(*args)
    assert result.exit_code == 1
    assert "apply only to report-duplicates" in result.stdout


def test_keep_path_prefix_with_a_filter_rule_exits_1(run_cli, db_path):
    result = _report(run_cli, db_path, "--keep-path-prefix", "/a",
                     "--filter", "P /b/")
    assert result.exit_code == 1
    assert "--keep-path-prefix cannot be used with a filter rule" in result.stdout
    assert "#!/bin/bash" not in result.stdout


@pytest.mark.parametrize("rule,message", [("X a", "unknown rule"),
                                          ("P ", "empty pattern")])
def test_a_bad_rule_exits_1_before_the_header(run_cli, db_path, rule, message):
    result = _report(run_cli, db_path, "--filter", rule)
    assert result.exit_code == 1
    assert message in result.stdout
    assert "#!/bin/bash" not in result.stdout


def test_an_unreadable_rules_file_exits_1(run_cli, db_path, tmp_path):
    result = _report(run_cli, db_path, "--filter-from",
                     str(tmp_path / "absent.txt"))
    assert result.exit_code == 1
    assert "cannot read --filter-from" in result.stdout
    assert "#!/bin/bash" not in result.stdout


def _record_tree(db_path: str, root: Path, files: dict[str, bytes]) -> dict:
    paths = {}
    for name, payload in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        store_file_info(db_path, str(path), hash_file(str(path)))
        paths[name] = path
    return paths


def test_the_header_lists_each_rule_with_its_count(run_cli, db_path, tmp_path):
    """A rule that matches nothing shows 0, so a typing error shows. The count
    covers every recorded file, not only the files in groups."""
    _record_tree(db_path, tmp_path, {"k/x": b"1", "a/x": b"1", "k/solo": b"2"})
    result = _report(run_cli, db_path, "--filter", f"P {tmp_path}/k/",
                     "--exclude", f"{tmp_path}/typo/")
    assert result.exit_code == 0
    assert (f"# filter rule 1 : P {tmp_path}/k/  (decides 2 recorded file(s))"
            in result.stdout)
    assert (f"# filter rule 2 : - {tmp_path}/typo/  (decides 0 recorded "
            f"file(s))" in result.stdout)
    assert "# groups with no protected copy, nothing removed: 0" in result.stdout
    assert "# keep rule : every file that a P rule protects" in result.stdout
    assert "WARNING: no --keep-path-prefix" not in result.stdout


def test_the_order_holds_across_the_options(run_cli, db_path, tmp_path):
    """--include first, then a rules file that excludes the same directory:
    the include wins. The other way round, the exclude wins."""
    rules = tmp_path / "rules.txt"
    rules.write_text(f"- {tmp_path}/t/d/\n", encoding="utf-8")
    _record_tree(db_path, tmp_path / "t", {"d/x": b"1", "e/x": b"1"})

    first = _report(run_cli, db_path, "--include", "x", "--filter-from",
                    str(rules))
    assert "decides 2 recorded file(s)" in first.stdout
    assert "# groups left with fewer than 2 files by - rules: 0" in first.stdout

    second = _report(run_cli, db_path, "--filter-from", str(rules),
                     "--include", "x")
    assert "# groups left with fewer than 2 files by - rules: 1" in second.stdout


# -- the owner's example, run with bash ------------------------------------------


IFO, VOB, OTHER, LOOSE = b"ifo" * 10, b"vob" * 10, b"other" * 10, b"loose" * 10


def test_the_owners_example_keeps_disc_complete(run_cli, db_path, tmp_path):
    """Disc must stay complete. Disc2 loses every file with a protected copy.
    A Disc2 file whose only copy is not protected stays."""
    root = tmp_path / "t"
    disc = _record_tree(db_path, root / "a/Video/Disc/VIDEO_TS", {
        "VIDEO_TS.IFO": IFO, "VIDEO_TS.BUP": IFO, "VTS_01_1.VOB": VOB})
    disc2 = _record_tree(db_path, root / "b/Video/REVIEW/Disc2/VIDEO_RM", {
        "VIDEO_TS.IFO": IFO, "VIDEO_TS.BUP": IFO, "VTS_01_1.VOB": VOB,
        "OTHER.VOB": OTHER, "LOOSE.VOB": LOOSE})
    third = _record_tree(db_path, root / "c/VIDEO_TS", {"OTHER.VOB": OTHER})
    loose = _record_tree(db_path, root / "d", {"LOOSE.VOB": LOOSE})

    rules = tmp_path / "rules.txt"
    rules.write_text("\n".join([
        "# the owner's rules file from #108",
        f"P {root}/a/Video/Disc/",
        f"R {root}/b/Video/REVIEW/Disc2/",
        "P VIDEO_TS/",
        "P VIDEO_RM/",
        "P BDMV/",
    ]) + "\n", encoding="utf-8")
    result = _report(run_cli, db_path, "--filter-from", str(rules))
    assert result.exit_code == 0
    assert "# groups with no protected copy, nothing removed: 1" in result.stdout

    script = tmp_path / "remove.sh"
    script.write_text(result.stdout, encoding="utf-8")
    ran = subprocess.run(["bash", str(script)], capture_output=True, text=True,
                         check=False)
    assert ran.returncode == 0, ran.stderr

    assert all(path.exists() for path in disc.values())
    assert all(path.exists() for path in third.values())
    assert all(path.exists() for path in loose.values())
    assert {name for name, path in disc2.items() if path.exists()} == {
        "LOOSE.VOB"}


def test_a_changed_protected_file_skips_its_group(run_cli, db_path, tmp_path):
    root = tmp_path / "t"
    kept = _record_tree(db_path, root / "k", {"x": IFO, "y": IFO})
    copy = _record_tree(db_path, root / "c", {"x": IFO})
    kept["y"].write_bytes(IFO + b"changed")

    result = _report(run_cli, db_path, "--filter", f"P {root}/k/")
    script = tmp_path / "remove.sh"
    script.write_text(result.stdout, encoding="utf-8")
    ran = subprocess.run(["bash", str(script)], capture_output=True, text=True,
                         check=False)
    assert ran.returncode == 3
    assert f"SKIPPED: kept file missing or changed: {kept['y']}" in ran.stderr
    assert f"SKIPPED: kept file missing or changed: {kept['x']}" not in ran.stderr
    assert copy["x"].exists()


def test_an_exclude_alone_keeps_the_old_rule_and_the_excluded_file(
        run_cli, db_path, tmp_path):
    root = tmp_path / "t"
    files = _record_tree(db_path, root, {"a/x": IFO, "b/x": IFO, "skip/x": IFO})
    result = _report(run_cli, db_path, "--exclude", f"{root}/skip/")
    assert "WARNING: no --keep-path-prefix" in result.stdout
    script = tmp_path / "remove.sh"
    script.write_text(result.stdout, encoding="utf-8")
    ran = subprocess.run(["bash", str(script)], capture_output=True, text=True,
                         check=False)
    assert ran.returncode == 0, ran.stderr
    assert files["a/x"].exists() and files["skip/x"].exists()
    assert not files["b/x"].exists()


def test_a_row_with_no_path_is_not_counted(run_cli, db_path, tmp_path):
    """The schema allows a NULL path. No rule can match it, and the count
    passes over it instead of failing."""
    _record_tree(db_path, tmp_path, {"k/x": b"1", "a/x": b"1"})
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute("INSERT INTO files (md5sum, size, last_modified, "
                         "path) VALUES ('m', 1, 1, NULL)")
    finally:
        conn.close()
    result = _report(run_cli, db_path, "--filter", f"P {tmp_path}/k/")
    assert result.exit_code == 0
    assert "(decides 1 recorded file(s))" in result.stdout
