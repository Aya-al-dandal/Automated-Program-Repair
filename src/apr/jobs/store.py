"""The Job Store interface and the records it works with.

The Job Store keeps the execution state of pipeline jobs. Only the
Pipeline Orchestrator and its workers use it; pipeline stages never do.

Claiming and fencing
--------------------
A worker takes a job with claim(). A successful claim returns a
ClaimGrant that carries a fencing token. The token grows by one on every
successful claim of the same job. Every write must present the token, and
a write with any token other than the current one is rejected.

Ownership is decided by the fencing token, not by the lease. The lease
only decides when another worker may take the job over:

* While no other worker has claimed the job, the current token stays
  valid, even after the lease has run out. The holder may still call
  set_current_stage(), mark_stage_completed(), complete() and fail().
* Once another worker claims the job and gets a new token, every write
  with the old token is rejected with StaleClaimError.
* A lease that has run out cannot be renewed, even if no other worker has
  taken the job over. A holder past its lease may finish its work but
  cannot extend the lease, and can be replaced at any moment.

How a worker keeps its lease alive during a long stage (a heartbeat) is
not decided yet; it belongs to the design of the Worker.

Order of checks for a write
---------------------------
1. the job exists (JobNotFoundError)
2. the token is the current one (StaleClaimError)
3. the job is RUNNING (InvalidTransitionError)
4. the rules of the operation itself

What the store returns
----------------------
Operations return the public JobStatus, so callers never see tokens or
leases. Only claim() and renew_lease() return a ClaimGrant, which is the
one place where a worker learns its fencing token. JobRecord is the full
stored state. It is a helper for implementations of JobStore (and for
test fakes) and is not returned by the interface.

Times are timezone-aware UTC datetimes. The store takes its clock when it
is constructed, so lease expiry can be tested without waiting.

The verdict reaches the job record through the Orchestrator: S18.1 returns
it in StageResult.verdict and the Orchestrator passes it to complete().

Not decided yet (do not rely on any behaviour here):

* How parallel stages are shown. JobRecord has a single current_stage.
* Lease duration and any other time value.
* How stage results and checkpoints are stored.
* How many attempts a job gets.
* What input a job carries.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol, runtime_checkable

from apr.contracts.ids import JobId, StageId
from apr.contracts.jobs import JobState, JobStatus, Verdict


class JobStoreError(Exception):
    """Base class for errors raised by a Job Store.

    These are errors of the store itself. They are not StageError.
    """


class JobNotFoundError(JobStoreError):
    """No job exists with the given id."""


class JobAlreadyExistsError(JobStoreError):
    """A job with the given id already exists."""


class StaleClaimError(JobStoreError):
    """The fencing token is not the current token of the job."""


class LeaseExpiredError(JobStoreError):
    """The lease has run out and cannot be renewed."""


class InvalidTransitionError(JobStoreError):
    """The operation is not allowed in the current state of the job."""


def _check_token(name: str, value: object, minimum: int) -> None:
    """Reject anything that is not an int (bool excluded) of at least minimum."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{name} must be an integer")

    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")


def _check_worker_id(worker_id: object) -> None:
    if not isinstance(worker_id, str):
        raise TypeError("worker_id must be a string")

    if not worker_id:
        raise ValueError("worker_id must not be empty")


def _check_utc(name: str, value: object) -> None:
    if not isinstance(value, datetime):
        raise TypeError(f"{name} must be a datetime")

    if value.utcoffset() != timedelta(0):
        raise ValueError(f"{name} must be a timezone-aware UTC datetime")


@dataclass(frozen=True)
class ClaimGrant:
    """What a worker receives when it claims or renews a job.

    The worker must present fencing_token on every write for the job.
    The grant is kept apart from JobStatus, so the public view of a job
    never shows tokens or leases.
    """

    job_id: JobId
    worker_id: str
    fencing_token: int
    lease_expires_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.job_id, str):
            raise TypeError("job_id must be a string")

        if not self.job_id:
            raise ValueError("job_id must not be empty")

        _check_worker_id(self.worker_id)
        _check_token("fencing_token", self.fencing_token, 1)
        _check_utc("lease_expires_at", self.lease_expires_at)


