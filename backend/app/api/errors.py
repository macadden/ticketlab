"""The single generic TicketLabError handler (docs/spec/15-errors.md, "Handler pipeline").

It reads only class attributes, never the exception type (open/closed, 10-design.md), and never
puts str(exc), driver messages or log_context in the body (S-27, CWE-209). Each handled error is
logged once here, at the level its class declares, with log_context as fields and no stack trace;
unexpected exceptions are handled by RequestContextMiddleware (error.unhandled, with the stack).
"""

import structlog
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api.v1.schemas.problem import Problem
from app.domain.errors import TicketLabError
from app.infrastructure.logging.handled import log_handled_error

PROBLEM_MEDIA_TYPE = "application/problem+json"
ERROR_TYPE_BASE = "https://ticketlab.dev/errors/"
# 500 and 503 never carry a detail: only type, title, status, code, request_id (and retry_after_s
# on 503).
_NO_DETAIL_STATUSES = frozenset({500, 503})


def current_request_id() -> str | None:
    request_id = structlog.contextvars.get_contextvars().get("request_id")
    return request_id if isinstance(request_id, str) else None


def _response(problem: Problem, retry_after_s: int | None = None) -> JSONResponse:
    headers = {"Cache-Control": "no-store"}
    if retry_after_s is not None:
        headers["Retry-After"] = str(retry_after_s)
    return JSONResponse(
        status_code=problem.status,
        content=problem.model_dump(exclude_none=True),
        media_type=PROBLEM_MEDIA_TYPE,
        headers=headers,
    )


def problem_response(exc: TicketLabError, request_id: str | None = None) -> JSONResponse:
    detail = None if exc.http_status in _NO_DETAIL_STATUSES else exc.detail
    problem = Problem(
        type=f"{ERROR_TYPE_BASE}{exc.code}",
        title=exc.title,
        status=exc.http_status,
        code=exc.code,
        detail=detail,
        retry_after_s=exc.retry_after_s,
        request_id=request_id,
    )
    return _response(problem, exc.retry_after_s)


def internal_error_response(request_id: str) -> JSONResponse:
    """500 internal_error for an unexpected exception: no detail, request_id only (S-27)."""
    problem = Problem(
        type=f"{ERROR_TYPE_BASE}internal_error",
        title="Internal error",
        status=500,
        code="internal_error",
        request_id=request_id,
    )
    return _response(problem)


async def _handle_ticketlab_error(_request: Request, exc: Exception) -> JSONResponse:
    # Registered only for TicketLabError; an explicit check, not an assert (-O strips asserts).
    if not isinstance(exc, TicketLabError):
        raise exc
    log_handled_error(exc)
    return problem_response(exc, current_request_id())


def register_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(TicketLabError, _handle_ticketlab_error)
