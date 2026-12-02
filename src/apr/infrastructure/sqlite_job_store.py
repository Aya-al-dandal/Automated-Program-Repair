
"""A JobStore that keeps jobs in a SQLite file.

This store is for development and tests only. It is not the production
store. SQLite serialises writers with a lock on the database file, and
that lock is what this store relies on.

Every operation opens a short-lived connection, so the store can be used
from several threads. Each store instance may point at the same file.
An in-memory database is not supported, because every connection would
see a different database.

Every row that is read goes through JobRecord, so a row that SQLite
accepted but that breaks the rules of a job never reaches the caller.

Times are stored as text in one fixed-width UTC format, so comparing the
text in SQL gives the same answer as comparing the times. The only format
is YYYY-MM-DDTHH:MM:SS.ffffff+00:00 (always six fractional digits, always
the +00:00 suffix). A timezone-aware time in any zone is converted to UTC
before it is stored. A time without a zone is rejected. Stored text in any
other format is rejected on read.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone

from apr.contracts.ids import JobId, StageId
from apr.contracts.jobs import JobState, JobStatus, Verdict
from apr.jobs.store import (
    ClaimGrant,
    InvalidTransitionError,
    JobAlreadyExistsError,
    JobNotFoundError,
    JobRecord,
    LeaseExpiredError,
    StaleClaimError,
)

Clock = Callable[[], datetime]

_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%f%z"

_STORED_TIME = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}\+00:00"
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id               TEXT    PRIMARY KEY,
    state                TEXT    NOT NULL
        CHECK (state IN ('PENDING', 'RUNNING', 'COMPLETED', 'FAILED')),
    fencing_token        INTEGER NOT NULL DEFAULT 0
        CHECK (fencing_token >= 0),
    worker_id            TEXT,
    lease_expires_at     TEXT,
    current_stage        TEXT,
    last_completed_stage TEXT,
    verdict              TEXT,
    error                TEXT
)
"""


def _to_utc(value: datetime) -> datetime:
    """Return the same moment in UTC. A time without a zone is rejected."""
    if not isinstance(value, datetime):
        raise TypeError("value must be a datetime")

    if value.utcoffset() is None:
        raise ValueError("value must be a timezone-aware datetime")

    return value.astimezone(timezone.utc)


def _format_time(value: datetime) -> str:
    """Return the fixed-width UTC text that is stored for a time."""
    return _to_utc(value).strftime("%Y-%m-%dT%H:%M:%S.%f") + "+00:00"


def _parse_time(text: str) -> datetime:
    """Read a stored time back. Only the exact stored format is accepted."""
    if not isinstance(text, str):
        raise TypeError("a stored time must be text")

    if _STORED_TIME.fullmatch(text) is None:
        raise ValueError(f"stored time {text!r} is not in the stored format")

    return datetime.strptime(text, _TIME_FORMAT)


def _check_job_id(job_id: object) -> None:
    if not isinstance(job_id, str):
        raise TypeError("job_id must be a string")

    if not job_id:
        raise ValueError("job_id must not be empty")


