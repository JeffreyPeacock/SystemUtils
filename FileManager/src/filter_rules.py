"""Filter rules in the rsync syntax, for the removal script (#108).

A rule is a type, one space, and a pattern:

    - PATTERN   exclude: the file is in no group, never removed, not a copy
    + PATTERN   include: the file is treated normally
    P PATTERN   protect: the file is never removed, and it is a kept copy
    R PATTERN   risk: the file can be removed

The rules are tested in the order given, and the first rule that matches a
file decides its type. A rule matches a file when its pattern matches the path
of the file, or the path of a directory that holds the file. A file that no
rule matches is treated normally.

This differs from rsync in one place. rsync walks the tree from the top, so a
rule on a directory is tested before a rule on a file below it. The database
holds only files, and the owner's example (#108) needs `R /a/Disc2/` before
`P VIDEO_RM/` to win for `/a/Disc2/VIDEO_RM/x.IFO`. So here the order of the
rules decides, not the depth of the directory.

Patterns follow rsync:

* `*` is any characters except `/`, `?` is one character except `/`, and
  `[...]` is a character class (`[!...]` negates it). `**` is any characters,
  `/` included. A backslash makes the next character literal.
* A leading `/` anchors the pattern at the root of the file system.
* Otherwise the pattern matches the end of the path, starting at a component
  boundary. A pattern with no `/` therefore matches one name at any depth.
* A trailing `/` matches a directory only.
* Matching is case-sensitive.

Nothing here reads the database or the file system.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from functools import lru_cache

EXCLUDE = '-'
INCLUDE = '+'
PROTECT = 'P'
RISK = 'R'
RULE_TYPES = (EXCLUDE, INCLUDE, PROTECT, RISK)

RULE_FORM = ("a rule is a type (-, +, P or R), one space, and a pattern, "
             "for example 'P /mnt/a/Disc/'")


class RuleError(ValueError):
    """A rule that cannot be parsed. The message names the rule."""


def _translate(pattern: str) -> str:
    """The regular expression for an rsync pattern, without anchors."""
    out: list[str] = []
    i, n = 0, len(pattern)
    while i < n:
        char = pattern[i]
        if char == '\\' and i + 1 < n:
            out.append(re.escape(pattern[i + 1]))
            i += 2
        elif char == '*':
            if pattern.startswith('**', i):
                out.append('.*')
                while i < n and pattern[i] == '*':
                    i += 1
            else:
                out.append('[^/]*')
                i += 1
        elif char == '?':
            out.append('[^/]')
            i += 1
        elif char == '[':
            start = i + 1
            if pattern.startswith('!', start):
                start += 1
            if pattern.startswith(']', start):
                start += 1
            end = pattern.find(']', start)
            if end < 0:
                out.append(re.escape(char))
                i += 1
                continue
            body = pattern[i + 1:end]
            if body.startswith('!'):
                body = '^' + body[1:]
            out.append('[' + body.replace('\\', '\\\\').replace('[', '\\[') + ']')
            i = end + 1
        else:
            out.append(re.escape(char))
            i += 1
    return ''.join(out)


@dataclass(frozen=True)
class Rule:
    """One parsed rule. `text` is the rule as it was given."""

    kind: str
    pattern: str
    text: str
    directory_only: bool = field(compare=False, default=False)
    regex: re.Pattern[str] = field(compare=False, default=re.compile(''))

    @classmethod
    def parse(cls, text: str) -> Rule:
        if len(text) < 2 or text[0] not in RULE_TYPES or text[1] != ' ':
            raise RuleError(f"unknown rule {text!r}: {RULE_FORM}")
        pattern = text[2:]
        if not pattern or pattern == '/':
            raise RuleError(f"rule {text!r} has an empty pattern")
        directory_only = pattern.endswith('/')
        body = pattern.rstrip('/') if directory_only else pattern
        if body.startswith('/'):
            regex = '^' + _translate(body) + '$'
        else:
            regex = '(?:^|/)' + _translate(body) + '$'
        return cls(text[0], pattern, text, directory_only,
                   re.compile(regex, re.DOTALL))

    def matches_file(self, path: str) -> bool:
        return not self.directory_only and self.regex.search(path) is not None

    def matches_directory(self, path: str) -> bool:
        return self.regex.search(path) is not None


def parse_rules(texts: Iterable[str]) -> list[Rule]:
    """The rules, in order. Raises RuleError on the first bad one."""
    return [Rule.parse(text) for text in texts]


def rules_from_lines(lines: Iterable[str]) -> list[str]:
    """The rule texts of a --filter-from file. A blank line and a line that
    starts with `#` are not rules. Only the line end is removed, so a pattern
    can end with a space."""
    texts = []
    for line in lines:
        line = line.rstrip('\r\n')
        if line.strip() and not line.startswith('#'):
            texts.append(line)
    return texts


class Classifier:
    """The first rule that matches each path.

    The rule for a directory is cached, so a tree of many files in few
    directories tests each directory once. The paths of a run come sorted by
    path, so a small cache holds the directories in use.
    """

    def __init__(self, rules: Sequence[Rule], cache_size: int = 4096):
        self.rules = list(rules)
        self._directory = lru_cache(maxsize=cache_size)(self._first_for_directory)

    def _first_for_directory(self, directory: str) -> int:
        """The index of the first rule that matches `directory` or a
        directory above it, or len(rules) when none does."""
        parent = os.path.dirname(directory)
        best = (self._directory(parent)
                if parent and parent != directory else len(self.rules))
        for index in range(best):
            if self.rules[index].matches_directory(directory):
                return index
        return best

    def first_index(self, path: str) -> int | None:
        """The index of the rule that decides `path`, or None."""
        directory = os.path.dirname(path)
        best = (self._directory(directory)
                if directory and directory != '/' else len(self.rules))
        for index in range(best):
            if self.rules[index].matches_file(path):
                return index
        return best if best < len(self.rules) else None

    def kind(self, path: str) -> str | None:
        """The type of the rule that decides `path`, or None."""
        index = self.first_index(path)
        return None if index is None else self.rules[index].kind


def has_protect_rule(rules: Sequence[Rule]) -> bool:
    """True when any rule is a P rule. Then a group needs a protected copy
    before anything in it is removed (owner, 2026-12-06)."""
    return any(rule.kind == PROTECT for rule in rules)


SCAN_RULE_TYPES = (EXCLUDE, INCLUDE)


class WalkFilter:
    """The rules of `scan`, tested as rsync tests them during its walk (#109).

    These are not the rules of the removal script (`Classifier`). The walk
    tests a directory on its own path when it reaches it, and does not enter
    a directory whose first matching rule is `-`. It tests a file on its own
    path. A rule that matches a directory does not decide the files below it
    (owner, 2026-12-11). So `+ */` lets the walk enter every directory, and a
    closing `- /tree/**` still leaves out every file that an earlier `+` rule
    did not keep, as in rsync.

    A path that no rule matches is walked or read. The top of a walk is not
    tested: it is the path the operator gave.
    """

    def __init__(self, rules: Sequence[Rule]):
        bad = [rule.text for rule in rules if rule.kind not in SCAN_RULE_TYPES]
        if bad:
            raise RuleError(
                f"scan takes only - and + rules, because it removes no file; "
                f"got {', '.join(repr(text) for text in bad)}")
        self.rules = list(rules)

    def enters(self, directory: str) -> bool:
        """False when the first rule that matches `directory` is `-`."""
        for rule in self.rules:
            if rule.matches_directory(directory):
                return rule.kind != EXCLUDE
        return True

    def takes(self, path: str) -> bool:
        """False when the first rule that matches the file `path` is `-`."""
        for rule in self.rules:
            if rule.matches_file(path):
                return rule.kind != EXCLUDE
        return True
