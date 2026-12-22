"""Celery task of the mobile app's payments (app/modules/m16_billing/service.py)."""
from app.workers.celery_app import celery_app
from app.workers.job_tasks import _run


@celery_app.task(name="app.workers.celery_app.check_pending_payments")
def check_pending_payments():
    from app.modules.m16_billing import service
    return _run(service.refresh_all_pending)
