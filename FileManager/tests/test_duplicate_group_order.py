"""#86 -- the paths in a duplicate group come back sorted by path.

The removal script keeps "the first file in the group" when no keep prefix
applies (#87). Before #86 the duplicate queries sorted by `md5sum` only, so the
order inside a group was whatever SQLite returned -- in practice the order the
rows were inserted, which is scan order, and nothing guaranteed even that. The
same database could then name a different file to keep on two runs.

Each test inserts the rows of one group in REVERSE order, so a query that
returns insertion order fails. Run against the old queries, both failed.
"""

from __future__ import annotations

import pytest

from src.db import (
    find_duplicates_under_prefix,
    find_duplicates_with_min_count,
    with_connection,
)

MD5 = "ff55ae79ad8d6f6ae95702323052a13f"

# Byte order, which is the order the queries must return. ' ' (0x20) sorts
# before '.' (0x2e), so the "(1)" copy comes before the original name: the
# reason #87 needs its copy-name rule.
SORTED = [
    "/v/00-DOWNLOADS/name (1).mp4",
    "/v/00-DOWNLOADS/name (2).mp4",
    "/v/00-DOWNLOADS/name.mp4",
    "/v/BEST/name.mp4",
    "/v/OTHER/name.mp4",
]


@pytest.fixture
def reversed_group(db_path):
    """One five-file group, inserted last path first."""
    def work(conn):
        conn.executemany(
            "INSERT INTO files (md5sum, size, last_modified, path) VALUES (?, 1, 1, ?)",
            [(MD5, path) for path in reversed(SORTED)],
        )
    with_connection(db_path, work, commit=True)
    return db_path


def test_sorted_is_byte_order():
    """The constant is what the test claims it is."""
    assert SORTED == sorted(SORTED, key=lambda p: p.encode("utf-8"))


def test_min_count_query_returns_the_group_sorted(reversed_group):
    assert find_duplicates_with_min_count(reversed_group)[MD5] == SORTED


def test_prefix_query_returns_the_group_sorted(reversed_group):
    assert find_duplicates_under_prefix(reversed_group, "/v/")[MD5] == SORTED
