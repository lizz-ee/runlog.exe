"""Authenticate the desktop's loopback API without exposing tokens in responses."""

import hmac
import re

from starlette.datastructures import Headers, QueryParams
from starlette.responses import JSONResponse


AUTH_PROTOCOL = "runlog-token-v1"


def _media_query_allowed(path: str) -> bool:
    return (
        path in ("/api/sse/events", "/api/capture/frame")
        or path.startswith(("/api/capture/clips/", "/api/capture/clip/", "/api/capture/thumbnail/"))
        or re.fullmatch(r"/api/runs/\d+/evidence/[A-Za-z_]+", path) is not None
    )


class LoopbackAuthMiddleware:
    def __init__(self, app, token: str = "", allowed_origins=()):
        self.app = app
        self.token = token.encode("utf-8")
        self.allowed_origins = frozenset(allowed_origins)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        method = scope["method"]
        if method == "OPTIONS" or (path == "/" and method in ("GET", "HEAD")):
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        if self.token:
            provided = headers.get("x-runlog-token", "")
            if not provided and method in ("GET", "HEAD") and _media_query_allowed(path):
                provided = QueryParams(scope.get("query_string", b"")).get("token", "")
            if not hmac.compare_digest(provided.encode("utf-8"), self.token):
                response = JSONResponse({"detail": "RunLog API authentication required"}, status_code=401)
                await response(scope, receive, send)
                return
        else:
            # Direct development servers can be called by local tools, while
            # remote pages cannot use form POSTs or opaque-origin requests.
            origin = headers.get("origin")
            if (origin and origin not in self.allowed_origins) or headers.get("sec-fetch-site") == "cross-site":
                response = JSONResponse({"detail": "Untrusted request origin"}, status_code=403)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