@dataclass(frozen=True)
class JobRecord:
    """The full stored state of a job, including claim details.

    Implementations of JobStore keep their state in this form. It is not
    returned by the JobStore interface. to_status() gives the public
    JobStatus.

    The rules of JobStatus apply here too (verdict only with COMPLETED,
    error only with FAILED).

    Claim rules:
    * PENDING has no worker and no lease.
    * RUNNING has a worker, a lease, and a fencing token of at least 1.
    * COMPLETED and FAILED have no worker and no lease. The fencing token
      stays, so a late write from an old worker is still rejected.
    """

    job_id: JobId
    state: JobState
    fencing_token: int = 0
    worker_id: str | None = None
    lease_expires_at: datetime | None = None
    current_stage: StageId | None = None
    last_completed_stage: StageId | None = None
    verdict: Verdict | None = None
    error: Mapping[str, str] | None = None

    def __post_init__(self) -> None:
        _check_token("fencing_token", self.fencing_token, 0)

        if self.worker_id is not None:
            _check_worker_id(self.worker_id)

        if self.lease_expires_at is not None:
            _check_utc("lease_expires_at", self.lease_expires_at)

        status = self.to_status()
        object.__setattr__(self, "error", status.error)

        has_worker = self.worker_id is not None
        has_lease = self.lease_expires_at is not None

        if has_worker != has_lease:
            raise ValueError("worker_id and lease_expires_at go together")

        if self.state is JobState.RUNNING:
            if not has_worker:
                raise ValueError("a RUNNING job must have a worker and a lease")

            if self.fencing_token < 1:
                raise ValueError("a RUNNING job must have a fencing token")
        elif has_worker:
            raise ValueError("only a RUNNING job can have a worker and a lease")

    def to_status(self) -> JobStatus:
        """Return the public view of this job."""
        return JobStatus(
            job_id=self.job_id,
            state=self.state,
            current_stage=self.current_stage,
            last_completed_stage=self.last_completed_stage,
            verdict=self.verdict,
            error=self.error,
        )


@runtime_checkable
class JobStore(Protocol):
    """Keeps the state of jobs and enforces claiming and fencing."""

    def create(self, job_id: JobId) -> JobStatus:
        """Create a PENDING job.

        Raises JobAlreadyExistsError if the id is taken.
        """
        ...

    def get(self, job_id: JobId) -> JobStatus:
        """Return the job. Raises JobNotFoundError if it does not exist."""
        ...

    def claim(
        self,
        job_id: JobId,
        *,
        worker_id: str,
        lease_seconds: float,
    ) -> ClaimGrant | None:
        """Try to take the job, atomically. Return None if it is refused.

        PENDING: the job is taken.
        RUNNING with a lease still valid: refused.
        RUNNING with a lease that has run out: taken over, and the
        fencing token grows by one.
        COMPLETED or FAILED: refused.

        Two workers must never both succeed for the same job. Raises
        JobNotFoundError if the job does not exist. lease_seconds must be
        greater than zero.
        """
        ...

    def renew_lease(
        self,
        job_id: JobId,
        *,
        fencing_token: int,
        lease_seconds: float,
    ) -> ClaimGrant:
        """Extend the lease of the current holder.

        Raises LeaseExpiredError if the lease has already run out, even
        when no other worker has taken the job over. This is deliberate:
        a holder past its lease can still write with its token (see the
        module docstring) but cannot extend the lease.
        """
        ...

    def set_current_stage(
        self,
        job_id: JobId,
        *,
        fencing_token: int,
        stage_id: StageId,
    ) -> JobStatus:
        """Record the stage that is running now."""
        ...

    def mark_stage_completed(
        self,
        job_id: JobId,
        *,
        fencing_token: int,
        stage_id: StageId,
    ) -> JobStatus:
        """Record that a stage finished.

        stage_id must be the current stage, otherwise
        InvalidTransitionError. The order of stages is not checked here;
        that belongs to the Orchestrator.

        Afterwards current_stage is None and last_completed_stage is
        stage_id. complete() requires that no stage is current.
        """
        ...

    def complete(
        self,
        job_id: JobId,
        *,
        fencing_token: int,
        verdict: Verdict,
    ) -> JobStatus:
        """Finish the job as COMPLETED with a verdict.

        PLAUSIBLE, REJECTED and NEEDS_REVIEW all end COMPLETED.
        """
        ...

    def fail(
        self,
        job_id: JobId,
        *,
        fencing_token: int,
        error: Mapping[str, str],
    ) -> JobStatus:
        """Finish the job as FAILED after a final technical error."""
        ...
