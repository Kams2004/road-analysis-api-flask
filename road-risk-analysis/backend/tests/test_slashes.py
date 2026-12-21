"""An address is served with or without its last slash, by one request."""
import httpx
import pytest
from fastapi import FastAPI, Request

from app.core import rate_limit, slashes


@pytest.fixture
async def client():
    app = FastAPI()
    seen = []

    @app.middleware("http")
    async def count(request: Request, call_next):
        seen.append(request.url.path)
        return await call_next(request)

    @app.get("/users/")
    async def users(q: str = ""):
        return {"users": q}

    @app.post("/jobs/{job}/chunk")
    async def chunk(job: str, request: Request):
        return {"job": job, "size": len(await request.body()), "route": request.scope["route"].path}
    slashes.install(app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c, seen


async def test_both_forms_in_one_request(client):
    c, seen = client
    for path in ("/users", "/users/"):
        r = await c.get(path, params={"q": "é a"})
        assert (r.status_code, r.json()) == (200, {"users": "é a"})
    r = await c.post("/jobs/7/chunk/", content=b"x" * 5000)
    assert r.json() == {"job": "7", "size": 5000, "route": "/jobs/{job}/chunk"}
    assert len(seen) == 3


async def test_errors_stay_errors(client):
    c, _ = client
    assert (await c.get("/nothing/")).status_code == 404
    assert (await c.get("/")).status_code == 404
    assert (await c.get("/jobs/7/chunk/")).status_code == 405


def test_the_sign_in_limits_see_both_forms():
    assert rate_limit.rule_for("POST", "/auth/login") == rate_limit.rule_for("POST", "/auth/login/") == "RATE_LIMIT_AUTH_PER_MIN"
    assert rate_limit.rule_for("POST", "/auth/mfa/verify/") == "RATE_LIMIT_AUTH_PER_MIN"


async def test_the_platform_redirects_nothing():
    from app.main import app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        for path in ("/health", "/health/", "/auth/me", "/auth/me/"):
            assert (await c.get(path)).status_code != 307


async def test_the_raw_path_is_kept():
    """The web server reads it after the answer, to write its log."""
    app = FastAPI()
    scopes = []

    @app.get("/places/{name}/")
    async def place(name: str, request: Request):
        scopes.append(request.scope)
        return name
    slashes.install(app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.get("/places/Edéa")).json() == "Edéa"
    assert scopes[0]["raw_path"] == b"/places/Ed%C3%A9a/"
