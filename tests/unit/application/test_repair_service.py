import io
import zipfile
from datetime import timedelta
from unittest.mock import Mock

import pytest

from apr.application.models import NotFound, ValidationFailed
from apr.application.repair_service import RepairService, stage_progress
from apr.contracts.jobs import JobState, JobStatus, Verdict
from apr.infrastructure.safe_archive import ArchiveLimits
from apr.infrastructure.sqlite_app_store import SQLiteAppStore
from apr.infrastructure.sqlite_job_store import SQLiteJobStore
from tests.fakes.clock import FakeClock

ORDER = ("S1", "S2", "S3")
LIMITS = ArchiveLimits(1_000_000, 100, 500_000, 2_000_000, 200)


def _zip(files=None):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in (files or {"m.py": "x = 1\n"}).items():
            archive.writestr(name, content)
    return buffer.getvalue()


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
def service(tmp_path, app_store, job_store, clock):
    return RepairService(
        job_store=job_store,
        submissions=app_store,
        workspace_root=tmp_path / "work",
        stage_order=ORDER,
        limits=LIMITS,
        clock=clock,
    )


@pytest.fixture
def alice(app_store, clock):
    from apr.application.models import User

    stored = app_store.add_user("alice@example.com", "h", clock())
    return User(stored.user_id, stored.email, stored.created_at)


@pytest.fixture
def bob(app_store, clock):
    from apr.application.models import User

    stored = app_store.add_user("bob@example.com", "h", clock())
    return User(stored.user_id, stored.email, stored.created_at)


def test_a_submission_creates_a_pending_job_owned_by_the_user(service, alice, job_store, tmp_path):
    job_id = service.submit(alice, "proj.zip", _zip(), "  it crashes  ")

    view = service.get_job(alice, job_id)

    assert view.state is JobState.PENDING
    assert view.description == "it crashes"
    assert job_store.get(job_id).state is JobState.PENDING
    assert (tmp_path / "work" / str(alice.user_id) / job_id / "project" / "m.py").exists()


def test_each_job_gets_its_own_working_directory(service, alice):
    first = service.submit(alice, "p.zip", _zip(), "")
    second = service.submit(alice, "p.zip", _zip(), "")

    assert first != second
    assert service.get_job(alice, first).job_id != service.get_job(alice, second).job_id


@pytest.mark.parametrize("name", ["p.txt", "", "p.zip.exe"])
def test_only_zip_file_names_are_accepted(service, alice, name):
    with pytest.raises(ValidationFailed) as raised:
        service.submit(alice, name, _zip(), "")

    assert "file" in raised.value.errors


def test_a_path_in_the_file_name_is_reduced_to_its_base_name(service, alice):
    job_id = service.submit(alice, "../../etc/p.zip", _zip(), "")

    assert service.get_job(alice, job_id).filename == "p.zip"


def test_an_over_long_description_is_refused(service, alice):
    with pytest.raises(ValidationFailed) as raised:
        service.submit(alice, "p.zip", _zip(), "x" * 5001)

    assert "description" in raised.value.errors


def test_a_bad_archive_is_refused_with_a_message_and_creates_no_job(service, alice, app_store, tmp_path):
    with pytest.raises(ValidationFailed) as raised:
        service.submit(alice, "p.zip", _zip({"../evil.py": "x", "a.py": "y"}), "")

    assert raised.value.errors["file"] == "The archive contains an unsafe file path."
    assert service.list_jobs(alice) == []
    assert not (tmp_path / "work").exists() or not any((tmp_path / "work").rglob("*.py"))


def test_the_working_directory_is_removed_if_the_job_cannot_be_created(tmp_path, app_store, clock, alice):
    job_store = Mock()
    job_store.create.side_effect = RuntimeError("store down")
    service = RepairService(
        job_store=job_store,
        submissions=app_store,
        workspace_root=tmp_path / "work",
        stage_order=ORDER,
        limits=LIMITS,
        clock=clock,
    )

    with pytest.raises(RuntimeError):
        service.submit(alice, "p.zip", _zip(), "")

    assert list((tmp_path / "work").rglob("*.py")) == []


