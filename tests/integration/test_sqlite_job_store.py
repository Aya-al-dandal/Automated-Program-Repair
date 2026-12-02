import sqlite3

import pytest

from apr.contracts.jobs import JobState
from apr.jobs.store import JobAlreadyExistsError, JobNotFoundError


# ---------------------------------------------------------
# Basic job operations
# ---------------------------------------------------------

def test_create_returns_pending_job(store):
    status = store.create("job-001")

    assert status.job_id == "job-001"
    assert status.state is JobState.PENDING
    assert status.current_stage is None
    assert status.last_completed_stage is None
    assert status.verdict is None
    assert status.error is None


def test_get_returns_created_job(store):
    store.create("job-002")

    status = store.get("job-002")

    assert status.job_id == "job-002"
    assert status.state is JobState.PENDING


def test_create_rejects_duplicate_job_id(store):
    store.create("job-003")

    with pytest.raises(JobAlreadyExistsError):
        store.create("job-003")


def test_get_raises_when_job_does_not_exist(store):
    with pytest.raises(JobNotFoundError):
        store.get("missing-job")


# ---------------------------------------------------------
# Database structure and constraints
# ---------------------------------------------------------

def test_database_uses_wal_mode(db_path, store):
    with sqlite3.connect(db_path) as connection:
        mode = connection.execute(
            "PRAGMA journal_mode"
        ).fetchone()[0]

    assert mode.lower() == "wal"


def test_created_job_survives_store_reopening(db_path, store):
    store.create("persistent-job")

    reopened_store = type(store)(db_path, clock=store._clock)

    status = reopened_store.get("persistent-job")

    assert status.job_id == "persistent-job"
    assert status.state is JobState.PENDING


def test_database_has_expected_jobs_table_columns(db_path, store):
    with sqlite3.connect(db_path) as connection:
        columns = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(jobs)"
            ).fetchall()
        }

    assert columns == {
        "job_id",
        "state",
        "fencing_token",
        "worker_id",
        "lease_expires_at",
        "current_stage",
        "last_completed_stage",
        "verdict",
        "error",
    }


def test_database_rejects_unknown_job_state(db_path, store):
    with sqlite3.connect(db_path) as connection:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                """
                INSERT INTO jobs (job_id, state, fencing_token)
                VALUES (?, ?, ?)
                """,
                ("invalid-state-job", "UNKNOWN", 0),
            )


def test_database_rejects_negative_fencing_token(db_path, store):
    with sqlite3.connect(db_path) as connection:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                """
                INSERT INTO jobs (job_id, state, fencing_token)
                VALUES (?, ?, ?)
                """,
                ("negative-token-job", "PENDING", -1),
            )


# ---------------------------------------------------------
# Database record validation
# ---------------------------------------------------------

def test_get_rejects_running_job_without_worker_and_lease(db_path, store):
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO jobs (job_id, state, fencing_token)
            VALUES (?, ?, ?)
            """,
            ("broken-running-job", "RUNNING", 1),
        )

    with pytest.raises(ValueError, match="RUNNING job must have a worker"):
        store.get("broken-running-job")


def test_get_rejects_unknown_verdict(db_path, store):
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO jobs (job_id, state, fencing_token, verdict)
            VALUES (?, ?, ?, ?)
            """,
            ("invalid-verdict-job", "COMPLETED", 0, "UNKNOWN"),
        )

    with pytest.raises(ValueError):
        store.get("invalid-verdict-job")


def test_get_rejects_malformed_error_json(db_path, store):
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO jobs (job_id, state, fencing_token, error)
            VALUES (?, ?, ?, ?)
            """,
            ("malformed-error-job", "FAILED", 0, "{invalid-json"),
        )

    with pytest.raises(ValueError):
        store.get("malformed-error-job")


def test_get_rejects_error_with_non_string_value(db_path, store):
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO jobs (job_id, state, fencing_token, error)
            VALUES (?, ?, ?, ?)
            """,
            ("invalid-error-value-job", "FAILED", 0, '{"message": 123}'),
        )

    with pytest.raises((TypeError, ValueError)):
        store.get("invalid-error-value-job")


