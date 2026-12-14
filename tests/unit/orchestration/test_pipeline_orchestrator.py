from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from apr.contracts.artefacts import ArtefactRef
from apr.contracts.jobs import Verdict
from apr.contracts.errors import PermanentStageError, TransientStageError
from apr.contracts.stages import StageResult
from apr.jobs.store import (
    ClaimGrant,
    InvalidTransitionError,
    JobNotFoundError,
    JobStore,
    LeaseExpiredError,
    StaleClaimError,
)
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


def _ref(job_id, stage_id, name):
    return ArtefactRef(
        job_id=job_id,
        stage_id=stage_id,
        name=name,
        iteration=0,
        uri=f"artifacts/{job_id}/{stage_id}/{name}.json",
        media_type="application/json",
    )


def _run_pipeline(definition, outputs_by_stage):
    """Run a pipeline whose stages each emit one artefact; return the stages."""
    job_id = "job-1"
    events = []
    stages = {
        stage_id: RecordingStage(
            stage_id=stage_id,
            events=events,
            result=StageResult(
                outputs=tuple(
                    _ref(job_id, stage_id, name)
                    for name in ((names,) if isinstance(names, str) else names)
                )
            ),
        )
        for stage_id, names in outputs_by_stage.items()
    }

    job_store = Mock(spec=JobStore)
    job_store.claim.return_value = ClaimGrant(
        job_id=job_id,
        worker_id="worker-1",
        fencing_token=1,
        lease_expires_at=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
    )

    PipelineOrchestrator(
        stages=stages,
        definition=definition,
        job_store=job_store,
        lease_seconds=60,
    ).run(job_id=job_id, worker_id="worker-1")

    return stages


def test_stage_receives_only_outputs_of_its_declared_dependencies():
    # A runs first but C does not declare it, so C must not see it.
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="A"),
            StageDefinition(stage_id="B"),
            StageDefinition(stage_id="C", dependencies=("B",)),
        ),
    )

    stages = _run_pipeline(definition, {"A": "a_out", "B": "b_out", "C": "c_out"})

    assert stages["C"].received_context.inputs == {
        "B.b_out": _ref("job-1", "B", "b_out"),
    }


def test_stage_without_dependencies_receives_empty_inputs():
    # B runs after A, but declares no dependencies.
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="A"),
            StageDefinition(stage_id="B"),
        ),
    )

    stages = _run_pipeline(definition, {"A": "a_out", "B": "b_out"})

    assert stages["A"].received_context.inputs == {}
    assert stages["B"].received_context.inputs == {}


def test_stage_does_not_receive_outputs_of_indirect_ancestors():
    # A -> B -> C: C declares only B, so A's output must not reach C.
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="A"),
            StageDefinition(stage_id="B", dependencies=("A",)),
            StageDefinition(stage_id="C", dependencies=("B",)),
        ),
    )

    stages = _run_pipeline(definition, {"A": "a_out", "B": "b_out", "C": "c_out"})

    assert stages["B"].received_context.inputs == {
        "A.a_out": _ref("job-1", "A", "a_out"),
    }
    assert stages["C"].received_context.inputs == {
        "B.b_out": _ref("job-1", "B", "b_out"),
    }


def test_stage_receives_all_artefacts_of_a_dependency():
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="A"),
            StageDefinition(stage_id="B", dependencies=("A",)),
        ),
    )

    stages = _run_pipeline(definition, {"A": ("ast", "metadata"), "B": "b_out"})

    assert stages["B"].received_context.inputs == {
        "A.ast": _ref("job-1", "A", "ast"),
        "A.metadata": _ref("job-1", "A", "metadata"),
    }


def test_stage_receives_outputs_of_enabled_optional_dependency():
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="S2"),
            StageDefinition(stage_id="S7", dependencies=("S2",), optional=True),
            StageDefinition(
                stage_id="S8",
                dependencies=("S2",),
                optional_dependencies=("S7",),
            ),
        ),
        enabled_optional_stages=("S7",),
    )

    stages = _run_pipeline(
        definition, {"S2": "s2_out", "S7": "s7_out", "S8": "s8_out"}
    )

    assert stages["S8"].received_context.inputs == {
        "S2.s2_out": _ref("job-1", "S2", "s2_out"),
        "S7.s7_out": _ref("job-1", "S7", "s7_out"),
    }