def test_a_user_cannot_read_another_users_job(service, alice, bob):
    job_id = service.submit(alice, "p.zip", _zip(), "")

    with pytest.raises(NotFound):
        service.get_job(bob, job_id)
    with pytest.raises(NotFound):
        service.patch(bob, job_id)
    assert service.list_jobs(bob) == []


def test_an_unknown_job_is_not_found(service, alice):
    with pytest.raises(NotFound):
        service.get_job(alice, "nope")


def test_jobs_are_listed_newest_first(service, alice, clock):
    first = service.submit(alice, "p.zip", _zip(), "")
    clock.advance(60)
    second = service.submit(alice, "p.zip", _zip(), "")

    assert [v.job_id for v in service.list_jobs(alice)] == [second, first]


# --- why a job is still pending ---


def test_a_pending_job_without_a_worker_says_so(service, alice):
    job_id = service.submit(alice, "p.zip", _zip(), "")

    assert service.get_job(alice, job_id).note_code == "no_worker"


def test_a_pending_job_with_a_worker_but_no_pipeline_says_so(service, alice, app_store, clock):
    job_id = service.submit(alice, "p.zip", _zip(), "")
    app_store.record_worker("w1", clock(), pipeline_connected=False)

    view = service.get_job(alice, job_id)

    assert view.note_code == "pipeline_not_connected"
    assert "not implemented" in view.note


def test_a_pending_job_with_a_ready_worker_is_waiting(service, alice, app_store, clock):
    job_id = service.submit(alice, "p.zip", _zip(), "")
    app_store.record_worker("w1", clock(), pipeline_connected=True)

    assert service.get_job(alice, job_id).note_code == "waiting_for_worker"


def test_a_stale_worker_does_not_count_as_online(service, alice, app_store, clock):
    job_id = service.submit(alice, "p.zip", _zip(), "")
    app_store.record_worker("w1", clock(), pipeline_connected=True)
    clock.advance(31)

    assert service.get_job(alice, job_id).note_code == "no_worker"


def test_a_running_job_has_no_pending_note_and_is_running_only_after_a_claim(service, alice, job_store):
    job_id = service.submit(alice, "p.zip", _zip(), "")
    assert service.get_job(alice, job_id).state is JobState.PENDING

    job_store.claim(job_id, worker_id="w1", lease_seconds=60)

    view = service.get_job(alice, job_id)
    assert view.state is JobState.RUNNING
    assert view.note is None


# --- progress ---


def _status(**kw):
    return JobStatus(job_id="j", **kw)


def test_progress_of_a_pending_job_is_all_pending():
    rows = stage_progress(ORDER, _status(state=JobState.PENDING))

    assert [r.status for r in rows] == ["pending"] * 3


def test_progress_of_a_running_job():
    rows = stage_progress(
        ORDER,
        _status(state=JobState.RUNNING, current_stage="S2", last_completed_stage="S1"),
    )

    assert [r.status for r in rows] == ["completed", "running", "pending"]


def test_progress_of_a_failed_job_marks_the_failed_stage():
    rows = stage_progress(
        ORDER,
        _status(
            state=JobState.FAILED,
            last_completed_stage="S1",
            current_stage="S2",
            error={"type": "X", "kind": "permanent", "message": "m", "stage_id": "S2"},
        ),
    )

    assert [r.status for r in rows] == ["completed", "failed", "pending"]


def test_progress_of_a_completed_job_is_all_completed():
    rows = stage_progress(
        ORDER,
        _status(state=JobState.COMPLETED, verdict=Verdict.REJECTED, last_completed_stage="S3"),
    )

    assert [r.status for r in rows] == ["completed"] * 3


def test_a_patch_is_not_available_until_a_stage_provides_one(service, alice):
    job_id = service.submit(alice, "p.zip", _zip(), "")

    with pytest.raises(NotFound):
        service.patch(alice, job_id)
