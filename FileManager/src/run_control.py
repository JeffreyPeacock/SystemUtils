"""When a long run stops before it has read everything: a time budget or a
signal (#122).

A verify of a large database takes days, and the operator can give it a window
of a few hours a night (#119). A run with `--max-runtime` stops taking new
files when the budget ends, finishes the files it is reading, records what it
did and exits with EXIT_PARTIAL. SIGTERM and SIGINT stop it the same way, so
`timeout` or a Ctrl-C leaves the same record as a budget.

The run asks `RunControl.reason` before it takes each new file. Nothing here
interrupts a file that is being read.
"""

from __future__ import annotations

import re
import signal
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

STOP_BUDGET = 'time budget'
STOP_SIGNAL = 'signal'

# A duration is one or more of <N>h, <N>m, <N>s, in that order: 5h, 90m,
# 1h30m, 45s. A bare number is refused, because "5" could mean seconds,
# minutes or hours.
DURATION = re.compile(r'(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?')

SIGNALS = (signal.SIGTERM, signal.SIGINT)


def parse_duration(text: str) -> int:
    """The number of seconds in `text`, such as '5h' or '1h30m'.

    Raises ValueError for anything else.
    """
    match = DURATION.fullmatch(text)
    if not text or match is None or not any(match.groups()):
        raise ValueError(
            f"{text!r} is not a duration; give hours, minutes and seconds as "
            f"5h, 90m, 1h30m or 45s")
    hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def format_duration(seconds: int) -> str:
    """`seconds` in the form `parse_duration` reads, such as '1h30m'."""
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    text = ''.join(f"{value}{unit}" for value, unit in
                   ((hours, 'h'), (minutes, 'm'), (secs, 's')) if value)
    return text or '0s'


class RunControl:
    """Whether the run must stop, and why.

    Args:
        max_seconds: the time budget, or None for no budget.
        clock: a monotonic clock in seconds. Tests give their own.
    """

    def __init__(self, max_seconds: int | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.max_seconds = max_seconds
        self._clock = clock
        self._start = clock()
        self.signal_name: str | None = None

    def request_stop(self, signum: int) -> None:
        """Called from the signal handler."""
        self.signal_name = signal.Signals(signum).name

    @property
    def reason(self) -> str | None:
        """STOP_SIGNAL, STOP_BUDGET, or None when the run can go on."""
        if self.signal_name is not None:
            return STOP_SIGNAL
        if (self.max_seconds is not None
                and self._clock() - self._start >= self.max_seconds):
            return STOP_BUDGET
        return None

    def describe(self) -> str:
        """The reason in words, for the summary."""
        reason = self.reason
        if reason == STOP_SIGNAL:
            return f"stopped by {self.signal_name}"
        if reason == STOP_BUDGET:
            return (f"stopped at its time budget of "
                    f"{format_duration(self.max_seconds or 0)}")
        return "complete"


@contextmanager
def stop_on_signals(control: RunControl) -> Iterator[None]:
    """SIGTERM and SIGINT ask `control` to stop, for the length of the block.

    The first signal only asks. It also puts the previous handlers back, so a
    second signal acts as it did before the run: an operator who presses
    Ctrl-C twice gets the default behaviour.
    """
    previous = {signum: signal.getsignal(signum) for signum in SIGNALS}

    def restore() -> None:
        for signum, handler in previous.items():
            signal.signal(signum, handler)

    def handler(signum, frame):
        control.request_stop(signum)
        restore()

    for signum in SIGNALS:
        signal.signal(signum, handler)
    try:
        yield
    finally:
        restore()
