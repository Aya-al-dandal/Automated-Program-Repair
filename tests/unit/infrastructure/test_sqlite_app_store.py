from datetime import datetime, timedelta, timezone

import pytest

from apr.application.models import (
    EmailAlreadyRegistered,
    SessionRecord,
    Submission,
)
from apr.infrastructure.sqlite_app_store import SQLiteAppStore

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def store(tmp_path):
    return SQLiteAppStore(tmp_path / "app.db")


def _submission(job_id, user_id, minutes=0):
    return Submission(
        job_id=job_id,
        user_id=user_id,
        filename="p.zip",
        description="d",
        workdir=f"/w/{job_id}",
        created_at=T0 + timedelta(minutes=minutes),
    )


def test_a_user_can_be_added_and_read_back(store):
    user = store.add_user("a@example.com", "hash", T0)

    assert store.get_user_by_email("a@example.com") == user
    assert store.get_user(user.user_id) == user
    assert user.is_active is True


def test_the_same_email_cannot_be_registered_twice(store):
    store.add_user("a@example.com", "hash", T0)

    with pytest.raises(EmailAlreadyRegistered):
        store.add_user("a@example.com", "other", T0)


def test_a_missing_user_is_none(store):
    assert store.get_user_by_email("none@example.com") is None
    assert store.get_user(99) is None


def test_a_session_round_trips_and_can_be_deleted(store):
    user = store.add_user("a@example.com", "hash", T0)
    record = SessionRecord("th", user.user_id, "csrf", T0, T0 + timedelta(hours=1))
    store.add_session(record)

    assert store.get_session("th") == record

    store.delete_session("th")

    assert store.get_session("th") is None


def test_expired_sessions_can_be_purged(store):
    user = store.add_user("a@example.com", "hash", T0)
    store.add_session(SessionRecord("old", user.user_id, "c", T0, T0 + timedelta(hours=1)))
    store.add_session(SessionRecord("new", user.user_id, "c", T0, T0 + timedelta(hours=9)))

    store.delete_expired_sessions(T0 + timedelta(hours=2))

    assert store.get_session("old") is None
    assert store.get_session("new") is not None


def test_a_user_only_sees_their_own_submissions(store):
    a = store.add_user("a@example.com", "h", T0)
    b = store.add_user("b@example.com", "h", T0)
    store.add_submission(_submission("job-a", a.user_id))
    store.add_submission(_submission("job-b", b.user_id))

    assert [s.job_id for s in store.list_submissions(a.user_id, 10)] == ["job-a"]
    assert store.get_submission("job-b", a.user_id) is None
    assert store.get_submission("job-a", a.user_id).job_id == "job-a"


def test_submissions_are_listed_newest_first(store):
    a = store.add_user("a@example.com", "h", T0)
    store.add_submission(_submission("old", a.user_id, 0))
    store.add_submission(_submission("new", a.user_id, 5))

    assert [s.job_id for s in store.list_submissions(a.user_id, 10)] == ["new", "old"]


def test_a_submission_needs_an_existing_user(store):
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError):
        store.add_submission(_submission("job-x", 404))


def test_failed_logins_are_counted_inside_the_window_only(store):
    store.record_failed_login("k", T0)
    store.record_failed_login("k", T0 + timedelta(minutes=20))

    assert store.count_failed_logins("k", T0 - timedelta(minutes=1)) == 2
    assert store.count_failed_logins("k", T0 + timedelta(minutes=10)) == 1

    store.clear_failed_logins("k")

    assert store.count_failed_logins("k", T0 - timedelta(minutes=1)) == 0


def test_worker_presence_is_reported_only_while_recent(store):
    store.record_worker("w1", T0, pipeline_connected=False)
    store.record_worker("w1", T0 + timedelta(seconds=30), pipeline_connected=True)

    seen = store.workers_seen_since(T0 + timedelta(seconds=10))

    assert [(w.worker_id, w.pipeline_connected) for w in seen] == [("w1", True)]
    assert store.workers_seen_since(T0 + timedelta(minutes=5)) == []


def test_an_in_memory_database_is_refused():
    with pytest.raises(ValueError):
        SQLiteAppStore(":memory:")
