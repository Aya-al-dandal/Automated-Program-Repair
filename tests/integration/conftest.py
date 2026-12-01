from __future__ import annotations

import pytest

from apr.infrastructure.sqlite_job_store import SQLiteJobStore
from tests.fakes.clock import FakeClock


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "jobs.db"


@pytest.fixture
def store(db_path, clock) -> SQLiteJobStore:
    return SQLiteJobStore(db_path, clock=clock)
