
from datetime import datetime, timezone
from unittest.mock import Mock

from apr.contracts.artefacts import ArtefactRef
from apr.contracts.stages import StageResult
from apr.jobs.store import ClaimGrant, JobStore
from apr.orchestration import PipelineOrchestrator
from apr.orchestration.definition import (
    PipelineDefinition,
    StageDefinition,
)


class RecordingStage:
    """Stage بسيطة تسجل تشغيلها والسياق الذي استلمته."""

    def __init__(self, stage_id, events, result):
        self.stage_id = stage_id
        self.events = events
        self.result = result
        self.received_context = None

    def run(self, context):
        self.events.append(self.stage_id)
        self.received_context = context
        return self.result


def test_orchestrator_runs_stages_in_order_and_passes_previous_outputs():
    # Arrange: تجهيز بيانات الاختبار

    job_id = "job-1"
    worker_id = "worker-1"
    lease_seconds = 60
    events = []

    localization_ref = ArtefactRef(
        job_id=job_id,
        stage_id="S9",
        name="localization_results",
        iteration=0,
        uri="artifacts/job-1/S9/localization_results.json",
        media_type="application/json",
    )

    s9 = RecordingStage(
        stage_id="S9",
        events=events,
        result=StageResult(outputs=(localization_ref,)),
    )

    s10 = RecordingStage(
        stage_id="S10",
        events=events,
        result=StageResult(),
    )

    job_store = Mock(spec=JobStore)

    job_store.claim.return_value = ClaimGrant(
        job_id=job_id,
        worker_id=worker_id,
        fencing_token=1,
        lease_expires_at=datetime(
            2026, 12, 1, 12, 0, tzinfo=timezone.utc
        ),
    )

    # S10 is declared before S9, so the execution order cannot be
    # read off the declaration order; it must come from the dependencies.
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="S10", dependencies=("S9",)),
            StageDefinition(stage_id="S9"),
        ),
    )

    orchestrator = PipelineOrchestrator(
        stages={
            "S9": s9,
            "S10": s10,
        },
        definition=definition,
        job_store=job_store,
        lease_seconds=lease_seconds,
    )

    # Act: تشغيل الـ Pipeline

    orchestrator.run(
        job_id=job_id,
        worker_id=worker_id,
    )

    # Assert: التحقق من السلوك المتوقع

    assert events == ["S9", "S10"]

    assert s10.received_context is not None

    assert s10.received_context.inputs == {
        "S9.localization_results": localization_ref
    }

    job_store.claim.assert_called_once_with(
        job_id,
        worker_id=worker_id,
        lease_seconds=lease_seconds,
    )