def test_disabled_optional_stage_is_not_run_and_its_output_is_not_visible():
    # S7 is optional and NOT enabled, so it is not registered in `stages`
    # (registering it is rejected, see the mismatch tests below).
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="S2"),
            StageDefinition(stage_id="S7", dependencies=("S2",), optional=True),
            StageDefinition(
                stage_id="S8",
                dependencies=("S2",),
                optional_dependencies=("S7",),
            ),
        ),
    )

    stages = _run_pipeline(definition, {"S2": "s2_out", "S8": "s8_out"})

    assert set(stages) == {"S2", "S8"}
    assert stages["S2"].events == ["S2", "S8"]
    assert stages["S8"].received_context.inputs == {
        "S2.s2_out": _ref("job-1", "S2", "s2_out"),
    }


def _orchestrator(definition, stage_ids):
    events = []

    return PipelineOrchestrator(
        stages={
            stage_id: RecordingStage(stage_id, events, StageResult())
            for stage_id in stage_ids
        },
        definition=definition,
        job_store=Mock(spec=JobStore),
        lease_seconds=60,
    )


def test_orchestrator_rejects_missing_stage_implementation():
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="A"),
            StageDefinition(stage_id="B", dependencies=("A",)),
        ),
    )

    with pytest.raises(ValueError):
        _orchestrator(definition, ["A"])


def test_orchestrator_rejects_disabled_optional_stage_in_stages():
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="A"),
            StageDefinition(stage_id="B", dependencies=("A",), optional=True),
        ),
    )

    with pytest.raises(ValueError):
        _orchestrator(definition, ["A", "B"])


def test_orchestrator_rejects_stage_unknown_to_definition():
    definition = PipelineDefinition(stages=(StageDefinition(stage_id="A"),))

    with pytest.raises(ValueError):
        _orchestrator(definition, ["A", "Z"])


class RaisingStage:
    """Stage that fails with the given exception."""

    def __init__(self, error):
        self.error = error

    def run(self, context):
        raise self.error


def test_permanent_stage_error_fails_the_job_with_error_details():
    job_id = "job-1"
    definition = PipelineDefinition(stages=(StageDefinition(stage_id="S9"),))

    job_store = Mock(spec=JobStore)
    job_store.claim.return_value = ClaimGrant(
        job_id=job_id,
        worker_id="worker-1",
        fencing_token=7,
        lease_expires_at=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
    )

    orchestrator = PipelineOrchestrator(
        stages={"S9": RaisingStage(PermanentStageError("repository is missing"))},
        definition=definition,
        job_store=job_store,
        lease_seconds=60,
    )

    orchestrator.run(job_id=job_id, worker_id="worker-1")

    job_store.fail.assert_called_once_with(
        job_id,
        fencing_token=7,
        error={
            "type": "PermanentStageError",
            "kind": "permanent",
            "message": "repository is missing",
            "stage_id": "S9",
        },
    )


def test_unexpected_exception_fails_the_job_as_permanent_error():
    job_id = "job-1"
    definition = PipelineDefinition(stages=(StageDefinition(stage_id="S9"),))

    job_store = Mock(spec=JobStore)
    job_store.claim.return_value = ClaimGrant(
        job_id=job_id,
        worker_id="worker-1",
        fencing_token=7,
        lease_expires_at=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
    )

    orchestrator = PipelineOrchestrator(
        stages={"S9": RaisingStage(RuntimeError("unexpected failure"))},
        definition=definition,
        job_store=job_store,
        lease_seconds=60,
    )

    orchestrator.run(job_id=job_id, worker_id="worker-1")

    job_store.fail.assert_called_once_with(
        job_id,
        fencing_token=7,
        error={
            "type": "RuntimeError",
            "kind": "permanent",
            "message": "unexpected failure",
            "stage_id": "S9",
        },
    )


