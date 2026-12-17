"""Celery task of the road sections with a registered speed limit (app/modules/m03_maps/speed_sections.py)."""
from app.workers.celery_app import celery_app
from app.workers.job_tasks import _run


@celery_app.task(name="app.workers.celery_app.sync_speed_sections")
def sync_speed_sections(force: bool = False):
    from app.modules.m03_maps import speed_sections
    return _run(lambda db: speed_sections.sync_if_due(db, force=force))
