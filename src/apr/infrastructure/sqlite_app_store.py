"""SQLite storage for the web application: users, sessions and submissions.

This is separate from the Job Store. The Job Store knows nothing about
users; this store links each job to the user who submitted it.

Like the SQLite Job Store, it opens a short-lived connection per
operation, keeps times as fixed-width UTC text, and does not support an
in-memory database.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from apr.application.models import (
    EmailAlreadyRegistered,
    SessionRecord,
    StoredUser,
    Submission,
    WorkerInfo,
)

Clock = Callable[[], datetime]

_FORMAT = "%Y-%m-%dT%H:%M:%S.%f+00:00"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    email         TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    is_active     INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1))
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    csrf_token TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS submissions (
    job_id      TEXT PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(user_id),
    filename    TEXT NOT NULL,
    description TEXT NOT NULL,
    workdir     TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS submissions_by_user
    ON submissions (user_id, created_at DESC);
CREATE TABLE IF NOT EXISTS failed_logins (
    key       TEXT NOT NULL,
    failed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS failed_logins_by_key ON failed_logins (key, failed_at);
CREATE TABLE IF NOT EXISTS workers (
    worker_id          TEXT PRIMARY KEY,
    last_seen          TEXT NOT NULL,
    pipeline_connected INTEGER NOT NULL CHECK (pipeline_connected IN (0, 1))
);
"""


def _text(value: datetime) -> str:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("time must be a timezone-aware datetime")
    return value.astimezone(timezone.utc).strftime(_FORMAT)


def _time(text: str) -> datetime:
    return datetime.strptime(text, _FORMAT).replace(tzinfo=timezone.utc)


class SQLiteAppStore:
    def __init__(self, path: str | Path) -> None:
        if str(path) == ":memory:":
            raise ValueError("an in-memory database is not supported")
        self._path = str(path)
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _run(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with closing(self._connect()) as connection:
            return connection.execute(sql, params).fetchall()

    # users

    def add_user(
        self, email: str, password_hash: str, created_at: datetime
    ) -> StoredUser:
        try:
            self._run(
                "INSERT INTO users (email, password_hash, created_at) VALUES (?, ?, ?)",
                (email, password_hash, _text(created_at)),
            )
        except sqlite3.IntegrityError as error:
            raise EmailAlreadyRegistered(email) from error
        return self.get_user_by_email(email)

    def get_user_by_email(self, email: str) -> StoredUser | None:
        rows = self._run("SELECT * FROM users WHERE email = ?", (email,))
        return self._user(rows[0]) if rows else None

    def get_user(self, user_id: int) -> StoredUser | None:
        rows = self._run("SELECT * FROM users WHERE user_id = ?", (user_id,))
        return self._user(rows[0]) if rows else None

    @staticmethod
    def _user(row: sqlite3.Row) -> StoredUser:
        return StoredUser(
            user_id=row["user_id"],
            email=row["email"],
            password_hash=row["password_hash"],
            created_at=_time(row["created_at"]),
            is_active=bool(row["is_active"]),
        )

    # sessions

    def add_session(self, record: SessionRecord) -> None:
        self._run(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?)",
            (
                record.token_hash,
                record.user_id,
                record.csrf_token,
                _text(record.created_at),
                _text(record.expires_at),
            ),
        )

    def get_session(self, token_hash: str) -> SessionRecord | None:
        rows = self._run("SELECT * FROM sessions WHERE token_hash = ?", (token_hash,))
        if not rows:
            return None
        row = rows[0]
        return SessionRecord(
            token_hash=row["token_hash"],
            user_id=row["user_id"],
            csrf_token=row["csrf_token"],
            created_at=_time(row["created_at"]),
            expires_at=_time(row["expires_at"]),
        )

    def delete_session(self, token_hash: str) -> None:
        self._run("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))

    def delete_expired_sessions(self, now: datetime) -> None:
        self._run("DELETE FROM sessions WHERE expires_at <= ?", (_text(now),))

    # failed logins

    def record_failed_login(self, key: str, at: datetime) -> None:
        self._run("INSERT INTO failed_logins VALUES (?, ?)", (key, _text(at)))

    def count_failed_logins(self, key: str, since: datetime) -> int:
        rows = self._run(
            "SELECT COUNT(*) AS n FROM failed_logins WHERE key = ? AND failed_at > ?",
            (key, _text(since)),
        )
        return rows[0]["n"]

    def clear_failed_logins(self, key: str) -> None:
        self._run("DELETE FROM failed_logins WHERE key = ?", (key,))

    # submissions: every user-facing read is filtered by user_id

    def add_submission(self, submission: Submission) -> None:
        self._run(
            "INSERT INTO submissions VALUES (?, ?, ?, ?, ?, ?)",
            (
                submission.job_id,
                submission.user_id,
                submission.filename,
                submission.description,
                submission.workdir,
                _text(submission.created_at),
            ),
        )

    def get_submission(self, job_id: str, user_id: int) -> Submission | None:
        rows = self._run(
            "SELECT * FROM submissions WHERE job_id = ? AND user_id = ?",
            (job_id, user_id),
        )
        return self._submission(rows[0]) if rows else None

    def list_submissions(self, user_id: int, limit: int) -> list[Submission]:
        rows = self._run(
            "SELECT * FROM submissions WHERE user_id = ? "
            "ORDER BY created_at DESC, job_id LIMIT ?",
            (user_id, limit),
        )
        return [self._submission(row) for row in rows]

    def oldest_submissions(self, limit: int, offset: int = 0) -> list[Submission]:
        """All users' submissions, oldest first. For the worker only."""
        rows = self._run(
            "SELECT * FROM submissions ORDER BY created_at, job_id LIMIT ? OFFSET ?",
            (limit, offset),
        )
        return [self._submission(row) for row in rows]

    @staticmethod
    def _submission(row: sqlite3.Row) -> Submission:
        return Submission(
            job_id=row["job_id"],
            user_id=row["user_id"],
            filename=row["filename"],
            description=row["description"],
            workdir=row["workdir"],
            created_at=_time(row["created_at"]),
        )

    # workers

    def record_worker(
        self, worker_id: str, seen_at: datetime, pipeline_connected: bool
    ) -> None:
        self._run(
            "INSERT INTO workers VALUES (?, ?, ?) "
            "ON CONFLICT(worker_id) DO UPDATE SET "
            "last_seen = excluded.last_seen, "
            "pipeline_connected = excluded.pipeline_connected",
            (worker_id, _text(seen_at), int(pipeline_connected)),
        )

    def workers_seen_since(self, since: datetime) -> list[WorkerInfo]:
        rows = self._run(
            "SELECT * FROM workers WHERE last_seen > ? ORDER BY worker_id",
            (_text(since),),
        )
        return [
            WorkerInfo(
                worker_id=row["worker_id"],
                last_seen=_time(row["last_seen"]),
                pipeline_connected=bool(row["pipeline_connected"]),
            )
            for row in rows
        ]
