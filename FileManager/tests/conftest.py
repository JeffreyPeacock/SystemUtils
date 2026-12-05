"""Shared fixtures.

Two things were stopping tests from being written, and both are here:

1. Every test had to build its own database, and the ones that existed wrote
   `test.db` into the repository working directory. Use `db_path`.

2. Anything exercising duplicate detection, the skip check, or the reporting
   queries first had to construct a tree of files with known relationships.
   That is `dup_tree`, and its shape is deliberate -- see `DuplicateTree`.

The model for this is the `conftest.py` of a larger reference project, a web
service, but only in shape. Most of its lines are `autouse` mocks for external
services: object storage, a task queue, push notifications, email and rate
limiters. FileManager talks to no external service, so there is
nothing to mock; what transfers is the pattern of a fresh resource per test.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from src.db import initialize_db

# Content is fixed rather than random so a failure names the same bytes twice.
_UNIQUE_LEFT = b"left only, not duplicated anywhere\n"
_UNIQUE_RIGHT = b"right only, not duplicated anywhere\n"
_SHARED_ONE = b"shared payload one\n"
_SHARED_TWO = b"shared payload two, a little longer\n"
_COMMA = b"a path with a comma in it\n"
_VOLATILE = b"0123456789"


@pytest.fixture
def db_path(tmp_path: Path) -> str:
    """An initialised, empty database, one per test, outside the repository."""
    path = tmp_path / "file_manager.db"
    initialize_db(str(path))
    return str(path)


@dataclass
class DuplicateTree:
    """A file tree whose duplicate relationships are known in advance.

        <root>/left/   unique-left.txt      no counterpart
                       shared-one.txt   ─┐
                       shared-two.txt   ─┼─ byte-identical across left/right
                       with,comma.txt   ─┘
        <root>/right/  unique-right.txt     no counterpart
                       shared-one.txt
                       shared-two.txt
                       with,comma.txt
        <root>/volatile/ grows.txt          for the size half of the skip check
                         touched.txt        for the mtime half

    `with,comma.txt` is duplicated like the others AND carries a comma, so any
    test of the duplicate-group queries also exercises the `GROUP_CONCAT`
    splitting bug (#5) without needing a second fixture.

    `volatile/` exists because the skip check in `process_file` compares size
    **and** mtime: a file that changes size and a file that changes only its
    mtime take different paths through it, and both must be reachable.
    """

    root: Path
    left: Path
    right: Path
    volatile: Path
    unique: list[Path] = field(default_factory=list)
    duplicated: list[tuple[Path, Path]] = field(default_factory=list)
    comma_pair: tuple[Path, Path] | None = None
    grows: Path | None = None
    touched: Path | None = None

    # -- the two ways a file can defeat the skip check ---------------------

    def grow(self) -> Path:
        """Append to `grows.txt`, changing its size. Returns the path."""
        assert self.grows is not None
        with open(self.grows, "ab") as handle:
            handle.write(b"more")
        return self.grows

    def touch(self, when: float = 1_000_000_000.0) -> Path:
        """Change `touched.txt`'s mtime while keeping its size identical.

        Rewrites the same number of bytes, then forces the mtime, so the file
        differs from its recorded state in mtime alone. `when` is seconds since
        the epoch and defaults to a fixed past time so the value is stable.
        """
        assert self.touched is not None
        self.touched.write_bytes(_VOLATILE[::-1])  # same length, new content
        os.utime(self.touched, (when, when))
        return self.touched

    # -- convenience -------------------------------------------------------

    def all_files(self) -> list[Path]:
        out: list[Path] = list(self.unique)
        for a, b in self.duplicated:
            out.extend((a, b))
        if self.grows:
            out.append(self.grows)
        if self.touched:
            out.append(self.touched)
        return sorted(out)


@pytest.fixture
def dup_tree(tmp_path: Path) -> DuplicateTree:
    """Build the tree described by `DuplicateTree`, under pytest's tmp_path."""
    root = tmp_path / "tree"
    left, right, volatile = root / "left", root / "right", root / "volatile"
    for directory in (left, right, volatile):
        directory.mkdir(parents=True)

    tree = DuplicateTree(root=root, left=left, right=right, volatile=volatile)

    (left / "unique-left.txt").write_bytes(_UNIQUE_LEFT)
    (right / "unique-right.txt").write_bytes(_UNIQUE_RIGHT)
    tree.unique = [left / "unique-left.txt", right / "unique-right.txt"]

    for name, payload in (
        ("shared-one.txt", _SHARED_ONE),
        ("shared-two.txt", _SHARED_TWO),
        ("with,comma.txt", _COMMA),
    ):
        (left / name).write_bytes(payload)
        (right / name).write_bytes(payload)
        tree.duplicated.append((left / name, right / name))
    tree.comma_pair = (left / "with,comma.txt", right / "with,comma.txt")

    tree.grows = volatile / "grows.txt"
    tree.touched = volatile / "touched.txt"
    tree.grows.write_bytes(_VOLATILE)
    tree.touched.write_bytes(_VOLATILE)

    return tree


# -- assertion helpers -----------------------------------------------------
#
# These exist so a failure says which paths were expected in a group, rather
# than printing two unordered lists and leaving the reader to diff them.


def assert_one_group(duplicates: dict[str, list[str]], *paths: Path) -> str:
    """Assert `paths` form exactly one duplicate group. Returns its md5sum."""
    wanted = {str(p) for p in paths}
    for md5sum, members in duplicates.items():
        if set(members) == wanted:
            return md5sum
    raise AssertionError(
        f"no duplicate group matched {sorted(wanted)}\n"
        f"groups present: { {k: sorted(v) for k, v in duplicates.items()} }"
    )


def assert_not_duplicated(duplicates: dict[str, list[str]], *paths: Path) -> None:
    """Assert none of `paths` appears in any duplicate group."""
    for md5sum, members in duplicates.items():
        for path in paths:
            if str(path) in members:
                raise AssertionError(
                    f"{path} was reported as a duplicate under {md5sum} "
                    f"with {sorted(members)}"
                )


@pytest.fixture(autouse=True)
def _no_writes_into_the_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Run every test from a scratch directory.

    Several code paths write relative to the *current* directory -- the default
    database is `./file_manager.db`, and `scan-unique-files` drops a
    `.processed_files.txt` resume log into whatever it is scanning. A test that
    triggers one of those used to leave the file in the working tree.
    """
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    yield
    shutil.rmtree(cwd, ignore_errors=True)


_DIST = Path(__file__).resolve().parents[1] / "dist"


def _dist_state() -> dict[str, tuple[int, int, str]]:
    """Every file under the real `dist/`: (size, mtime_ns, sha256). Empty if absent."""
    state = {}
    if _DIST.exists():
        for path in sorted(_DIST.rglob("*")):
            if path.is_file():
                st = path.stat()
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                state[str(path.relative_to(_DIST))] = (st.st_size, st.st_mtime_ns, digest)
    return state


@pytest.fixture(scope="session", autouse=True)
def _dist_is_not_touched():
    """Fail the run if any test changed the real `FileManager/dist/` (#78).

    `dist/FileManager.pyz` is the file the deployment installer reads. A test
    that built into it replaced a release bundle waiting to be installed with a
    dirty build of the branch under test, and the installer has no expected
    sha256 to notice. A test that needs a build writes it under `tmp_path`.
    """
    before = _dist_state()
    yield
    after = _dist_state()
    assert after == before, (
        f"the test session changed {_DIST}, the path the installer reads (#78).\n"
        f"before: {before}\nafter:  {after}"
    )


# -- invoking the CLI ------------------------------------------------------
#
# main() is 107 statements of argparse setup and dispatch, and none of it was
# reachable from a test: it reads sys.argv, prints to stdout, and lets argparse
# raise SystemExit. The reference project has no equivalent to copy -- its entry
# point is a web application driven through a test client, which does not apply
# to a CLI.


@dataclass
class CliResult:
    """What one CLI invocation did."""

    argv: list[str]
    exit_code: int
    stdout: str
    stderr: str

    def __contains__(self, text: str) -> bool:
        """`"usage" in result` searches both streams -- main() uses both."""
        return text in self.stdout or text in self.stderr


@pytest.fixture
def run_cli(capsys, monkeypatch):
    """Run `main()` with the given arguments and capture everything.

    Returns a CliResult rather than raising, because argparse exits through
    SystemExit for both success (`help`) and failure (a bad action), and a test
    that has to wrap every call in pytest.raises says less than one that
    asserts on the code.
    """
    from src import main as main_module

    def invoke(*args: str) -> CliResult:
        argv = ["main.py", *args]
        monkeypatch.setattr(sys, "argv", argv)
        code = 0
        try:
            # main() reports failure by RETURNING a code (#23); argparse can
            # still raise SystemExit from inside, so both paths are handled.
            code = main_module.main() or 0
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
        captured = capsys.readouterr()
        return CliResult(argv=argv, exit_code=code,
                         stdout=captured.out, stderr=captured.err)

    return invoke


def _write_coverage_summary(session):
    """Write .coverage-summary.md after every run that measured coverage.

    Two ways to decline, and both are needed. `--no-cov` measured nothing, so
    there is no new data -- but coverage.xml is left over from the previous run
    and reading it would rewrite the summary from stale numbers, which is worse
    than not writing one. That happened: a `--no-cov` run regenerated the
    summary against a coverage.xml produced under a different `.coveragerc`,
    and the committed report then disagreed with the configuration it claims to
    describe. The second check is the ordinary one: no coverage.xml at all.

    It writes the file and deliberately does NOT open an editor: this hook runs
    on every session, including CI and any pre-commit hook, and launching one
    would steal focus on runs nobody is watching. Read it when you want it:
    `cat FileManager/.coverage-summary.md`.
    """
    import subprocess

    if getattr(session.config.option, "no_cov", False):
        return

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    coverage_xml = os.path.join(root, "coverage.xml")
    if not os.path.exists(coverage_xml):
        return

    script = os.path.join(root, "scripts", "coverage_summary.py")
    if not os.path.exists(script):
        print(f"\nCANNOT WRITE SUMMARY: {script} is missing")
        return

    junit = os.path.join(root, "test-results.xml")
    result = subprocess.run(
        [sys.executable, script, coverage_xml,
         os.path.join(root, ".coverage-summary.md"), junit],
        cwd=root, capture_output=True, text=True,
    )
    if result.returncode != 0:
        # Say so rather than leaving a stale summary looking current.
        print(f"\nCANNOT WRITE SUMMARY: {script} exited {result.returncode}\n{result.stderr}")
    elif result.stdout:
        print(result.stdout.rstrip())


def _render_man_page():
    """Regenerate man/filemanager.md from man/filemanager.1 after every run.

    Same arrangement as the coverage summary -- a generated file that is
    committed, so the rendered manual moves in a pull request diff alongside
    the troff it came from -- but with none of the staleness problem that one
    has. The coverage summary can be rewritten from a previous run's numbers,
    which is why it declines on `--no-cov`. This render's only input is the
    troff file itself, so it is correct on every run, including `--no-cov`.

    `tests/test_man_page.py` is the gate and this is the convenience: the test
    fails while the committed markdown disagrees with the troff, and this makes
    that almost never happen, because editing the page and running the suite
    leaves the markdown current. Note the order -- tests run BEFORE this hook,
    so a session that starts stale still goes red, and the file is correct for
    the next one.
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = os.path.join(root, "scripts", "render_man.py")
    source = os.path.join(root, "man", "filemanager.1")

    # Not a failure: the manual is one file, and a checkout without it is a
    # checkout with nothing to render. Saying so beats silence either way.
    for path in (script, source):
        if not os.path.exists(path):
            print(f"\nCANNOT RENDER MANUAL: {path} is missing")
            return

    import subprocess

    result = subprocess.run(
        [sys.executable, script, source],
        cwd=root, capture_output=True, text=True,
    )
    if result.returncode != 0:
        # Leave the old markdown in place and say why it was not replaced --
        # the renderer refuses rather than writing a partial file.
        print(f"\nCANNOT RENDER MANUAL: {script} exited "
              f"{result.returncode}\n{result.stderr.rstrip()}")


def pytest_sessionfinish(session, exitstatus):
    """Regenerate both committed reports.

    Each reports its own failure and neither stops the other: a missing
    coverage.xml should not leave the manual unrendered.
    """
    _write_coverage_summary(session)
    _render_man_page()