def test_transient_stage_error_is_reraised_without_failing_the_job():
    # Temporary behaviour: until the retry design exists, a transient error
    # leaves the job RUNNING and propagates to the caller unchanged.
    job_id = "job-1"
    events = []
    transient_error = TransientStageError("service unavailable")
    next_stage = RecordingStage("B", events, StageResult())
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="A"),
            StageDefinition(stage_id="B", dependencies=("A",)),
        ),
    )

    job_store = Mock(spec=JobStore)
    job_store.claim.return_value = ClaimGrant(
        job_id=job_id,
        worker_id="worker-1",
        fencing_token=7,
        lease_expires_at=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
    )

    orchestrator = PipelineOrchestrator(
        stages={"A": RaisingStage(transient_error), "B": next_stage},
        definition=definition,
        job_store=job_store,
        lease_seconds=60,
    )

    with pytest.raises(TransientStageError) as raised:
        orchestrator.run(job_id=job_id, worker_id="worker-1")

    assert raised.value is transient_error
    job_store.fail.assert_not_called()
    job_store.mark_stage_completed.assert_not_called()
    assert events == []


def test_later_stages_do_not_run_after_a_stage_fails_permanently():
    job_id = "job-1"
    events = []
    next_stage = RecordingStage("B", events, StageResult())
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="A"),
            StageDefinition(stage_id="B", dependencies=("A",)),
        ),
    )

    job_store = Mock(spec=JobStore)
    job_store.claim.return_value = ClaimGrant(
        job_id=job_id,
        worker_id="worker-1",
        fencing_token=7,
        lease_expires_at=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
    )

    orchestrator = PipelineOrchestrator(
        stages={
            "A": RaisingStage(PermanentStageError("boom")),
            "B": next_stage,
        },
        definition=definition,
        job_store=job_store,
        lease_seconds=60,
    )

    orchestrator.run(job_id=job_id, worker_id="worker-1")

    assert events == []
    assert next_stage.received_context is None
    job_store.fail.assert_called_once()
    assert job_store.fail.call_args.kwargs["error"]["stage_id"] == "A"


def test_independent_later_stage_does_not_run_after_a_permanent_failure():
    # B does not depend on A, so nothing but the failure handling can stop it.
    job_id = "job-1"
    events = []
    next_stage = RecordingStage("B", events, StageResult())
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="A"),
            StageDefinition(stage_id="B"),
        ),
    )

    job_store = Mock(spec=JobStore)
    job_store.claim.return_value = ClaimGrant(
        job_id=job_id,
        worker_id="worker-1",
        fencing_token=7,
        lease_expires_at=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
    )

    orchestrator = PipelineOrchestrator(
        stages={
            "A": RaisingStage(PermanentStageError("boom")),
            "B": next_stage,
        },
        definition=definition,
        job_store=job_store,
        lease_seconds=60,
    )

    orchestrator.run(job_id=job_id, worker_id="worker-1")

    assert events == []
    job_store.fail.assert_called_once()


def test_failed_stage_is_not_recorded_as_completed():
    job_id = "job-1"
    definition = PipelineDefinition(stages=(StageDefinition(stage_id="A"),))

    job_store = Mock(spec=JobStore)
    job_store.claim.return_value = ClaimGrant(
        job_id=job_id,
        worker_id="worker-1",
        fencing_token=7,
        lease_expires_at=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
    )

    orchestrator = PipelineOrchestrator(
        stages={"A": RaisingStage(PermanentStageError("boom"))},
        definition=definition,
        job_store=job_store,
        lease_seconds=60,
    )

    orchestrator.run(job_id=job_id, worker_id="worker-1")

    job_store.mark_stage_completed.assert_not_called()
    job_store.fail.assert_called_once()


class ReturningStage:
    """Stage that returns the given value as its result."""

    def __init__(self, value):
        self.value = value

    def run(self, context):
        return self.value


