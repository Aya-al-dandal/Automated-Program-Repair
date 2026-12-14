"""Browser-facing API, worker and the real PipelineOrchestrator together."""

from apr.contracts.errors import PermanentStageError
from apr.contracts.jobs import Verdict
from apr.contracts.stages import StageResult
from apr.orchestration import PipelineOrchestrator
from apr.orchestration.definition import PipelineDefinition, StageDefinition
from apr.workers.worker import JobWorker
from tests.api.conftest import make_zip


class Stage:
    def __init__(self, result=None, error=None):
        self.result, self.error = result, error

    def run(self, context):
        if self.error:
            raise self.error
        return self.result


def _orchestrator(env, stages):
    return PipelineOrchestrator(
        stages=stages,
        definition=PipelineDefinition(
            stages=(StageDefinition("S1"), StageDefinition("S2", dependencies=("S1",)))
        ),
        job_store=env.job_store,
        lease_seconds=60,
        verdict_stage_id="S2",
    )


def _worker(env, runner):
    return JobWorker(
        worker_id="w1",
        submissions=env.app_store,
        job_store=env.job_store,
        clock=env.clock,
        runner=runner,
    )


def _submit(client):
    response = client.post(
        "/api/jobs",
        files={"file": ("p.zip", make_zip(), "application/zip")},
        data={"description": "bug"},
        headers=client.csrf,
    )
    return response.json()["job_id"]


def test_a_job_runs_end_to_end_and_the_verdict_reaches_the_user(env):
    client = env.signed_in()
    job_id = _submit(client)
    runner = _orchestrator(env, {"S1": Stage(StageResult()), "S2": Stage(StageResult(verdict=Verdict.REJECTED))})

    assert _worker(env, runner).run_once() == job_id

    body = client.get(f"/api/jobs/{job_id}").json()
    assert body["state"] == "COMPLETED"
    assert body["verdict"] == "REJECTED"
    assert body["error"] is None
    assert [s["status"] for s in body["stages"]] == ["completed", "completed"]
    assert "does not apply" in body["verdict_text"]


def test_a_plausible_verdict_is_never_described_as_correct(env):
    client = env.signed_in()
    job_id = _submit(client)
    runner = _orchestrator(env, {"S1": Stage(StageResult()), "S2": Stage(StageResult(verdict=Verdict.PLAUSIBLE))})

    _worker(env, runner).run_once()

    text = client.get(f"/api/jobs/{job_id}").json()["verdict_text"]
    assert "does not mean the patch is correct" in text


def test_a_stage_failure_is_shown_as_a_failed_job_with_the_failed_stage(env):
    client = env.signed_in()
    job_id = _submit(client)
    runner = _orchestrator(
        env,
        {"S1": Stage(StageResult()), "S2": Stage(error=PermanentStageError("bad input"))},
    )

    _worker(env, runner).run_once()

    body = client.get(f"/api/jobs/{job_id}").json()
    assert body["state"] == "FAILED"
    assert body["verdict"] is None
    assert body["error"]["stage_id"] == "S2"
    assert [s["status"] for s in body["stages"]] == ["completed", "failed"]


def test_without_a_runner_the_job_stays_pending_and_the_user_is_told_why(env):
    client = env.signed_in()
    job_id = _submit(client)

    assert _worker(env, None).run_once() is None

    body = client.get(f"/api/jobs/{job_id}").json()
    assert body["state"] == "PENDING"
    assert body["note_code"] == "pipeline_not_connected"
    assert "not implemented" in body["note"]


def test_one_users_run_does_not_appear_for_another_user(env):
    alice = env.signed_in("alice@example.com")
    job_id = _submit(alice)
    runner = _orchestrator(env, {"S1": Stage(StageResult()), "S2": Stage(StageResult(verdict=Verdict.PLAUSIBLE))})
    _worker(env, runner).run_once()

    bob = env.signed_in("bob@example.com")

    assert bob.get(f"/api/jobs/{job_id}").status_code == 404
