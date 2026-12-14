"""The worker: takes pending jobs and hands them to a pipeline runner.

The worker is the only part that starts pipeline execution. The web
application never does.

`runner` is anything with ``run(*, job_id, worker_id)``. A
PipelineOrchestrator fits as it is: it claims the job itself, so the job
becomes RUNNING only when it has really been taken. When no runner is
connected (the pipeline stages are not implemented yet) the worker stays
online and reports that, but it never claims a job, so jobs stay PENDING
and the application can say why.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Protocol

from apr.application.models import Submission
from apr.contracts.jobs import JobState

logger = logging.getLogger(__name__)

_PAGE = 50


class JobRunner(Protocol):
    def run(self, *, job_id: str, worker_id: str) -> None: ...


class WorkerSubmissions(Protocol):
    def oldest_submissions(self, limit: int, offset: int = 0) -> list[Submission]: ...
    def record_worker(
        self, worker_id: str, seen_at: datetime, pipeline_connected: bool
    ) -> None: ...


class WorkerJobs(Protocol):
    def get(self, job_id: str): ...


class JobWorker:
    def __init__(
        self,
        *,
        worker_id: str,
        submissions: WorkerSubmissions,
        job_store: WorkerJobs,
        clock: Callable[[], datetime],
        runner: JobRunner | None = None,
    ) -> None:
        if not worker_id:
            raise ValueError("worker_id must not be empty")
        self.worker_id = worker_id
        self._submissions = submissions
        self._jobs = job_store
        self._clock = clock
        self._runner = runner

    def heartbeat(self) -> None:
        self._submissions.record_worker(
            self.worker_id, self._clock(), self._runner is not None
        )

    def run_once(self) -> str | None:
        """Report presence and run at most one pending job. Return its id."""
        self.heartbeat()

        if self._runner is None:
            return None

        job_id = self._next_pending()

        if job_id is None:
            return None

        try:
            self._runner.run(job_id=job_id, worker_id=self.worker_id)
        except Exception:
            # The runner records permanent failures itself. Anything that
            # reaches here (a transient error, a lost claim) is logged and
            # the worker carries on; the job state in the store is the truth.
            logger.exception("job %s did not finish", job_id)

        return job_id

    def _next_pending(self) -> str | None:
        offset = 0
        while True:
            page = self._submissions.oldest_submissions(_PAGE, offset)
            for submission in page:
                if self._jobs.get(submission.job_id).state is JobState.PENDING:
                    return submission.job_id
            if len(page) < _PAGE:
                return None
            offset += _PAGE