def test_result_that_is_not_a_stage_result_fails_the_job():
    job_id = "job-1"
    events = []
    next_stage = RecordingStage("S10", events, StageResult())
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="S9"),
            StageDefinition(stage_id="S10"),
        ),
    )

    job_store = Mock(spec=JobStore)
    job_store.claim.return_value = ClaimGrant(
        job_id=job_id,
        worker_id="worker-1",
        fencing_token=7,
        lease_expires_at=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
    )

    orchestrator = PipelineOrchestrator(
        stages={"S9": ReturningStage(None), "S10": next_stage},
        definition=definition,
        job_store=job_store,
        lease_seconds=60,
    )

    orchestrator.run(job_id=job_id, worker_id="worker-1")

    job_store.fail.assert_called_once_with(
        job_id,
        fencing_token=7,
        error={
            "type": "TypeError",
            "kind": "permanent",
            "message": "Stage 'S9' must return a StageResult",
            "stage_id": "S9",
        },
    )
    job_store.mark_stage_completed.assert_not_called()
    assert events == []


def test_stale_claim_error_from_the_store_is_reraised_without_failing_the_job():
    job_id = "job-1"
    stale_error = StaleClaimError("fencing token is not current")
    definition = PipelineDefinition(stages=(StageDefinition(stage_id="A"),))

    job_store = Mock(spec=JobStore)
    job_store.claim.return_value = ClaimGrant(
        job_id=job_id,
        worker_id="worker-1",
        fencing_token=7,
        lease_expires_at=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
    )
    job_store.mark_stage_completed.side_effect = stale_error

    orchestrator = PipelineOrchestrator(
        stages={"A": ReturningStage(StageResult())},
        definition=definition,
        job_store=job_store,
        lease_seconds=60,
    )

    with pytest.raises(StaleClaimError) as raised:
        orchestrator.run(job_id=job_id, worker_id="worker-1")

    assert raised.value is stale_error
    job_store.mark_stage_completed.assert_called_once()
    job_store.fail.assert_not_called()


def test_lease_expired_error_before_a_stage_is_reraised_and_stage_does_not_run():
    # The error here is injected into a Mock store to check that the
    # Orchestrator passes store errors through untouched. It does not claim
    # that the real set_current_stage() raises LeaseExpiredError: under the
    # adopted lease policy only renew_lease() does (see apr.jobs.store).
    job_id = "job-1"
    events = []
    lease_error = LeaseExpiredError("lease has expired")
    stage = RecordingStage("A", events, StageResult())
    definition = PipelineDefinition(stages=(StageDefinition(stage_id="A"),))

    job_store = Mock(spec=JobStore)
    job_store.claim.return_value = ClaimGrant(
        job_id=job_id,
        worker_id="worker-1",
        fencing_token=7,
        lease_expires_at=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
    )
    job_store.set_current_stage.side_effect = lease_error

    orchestrator = PipelineOrchestrator(
        stages={"A": stage},
        definition=definition,
        job_store=job_store,
        lease_seconds=60,
    )

    with pytest.raises(LeaseExpiredError) as raised:
        orchestrator.run(job_id=job_id, worker_id="worker-1")

    assert raised.value is lease_error
    job_store.set_current_stage.assert_called_once()
    job_store.fail.assert_not_called()
    assert events == []


def test_stale_claim_error_from_fail_is_reraised_unchanged():
    job_id = "job-1"
    stale_error = StaleClaimError("fencing token is not current")
    definition = PipelineDefinition(stages=(StageDefinition(stage_id="A"),))

    job_store = Mock(spec=JobStore)
    job_store.claim.return_value = ClaimGrant(
        job_id=job_id,
        worker_id="worker-1",
        fencing_token=7,
        lease_expires_at=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
    )
    job_store.fail.side_effect = stale_error

    orchestrator = PipelineOrchestrator(
        stages={"A": RaisingStage(PermanentStageError("boom"))},
        definition=definition,
        job_store=job_store,
        lease_seconds=60,
    )

    with pytest.raises(StaleClaimError) as raised:
        orchestrator.run(job_id=job_id, worker_id="worker-1")

    assert raised.value is stale_error
    job_store.fail.assert_called_once()
    job_store.mark_stage_completed.assert_not_called()


def _fails_on_call(number, error):
    """Return a store-method stub that raises `error` on its n-th call only."""
    calls = []

    def stub(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) == number:
            raise error

    return stub


