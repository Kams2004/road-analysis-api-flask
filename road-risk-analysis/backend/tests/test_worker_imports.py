"""
The worker modules import one another (celery_app loads the task modules, which need names of
job_tasks). Whatever is imported first — the API queues an upload through job_tasks, the worker starts
from celery_app — the import must succeed: in a fresh interpreter each time, as a process starts.
"""
import subprocess
import sys

import pytest

FIRST = [
    "from app.workers.job_tasks import process_video",                      # the API queuing an upload
    "import app.workers.celery_app",                                        # the worker / beat
    "from app.workers import road_tasks",
    "from app.workers import import_tasks",
    "from app.modules.m07_ingestion import job_service; import app.workers.job_tasks",
]


@pytest.mark.parametrize("statement", FIRST)
def test_worker_modules_import_whatever_comes_first(statement):
    done = subprocess.run([sys.executable, "-W", "ignore", "-c", statement], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr.strip().splitlines()[-1:]
