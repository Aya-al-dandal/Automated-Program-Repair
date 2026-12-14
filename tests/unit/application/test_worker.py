from unittest.mock import Mock

import pytest

from apr.application.models import Submission, User
from apr.contracts.jobs import JobState
from apr.infrastructure.sqlite_app_store import SQLiteAppStore
from apr.infrastructure.sqlite_job_store import SQLiteJobStore
from apr.workers.worker import JobWorker
from tests.fakes.clock import FakeClock


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def app_store(tmp_path):
    return SQLiteAppStore(tmp_path / "app.db")


@pytest.fixture
def job_store(tmp_path, clock):
    return SQLiteJobStore(tmp_path / "jobs.db", clock=clock)


@pytest.fixture
def user_id(app_store, clock):
    return app_store.add_user("a@example.com", "h", clock()).user_id


def _add(app_store, job_store, clock, user_id, job_id):
    job_store.create(job_id)
    app_store.add_submission(Submission(job_id, user_id, "p.zip", "", "/w", clock()))
    clock.advance(1)


def _worker(app_store, job_store, clock, runner):
    return JobWorker(
        worker_id="w1", submissions=app_store, job_store=job_store, clock=clock, runner=runner
    )


def test_a_worker_without_a_runner_reports_itself_but_never_claims(app_store, job_store, clock, user_id):
    _add(app_store, job_store, clock, user_id, "j1")

    assert _worker(app_store, job_store, clock, None).run_once() is None

    assert job_store.get("j1").state is JobState.PENDING
    [info] = app_store.workers_seen_since(clock() - __import__("datetime").timedelta(seconds=5))
    assert info.pipeline_connected is False


def test_a_worker_with_a_runner_reports_the_pipeline_as_connected(app_store, job_store, clock):
    _worker(app_store, job_store, clock, Mock()).run_once()

    [info] = app_store.workers_seen_since(clock() - __import__("datetime").timedelta(seconds=5))
    assert info.pipeline_connected is True


def test_the_oldest_pending_job_is_handed_to_the_runner(app_store, job_store, clock, user_id):
    _add(app_store, job_store, clock, user_id, "old")
    _add(app_store, job_store, clock, user_id, "new")
    runner = Mock()

    assert _worker(app_store, job_store, clock, runner).run_once() == "old"

    runner.run.assert_called_once_with(job_id="old", worker_id="w1")


def test_finished_and_running_jobs_are_skipped(app_store, job_store, clock, user_id):
    _add(app_store, job_store, clock, user_id, "taken")
    job_store.claim("taken", worker_id="other", lease_seconds=60)
    _add(app_store, job_store, clock, user_id, "free")
    runner = Mock()

    assert _worker(app_store, job_store, clock, runner).run_once() == "free"


def test_with_nothing_pending_the_runner_is_not_called(app_store, job_store, clock):
    runner = Mock()

    assert _worker(app_store, job_store, clock, runner).run_once() is None
    runner.run.assert_not_called()


def test_a_runner_error_is_logged_and_does_not_stop_the_worker(app_store, job_store, clock, user_id, caplog):
    _add(app_store, job_store, clock, user_id, "j1")
    runner = Mock()
    runner.run.side_effect = RuntimeError("boom")

    assert _worker(app_store, job_store, clock, runner).run_once() == "j1"
    assert "j1 did not finish" in caplog.text


def test_a_job_is_running_only_once_the_orchestrator_has_claimed_it(app_store, job_store, clock, user_id):
    _add(app_store, job_store, clock, user_id, "j1")
    seen = []

    class Runner:
        def run(self, *, job_id, worker_id):
            seen.append(("before", job_store.get(job_id).state))
            job_store.claim(job_id, worker_id=worker_id, lease_seconds=60)
            seen.append(("after", job_store.get(job_id).state))

    _worker(app_store, job_store, clock, Runner()).run_once()

    assert seen == [("before", JobState.PENDING), ("after", JobState.RUNNING)]


def test_a_worker_needs_an_id(app_store, job_store, clock):
    with pytest.raises(ValueError):
        JobWorker(worker_id="", submissions=app_store, job_store=job_store, clock=clock)