@pytest.mark.parametrize(
    ("store_method", "failing_call", "error"),
    [
        # A runs, then recording its completion fails: B and C must not run.
        ("mark_stage_completed", 1, StaleClaimError("token is not current")),
        # A runs and completes, then the store raises before B: B and C
        # must not run. (Injected error; see the note on the test above.)
        ("set_current_stage", 2, LeaseExpiredError("lease has expired")),
    ],
)
def test_no_later_stage_runs_after_a_store_ownership_error(
    store_method, failing_call, error
):
    job_id = "job-1"
    events = []
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="A"),
            StageDefinition(stage_id="B"),
            StageDefinition(stage_id="C"),
        ),
    )

    job_store = Mock(spec=JobStore)
    job_store.claim.return_value = ClaimGrant(
        job_id=job_id,
        worker_id="worker-1",
        fencing_token=7,
        lease_expires_at=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
    )
    getattr(job_store, store_method).side_effect = _fails_on_call(
        failing_call, error
    )

    orchestrator = PipelineOrchestrator(
        stages={
            stage_id: RecordingStage(stage_id, events, StageResult())
            for stage_id in ("A", "B", "C")
        },
        definition=definition,
        job_store=job_store,
        lease_seconds=60,
    )

    with pytest.raises(type(error)) as raised:
        orchestrator.run(job_id=job_id, worker_id="worker-1")

    assert raised.value is error
    assert events == ["A"]
    job_store.fail.assert_not_called()


@pytest.mark.parametrize("verdict_stage_id", [1, True, ["S9"], object()])
def test_orchestrator_rejects_a_verdict_stage_id_that_is_not_a_string(
    verdict_stage_id,
):
    definition = PipelineDefinition(stages=(StageDefinition(stage_id="S9"),))

    with pytest.raises(TypeError, match="verdict_stage_id must be a string"):
        PipelineOrchestrator(
            stages={"S9": RecordingStage("S9", [], StageResult())},
            definition=definition,
            job_store=Mock(spec=JobStore),
            lease_seconds=60,
            verdict_stage_id=verdict_stage_id,
        )


def _two_stage_orchestrator(verdict_stage_id):
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="S9"),
            StageDefinition(stage_id="S10", dependencies=("S9",)),
        ),
    )
    return PipelineOrchestrator(
        stages={
            "S9": RecordingStage("S9", [], StageResult()),
            "S10": RecordingStage("S10", [], StageResult()),
        },
        definition=definition,
        job_store=Mock(spec=JobStore),
        lease_seconds=60,
        verdict_stage_id=verdict_stage_id,
    )


def test_orchestrator_rejects_a_verdict_stage_id_unknown_to_the_pipeline():
    with pytest.raises(
        ValueError, match="verdict_stage_id 'S99' is not a stage of the pipeline"
    ):
        _two_stage_orchestrator("S99")


def test_orchestrator_rejects_a_verdict_stage_that_is_not_the_last_stage():
    with pytest.raises(
        ValueError, match="verdict_stage_id 'S9' must be the last stage"
    ):
        _two_stage_orchestrator("S9")


def test_orchestrator_accepts_the_last_stage_as_the_verdict_stage():
    orchestrator = _two_stage_orchestrator("S10")

    assert orchestrator is not None


# --- the verdict of the final stage completes the job -----------------


def _verdict_pipeline(verdicts, verdict_stage_id="S10", events=None):
    """Two stages, S9 then S10; each returns the verdict given for it."""
    events = [] if events is None else events
    job_store = Mock(spec=JobStore)
    job_store.claim.return_value = ClaimGrant(
        job_id="job-1",
        worker_id="worker-1",
        fencing_token=7,
        lease_expires_at=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
    )
    for method in (
        "set_current_stage",
        "mark_stage_completed",
        "complete",
        "fail",
    ):
        getattr(job_store, method).side_effect = (
            lambda *a, _m=method, **k: events.append(f"store.{_m}")
        )
    stages = {
        stage_id: RecordingStage(
            stage_id, events, StageResult(verdict=verdicts.get(stage_id))
        )
        for stage_id in ("S9", "S10")
    }
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="S9"),
            StageDefinition(stage_id="S10", dependencies=("S9",)),
        ),
    )
    orchestrator = PipelineOrchestrator(
        stages=stages,
        definition=definition,
        job_store=job_store,
        lease_seconds=60,
        verdict_stage_id=verdict_stage_id,
    )
    return orchestrator, job_store, events