def test_public_status_does_not_expose_claim_details(store):
    status = store.create("public-status-job")

    assert not hasattr(status, "fencing_token")
    assert not hasattr(status, "worker_id")
    assert not hasattr(status, "lease_expires_at")


def test_get_preserves_valid_error_mapping(db_path, store):
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO jobs (job_id, state, fencing_token, error)
            VALUES (?, ?, ?, ?)
            """,
            (
                "valid-error-job",
                "FAILED",
                0,
                '{"type": "RuntimeError", "message": "Something failed"}',
            ),
        )

    status = store.get("valid-error-job")

    assert status.state is JobState.FAILED
    assert status.error == {
        "type": "RuntimeError",
        "message": "Something failed",
    }


def test_get_rejects_time_with_wrong_format(db_path, store):
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO jobs (
                job_id, state, fencing_token,
                worker_id, lease_expires_at
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                "wrong-time-format-job",
                "RUNNING",
                1,
                "worker-1",
                "2026-12-01T12:00:00+00:00",
            ),
        )

    with pytest.raises(ValueError):
        store.get("wrong-time-format-job")


def test_get_rejects_impossible_calendar_date(db_path, store):
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO jobs (
                job_id, state, fencing_token,
                worker_id, lease_expires_at
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                "impossible-date-job",
                "RUNNING",
                1,
                "worker-1",
                "2026-13-01T12:00:00.000000+00:00",
            ),
        )

    with pytest.raises(ValueError):
        store.get("impossible-date-job")


# ---------------------------------------------------------
# Time formatting and parsing
# ---------------------------------------------------------

def test_timezone_aware_time_is_converted_to_utc():
    from datetime import datetime, timedelta, timezone

    from apr.infrastructure.sqlite_job_store import _format_time

    local_time = datetime(
        2026, 12, 1, 15, 0,
        tzinfo=timezone(timedelta(hours=3)),
    )

    stored_time = _format_time(local_time)

    assert stored_time == "2026-12-01T12:00:00.000000+00:00"


def test_format_time_rejects_naive_datetime():
    from datetime import datetime

    from apr.infrastructure.sqlite_job_store import _format_time

    naive_time = datetime(2026, 12, 1, 12, 0)

    with pytest.raises(ValueError, match="timezone-aware"):
        _format_time(naive_time)


def test_parse_time_accepts_exact_stored_format():
    from datetime import datetime, timezone

    from apr.infrastructure.sqlite_job_store import _parse_time

    result = _parse_time("2026-12-01T12:00:00.123456+00:00")

    assert result == datetime(
        2026, 12, 1, 12, 0, 0, 123456, tzinfo=timezone.utc
    )
    assert result.utcoffset().total_seconds() == 0


def test_format_time_always_uses_six_fractional_digits():
    from datetime import datetime, timezone

    from apr.infrastructure.sqlite_job_store import _format_time

    value = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    result = _format_time(value)

    assert result == "2026-12-01T12:00:00.000000+00:00"


def test_same_moment_in_different_timezones_has_same_stored_text():
    from datetime import datetime, timedelta, timezone

    from apr.infrastructure.sqlite_job_store import _format_time

    utc_time = datetime(
        2026, 12, 1, 12, 0, tzinfo=timezone.utc
    )

    other_zone_time = datetime(
        2026, 12, 1, 15, 0,
        tzinfo=timezone(timedelta(hours=3)),
    )

    assert _format_time(utc_time) == _format_time(other_zone_time)


def test_formatted_times_sort_in_chronological_order():
    from datetime import datetime, timedelta, timezone

    from apr.infrastructure.sqlite_job_store import _format_time

    first = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    second = first + timedelta(hours=2)
    third = first + timedelta(hours=5)

    formatted = [
        _format_time(third),
        _format_time(first),
        _format_time(second),
    ]

    assert sorted(formatted) == [
        _format_time(first),
        _format_time(second),
        _format_time(third),
    ]


@pytest.mark.parametrize(
    "stored_text",
    [
        "2026-12-01T12:00:00+00:00",
        "2026-12-01T12:00:00.000+00:00",
        "2026-12-01T12:00:00.000000Z",
        "2026-12-01T12:00:00.000000+0000",
        "2026-12-01T12:00:00.000000+01:00",
        "2026-12-01 12:00:00.000000+00:00",
        "2026/12/01T12:00:00.000000+00:00",
        "2026-12-01t12:00:00.000000+00:00",
        "2026-12-01T12:00:00.0000000+00:00",
        "2026-12-01T12:00:00.000000",
        "2026-12-01T12:00:00.000000+00:00 ",
    ],
)
def test_parse_time_rejects_nonstandard_formats(stored_text):
    from apr.infrastructure.sqlite_job_store import _parse_time

    with pytest.raises(ValueError):
        _parse_time(stored_text)


# ---------------------------------------------------------
# Job ID validation
# ---------------------------------------------------------

@pytest.mark.parametrize(
    "job_id, expected_error",
    [
        ("", ValueError),
        (None, TypeError),
        (123, TypeError),
    ],
)
def test_create_rejects_invalid_job_id(store, job_id, expected_error):
    with pytest.raises(expected_error):
        store.create(job_id)


@pytest.mark.parametrize(
    "job_id, expected_error",
    [
        ("", ValueError),
        (None, TypeError),
        (123, TypeError),
    ],
)
def test_get_rejects_invalid_job_id(store, job_id, expected_error):
    with pytest.raises(expected_error):
        store.get(job_id)


# ---------------------------------------------------------
# SQLiteJobStore configuration
# ---------------------------------------------------------

def test_store_rejects_in_memory_database():
    from apr.infrastructure.sqlite_job_store import SQLiteJobStore

    with pytest.raises(ValueError):
        SQLiteJobStore(":memory:")


def test_store_rejects_empty_database_path():
    from apr.infrastructure.sqlite_job_store import SQLiteJobStore

    with pytest.raises(ValueError):
        SQLiteJobStore("")


def test_store_rejects_non_callable_clock(tmp_path):
    from apr.infrastructure.sqlite_job_store import SQLiteJobStore

    with pytest.raises(TypeError, match="clock must be callable"):
        SQLiteJobStore(tmp_path / "invalid-clock.db", clock=123)


def test_store_rejects_directory_as_database_path(tmp_path):
    from apr.infrastructure.sqlite_job_store import SQLiteJobStore

    with pytest.raises(sqlite3.OperationalError):
        SQLiteJobStore(tmp_path)


# ---------------------------------------------------------
# Multiple store instances
# ---------------------------------------------------------

def test_two_store_instances_share_the_same_database(db_path, store):
    from apr.infrastructure.sqlite_job_store import SQLiteJobStore

    store.create("shared-job")

    second_store = SQLiteJobStore(db_path, clock=store._clock)

    status = second_store.get("shared-job")

    assert status.job_id == "shared-job"
    assert status.state is JobState.PENDING


# ---------------------------------------------------------
# Claim operations
# ---------------------------------------------------------

def test_claim_pending_job_returns_first_grant(store, clock):
    from datetime import timedelta

    from apr.jobs.store import ClaimGrant

    store.create("claim-job")

    grant = store.claim(
        "claim-job",
        worker_id="worker-1",
        lease_seconds=30,
    )

    assert isinstance(grant, ClaimGrant)
    assert grant.job_id == "claim-job"
    assert grant.worker_id == "worker-1"
    assert grant.fencing_token == 1
    assert grant.lease_expires_at == clock() + timedelta(seconds=30)

    status = store.get("claim-job")

    assert status.state is JobState.RUNNING


def test_second_worker_cannot_claim_job_with_valid_lease(store):
    store.create("shared-job")

    first_grant = store.claim(
        "shared-job",
        worker_id="worker-1",
        lease_seconds=30,
    )

    second_grant = store.claim(
        "shared-job",
        worker_id="worker-2",
        lease_seconds=30,
    )

    assert first_grant is not None
    assert first_grant.worker_id == "worker-1"
    assert first_grant.fencing_token == 1

    assert second_grant is None

    status = store.get("shared-job")
    assert status.state is JobState.RUNNING


def test_second_worker_can_take_over_after_lease_expires(store, clock):
    from datetime import timedelta

    store.create("expired-lease-job")

    first_grant = store.claim(
        "expired-lease-job",
        worker_id="worker-1",
        lease_seconds=30,
    )

    assert first_grant is not None
    assert first_grant.fencing_token == 1

    clock.advance(31)

    second_grant = store.claim(
        "expired-lease-job",
        worker_id="worker-2",
        lease_seconds=30,
    )

    assert second_grant is not None
    assert second_grant.worker_id == "worker-2"
    assert second_grant.fencing_token == 2
    assert second_grant.lease_expires_at == clock() + timedelta(seconds=30)

    status = store.get("expired-lease-job")

    assert status.state is JobState.RUNNING


# ---------------------------------------------------------
# Lease renewal
# ---------------------------------------------------------

def test_renew_lease_extends_current_lease(store, clock):
    from datetime import timedelta

    from apr.jobs.store import ClaimGrant

    store.create("renew-job")

    original_grant = store.claim(
        "renew-job",
        worker_id="worker-1",
        lease_seconds=30,
    )

    clock.advance(10)

    renewed_grant = store.renew_lease(
        "renew-job",
        fencing_token=original_grant.fencing_token,
        lease_seconds=30,
    )

    assert isinstance(renewed_grant, ClaimGrant)
    assert renewed_grant.job_id == "renew-job"
    assert renewed_grant.worker_id == "worker-1"
    assert renewed_grant.fencing_token == 1
    assert renewed_grant.lease_expires_at == clock() + timedelta(seconds=30)


def test_renew_lease_fails_after_expiration(store, clock):
    from apr.jobs.store import LeaseExpiredError

    store.create("expired-renew-job")

    grant = store.claim(
        "expired-renew-job",
        worker_id="worker-1",
        lease_seconds=30,
    )

    clock.advance(30)

    with pytest.raises(LeaseExpiredError):
        store.renew_lease(
            "expired-renew-job",
            fencing_token=grant.fencing_token,
            lease_seconds=30,
        )


def test_renew_lease_rejects_stale_worker(store, clock):
    from apr.jobs.store import StaleClaimError

    store.create("stale-renew-job")

    first_grant = store.claim(
        "stale-renew-job",
        worker_id="worker-1",
        lease_seconds=30,
    )

    clock.advance(30)

    second_grant = store.claim(
        "stale-renew-job",
        worker_id="worker-2",
        lease_seconds=30,
    )

    assert second_grant is not None
    assert second_grant.fencing_token == first_grant.fencing_token + 1

    with pytest.raises(StaleClaimError):
        store.renew_lease(
            "stale-renew-job",
            fencing_token=first_grant.fencing_token,
            lease_seconds=30,
        )


@pytest.mark.parametrize(
    "lease_seconds, expected_error",
    [
        (0, ValueError),
        (-10, ValueError),
        (True, TypeError),
        (float("inf"), ValueError),
        (float("nan"), ValueError),
    ],
)
def test_renew_lease_rejects_invalid_lease_seconds(
    store,
    lease_seconds,
    expected_error,
):
    store.create("invalid-renew-job")

    grant = store.claim(
        "invalid-renew-job",
        worker_id="worker-1",
        lease_seconds=30,
    )

    with pytest.raises(expected_error):
        store.renew_lease(
            "invalid-renew-job",
            fencing_token=grant.fencing_token,
            lease_seconds=lease_seconds,
        )


@pytest.mark.parametrize(
    "fencing_token, expected_error",
    [
        (0, ValueError),
        (-1, ValueError),
        (True, TypeError),
        (1.5, TypeError),
    ],
)
def test_renew_lease_rejects_invalid_fencing_token(
    store,
    fencing_token,
    expected_error,
):
    store.create("invalid-token-job")

    with pytest.raises(expected_error):
        store.renew_lease(
            "invalid-token-job",
            fencing_token=fencing_token,
            lease_seconds=30,
        )


def test_renew_lease_raises_when_job_does_not_exist(store):
    with pytest.raises(JobNotFoundError):
        store.renew_lease(
            "missing-job",
            fencing_token=1,
            lease_seconds=30,
        )


# ---------------------------------------------------------
# Set current stage
# ---------------------------------------------------------

def test_set_current_stage_updates_job(store):
    store.create("stage-job")

    grant = store.claim(
        "stage-job",
        worker_id="worker-1",
        lease_seconds=30,
    )

    status = store.set_current_stage(
        "stage-job",
        fencing_token=grant.fencing_token,
        stage_id="CONTEXT_RETRIEVAL",
    )

    assert status.job_id == "stage-job"
    assert status.state is JobState.RUNNING
    assert status.current_stage == "CONTEXT_RETRIEVAL"
    assert status.last_completed_stage is None


def test_set_current_stage_allows_expired_lease_without_new_claim(store, clock):
    store.create("expired-stage-job")

    grant = store.claim(
        "expired-stage-job",
        worker_id="worker-1",
        lease_seconds=30,
    )

    assert grant is not None

    # The lease expires, but no other worker claims the job.
    clock.advance(30)

    status = store.set_current_stage(
        "expired-stage-job",
        fencing_token=grant.fencing_token,
        stage_id="CONTEXT_RETRIEVAL",
    )

    assert status.state is JobState.RUNNING
    assert status.current_stage == "CONTEXT_RETRIEVAL"
    assert status.last_completed_stage is None


def test_set_current_stage_rejects_stale_worker(store, clock):
    from apr.jobs.store import StaleClaimError

    store.create("stale-stage-job")

    first_grant = store.claim(
        "stale-stage-job",
        worker_id="worker-1",
        lease_seconds=30,
    )

    clock.advance(30)

    second_grant = store.claim(
        "stale-stage-job",
        worker_id="worker-2",
        lease_seconds=30,
    )

    assert second_grant is not None
    assert second_grant.fencing_token == first_grant.fencing_token + 1

    with pytest.raises(StaleClaimError):
        store.set_current_stage(
            "stale-stage-job",
            fencing_token=first_grant.fencing_token,
            stage_id="CONTEXT_RETRIEVAL",
        )


@pytest.mark.parametrize(
    "stage_id, expected_error",
    [
        ("", ValueError),
        (None, TypeError),
        (123, TypeError),
        (True, TypeError),
    ],
)
def test_set_current_stage_rejects_invalid_stage_id(
    store,
    stage_id,
    expected_error,
):
    store.create("invalid-stage-job")

    grant = store.claim(
        "invalid-stage-job",
        worker_id="worker-1",
        lease_seconds=30,
    )

    with pytest.raises(expected_error):
        store.set_current_stage(
            "invalid-stage-job",
            fencing_token=grant.fencing_token,
            stage_id=stage_id,
        )


@pytest.mark.parametrize(
    "fencing_token, expected_error",
    [
        (0, ValueError),
        (-1, ValueError),
        (True, TypeError),
        (1.5, TypeError),
    ],
)
def test_set_current_stage_rejects_invalid_fencing_token(
    store,
    fencing_token,
    expected_error,
):
    store.create("invalid-stage-token-job")

    with pytest.raises(expected_error):
        store.set_current_stage(
            "invalid-stage-token-job",
            fencing_token=fencing_token,
            stage_id="CONTEXT_RETRIEVAL",
        )


def test_set_current_stage_raises_when_job_does_not_exist(store):
    with pytest.raises(JobNotFoundError):
        store.set_current_stage(
            "missing-stage-job",
            fencing_token=1,
            stage_id="CONTEXT_RETRIEVAL",
        )


# ---------------------------------------------------------
# Mark stage completed
# ---------------------------------------------------------

def test_mark_stage_completed_updates_job(store):
    store.create("stage-completion-job")

    grant = store.claim(
        "stage-completion-job",
        worker_id="worker-1",
        lease_seconds=30,
    )

    assert grant is not None

    store.set_current_stage(
        "stage-completion-job",
        fencing_token=grant.fencing_token,
        stage_id="CONTEXT_RETRIEVAL",
    )

    status = store.mark_stage_completed(
        "stage-completion-job",
        fencing_token=grant.fencing_token,
        stage_id="CONTEXT_RETRIEVAL",
    )

    assert status.state is JobState.RUNNING
    assert status.current_stage is None
    assert status.last_completed_stage == "CONTEXT_RETRIEVAL"


def test_mark_stage_completed_rejects_different_stage(store):
    from apr.jobs.store import InvalidTransitionError

    store.create("wrong-stage-job")

    grant = store.claim(
        "wrong-stage-job",
        worker_id="worker-1",
        lease_seconds=30,
    )

    assert grant is not None

    store.set_current_stage(
        "wrong-stage-job",
        fencing_token=grant.fencing_token,
        stage_id="CONTEXT_RETRIEVAL",
    )

    with pytest.raises(InvalidTransitionError):
        store.mark_stage_completed(
            "wrong-stage-job",
            fencing_token=grant.fencing_token,
            stage_id="PATCH_GENERATION",
        )

    status = store.get("wrong-stage-job")

    assert status.current_stage == "CONTEXT_RETRIEVAL"
    assert status.last_completed_stage is None


def test_mark_stage_completed_allows_expired_lease_without_new_claim(store, clock):
    store.create("expired-completion-job")

    grant = store.claim(
        "expired-completion-job",
        worker_id="worker-1",
        lease_seconds=30,
    )

    assert grant is not None

    store.set_current_stage(
        "expired-completion-job",
        fencing_token=grant.fencing_token,
        stage_id="CONTEXT_RETRIEVAL",
    )

    # The lease expires, but no other worker claims the job.
    clock.advance(30)

    status = store.mark_stage_completed(
        "expired-completion-job",
        fencing_token=grant.fencing_token,
        stage_id="CONTEXT_RETRIEVAL",
    )

    assert status.state is JobState.RUNNING
    assert status.current_stage is None
    assert status.last_completed_stage == "CONTEXT_RETRIEVAL"


def test_mark_stage_completed_rejects_stale_worker(store, clock):
    from apr.jobs.store import StaleClaimError

    store.create("stale-completion-job")

    first_grant = store.claim(
        "stale-completion-job",
        worker_id="worker-1",
        lease_seconds=30,
    )

    assert first_grant is not None

    store.set_current_stage(
        "stale-completion-job",
        fencing_token=first_grant.fencing_token,
        stage_id="CONTEXT_RETRIEVAL",
    )

    clock.advance(30)

    second_grant = store.claim(
        "stale-completion-job",
        worker_id="worker-2",
        lease_seconds=30,
    )

    assert second_grant is not None
    assert second_grant.fencing_token == first_grant.fencing_token + 1

    with pytest.raises(StaleClaimError):
        store.mark_stage_completed(
            "stale-completion-job",
            fencing_token=first_grant.fencing_token,
            stage_id="CONTEXT_RETRIEVAL",
        )

    status = store.get("stale-completion-job")

    assert status.current_stage == "CONTEXT_RETRIEVAL"
    assert status.last_completed_stage is None
