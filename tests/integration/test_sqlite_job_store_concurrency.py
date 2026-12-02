"""Concurrency tests for SQLiteJobStore.claim.

Several workers, each with its own store object and its own database
connection, start at the same moment and try to take the same job.
Exactly one of them may succeed.
"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from apr.infrastructure.sqlite_job_store import SQLiteJobStore

WORKERS = 8
ROUNDS = 10


def _race(db_path, clock, job_id):
    """Release every worker at the same moment and collect what each gets."""
    barrier = Barrier(WORKERS)

    def worker(number):
        store = SQLiteJobStore(db_path, clock=clock)
        barrier.wait()
        return store.claim(
            job_id,
            worker_id=f"worker-{number}",
            lease_seconds=60,
        )

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = [pool.submit(worker, number) for number in range(WORKERS)]
        return [future.result() for future in futures]


def test_only_one_of_many_workers_gets_a_pending_job(db_path, clock):
    for round_number in range(ROUNDS):
        job_id = f"pending-{round_number}"
        SQLiteJobStore(db_path, clock=clock).create(job_id)

        results = _race(db_path, clock, job_id)
        grants = [result for result in results if result is not None]

        assert len(grants) == 1
        assert grants[0].fencing_token == 1


def test_only_one_of_many_workers_takes_over_an_expired_lease(db_path, clock):
    for round_number in range(ROUNDS):
        job_id = f"expired-{round_number}"
        first = SQLiteJobStore(db_path, clock=clock)
        first.create(job_id)
        first.claim(job_id, worker_id="dead-worker", lease_seconds=60)
        clock.advance(60)

        results = _race(db_path, clock, job_id)
        grants = [result for result in results if result is not None]

        assert len(grants) == 1
        assert grants[0].fencing_token == 2
        clock.advance(120)
