"""Re-downloading a job's source (road analysis re-run, job retry) goes through the provider class,
so a OneDrive shared-folder id ("<drive>!<item>") is fetched from its drive and a broken transfer resumes."""
from types import SimpleNamespace

import pytest

from app.modules.m07_ingestion import cloud_providers, cloud_storage
from app.workers import celery_app  # noqa: F401 — loaded first, as in the worker (avoids the import cycle)
from app.workers import job_tasks


class FakeProvider:
    def __init__(self, fail_first=False):
        self.calls = []
        self.fail_first = fail_first

    async def download(self, token, file_id, dest, *, offset=0, on_progress=None, client=None):
        self.calls.append((token, file_id, offset))
        if self.fail_first and len(self.calls) == 1:
            with open(dest, "wb") as fh:
                fh.write(b"abc")
            raise cloud_providers.TransientCloudError("connection reset")
        with open(dest, "ab") as fh:
            fh.write(b"defg")
        return 7


async def _token(db, conn, *a, **k):
    return "tok"


@pytest.mark.asyncio
async def test_shared_item_goes_through_the_provider(monkeypatch, tmp_path):
    prov = FakeProvider()
    monkeypatch.setattr(cloud_providers, "get_provider", lambda pid: prov)
    monkeypatch.setattr(cloud_storage, "connection_token", _token)
    dest = str(tmp_path / "v.mp4")
    await job_tasks.fetch_source(None, SimpleNamespace(provider="onedrive"), "b!DRIVE!ITEM", dest)
    assert prov.calls == [("tok", "b!DRIVE!ITEM", 0)]


@pytest.mark.asyncio
async def test_transient_failure_resumes_where_it_stopped(monkeypatch, tmp_path):
    prov = FakeProvider(fail_first=True)
    monkeypatch.setattr(cloud_providers, "get_provider", lambda pid: prov)
    monkeypatch.setattr(cloud_storage, "connection_token", _token)
    dest = str(tmp_path / "v.mp4")
    size = await job_tasks.fetch_source(None, SimpleNamespace(provider="onedrive"), "x!y", dest)
    assert [c[2] for c in prov.calls] == [0, 3]          # second attempt resumes after the 3 bytes on disk
    assert size == 7 and open(dest, "rb").read() == b"abcdefg"
