"""Starts a worker:  python -m apr.entrypoints.worker

No pipeline runner is connected yet, because the pipeline stages are not
implemented. The worker still reports that it is online and that no
pipeline is connected, so the web application can explain why jobs stay
pending. To connect the engine later, build a PipelineOrchestrator and
pass it as `runner`; nothing else has to change.
"""

from __future__ import annotations

import logging
import socket
import time
from datetime import datetime, timezone

from apr.api.settings import Settings
from apr.infrastructure.sqlite_app_store import SQLiteAppStore
from apr.infrastructure.sqlite_job_store import SQLiteJobStore
from apr.workers.worker import JobWorker

POLL_SECONDS = 5


def _now() -> datetime:
    return datetime.now(timezone.utc)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    settings = Settings.from_env()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    worker = JobWorker(
        worker_id=f"{socket.gethostname()}-worker",
        submissions=SQLiteAppStore(settings.app_db),
        job_store=SQLiteJobStore(settings.jobs_db, clock=_now),
        clock=_now,
        runner=None,
    )
    logging.info("worker %s online; no pipeline runner connected", worker.worker_id)
    while True:
        worker.run_once()
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
