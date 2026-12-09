"""
Road analysis of an already-processed video (ARR module, app/modules/m15_road_risk/road_service.py),
asked from the Jobs page or for all past videos at once.

The video file is deleted after processing: it is downloaded again from its cloud connection when
that connection is usable (pictures taken), otherwise the analysis works from the stored positions
and speeds only. One run takes a processing slot (same limit as the video jobs), so a batch of
re-runs never overloads the worker.
"""
import logging
import uuid
from pathlib import Path

from celery.exceptions import Retry

from app.modules.m07_ingestion import job_slots
# Only names job_tasks defines BEFORE it imports celery_app: when the API imports job_tasks first (an
# upload being queued), celery_app — and through it this module — loads in the middle of job_tasks.
# `_acquire` is defined after that point: asked for here, every upload failed with "Could not queue
# the job: cannot import name '_acquire'" (imports from a drive are queued by the worker, where
# celery_app loads first, and were not affected).
from app.workers import job_tasks
from app.workers.job_tasks import CAPACITY_RETRY_S, TEMP_DIR, _run
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(bind=True, name="app.workers.celery_app.road_analysis", max_retries=None)
def road_analysis(self, job_id: str, requested_by: str = None, download: bool = True):
    """`download=False`: re-measure from the stored positions only, keeping the earlier pictures of the
    events found again (minutes for all the videos instead of downloading each one again)."""
    r = job_slots.client()
    key = f"road-{job_id}"
    acquired = False
    try:
        capacity = _run(lambda db: _capacity(db))
        acquired = job_tasks._acquire(r, key, capacity)
        if not acquired:
            raise self.retry(countdown=CAPACITY_RETRY_S, max_retries=None)
        return _run(lambda db: _analyse(db, job_id, requested_by, download))
    except Retry:
        raise
    except Exception:
        logger.exception(f"[Road {job_id}] failed")
        return "failed"
    finally:
        if acquired:
            try:
                job_slots.release(r, key)
            except Exception:
                pass


async def _capacity(db) -> int:
    from app.core.settings_service import get_section
    return (await get_section(db, "processing")).max_concurrent_jobs


async def _analyse(db, job_id: str, requested_by, download: bool = True):
    import os
    from app.modules.m07_ingestion import job_service
    from app.modules.m07_ingestion.models.cloud_connection import CloudConnection
    from app.modules.m07_ingestion.models.job import CLOUD_SOURCES, Job
    from app.modules.m15_road_risk import road_service

    job = await db.get(Job, job_id)
    if job is None:
        return "skipped"
    path, temp = None, None
    if job.source_path and os.path.exists(job.source_path):
        path = job.source_path
    elif download and job.source_type in CLOUD_SOURCES and job.source_ref and job.connection_id:
        conn = await db.get(CloudConnection, job.connection_id)
        if job_service.connection_usable(conn):
            ext = Path(job.filename or "").suffix.lower() or ".mp4"
            temp = str(TEMP_DIR / f"road-{uuid.uuid4().hex}{ext}")
            TEMP_DIR.mkdir(parents=True, exist_ok=True)
            try:
                from app.workers.job_tasks import fetch_source
                await fetch_source(db, conn, job.source_ref, temp)
                await db.commit()                     # refreshed tokens
                from app.modules.m07_ingestion import media_rewrap
                temp = media_rewrap.readable_video(temp)        # a recorder's ASF file: rewrapped as MP4
                path = temp
            except Exception as exc:
                logger.warning(f"[Road {job_id}] video not downloaded again ({exc}) — positions only")
                Path(temp).unlink(missing_ok=True)
                temp = None
    try:
        run = await road_service.run_for_job(db, job, path, requested_by=requested_by)
        return run.status
    finally:
        if temp:
            Path(temp).unlink(missing_ok=True)
