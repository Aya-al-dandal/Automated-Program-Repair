import pytest
from apr.jobs.store import StaleClaimError
from apr.jobs.store import InvalidTransitionError
from apr.contracts.jobs import JobState, Verdict


@pytest.mark.parametrize(
    "verdict",
    [Verdict.PLAUSIBLE, Verdict.REJECTED, Verdict.NEEDS_REVIEW],
)
def test_complete_finishes_the_job_with_the_verdict(store, verdict):
    store.create("job-1")
    grant = store.claim("job-1", worker_id="worker-1", lease_seconds=60)

    status = store.complete(
        "job-1",
        fencing_token=grant.fencing_token,
        verdict=verdict,
    )

    assert status.job_id == "job-1"
    assert status.state is JobState.COMPLETED
    assert status.verdict is verdict
    assert status.error is None
def test_complete_rejects_a_stale_fencing_token(store, clock):
    store.create("job-1")

    old_grant = store.claim("job-1", worker_id="worker-1", lease_seconds=30)

    clock.advance(30)

    new_grant = store.claim("job-1", worker_id="worker-2", lease_seconds=30)

    assert new_grant is not None
    assert new_grant.fencing_token == old_grant.fencing_token + 1

    with pytest.raises(StaleClaimError):
        store.complete(
            "job-1",
            fencing_token=old_grant.fencing_token,
            verdict=Verdict.PLAUSIBLE,
        )

    status = store.get("job-1")

    assert status.state is JobState.RUNNING
    assert status.verdict is None 
def test_complete_rejects_a_job_that_is_already_completed(store):
    store.create("job-1")

    grant = store.claim("job-1", worker_id="worker-1", lease_seconds=60)

    store.complete(
        "job-1",
        fencing_token=grant.fencing_token,
        verdict=Verdict.PLAUSIBLE,
    )

    with pytest.raises(InvalidTransitionError):
        store.complete(
            "job-1",
            fencing_token=grant.fencing_token,
            verdict=Verdict.REJECTED,
        )

    status = store.get("job-1")

    assert status.state is JobState.COMPLETED
    assert status.verdict is Verdict.PLAUSIBLE
def test_complete_rejects_a_job_with_an_active_stage(store):
    store.create("job-1")

    grant = store.claim(
        "job-1",
        worker_id="worker-1",
        lease_seconds=60,
    )

    store.set_current_stage(
        "job-1",
        fencing_token=grant.fencing_token,
        stage_id="CONTEXT_RETRIEVAL",
    )

    with pytest.raises(InvalidTransitionError):
        store.complete(
            "job-1",
            fencing_token=grant.fencing_token,
            verdict=Verdict.PLAUSIBLE,
        )

    status = store.get("job-1")

    assert status.state is JobState.RUNNING
    assert status.current_stage == "CONTEXT_RETRIEVAL"
    assert status.verdict is None
def test_fail_marks_job_as_failed_and_saves_error(store):
    store.create("job-1")

    grant = store.claim(
        "job-1",
        worker_id="worker-1",
        lease_seconds=60,
    )

    error = {
        "type": "RuntimeError",
        "message": "Repair execution failed",
    }

    status = store.fail(
        "job-1",
        fencing_token=grant.fencing_token,
        error=error,
    )

    assert status.job_id == "job-1"
    assert status.state is JobState.FAILED
    assert status.error == error
    assert status.verdict is None
def test_complete_allows_expired_lease_without_new_claim(store, clock):
    store.create("expired-completion-job")

    grant = store.claim(
        "expired-completion-job",
        worker_id="worker-1",
        lease_seconds=30,
    )

    assert grant is not None

    # The lease expires, but no other worker claims the job.
    clock.advance(30)

    status = store.complete(
        "expired-completion-job",
        fencing_token=grant.fencing_token,
        verdict=Verdict.PLAUSIBLE,
    )

    assert status.state is JobState.COMPLETED
    assert status.verdict is Verdict.PLAUSIBLE

def test_fail_allows_expired_lease_without_new_claim(store, clock):
    store.create("expired-failure-job")

    grant = store.claim(
        "expired-failure-job",
        worker_id="worker-1",
        lease_seconds=30,
    )

    assert grant is not None

    # The lease expires, but no other worker claims the job.
    clock.advance(30)

    status = store.fail(
        "expired-failure-job",
        fencing_token=grant.fencing_token,
        error={"type": "PermanentStageError", "kind": "permanent"},
    )

    assert status.state is JobState.FAILED
    assert dict(status.error) == {
        "type": "PermanentStageError",
        "kind": "permanent",
    }


def test_fail_rejects_a_stale_fencing_token_and_leaves_the_job_unchanged(
    store, clock
):
    store.create("taken-over-job")

    first = store.claim("taken-over-job", worker_id="worker-1", lease_seconds=30)
    assert first is not None

    # The lease expires and a second worker takes the job over.
    clock.advance(30)
    second = store.claim("taken-over-job", worker_id="worker-2", lease_seconds=30)
    assert second is not None
    assert second.fencing_token == first.fencing_token + 1

    store.set_current_stage(
        "taken-over-job",
        fencing_token=second.fencing_token,
        stage_id="S9",
    )
    before = store.get("taken-over-job")

    with pytest.raises(StaleClaimError):
        store.fail(
            "taken-over-job",
            fencing_token=first.fencing_token,
            error={"type": "PermanentStageError", "kind": "permanent"},
        )

    after = store.get("taken-over-job")

    assert after == before
    assert after.state is JobState.RUNNING
    assert after.current_stage == "S9"
    assert after.error is None

    # The new worker still owns the job and can finish it.
    failed = store.fail(
        "taken-over-job",
        fencing_token=second.fencing_token,
        error={"type": "PermanentStageError", "kind": "permanent"},
    )
    assert failed.state is JobState.FAILED
