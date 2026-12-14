"""Repair requests: submit a project, follow its progress, read its result.

The service never runs the pipeline. It accepts and checks the upload,
creates the job in the Job Store, records who owns it, and reads the job
back. A worker (see apr.workers) takes the job from there.

Every read is scoped to the user. A job that belongs to someone else is
reported as NotFound, exactly like a job that does not exist.
"""

from __future__ import annotations

import shutil
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

from apr.application.models import (
    NotFound,
    Submission,
    User,
    ValidationFailed,
    WorkerInfo,
)
from apr.contracts.jobs import JobState, JobStatus, Verdict
from apr.infrastructure.safe_archive import (
    ArchiveLimits,
    ArchiveRejectedError,
    extract_project_archive,
)
from apr.jobs.store import JobNotFoundError

MAX_DESCRIPTION = 5000
MAX_FILENAME = 200

_ARCHIVE_MESSAGES = {
    "empty": "The uploaded file is empty.",
    "not_a_zip": "The file is not a valid ZIP archive.",
    "archive_too_large": "The uploaded file is larger than the allowed size.",
    "archive_too_large_when_unpacked": "The project is too large once unpacked.",
    "too_many_files": "The archive contains too many files.",
    "file_too_large": "A file in the archive is too large.",
    "unsafe_path": "The archive contains an unsafe file path.",
    "symlink": "The archive contains a symbolic link, which is not allowed.",
    "encrypted": "The archive contains an encrypted file, which is not allowed.",
    "duplicate_entry": "The archive contains the same file name twice.",
    "suspicious_compression_ratio": "The archive is compressed suspiciously well and was refused.",
    "corrupt_archive": "The ZIP archive is damaged.",
    "no_python_files": "The archive contains no Python (.py) files.",
}


class SubmissionStore(Protocol):
    def add_submission(self, submission: Submission) -> None: ...
    def get_submission(self, job_id: str, user_id: int) -> Submission | None: ...
    def list_submissions(self, user_id: int, limit: int) -> list[Submission]: ...
    def workers_seen_since(self, since: datetime) -> list[WorkerInfo]: ...


class JobReader(Protocol):
    def create(self, job_id: str) -> JobStatus: ...
    def get(self, job_id: str) -> JobStatus: ...


class ResultArtefacts(Protocol):
    """Where the generated patch and tests come from, once stages write them."""

    def patch(self, job_id: str) -> bytes | None: ...
    def generated_tests(self, job_id: str) -> bytes | None: ...


class NoArtefacts:
    """Used until the stages and their artefact names exist."""

    def patch(self, job_id: str) -> bytes | None:
        return None

    def generated_tests(self, job_id: str) -> bytes | None:
        return None


@dataclass(frozen=True)
class StageProgress:
    stage_id: str
    status: str  # pending | running | completed | failed


@dataclass(frozen=True)
class JobView:
    job_id: str
    filename: str
    description: str
    created_at: datetime
    state: JobState
    current_stage: str | None
    last_completed_stage: str | None
    verdict: Verdict | None
    error: dict[str, str] | None
    stages: tuple[StageProgress, ...]
    note_code: str | None
    note: str | None


VERDICT_TEXT = {
    Verdict.PLAUSIBLE: (
        "Plausible. The patch passes the existing suite and the trusted tests. "
        "This does not mean the patch is correct."
    ),
    Verdict.REJECTED: "Rejected. The patch fails the existing suite or a trusted test, or does not apply.",
    Verdict.NEEDS_REVIEW: (
        "Needs review. The patch passes the trusted tests but fails only uncertain tests, "
        "or the evidence conflicts."
    ),
}


def stage_progress(
    order: Sequence[str], status: JobStatus
) -> tuple[StageProgress, ...]:
    """Stage statuses, derived from the job status and the sequential order."""
    done = -1
    if status.state is JobState.COMPLETED:
        done = len(order) - 1
    elif status.last_completed_stage in order:
        done = list(order).index(status.last_completed_stage)

    failed_stage = (status.error or {}).get("stage_id")
    rows = []

    for index, stage_id in enumerate(order):
        if index <= done:
            value = "completed"
        elif status.state is JobState.FAILED and stage_id == failed_stage:
            value = "failed"
        elif status.state is JobState.RUNNING and stage_id == status.current_stage:
            value = "running"
        else:
            value = "pending"
        rows.append(StageProgress(stage_id, value))

    return tuple(rows)


