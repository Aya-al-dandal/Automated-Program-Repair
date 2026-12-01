import dataclasses
from datetime import datetime, timedelta, timezone

import pytest

from apr.contracts.errors import StageError
from apr.contracts.jobs import JobState, JobStatus, Verdict
from apr.jobs.store import (
    ClaimGrant,
    InvalidTransitionError,
    JobAlreadyExistsError,
    JobNotFoundError,
    JobRecord,
    JobStore,
    JobStoreError,
    LeaseExpiredError,
    StaleClaimError,
)

LEASE = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
ERROR = {"type": "PermanentStageError", "kind": "permanent", "message": "x"}


def pending(**overrides):
    values = {"job_id": "job-1", "state": JobState.PENDING}
    values.update(overrides)
    return JobRecord(**values)


def running(**overrides):
    values = {
        "job_id": "job-1",
        "state": JobState.RUNNING,
        "fencing_token": 1,
        "worker_id": "worker-1",
        "lease_expires_at": LEASE,
    }
    values.update(overrides)
    return JobRecord(**values)


def grant(**overrides):
    values = {
        "job_id": "job-1",
        "worker_id": "worker-1",
        "fencing_token": 1,
        "lease_expires_at": LEASE,
    }
    values.update(overrides)
    return ClaimGrant(**values)


# ---- JobRecord: valid records ------------------------------------------


def test_pending_record_defaults():
    record = pending()

    assert record.fencing_token == 0
    assert record.worker_id is None
    assert record.lease_expires_at is None
    assert record.current_stage is None


def test_running_record_keeps_its_claim():
    record = running(current_stage="S3")

    assert record.worker_id == "worker-1"
    assert record.lease_expires_at == LEASE
    assert record.fencing_token == 1
    assert record.current_stage == "S3"


@pytest.mark.parametrize(
    "verdict", [Verdict.PLAUSIBLE, Verdict.REJECTED, Verdict.NEEDS_REVIEW]
)
def test_every_verdict_gives_a_completed_record(verdict):
    record = JobRecord(
        job_id="job-1",
        state=JobState.COMPLETED,
        fencing_token=2,
        verdict=verdict,
    )

    assert record.state is JobState.COMPLETED


def test_failed_record_needs_an_error():
    record = JobRecord(
        job_id="job-1", state=JobState.FAILED, fencing_token=1, error=ERROR
    )

    assert record.error == ERROR


def test_record_is_immutable():
    with pytest.raises(dataclasses.FrozenInstanceError):
        pending().state = JobState.RUNNING


def test_record_error_is_copied_and_read_only():
    source = dict(ERROR)
    record = JobRecord(
        job_id="job-1", state=JobState.FAILED, fencing_token=1, error=source
    )

    source["message"] = "changed"

    assert record.error["message"] == "x"
    with pytest.raises(TypeError):
        record.error["message"] = "again"


# ---- JobRecord: to_status ----------------------------------------------


def test_to_status_gives_the_public_view_without_claim_details():
    record = running(current_stage="S3", last_completed_stage="S2")

    status = record.to_status()

    assert status == JobStatus(
        job_id="job-1",
        state=JobState.RUNNING,
        current_stage="S3",
        last_completed_stage="S2",
    )
    assert "fencing_token" not in status.to_dict()
    assert "lease_expires_at" not in status.to_dict()


# ---- JobRecord: rules inherited from JobStatus -------------------------


def test_completed_record_without_verdict_is_rejected():
    with pytest.raises(ValueError):
        JobRecord(job_id="job-1", state=JobState.COMPLETED, fencing_token=1)


def test_verdict_on_a_running_record_is_rejected():
    with pytest.raises(ValueError):
        running(verdict=Verdict.PLAUSIBLE)


def test_failed_record_without_error_is_rejected():
    with pytest.raises(ValueError):
        JobRecord(job_id="job-1", state=JobState.FAILED, fencing_token=1)


def test_error_on_a_pending_record_is_rejected():
    with pytest.raises(ValueError):
        pending(error=ERROR)


def test_state_must_be_a_job_state():
    with pytest.raises(TypeError):
        JobRecord(job_id="job-1", state="PENDING")


# ---- JobRecord: fencing token ------------------------------------------


@pytest.mark.parametrize("token", [1.5, "1", None, True, False])
def test_record_rejects_a_token_that_is_not_an_integer(token):
    with pytest.raises(TypeError):
        pending(fencing_token=token)


def test_record_rejects_a_negative_token():
    with pytest.raises(ValueError):
        pending(fencing_token=-1)


def test_running_record_needs_a_token_of_at_least_one():
    with pytest.raises(ValueError):
        running(fencing_token=0)


# ---- JobRecord: worker and lease ---------------------------------------