def test_final_stage_verdict_completes_the_job():
    orchestrator, job_store, _ = _verdict_pipeline(
        {"S10": Verdict.PLAUSIBLE}
    )

    orchestrator.run(job_id="job-1", worker_id="worker-1")

    job_store.complete.assert_called_once_with(
        "job-1", fencing_token=7, verdict=Verdict.PLAUSIBLE
    )
    job_store.fail.assert_not_called()


def test_the_job_is_completed_only_after_the_last_stage_is_recorded():
    orchestrator, _, events = _verdict_pipeline({"S10": Verdict.PLAUSIBLE})

    orchestrator.run(job_id="job-1", worker_id="worker-1")

    assert events == [
        "store.set_current_stage",
        "S9",
        "store.mark_stage_completed",
        "store.set_current_stage",
        "S10",
        "store.mark_stage_completed",
        "store.complete",
    ]


@pytest.mark.parametrize("verdict", list(Verdict))
def test_every_verdict_completes_the_job_and_none_fails_it(verdict):
    orchestrator, job_store, _ = _verdict_pipeline({"S10": verdict})

    orchestrator.run(job_id="job-1", worker_id="worker-1")

    job_store.complete.assert_called_once_with(
        "job-1", fencing_token=7, verdict=verdict
    )
    job_store.fail.assert_not_called()


def test_without_a_verdict_stage_the_job_is_not_completed():
    orchestrator, job_store, _ = _verdict_pipeline(
        {"S10": Verdict.PLAUSIBLE}, verdict_stage_id=None
    )

    orchestrator.run(job_id="job-1", worker_id="worker-1")

    job_store.complete.assert_not_called()


def test_final_stage_without_a_verdict_fails_the_job():
    orchestrator, job_store, _ = _verdict_pipeline({})

    orchestrator.run(job_id="job-1", worker_id="worker-1")

    job_store.complete.assert_not_called()
    job_store.fail.assert_called_once()
    error = job_store.fail.call_args.kwargs["error"]
    assert error["type"] == "ValueError"
    assert error["kind"] == "permanent"
    assert error["message"] == "Stage 'S10' must return a verdict"
    assert error["stage_id"] == "S10"


def test_non_final_stage_returning_a_verdict_fails_the_job():
    orchestrator, job_store, events = _verdict_pipeline(
        {"S9": Verdict.PLAUSIBLE, "S10": Verdict.PLAUSIBLE}
    )

    orchestrator.run(job_id="job-1", worker_id="worker-1")

    assert "S10" not in events
    job_store.complete.assert_not_called()
    error = job_store.fail.call_args.kwargs["error"]
    assert error["type"] == "ValueError"
    assert error["message"] == "Stage 'S9' must not return a verdict"
    assert error["stage_id"] == "S9"


def test_stale_claim_when_recording_the_final_stage_does_not_complete_or_fail():
    orchestrator, job_store, _ = _verdict_pipeline({"S10": Verdict.PLAUSIBLE})
    error = StaleClaimError("token is not current")
    job_store.mark_stage_completed.side_effect = _fails_on_call(2, error)

    with pytest.raises(StaleClaimError) as raised:
        orchestrator.run(job_id="job-1", worker_id="worker-1")

    assert raised.value is error
    job_store.complete.assert_not_called()
    job_store.fail.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [
        StaleClaimError("token is not current"),
        InvalidTransitionError("job is not running"),
        JobNotFoundError("no such job"),
    ],
)
def test_errors_from_complete_are_reraised_unchanged_and_never_fail_the_job(
    error,
):
    orchestrator, job_store, _ = _verdict_pipeline({"S10": Verdict.PLAUSIBLE})
    job_store.complete.side_effect = error

    with pytest.raises(type(error)) as raised:
        orchestrator.run(job_id="job-1", worker_id="worker-1")

    assert raised.value is error
    job_store.fail.assert_not_called()
