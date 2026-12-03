"""Time, injected.

Retries need to wait, and waiting is the one thing that makes a test suite
slow and flaky.  So the engine never calls :func:`time.sleep`; it asks a clock.
:class:`ManualClock` makes a three-hour backoff take zero seconds and, more
importantly, makes the journal byte-for-byte reproducible.
"""

from __future__ import annotations

import time
from typing import List


class Clock:
    """The two things the engine needs from time."""

    def now(self) -> float:  # pragma: no cover - interface
        raise NotImplementedError

    def sleep(self, seconds: float) -> None:  # pragma: no cover - interface
        raise NotImplementedError


class RealClock(Clock):
    """Wall-clock seconds, because a journal outlives the process that wrote it.

    ``time.monotonic`` would be the safer choice inside one process, but a
    resumed run compares its new records against records written by a process
    that no longer exists.  Wall clock is the only origin both can agree on.
    """

    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)


class ManualClock(Clock):
    """A clock that only moves when someone asks it to."""

    def __init__(self, start: float = 0.0) -> None:
        self._now = float(start)
        self.slept: List[float] = []

    def now(self) -> float:
        return self._now

    def sleep(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("cannot sleep backwards")
        self.slept.append(seconds)
        self._now += seconds

    def advance(self, seconds: float) -> None:
        self._now += float(seconds)
