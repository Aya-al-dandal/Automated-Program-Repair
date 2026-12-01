from datetime import timedelta

from tests.fakes.clock import FakeClock


def test_fake_clock_returns_initial_time():
    clock = FakeClock()

    assert clock().isoformat() == "2026-12-01T12:00:00+00:00"


def test_fake_clock_advances_by_requested_seconds():
    clock = FakeClock()

    clock.advance(30)

    assert clock().isoformat() == "2026-12-01T12:00:30+00:00"


def test_fake_clock_can_start_from_custom_time():
    from datetime import datetime, timezone

    start = datetime(2025, 1, 1, 10, 0, tzinfo=timezone.utc)
    clock = FakeClock(start)

    assert clock() == start
