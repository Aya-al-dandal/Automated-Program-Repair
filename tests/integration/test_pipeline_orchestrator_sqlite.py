"""The Pipeline Orchestrator working against a real SQLiteJobStore."""

from __future__ import annotations

import pytest

from apr.contracts.errors import PermanentStageError
from apr.contracts.jobs import JobState, Verdict
from apr.contracts.stages import StageResult
from apr.jobs.store import StaleClaimError
from apr.orchestration import PipelineOrchestrator
from apr.orchestration.definition import PipelineDefinition, StageDefinition


class RecordingStage:
    """Stage that records that it ran and returns an empty result."""

    def __init__(self, stage_id, events):
        self.stage_id = stage_id
        self.events = events

    def run(self, context):
        self.events.append(self.stage_id)
        return StageResult()


class FailingStage:
    """Stage that fails with the given error."""

    def __init__(self, error):
        self.error = error

    def run(self, context):
        raise self.error


def test_successful_run_records_progress_in_the_store(store):
    events = []
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="S9"),
            StageDefinition(stage_id="S10", dependencies=("S9",)),
        ),
    )
    store.create("job-1")

    PipelineOrchestrator(
        stages={
            "S9": RecordingStage("S9", events),
            "S10": RecordingStage("S10", events),
        },
        definition=definition,
        job_store=store,
        lease_seconds=60,
    ).run(job_id="job-1", worker_id="worker-1")

    status = store.get("job-1")

    assert events == ["S9", "S10"]
    assert status.state is JobState.RUNNING
    assert status.last_completed_stage == "S10"
    assert status.current_stage is None
    assert status.verdict is None
    assert status.error is None


def test_permanent_failure_marks_the_job_failed_in_the_store(store):
    events = []
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="S9"),
            StageDefinition(stage_id="S10", dependencies=("S9",)),
            StageDefinition(stage_id="S11", dependencies=("S10",)),
        ),
    )
    store.create("job-1")

    PipelineOrchestrator(
        stages={
            "S9": RecordingStage("S9", events),
            "S10": FailingStage(PermanentStageError("repository is missing")),
            "S11": RecordingStage("S11", events),
        },
        definition=definition,
        job_store=store,
        lease_seconds=60,
    ).run(job_id="job-1", worker_id="worker-1")

    status = store.get("job-1")

    assert events == ["S9"]
    assert status.state is JobState.FAILED
    assert dict(status.error) == {
        "type": "PermanentStageError",
        "kind": "permanent",
        "message": "repository is missing",
        "stage_id": "S10",
    }
    assert status.current_stage == "S10"
    assert status.last_completed_stage == "S9"
    assert status.verdict is None


class StageThatLosesTheJob:
    """Stage whose lease runs out while it works and another worker takes over."""

    def __init__(self, store, clock, events):
        self.store = store
        self.clock = clock
        self.events = events
        self.second_grant = None

    def run(self, context):
        self.events.append("A")
        self.clock.advance(61)
        self.second_grant = self.store.claim(
            context.job_id, worker_id="worker-2", lease_seconds=60
        )
        return StageResult()


def test_worker_that_lost_the_job_is_rejected_and_does_not_corrupt_it(
    store, clock
):
    events = []
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="A"),
            StageDefinition(stage_id="B", dependencies=("A",)),
        ),
    )
    store.create("job-1")
    stage_a = StageThatLosesTheJob(store, clock, events)

    orchestrator = PipelineOrchestrator(
        stages={"A": stage_a, "B": RecordingStage("B", events)},
        definition=definition,
        job_store=store,
        lease_seconds=60,
    )

    with pytest.raises(StaleClaimError):
        orchestrator.run(job_id="job-1", worker_id="worker-1")

    # The second worker holds the job with a newer token.
    assert stage_a.second_grant is not None
    assert stage_a.second_grant.worker_id == "worker-2"
    assert stage_a.second_grant.fencing_token == 2

    # B never ran, and the old worker changed nothing.
    status = store.get("job-1")
    assert events == ["A"]
    assert status.state is JobState.RUNNING
    assert status.current_stage == "A"
    assert status.last_completed_stage is None
    assert status.error is None

    # The new worker can carry on with its own token.
    resumed = store.set_current_stage(
        "job-1", fencing_token=stage_a.second_grant.fencing_token, stage_id="A"
    )
    assert resumed.state is JobState.RUNNING


class VerdictStage:
    """Final stage that returns the given verdict."""

    def __init__(self, verdict):
        self.verdict = verdict

    def run(self, context):
        return StageResult(verdict=self.verdict)


def _run_with_verdict(store, verdict):
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="S9"),
            StageDefinition(stage_id="S10", dependencies=("S9",)),
        ),
    )
    store.create("job-1")

    PipelineOrchestrator(
        stages={
            "S9": RecordingStage("S9", []),
            "S10": VerdictStage(verdict),
        },
        definition=definition,
        job_store=store,
        lease_seconds=60,
        verdict_stage_id="S10",
    ).run(job_id="job-1", worker_id="worker-1")

    return store.get("job-1")


def test_full_run_completes_the_job_with_the_verdict_in_the_store(store):
    status = _run_with_verdict(store, Verdict.PLAUSIBLE)

    assert status.state is JobState.COMPLETED
    assert status.verdict is Verdict.PLAUSIBLE
    assert status.current_stage is None
    assert status.last_completed_stage == "S10"
    assert status.error is None


@pytest.mark.parametrize("verdict", [Verdict.REJECTED, Verdict.NEEDS_REVIEW])
def test_a_negative_verdict_still_ends_completed_not_failed(store, verdict):
    status = _run_with_verdict(store, verdict)

    assert status.state is JobState.COMPLETED
    assert status.verdict is verdict
    assert status.error is None
