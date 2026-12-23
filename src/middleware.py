"""Application-level middleware."""

import logging
import time

from starlette import status
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src import metrics
from src.logs import new_request_id, request_id
from src.version import API_VERSION

logger = logging.getLogger(__name__)


def _content_length(scope: Scope) -> int | None:
    """The body size the client claims, or ``None`` if it claims nothing."""
    for name, value in scope.get("headers") or ():
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


class BodySizeLimitMiddleware:
    """Refuse an oversized request body before it is read into memory.

    The per-entry ceilings in ``push_entries`` are the contract, but they are
    read off an already-parsed body: by the time one of them runs, the whole
    request has been buffered and built into up to ``max_push_batch`` models.
    This answers a different question - not "is this row too large" but "is this
    worth reading at all" - so it has to sit in front of that, not beside it.

    Pure ASGI rather than ``BaseHTTPMiddleware`` because the check belongs on the
    receive channel. ``Content-Length`` is a claim the client makes, and a
    chunked request makes no claim at all, so the running total is the only
    thing that actually bounds anything.

    **Why it answers from inside the receive channel.** Raising out of
    ``receive`` does stop the read, but nobody ever sees the reason: FastAPI
    wraps every body read in ``except Exception`` and re-raises it as its own
    400 "There was an error parsing the body", so the exception never reaches
    this middleware. So the refusal is sent here, at the moment the total goes
    over, and the stream is then closed as a disconnect - which unwinds the
    route without running it. Whatever the framework says afterwards is dropped,
    because the answer has already gone out.
    """

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # WebSocket frames are bounded by the socket layer; lifespan has no body.
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        declared = _content_length(scope)
        if declared is not None and declared > self.max_bytes:
            # Nothing has been read at all on this path.
            await self._refuse(scope, send)
            return

        read = 0
        answered = False

        async def counting_receive() -> Message:
            nonlocal read, answered
            message = await receive()
            if message["type"] != "http.request":
                return message
            read += len(message.get("body", b""))
            if read <= self.max_bytes or answered:
                return message
            answered = True
            await self._refuse(scope, send)
            # Not a truncated body: a truncation could in principle parse, and
            # then the route would run for a request already refused. A
            # disconnect makes the read raise instead, so it cannot.
            return {"type": "http.disconnect"}

        async def guarded_send(message: Message) -> None:
            # The 413 is already on the wire, so the framework's own answer to
            # the aborted read has nowhere to go.
            if not answered:
                await send(message)

        await self.app(scope, counting_receive, guarded_send)

    async def _refuse(self, scope: Scope, send: Send) -> None:
        response = JSONResponse(
            {"detail": f"Request body is over the {self.max_bytes} byte limit."},
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
        )
        # `receive` is unused by a response with no background task, and there
        # is nothing left worth reading on this connection anyway.
        await response(scope, _no_receive, send)


async def _no_receive() -> Message:  # pragma: no cover - defensive
    return {"type": "http.disconnect"}


class RequestLogMiddleware:
    """One log line and one timing per request, under an id the reply also carries.

    Logs the route template (`/spaces/{space_id}`), never the path or the query: a
    path can hold an invite code. The id is always ours, so a client cannot write
    its own text into the log. Outermost, so a refusal by any other middleware is
    counted too.
    """

    # Polled every few seconds by the container health check and the metrics reader.
    _QUIET = frozenset({"/internal/healthz", "/internal/metrics"})

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        rid = new_request_id()
        token = request_id.set(rid)
        started = time.perf_counter()
        code = 500

        async def send_with_id(message: Message) -> None:
            nonlocal code
            if message["type"] == "http.response.start":
                code = message["status"]
                message.setdefault("headers", []).append((b"x-request-id", rid.encode()))
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            ms = (time.perf_counter() - started) * 1000
            route = getattr(scope.get("route"), "path", None) or "unmatched"
            method = scope["method"]
            metrics.http_ms.observe(ms, route=route, method=method, status=f"{code // 100}xx")
            level = logging.DEBUG if route in self._QUIET and code < 500 else logging.INFO
            state = scope.get("state") or {}
            logger.log(
                level,
                "request",
                extra={"fields": {
                    "method": method, "route": route, "status": code, "ms": round(ms, 1),
                    "user_id": state.get("user_id"),
                }},
            )
            request_id.reset(token)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Adds common defensive HTTP headers + the API contract version to every response."""

    async def dispatch(self, request: Request, call_next) -> Response:
        response: Response = await call_next(request)
        response.headers["X-API-Version"] = API_VERSION
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "geolocation=(), camera=(), microphone=()"
        # `setdefault`, not assignment: this default suits a JSON API and would
        # block the inline style and script the HTML pages in `src/web` are built
        # from, so those routes set their own (tighter in every other respect).
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'none'; connect-src 'self'; frame-ancestors 'none'",
        )
        # HSTS on HTTPS only. Behind Caddy the hop to this process is plain HTTP, so
        # the scheme is https only because uvicorn runs with --proxy-headers and
        # trusts Caddy's X-Forwarded-Proto (--forwarded-allow-ips is Caddy's fixed
        # address, see the Dockerfile and docker-compose.prod.yml). Without that
        # trust this branch never ran. Caddy sets the same header at the edge; this
        # one covers any deployment that terminates TLS elsewhere. Local dev over
        # http://localhost gets none, which is right.
        if request.url.scheme == "https":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response
