"""The Pipeline Orchestrator working against a real SQLiteJobStore."""

from __future__ import annotations

from apr.contracts.errors import PermanentStageError
from apr.contracts.jobs import JobState
from apr.contracts.stages import StageResult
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
