"""Pure ASGI middlewares, outermost first (06-api.md, "Hardening"): RequestContext, OriginVerify
(aws only), ClientAddress, TrustedHost, BodyGuard. FastAPI's handlers never see what they raise, so
each one renders its refusal through app/api/errors.py.

RequestContextMiddleware (14-logging.md, "Correlation"; 15-errors.md, "Handler pipeline") is the
outermost layer of the app. For every HTTP request it:
- generates request_id (UUIDv7 via new_id()); an incoming X-Request-ID is never trusted, and an
  incoming X-Apigw-Request-Id is kept as edge_request_id only when it matches the allowed shape;
- binds them to structlog's context and sets X-Request-ID on every response, errors included;
- writes one ticketlab.access line (http.request.completed) with the route template, never the raw
  path or query string (S-26), except for /api/v1/health*;
- is the API's last-resort handler: an unexpected exception logs error.unhandled once, with the
  stack trace, and answers 500 internal_error with request_id only (S-27).
"""

import hmac
import ipaddress
import re
import time
from collections.abc import Iterable, Sequence
from typing import Any

import structlog
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.errors import (
    current_request_id,
    error_response,
    internal_error_response,
    problem_response,
)
from app.domain.audit import AuditAction, AuditEvent, Operation, Outcome
from app.domain.errors import (
    Forbidden,
    MalformedRequest,
    NotFound,
    PayloadTooLarge,
    TicketLabError,
    UnsupportedMediaType,
)
from app.domain.identity import client_network, ip_hash
from app.domain.ids import new_id
from app.infrastructure.logging import LogEvent
from app.ports.audit import AuditTrail

log = structlog.get_logger(__name__)
access_log = structlog.get_logger("ticketlab.access")

REQUEST_ID_HEADER = "X-Request-ID"
_EDGE_REQUEST_ID = re.compile(r"^[A-Za-z0-9=-]{1,64}$")
# Matched by route template, never by path prefix: /api/v1/health-x/... is still logged.
HEALTH_ROUTES = frozenset({"/api/v1/health", "/api/v1/health/ready"})
# Requests that match no route (404, unknown paths) never log the path they asked for.
UNMATCHED_ROUTE = "<unmatched>"
# Access line only, as nginx does: the client left before any response started.
CLIENT_CLOSED_REQUEST = 499
MAX_USER_AGENT_CHARS = 200
# Uploads go to S3, never through the API (15-errors.md, payload_too_large).
MAX_BODY_BYTES = 64 * 1024


def _route_template(scope: Scope) -> str:
    """Full route template of the matched route, prefixes included; `<unmatched>` otherwise.

    FastAPI keeps included routers nested, so for a route reached through include_router,
    scope["route"].path is relative to the innermost router (`/health`, not `/api/v1/health`);
    the full template is in FastAPI's per-request route context. A route declared on the app
    itself has no such context and its path_format is already complete. Either way the value is
    a template, never the raw path (S-26); test_access_log.py pins both cases, so a FastAPI
    upgrade that moves the context fails a test instead of logging partial templates.
    """
    route = scope.get("route")
    if route is None:
        return UNMATCHED_ROUTE
    context = (scope.get("fastapi") or {}).get("effective_route_context")
    template = getattr(context if context is not None else route, "path_format", None)
    return template if isinstance(template, str) else UNMATCHED_ROUTE


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = str(new_id())
        headers = Headers(scope=scope)
        context: dict[str, Any] = {"request_id": request_id}
        edge_request_id = headers.get("x-apigw-request-id")
        if edge_request_id is not None and _EDGE_REQUEST_ID.fullmatch(edge_request_id):
            context["edge_request_id"] = edge_request_id
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(**context)

        started = time.perf_counter()
        state = {"status": 500, "bytes": 0, "started": False}

        async def send_with_request_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                state["status"] = message["status"]
                state["started"] = True
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            elif message["type"] == "http.response.body":
                state["bytes"] = int(state["bytes"]) + len(message.get("body", b""))
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
            if not state["started"]:
                state["status"] = CLIENT_CLOSED_REQUEST
        except Exception:  # last-resort API handler (15-errors.md, principle 8)
            log.exception(LogEvent.ERROR_UNHANDLED, outcome="error", error_code="internal_error")
            if not state["started"]:
                response = internal_error_response(request_id)
                await response(scope, receive, send_with_request_id)
        finally:
            route = _route_template(scope)
            if route not in HEALTH_ROUTES:
                user_agent = headers.get("user-agent")
                access_log.info(
                    LogEvent.HTTP_REQUEST_COMPLETED,
                    http_method=scope.get("method"),
                    route=route,
                    status=state["status"],
                    duration_ms=round((time.perf_counter() - started) * 1000, 1),
                    response_bytes=state["bytes"],
                    user_agent=None if user_agent is None else user_agent[:MAX_USER_AGENT_CHARS],
                )
            structlog.contextvars.clear_contextvars()


