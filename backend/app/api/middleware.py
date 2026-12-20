"""RequestContextMiddleware (14-logging.md, "Correlation"; 15-errors.md, "Handler pipeline").

Pure ASGI and the outermost layer of the app. For every HTTP request it:
- generates request_id (UUIDv7 via new_id()); an incoming X-Request-ID is never trusted, and an
  incoming X-Apigw-Request-Id is kept as edge_request_id only when it matches the allowed shape;
- binds them to structlog's context and sets X-Request-ID on every response, errors included;
- writes one ticketlab.access line (http.request.completed) with the route template, never the raw
  path or query string (S-26), except for /api/v1/health*;
- is the API's last-resort handler: an unexpected exception logs error.unhandled once, with the
  stack trace, and answers 500 internal_error with request_id only (S-27).
"""

import re
import time
from typing import Any

import structlog
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.errors import internal_error_response
from app.domain.ids import new_id
from app.infrastructure.logging import LogEvent

log = structlog.get_logger(__name__)
access_log = structlog.get_logger("ticketlab.access")

REQUEST_ID_HEADER = "X-Request-ID"
_EDGE_REQUEST_ID = re.compile(r"^[A-Za-z0-9=-]{1,64}$")
# Matched by route template, never by path prefix: /api/v1/health-x/... is still logged.
_EXCLUDED_ROUTES = frozenset({"/api/v1/health", "/api/v1/health/ready"})
# Requests that match no route (404, unknown paths) never log the path they asked for.
UNMATCHED_ROUTE = "<unmatched>"
MAX_USER_AGENT_CHARS = 200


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
        except Exception:  # last-resort API handler (15-errors.md, principle 8)
            log.exception(LogEvent.ERROR_UNHANDLED, outcome="error", error_code="internal_error")
            if not state["started"]:
                response = internal_error_response(request_id)
                await response(scope, receive, send_with_request_id)
        finally:
            route = _route_template(scope)
            if route not in _EXCLUDED_ROUTES:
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
