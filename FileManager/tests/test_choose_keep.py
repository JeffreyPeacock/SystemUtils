"""#87 and #88 -- the rule that chooses the file to keep in a duplicate group.

Every case of the rule is tested on lists of paths alone: `choose_keep` reads
neither the database nor the disk. Each list is in the byte order the duplicate
queries return (#86), and `test_examples_are_in_query_order` holds them to it.
"""

from __future__ import annotations

import pytest

from src.removal import choose_keep, default_choice, is_under, original_name

V = "/mnt/attached/RAID5/01/Video"
DL = f"{V}/00-DOWNLOADS"

# The owner's no-prefix example, in query order: ' ' (0x20) sorts before '.',
# so both copies come before the original.
DOWNLOADS = [f"{DL}/name (1).mp4", f"{DL}/name (2).mp4", f"{DL}/name.mp4"]

# The owner's first prefix example.
ORGANIZED = [f"{DL}/name (2).mp4", f"{V}/BEST/name.mp4", f"{V}/OTHER/name.mp4"]

# The owner's second prefix example: two volumes, different names.
BACKUPS = [
    "/mnt/attached/BACKUP/01/Video/sub/other-name.mp4",
    f"{V}/name.mp4",
]

EXAMPLES = [DOWNLOADS, ORGANIZED, BACKUPS]


@pytest.mark.parametrize("group", EXAMPLES)
def test_examples_are_in_query_order(group):
    assert group == sorted(group, key=lambda p: p.encode("utf-8"))


# -- #87: no prefix --------------------------------------------------------


def test_owner_example_keeps_the_original_name():
    keep, remove = choose_keep(DOWNLOADS)
    assert keep == f"{DL}/name.mp4"
    assert remove == [f"{DL}/name (1).mp4", f"{DL}/name (2).mp4"]


def test_first_path_is_kept_when_it_is_not_a_copy_name():
    group = [f"{V}/a/name.mp4", f"{V}/b/name (1).mp4"]
    assert choose_keep(group) == (group[0], [group[1]])


def test_first_path_is_kept_when_no_original_name_is_in_the_group():
    """`<a> (1).mp4` with only `<b>.mp4`: the common names differ."""
    group = [f"{V}/a (1).mp4", f"{V}/b.mp4"]
    assert choose_keep(group)[0] == group[0]


def test_more_than_one_digit_is_a_copy_name():
    group = [f"{V}/name (10).mp4", f"{V}/name.mp4"]
    assert choose_keep(group)[0] == f"{V}/name.mp4"


def test_the_space_before_the_number_is_optional():
    group = [f"{V}/name(2).mp4", f"{V}/name.mp4"]
    assert choose_keep(group)[0] == f"{V}/name.mp4"


def test_the_original_name_can_be_in_another_directory():
    group = [f"{V}/a/name (1).mp4", f"{V}/z/name.mp4"]
    assert choose_keep(group)[0] == f"{V}/z/name.mp4"


def test_the_first_of_two_original_names_is_kept():
    group = [f"{V}/a/name (1).mp4", f"{V}/b/name.mp4", f"{V}/c/name.mp4"]
    keep, remove = choose_keep(group)
    assert keep == f"{V}/b/name.mp4"
    assert remove == [f"{V}/a/name (1).mp4", f"{V}/c/name.mp4"]


def test_a_name_with_no_suffix():
    group = [f"{V}/name (1)", f"{V}/name"]
    assert choose_keep(group)[0] == f"{V}/name"


def test_a_suffix_with_two_dots():
    group = [f"{V}/name (1).tar.gz", f"{V}/name.tar.gz"]
    assert choose_keep(group)[0] == f"{V}/name.tar.gz"


def test_the_suffix_match_is_case_sensitive():
    group = [f"{V}/name (1).MP4", f"{V}/name.mp4"]
    assert choose_keep(group)[0] == group[0]


@pytest.mark.parametrize("name, expected", [
    ("name (1).mp4", "name.mp4"),
    ("name(12).mp4", "name.mp4"),
    ("name (1)", "name"),
    ("name.mp4", None),
    ("name (x).mp4", None),
    ("name (1)x.mp4", None),
    ("(1).mp4", None),
])
def test_original_name(name, expected):
    assert original_name(name) == expected


def test_an_empty_group_is_refused():
    with pytest.raises(ValueError):
        default_choice([])


# -- #88: --keep-path-prefix ----------------------------------------------


def test_owner_example_keeps_the_organized_copy():
    keep, remove = choose_keep(ORGANIZED, f"{V}/BEST/")
    assert keep == f"{V}/BEST/name.mp4"
    assert remove == [f"{DL}/name (2).mp4", f"{V}/OTHER/name.mp4"]


def test_owner_example_keeps_the_copy_on_the_primary_volume():
    keep, remove = choose_keep(BACKUPS, "/mnt/attached/RAID5/01")
    assert keep == f"{V}/name.mp4"
    assert remove == ["/mnt/attached/BACKUP/01/Video/sub/other-name.mp4"]


def test_two_under_the_prefix_the_default_rule_chooses_and_the_other_goes():
    group = [f"{V}/BEST/a/name (1).mp4", f"{V}/BEST/b/name.mp4", f"{V}/OTHER/name.mp4"]
    keep, remove = choose_keep(group, f"{V}/BEST")
    assert keep == f"{V}/BEST/b/name.mp4"
    assert remove == [f"{V}/BEST/a/name (1).mp4", f"{V}/OTHER/name.mp4"]


def test_the_copy_rule_looks_only_inside_the_prefix():
    """The original name outside the prefix is not chosen over a copy inside it."""
    group = [f"{V}/BEST/name (1).mp4", f"{V}/OTHER/name.mp4"]
    assert choose_keep(group, f"{V}/BEST")[0] == f"{V}/BEST/name (1).mp4"


def test_none_under_the_prefix_gives_the_default_rule():
    assert choose_keep(DOWNLOADS, "/mnt/elsewhere") == choose_keep(DOWNLOADS)


def test_a_sibling_directory_with_a_longer_name_is_not_under_the_prefix():
    """A plain startswith fails this: `/mnt/a/01` is not `/mnt/a/010`."""
    group = ["/mnt/a/01-other/x.mp4", "/mnt/a/010/x.mp4", "/mnt/a/01/x.mp4"]
    group.sort()
    keep, _ = choose_keep(group, "/mnt/a/01")
    assert keep == "/mnt/a/01/x.mp4"


@pytest.mark.parametrize("prefix", ["/mnt/a/01", "/mnt/a/01/"])
def test_trailing_slash_makes_no_difference(prefix):
    assert is_under("/mnt/a/01/x", prefix)
    assert not is_under("/mnt/a/010/x", prefix)


def test_the_root_prefix_covers_every_absolute_path():
    assert is_under("/x", "/")


def test_an_empty_prefix_is_no_prefix():
    assert choose_keep(DOWNLOADS, "") == choose_keep(DOWNLOADS)
