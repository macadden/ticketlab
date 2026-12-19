"""The single generic TicketLabError handler (docs/spec/15-errors.md, "Handler pipeline").

It reads only class attributes, never the exception type (open/closed, 10-design.md), and never
puts str(exc), driver messages or log_context in the body (S-27, CWE-209).
Logging of the error (e.g. dependency.unavailable at ERROR) is wired with the logging
foundation in Day 1C.
"""

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api.v1.schemas.problem import Problem
from app.domain.errors import TicketLabError

PROBLEM_MEDIA_TYPE = "application/problem+json"
ERROR_TYPE_BASE = "https://ticketlab.dev/errors/"
# 500 and 503 never carry a detail: only type, title, status, code (and retry_after_s on 503).
_NO_DETAIL_STATUSES = frozenset({500, 503})


def problem_response(exc: TicketLabError) -> JSONResponse:
    detail = None if exc.http_status in _NO_DETAIL_STATUSES else exc.detail
    problem = Problem(
        type=f"{ERROR_TYPE_BASE}{exc.code}",
        title=exc.title,
        status=exc.http_status,
        code=exc.code,
        detail=detail,
        retry_after_s=exc.retry_after_s,
    )
    headers = {"Cache-Control": "no-store"}
    if exc.retry_after_s is not None:
        headers["Retry-After"] = str(exc.retry_after_s)
    return JSONResponse(
        status_code=exc.http_status,
        content=problem.model_dump(exclude_none=True),
        media_type=PROBLEM_MEDIA_TYPE,
        headers=headers,
    )


async def _handle_ticketlab_error(_request: Request, exc: Exception) -> JSONResponse:
    # Registered only for TicketLabError; an explicit check, not an assert (-O strips asserts).
    if not isinstance(exc, TicketLabError):
        raise exc
    return problem_response(exc)


def register_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(TicketLabError, _handle_ticketlab_error)