def _is_loopback(scope: Scope) -> bool:
    """Whether the socket peer is this container. Never read from a forwarded header: uvicorn runs
    with --no-proxy-headers, so scope["client"] is always the real peer."""
    client = scope.get("client")
    if client is None:
        return False
    try:
        return ipaddress.ip_address(client[0]).is_loopback
    except ValueError:
        return False


class OriginVerifyMiddleware:
    """S-01: only requests that crossed our CloudFront distribution reach the API (aws only).

    The health routes answer without the header to the container's own healthcheck and to nobody
    else: any other peer passes the origin check first and then gets the standard 404.
    """

    def __init__(
        self, app: ASGIApp, accepted_values: Iterable[str], audit_trail: AuditTrail
    ) -> None:
        self.app = app
        self._accepted = tuple(value.encode() for value in accepted_values)
        self._audit_trail = audit_trail

    def _is_valid(self, value: bytes) -> bool:
        # Every accepted value is compared, in constant time, whatever the first result was.
        matches = [hmac.compare_digest(value, accepted) for accepted in self._accepted]
        return any(matches)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        is_health = scope["path"] in HEALTH_ROUTES
        if is_health and _is_loopback(scope):
            await self.app(scope, receive, send)
            return
        values = [value for name, value in scope["headers"] if name == b"x-origin-verify"]
        if len(values) != 1 or not self._is_valid(values[0]):
            self._audit_trail.record(
                AuditEvent(
                    event=AuditAction.ORIGIN_REJECTED,
                    operation=Operation.ORIGIN_VERIFY,
                    outcome=Outcome.FAILURE,
                    level="warning",
                    reason="mismatch" if values else "missing",
                )
            )
            # Rendered directly: error_response() would add an authz.denied line to origin.rejected.
            await problem_response(Forbidden(), current_request_id())(scope, receive, send)
            return
        if is_health:
            await error_response(NotFound(), self._audit_trail)(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _viewer_address(values: Sequence[str]) -> str | None:
    """Address of CloudFront-Viewer-Address: `<ip>:<port>`, IPv6 with or without brackets."""
    if len(values) != 1:
        return None
    host, separator, port = values[0].rpartition(":")
    if not separator or not port.isdecimal():
        return None
    return host.removeprefix("[").removesuffix("]")


class ClientAddressMiddleware:
    """Bind ip_hash for the logs and the IP buckets (S-05, S-26). The raw IP goes no further.

    It runs inside the origin check: in aws the viewer header is trustworthy only after it. Without
    a usable address nothing is bound, and a rate-limited route then answers 403 (fail closed).
    """

    def __init__(self, app: ASGIApp, *, behind_edge: bool, identity_pepper: bytes) -> None:
        self.app = app
        self._behind_edge = behind_edge
        self._pepper = identity_pepper

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            if self._behind_edge:
                address = _viewer_address(Headers(scope=scope).getlist("cloudfront-viewer-address"))
            else:
                client = scope.get("client")
                address = None if client is None else client[0]
            network = None if address is None else client_network(address)
            if network is not None:
                hashed = ip_hash(self._pepper, network)
                scope.setdefault("state", {})["ip_hash"] = hashed
                structlog.contextvars.bind_contextvars(ip_hash=hashed)
        await self.app(scope, receive, send)


class TrustedHostMiddleware:
    """S-15: exact Host allow-list. Like Starlette's, but it answers with our problem details."""

    def __init__(self, app: ASGIApp, allowed_hosts: Iterable[str], audit_trail: AuditTrail) -> None:
        self.app = app
        self._allowed = frozenset(allowed_hosts)
        self._audit_trail = audit_trail

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            hosts = Headers(scope=scope).getlist("host")
            name = hosts[0].partition(":")[0].lower() if len(hosts) == 1 else ""
            if name not in self._allowed:
                response = error_response(MalformedRequest(), self._audit_trail)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


class BodyGuardMiddleware:
    """413 for bodies over 64 KB and 415 for bodies that are not application/json (S-27).

    The body is read here, up to the limit, and replayed to the app. Counting inside the app's own
    receive() would not work: FastAPI turns any exception raised while it reads a body into a 400.
    """

    def __init__(self, app: ASGIApp, audit_trail: AuditTrail) -> None:
        self.app = app
        self._audit_trail = audit_trail

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        body = bytearray()
        more_body = True
        while more_body:
            message = await receive()
            if message["type"] != "http.request":
                return  # the client disconnected: there is nobody to answer
            body += message.get("body", b"")
            if len(body) > MAX_BODY_BYTES:
                await self._refuse(PayloadTooLarge(), scope, receive, send)
                return
            more_body = message.get("more_body", False)
        media_type = headers.get("content-type", "").partition(";")[0].strip().lower()
        if body and media_type != "application/json":
            await self._refuse(UnsupportedMediaType(), scope, receive, send)
            return

        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)

    async def _refuse(
        self, exc: TicketLabError, scope: Scope, receive: Receive, send: Send
    ) -> None:
        await error_response(exc, self._audit_trail)(scope, receive, send)