def test_worker_without_lease_is_rejected():
    with pytest.raises(ValueError):
        running(lease_expires_at=None)


def test_lease_without_worker_is_rejected():
    with pytest.raises(ValueError):
        running(worker_id=None)


def test_running_record_needs_a_worker_and_a_lease():
    with pytest.raises(ValueError):
        JobRecord(job_id="job-1", state=JobState.RUNNING, fencing_token=1)


def test_pending_record_cannot_hold_a_lease():
    with pytest.raises(ValueError):
        pending(worker_id="worker-1", lease_expires_at=LEASE)


def test_completed_record_cannot_hold_a_lease():
    with pytest.raises(ValueError):
        JobRecord(
            job_id="job-1",
            state=JobState.COMPLETED,
            fencing_token=1,
            verdict=Verdict.PLAUSIBLE,
            worker_id="worker-1",
            lease_expires_at=LEASE,
        )


def test_record_rejects_an_empty_worker_id():
    with pytest.raises(ValueError):
        running(worker_id="")


def test_record_rejects_a_worker_id_that_is_not_a_string():
    with pytest.raises(TypeError):
        running(worker_id=1)


def test_record_rejects_a_naive_lease_time():
    with pytest.raises(ValueError):
        running(lease_expires_at=datetime(2026, 12, 1, 12, 0))


def test_record_rejects_a_lease_time_that_is_not_utc():
    other = timezone(timedelta(hours=4))

    with pytest.raises(ValueError):
        running(lease_expires_at=datetime(2026, 12, 1, 12, 0, tzinfo=other))


def test_record_rejects_a_lease_time_that_is_not_a_datetime():
    with pytest.raises(TypeError):
        running(lease_expires_at="2026-12-01T12:00:00+00:00")


# ---- ClaimGrant --------------------------------------------------------


def test_grant_keeps_its_values():
    value = grant()

    assert value.job_id == "job-1"
    assert value.worker_id == "worker-1"
    assert value.fencing_token == 1
    assert value.lease_expires_at == LEASE


def test_grant_is_immutable():
    with pytest.raises(dataclasses.FrozenInstanceError):
        grant().fencing_token = 2


def test_grant_needs_a_token_of_at_least_one():
    with pytest.raises(ValueError):
        grant(fencing_token=0)


@pytest.mark.parametrize("token", [1.5, "1", None, True])
def test_grant_rejects_a_token_that_is_not_an_integer(token):
    with pytest.raises(TypeError):
        grant(fencing_token=token)


@pytest.mark.parametrize("field", ["job_id", "worker_id"])
def test_grant_rejects_an_empty_identifier(field):
    with pytest.raises(ValueError):
        grant(**{field: ""})


@pytest.mark.parametrize("field", ["job_id", "worker_id"])
def test_grant_rejects_an_identifier_that_is_not_a_string(field):
    with pytest.raises(TypeError):
        grant(**{field: 1})


def test_grant_rejects_a_naive_lease_time():
    with pytest.raises(ValueError):
        grant(lease_expires_at=datetime(2026, 12, 1, 12, 0))


# ---- Errors ------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        JobNotFoundError,
        JobAlreadyExistsError,
        StaleClaimError,
        LeaseExpiredError,
        InvalidTransitionError,
    ],
)
def test_store_errors_share_one_base_class(error):
    assert issubclass(error, JobStoreError)


def test_store_errors_are_not_stage_errors():
    assert not issubclass(JobStoreError, StageError)


# ---- JobStore interface ------------------------------------------------


class _ConformingStore:
    """A minimal test-only object that has every JobStore method."""

    def create(self, job_id):
        raise NotImplementedError

    def get(self, job_id):
        raise NotImplementedError

    def claim(self, job_id, *, worker_id, lease_seconds):
        raise NotImplementedError

    def renew_lease(self, job_id, *, fencing_token, lease_seconds):
        raise NotImplementedError

    def set_current_stage(self, job_id, *, fencing_token, stage_id):
        raise NotImplementedError

    def mark_stage_completed(self, job_id, *, fencing_token, stage_id):
        raise NotImplementedError

    def complete(self, job_id, *, fencing_token, verdict):
        raise NotImplementedError

    def fail(self, job_id, *, fencing_token, error):
        raise NotImplementedError


class _MissingFail:
    create = get = claim = renew_lease = lambda self, *a, **k: None
    set_current_stage = mark_stage_completed = complete = create


def test_object_with_all_methods_is_a_job_store():
    assert isinstance(_ConformingStore(), JobStore)


def test_object_without_fail_is_not_a_job_store():
    assert not isinstance(_MissingFail(), JobStore)


def test_unrelated_object_is_not_a_job_store():
    assert not isinstance(object(), JobStore)