class RepairService:
    def __init__(
        self,
        *,
        job_store: JobReader,
        submissions: SubmissionStore,
        workspace_root: Path,
        stage_order: Sequence[str],
        limits: ArchiveLimits,
        clock: Callable[[], datetime],
        artefacts: ResultArtefacts | None = None,
        worker_timeout: timedelta = timedelta(seconds=30),
    ) -> None:
        self._jobs = job_store
        self._submissions = submissions
        self._root = Path(workspace_root)
        self._order = tuple(stage_order)
        self._limits = limits
        self._clock = clock
        self._artefacts = artefacts or NoArtefacts()
        self._worker_timeout = worker_timeout

    def submit(
        self, user: User, filename: str, data: bytes, description: str
    ) -> str:
        errors: dict[str, str] = {}
        description = (description or "").strip()
        safe_name = Path((filename or "").replace("\\", "/")).name

        if not safe_name.lower().endswith(".zip"):
            errors["file"] = "Upload a .zip archive."
        if len(safe_name) > MAX_FILENAME:
            errors["file"] = "The file name is too long."
        if len(description) > MAX_DESCRIPTION:
            errors["description"] = f"The description must be at most {MAX_DESCRIPTION} characters."
        if errors:
            raise ValidationFailed(errors)

        job_id = uuid.uuid4().hex
        job_dir = self._root / str(user.user_id) / job_id
        project_dir = job_dir / "project"

        try:
            extract_project_archive(data, project_dir, self._limits)
        except ArchiveRejectedError as error:
            raise ValidationFailed(
                {"file": _ARCHIVE_MESSAGES.get(error.code, "The archive was refused.")}
            ) from error

        try:
            self._jobs.create(job_id)
            self._submissions.add_submission(
                Submission(
                    job_id=job_id,
                    user_id=user.user_id,
                    filename=safe_name,
                    description=description,
                    workdir=str(project_dir),
                    created_at=self._clock(),
                )
            )
        except BaseException:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise

        return job_id

    def list_jobs(self, user: User, limit: int = 50) -> list[JobView]:
        views = []
        for submission in self._submissions.list_submissions(user.user_id, limit):
            try:
                views.append(self._view(submission))
            except JobNotFoundError:
                continue
        return views

    def get_job(self, user: User, job_id: str) -> JobView:
        submission = self._submissions.get_submission(job_id, user.user_id)
        if submission is None:
            raise NotFound("Job not found.")
        try:
            return self._view(submission)
        except JobNotFoundError as error:
            raise NotFound("Job not found.") from error

    def patch(self, user: User, job_id: str) -> bytes:
        view = self.get_job(user, job_id)
        data = self._artefacts.patch(view.job_id)
        if data is None:
            raise NotFound("No patch is available for this job.")
        return data

    def _view(self, submission: Submission) -> JobView:
        status = self._jobs.get(submission.job_id)
        code, note = self._note(status)
        return JobView(
            job_id=submission.job_id,
            filename=submission.filename,
            description=submission.description,
            created_at=submission.created_at,
            state=status.state,
            current_stage=status.current_stage,
            last_completed_stage=status.last_completed_stage,
            verdict=status.verdict,
            error=dict(status.error) if status.error else None,
            stages=stage_progress(self._order, status),
            note_code=code,
            note=note,
        )

    def _note(self, status: JobStatus) -> tuple[str | None, str | None]:
        """Say why a pending job has not started. Nothing else needs a note."""
        if status.state is not JobState.PENDING:
            return None, None

        workers = self._submissions.workers_seen_since(
            self._clock() - self._worker_timeout
        )

        if not workers:
            return (
                "no_worker",
                "No worker is online, so nothing has picked this job up yet. "
                "Start a worker to process it.",
            )

        if not any(worker.pipeline_connected for worker in workers):
            return (
                "pipeline_not_connected",
                "A worker is online, but no pipeline is connected to it: the "
                "pipeline stages are not implemented yet. The job stays pending "
                "until they are.",
            )

        return "waiting_for_worker", "Waiting for a worker to pick this job up."
