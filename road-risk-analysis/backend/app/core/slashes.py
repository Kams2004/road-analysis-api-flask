"""
`/users` and `/users/` are the same address.

Starlette answers the one that is not declared with a 307 redirect to the other: every call of the
console (whose proxy ends all addresses with a slash) was made twice, its body sent twice. `install`
serves the declared route at once instead. The path seen by the rate limits and the audit trail is
the one the caller sent, as before.
"""
from urllib.parse import quote

from fastapi import FastAPI

_TRIED = "rr.other_slash"


def install(app: FastAPI) -> None:
    router = app.router
    not_found = router.default
    router.redirect_slashes = False

    async def other_slash(scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or scope.get(_TRIED) or path in ("", "/"):
            await not_found(scope, receive, send)
            return
        scope[_TRIED] = True
        scope["path"] = path.rstrip("/") or "/" if path.endswith("/") else path + "/"
        # kept in step, never removed: recent versions of uvicorn read it to write their log
        scope["raw_path"] = quote(scope["path"]).encode("ascii")
        await router(scope, receive, send)

    router.default = other_slash
