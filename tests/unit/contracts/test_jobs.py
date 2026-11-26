
import dataclasses
import json

import pytest

from apr.contracts.jobs import JobState, JobStatus, Verdict


ERROR = {
    "type": "PermanentStageError",
    "kind": "permanent",
    "message": "bad input",
}


# JobState tests

def test_job_states_have_expected_values():
    assert JobState.PENDING == "PENDING"
    assert JobState.RUNNING == "RUNNING"
    assert JobState.COMPLETED == "COMPLETED"
    assert JobState.FAILED == "FAILED"


def test_only_completed_and_failed_are_final_states():
    assert JobState.PENDING.is_final is False
    assert JobState.RUNNING.is_final is False
    assert JobState.COMPLETED.is_final is True
    assert JobState.FAILED.is_final is True


# Verdict tests

def test_verdicts_have_expected_values():
    assert Verdict.PLAUSIBLE == "PLAUSIBLE"
    assert Verdict.REJECTED == "REJECTED"
    assert Verdict.NEEDS_REVIEW == "NEEDS_REVIEW"


# JobStatus construction tests

def test_pending_job_status():
    status = JobStatus("job-1", JobState.PENDING)

    assert status.job_id == "job-1"
    assert status.state is JobState.PENDING
    assert status.verdict is None
    assert status.error is None


def test_running_job_status():
    status = JobStatus(
        "job-1",
        JobState.RUNNING,
        current_stage="S10",
        last_completed_stage="S9",
    )

    assert status.state is JobState.RUNNING
    assert status.current_stage == "S10"
    assert status.last_completed_stage == "S9"


def test_completed_job_requires_verdict():
    with pytest.raises(ValueError):
        JobStatus("job-1", JobState.COMPLETED)


def test_rejected_is_a_valid_completed_verdict():
    status = JobStatus(
        "job-1",
        JobState.COMPLETED,
        verdict=Verdict.REJECTED,
    )

    assert status.state is JobState.COMPLETED
    assert status.verdict is Verdict.REJECTED


def test_failed_job_requires_error():
    with pytest.raises(ValueError):
        JobStatus("job-1", JobState.FAILED)


def test_verdict_is_allowed_only_for_completed_jobs():
    with pytest.raises(ValueError):
        JobStatus(
            "job-1",
            JobState.RUNNING,
            verdict=Verdict.PLAUSIBLE,
        )


def test_error_is_allowed_only_for_failed_jobs():
    with pytest.raises(ValueError):
        JobStatus(
            "job-1",
            JobState.PENDING,
            error=ERROR,
        )


def test_job_status_is_immutable():
    status = JobStatus("job-1", JobState.PENDING)

    with pytest.raises(dataclasses.FrozenInstanceError):
        status.state = JobState.RUNNING


# Serialization tests

@pytest.mark.parametrize(
    "status",
    [
        JobStatus("job-1", JobState.PENDING),
        JobStatus("job-2", JobState.RUNNING, current_stage="S10"),
        JobStatus(
            "job-3",
            JobState.COMPLETED,
            verdict=Verdict.PLAUSIBLE,
        ),
        JobStatus(
            "job-4",
            JobState.FAILED,
            error=ERROR,
        ),
    ],
)
def test_job_status_round_trip(status):
    encoded = json.dumps(status.to_dict())
    decoded = json.loads(encoded)

    restored = JobStatus.from_dict(decoded)

    assert restored == status


def test_from_dict_rejects_unknown_state():
    data = {
        "job_id": "job-1",
        "state": "UNKNOWN",
    }

    with pytest.raises(ValueError):
        JobStatus.from_dict(data)


# Additional validation tests

def test_job_status_rejects_invalid_job_id():
    with pytest.raises(TypeError):
        JobStatus("", JobState.PENDING)


def test_job_status_rejects_string_instead_of_job_state():
    with pytest.raises(TypeError):
        JobStatus("job-1", "RUNNING")


def test_job_status_rejects_invalid_verdict_type():
    with pytest.raises(TypeError):
        JobStatus(
            "job-1",
            JobState.COMPLETED,
            verdict="PLAUSIBLE",
        )


def test_error_mapping_cannot_be_modified():
    status = JobStatus(
        "job-1",
        JobState.FAILED,
        error=ERROR,
    )

    with pytest.raises(TypeError):
        status.error["message"] = "changed"


def test_error_source_changes_do_not_affect_job_status():
    original_error = dict(ERROR)

    status = JobStatus(
        "job-1",
        JobState.FAILED,
        error=original_error,
    )

    original_error["message"] = "changed"

    assert status.error["message"] == "bad input"


def test_error_mapping_is_still_json_serializable():
    status = JobStatus(
        "job-1",
        JobState.FAILED,
        error=ERROR,
    )

    encoded = json.dumps(status.to_dict())

    assert "bad input" in encoded