def _record_from_row(row: sqlite3.Row) -> JobRecord:
    """Build a validated JobRecord from a stored row."""
    lease = row["lease_expires_at"]
    verdict = row["verdict"]
    error = row["error"]

    return JobRecord(
        job_id=row["job_id"],
        state=JobState(row["state"]),
        fencing_token=row["fencing_token"],
        worker_id=row["worker_id"],
        lease_expires_at=_parse_time(lease) if lease is not None else None,
        current_stage=row["current_stage"],
        last_completed_stage=row["last_completed_stage"],
        verdict=Verdict(verdict) if verdict is not None else None,
        error=json.loads(error) if error is not None else None,
    )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class SQLiteJobStore:
    """A JobStore backed by a SQLite file (development use only)."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        clock: Clock | None = None,
    ) -> None:
        text = os.fspath(path)

        if not isinstance(text, str) or not text or text == ":memory:":
            raise ValueError("path must be the path of a database file")

        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")

        self._path = text
        self._clock: Clock = clock if clock is not None else _utc_now
        self._create_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Open a short-lived connection that manages its own transactions."""
        with closing(sqlite3.connect(self._path, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            yield conn

    def _create_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(_SCHEMA)

    def _load_record(
        self,
        conn: sqlite3.Connection,
        job_id: JobId,
    ) -> JobRecord:
        """Read one job through JobRecord, or raise JobNotFoundError."""
        row = conn.execute(
            "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
        ).fetchone()

        if row is None:
            raise JobNotFoundError(f"no job with id {job_id!r}")

        return _record_from_row(row)

    def create(self, job_id: JobId) -> JobStatus:
        """Create a PENDING job. Raises JobAlreadyExistsError if it exists."""
        _check_job_id(job_id)
        record = JobRecord(job_id=job_id, state=JobState.PENDING)

        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO jobs (job_id, state, fencing_token) "
                "VALUES (?, ?, ?) ON CONFLICT (job_id) DO NOTHING",
                (record.job_id, record.state.value, record.fencing_token),
            )

            if cursor.rowcount == 0:
                raise JobAlreadyExistsError(f"job {job_id!r} already exists")

        return record.to_status()

    def get(self, job_id: JobId) -> JobStatus:
        """Return the public status. Raises JobNotFoundError if missing."""
        _check_job_id(job_id)

        with self._connect() as conn:
            return self._load_record(conn, job_id).to_status()

    def claim(
        self,
        job_id: JobId,
        *,
        worker_id: str,
        lease_seconds: float,
    ) -> ClaimGrant | None:
        """Atomically claim a pending job or take over an expired lease."""
        _check_job_id(job_id)

        if not isinstance(worker_id, str):
            raise TypeError("worker_id must be a string")

        if not worker_id:
            raise ValueError("worker_id must not be empty")

        if isinstance(lease_seconds, bool) or not isinstance(
            lease_seconds, (int, float)
        ):
            raise TypeError("lease_seconds must be a number")

        if not math.isfinite(lease_seconds):
            raise ValueError("lease_seconds must be finite")

        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be greater than zero")

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")

            try:
                record = self._load_record(conn, job_id)
                now = _to_utc(self._clock())

                can_claim = record.state is JobState.PENDING

                can_take_over = (
                    record.state is JobState.RUNNING
                    and record.lease_expires_at <= now
                )

                if not can_claim and not can_take_over:
                    conn.execute("COMMIT")
                    return None

                new_token = record.fencing_token + 1
                lease_expires_at = now + timedelta(seconds=lease_seconds)

                grant = ClaimGrant(
                    job_id=job_id,
                    worker_id=worker_id,
                    fencing_token=new_token,
                    lease_expires_at=lease_expires_at,
                )

                conn.execute(
                    """
                    UPDATE jobs
                    SET state = ?,
                        fencing_token = ?,
                        worker_id = ?,
                        lease_expires_at = ?
                    WHERE job_id = ?
                    """,
                    (
                        JobState.RUNNING.value,
                        new_token,
                        worker_id,
                        _format_time(lease_expires_at),
                        job_id,
                    ),
                )

                conn.execute("COMMIT")
                return grant

            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def renew_lease(
        self,
        job_id: JobId,
        *,
        fencing_token: int,
        lease_seconds: float,
    ) -> ClaimGrant:
        """Extend the current worker's lease without changing its token."""
        _check_job_id(job_id)

        if (
            not isinstance(fencing_token, int)
            or isinstance(fencing_token, bool)
        ):
            raise TypeError("fencing_token must be an integer")

        if fencing_token < 1:
            raise ValueError("fencing_token must be at least 1")

        if isinstance(lease_seconds, bool) or not isinstance(
            lease_seconds, (int, float)
        ):
            raise TypeError("lease_seconds must be a number")

        if not math.isfinite(lease_seconds):
            raise ValueError("lease_seconds must be finite")

        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be greater than zero")

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")

            try:
                record = self._load_record(conn, job_id)

                if record.fencing_token != fencing_token:
                    raise StaleClaimError(
                        f"fencing token {fencing_token} is not current "
                        f"for job {job_id!r}"
                    )

                if record.state is not JobState.RUNNING:
                    raise InvalidTransitionError(
                        f"job {job_id!r} is not RUNNING"
                    )

                now = _to_utc(self._clock())

                if record.lease_expires_at <= now:
                    raise LeaseExpiredError(
                        f"lease for job {job_id!r} has expired"
                    )

                new_expiry = now + timedelta(seconds=lease_seconds)

                grant = ClaimGrant(
                    job_id=job_id,
                    worker_id=record.worker_id,
                    fencing_token=record.fencing_token,
                    lease_expires_at=new_expiry,
                )

                conn.execute(
                    """
                    UPDATE jobs
                    SET lease_expires_at = ?
                    WHERE job_id = ?
                    """,
                    (_format_time(new_expiry), job_id),
                )

                conn.execute("COMMIT")
                return grant

            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def set_current_stage(
        self,
        job_id: JobId,
        *,
        fencing_token: int,
        stage_id: StageId,
    ) -> JobStatus:
        """Set the current stage for the worker holding the current claim."""
        _check_job_id(job_id)

        if (
            not isinstance(fencing_token, int)
            or isinstance(fencing_token, bool)
        ):
            raise TypeError("fencing_token must be an integer")

        if fencing_token < 1:
            raise ValueError("fencing_token must be at least 1")

        if not isinstance(stage_id, str):
            raise TypeError("stage_id must be a string")

        if not stage_id:
            raise ValueError("stage_id must not be empty")

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")

            try:
                record = self._load_record(conn, job_id)

                if record.fencing_token != fencing_token:
                    raise StaleClaimError(
                        f"fencing token {fencing_token} is not current "
                        f"for job {job_id!r}"
                    )

                if record.state is not JobState.RUNNING:
                    raise InvalidTransitionError(
                        f"job {job_id!r} is not RUNNING"
                    )

                

                conn.execute(
                    """
                    UPDATE jobs
                    SET current_stage = ?
                    WHERE job_id = ?
                    """,
                    (stage_id, job_id),
                )

                updated_record = self._load_record(conn, job_id)

                conn.execute("COMMIT")
                return updated_record.to_status()

            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def mark_stage_completed(
        self,
        job_id: JobId,
        *,
        fencing_token: int,
        stage_id: StageId,
    ) -> JobStatus:
        """Record that the current stage has finished."""
        _check_job_id(job_id)

        if (
            not isinstance(fencing_token, int)
            or isinstance(fencing_token, bool)
        ):
            raise TypeError("fencing_token must be an integer")

        if fencing_token < 1:
            raise ValueError("fencing_token must be at least 1")

        if not isinstance(stage_id, str):
            raise TypeError("stage_id must be a string")

        if not stage_id:
            raise ValueError("stage_id must not be empty")

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")

            try:
                record = self._load_record(conn, job_id)

                if record.fencing_token != fencing_token:
                    raise StaleClaimError(
                        f"fencing token {fencing_token} is not current "
                        f"for job {job_id!r}"
                    )

                if record.state is not JobState.RUNNING:
                    raise InvalidTransitionError(
                        f"job {job_id!r} is not RUNNING"
                    )

                
                 
                

                if record.current_stage != stage_id:
                    raise InvalidTransitionError(
                        "stage_id must match the current stage"
                    )

                conn.execute(
                    """
                    UPDATE jobs
                    SET current_stage = NULL,
                        last_completed_stage = ?
                    WHERE job_id = ?
                    """,
                    (stage_id, job_id),
                )

                updated_record = self._load_record(conn, job_id)

                conn.execute("COMMIT")
                return updated_record.to_status()

            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

            
            
    def complete(
        self,
        job_id: JobId,
        *,
        fencing_token: int,
        verdict: Verdict,
    ) -> JobStatus:
        """Finish the job as COMPLETED with a verdict."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")

            try:
                record = self._load_record(conn, job_id)

                if record.fencing_token != fencing_token:
                    raise StaleClaimError(
                        f"fencing token {fencing_token} is not current "
                        f"for job {job_id!r}"
                    )

                if record.state is not JobState.RUNNING:
                    raise InvalidTransitionError(
                        f"cannot complete job {job_id!r} "
                        f"from state {record.state.value}"
                    )
                if record.current_stage is not None:
                    raise InvalidTransitionError(
                        f"cannot complete job {job_id!r} "
                        f"while stage {record.current_stage!r} is active"
                    )

                

                conn.execute(
                    """
                    UPDATE jobs
                    SET state = ?,
                        verdict = ?,
                        worker_id = NULL,
                        lease_expires_at = NULL
                    WHERE job_id = ?
                    """,
                    (JobState.COMPLETED.value, verdict.value, job_id),
                )

                updated_record = self._load_record(conn, job_id)

                conn.execute("COMMIT")
                return updated_record.to_status()

            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
    
    def fail(
        self,
        job_id: JobId,
        *,
        fencing_token: int,
        error: Mapping[str, str],
    ) -> JobStatus:
        """Finish the job as FAILED after a final technical error."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")

            try:
                record = self._load_record(conn, job_id)

                if record.fencing_token != fencing_token:
                    raise StaleClaimError(
                        f"fencing token {fencing_token} is not current "
                        f"for job {job_id!r}"
                    )

                if record.state is not JobState.RUNNING:
                    raise InvalidTransitionError(
                        f"cannot fail job {job_id!r} "
                        f"from state {record.state.value}"
                    )

                conn.execute(
                    """
                    UPDATE jobs
                    SET state = ?,
                        error = ?,
                        verdict = NULL,
                        worker_id = NULL,
                        lease_expires_at = NULL
                    WHERE job_id = ?
                    """,
                    (
                        JobState.FAILED.value,
                        json.dumps(dict(error)),
                        job_id,
                    ),
                )

                updated_record = self._load_record(conn, job_id)

                conn.execute("COMMIT")
                return updated_record.to_status()

            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
