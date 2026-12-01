"""A clock for tests that only moves when the test says so."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone


class FakeClock:
    """Returns a fixed UTC time until advance() is called."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)
