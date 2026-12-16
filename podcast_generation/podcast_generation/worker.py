"""The background jobs, run by one Huey consumer process that takes them from a queue kept in a SQLite file.

Run it with `uv run huey_consumer podcast_generation.worker.huey -k thread -w 4 -m 1` (see README).
"""
import asyncio
import logging
import os
import threading

from huey import SqliteHuey

from podcast_generation.services import db, generation, infographic_creation, reports, sources
from podcast_generation.settings import QUEUE_DB_PATH

log = logging.getLogger(__name__)

# Under pytest a task runs in the call that queues it, on an in-memory queue: no consumer is needed.
huey = SqliteHuey("podcast", filename=str(QUEUE_DB_PATH), results=False,
                  immediate=os.environ.get("ENVIRONMENT") == "pytest")

_recovery_lock = threading.Lock()
_recovered = False


@huey.on_startup()
def recover_interrupted() -> None:
    """Every worker thread calls this before taking its first task. The first one marks as failed the rows left
    running by the previous consumer; the rest wait on the lock, so no task starts before that is done."""
    global _recovered
    with _recovery_lock:
        if _recovered:
            return
        db.init()
        sources.recover_interrupted()
        generation.recover_interrupted()
        reports.recover_interrupted()
        infographic_creation.recover_interrupted()
        _recovered = True


def _still_wanted(kind: str, row: dict | None, status: str) -> bool:
    """A task queued before a consumer restart is taken after `recover_interrupted` has marked its row failed. The
    user was told it failed and may have started it again, so it must not run."""
    if row is not None and row["status"] == status:
        return True
    log.warning("Skipping %s: it is %s.", kind, row["status"] if row else "deleted")
    return False


@huey.task()
def ingest_source(slug: str) -> None:
    if _still_wanted(f"source {slug}", sources.get_source(slug), "processing"):
        sources.ingest(slug)


@huey.task()
def advance_job(job_id: str, decision: dict | None = None) -> None:
    if _still_wanted(f"job {job_id}", generation.get_job(job_id), "running"):
        generation.advance(job_id, decision)


@huey.task()
def make_infographic(infographic_id: str) -> None:
    if _still_wanted(f"infographic {infographic_id}", infographic_creation.get_infographic(infographic_id), "running"):
        infographic_creation.generate_infographic(infographic_id)


@huey.task()
def write_report(report_id: str, format_id: str, instructions: str, description: str) -> None:
    if _still_wanted(f"report {report_id}", reports.get_report(report_id), "running"):
        asyncio.run(reports.run_report(report_id, reports.get_report_format(format_id), instructions, description))
