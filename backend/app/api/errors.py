"""Exceptions to problem details (docs/spec/15-errors.md, "Handler pipeline").

One generic path for every TicketLabError: it reads only class attributes, never the exception type
(open/closed, 10-design.md), and never puts str(exc), driver messages or log_context in the body
(S-27, CWE-209). FastAPI's and Starlette's own errors are first translated into the catalogue.
Middlewares, whose exceptions never reach FastAPI's handlers, answer through error_response() too.
Unexpected exceptions are handled by RequestContextMiddleware (error.unhandled, with the stack).
"""

from collections.abc import Mapping, Sequence
from typing import Any

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException

from app.api.v1.schemas.problem import Problem, ProblemField
from app.domain.audit import AuditAction, AuditEvent, Operation, Outcome, ResourceType
from app.domain.errors import (
    FieldError,
    InvalidRequest,
    MalformedRequest,
    MethodNotAllowed,
    NotFound,
    TicketLabError,
)
from app.domain.ids import parse_id
from app.infrastructure.logging.handled import log_handled_error
from app.ports.audit import AuditTrail

PROBLEM_MEDIA_TYPE = "application/problem+json"
ERROR_TYPE_BASE = "https://ticketlab.dev/errors/"
# 500 and 503 never carry a detail: only type, title, status, code, request_id (and retry_after_s
# on 503).
_NO_DETAIL_STATUSES = frozenset({500, 503})
# Used only if rendering a problem fails; a constant, so it cannot fail too.
_STATIC_INTERNAL_ERROR = (
    b'{"type":"https://ticketlab.dev/errors/internal_error","title":"Internal error",'
    b'"status":500,"code":"internal_error"}'
)
# Where FastAPI found the value; dropped from the public field name.
_LOCATIONS = frozenset({"body", "query", "path", "header", "cookie"})
# Pydantic error type whose last loc item is a key chosen by the client.
_EXTRA_FIELD = "extra_forbidden"


def current_request_id() -> str | None:
    request_id = structlog.contextvars.get_contextvars().get("request_id")
    return request_id if isinstance(request_id, str) else None


def _response(
    problem: Problem, retry_after_s: int | None = None, headers: Mapping[str, str] | None = None
) -> JSONResponse:
    all_headers = {**(headers or {}), "Cache-Control": "no-store"}
    if retry_after_s is not None:
        all_headers["Retry-After"] = str(retry_after_s)
    return JSONResponse(
        status_code=problem.status,
        content=problem.model_dump(exclude_none=True),
        media_type=PROBLEM_MEDIA_TYPE,
        headers=all_headers,
    )


def problem_response(exc: TicketLabError, request_id: str | None = None) -> JSONResponse:
    detail = None if exc.http_status in _NO_DETAIL_STATUSES else exc.detail
    errors = [ProblemField(field=e.field, code=e.code, message=e.message) for e in exc.field_errors]
    problem = Problem(
        type=f"{ERROR_TYPE_BASE}{exc.code}",
        title=exc.title,
        status=exc.http_status,
        code=exc.code,
        detail=detail,
        retry_after_s=exc.retry_after,
        request_id=request_id,
        errors=errors or None,
    )
    return _response(problem, exc.retry_after, exc.response_headers)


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


def _audit_event(exc: TicketLabError, event: AuditAction) -> AuditEvent:
    context = dict(exc.log_context)
    operation = context.pop("action", None) or exc.operation
    if operation is None:
        raise TypeError(f"{type(exc).__name__} is audited but declares no operation")
    resource_type = context.pop("resource_type", None)
    resource_id = context.pop("resource_id", None)
    reason = context.pop("reason", None)
    return AuditEvent(
        event=event,
        operation=Operation(str(operation)),
        outcome=Outcome.FAILURE,
        level="warning" if exc.level == "warning" else "info",
        resource_type=None if resource_type is None else ResourceType(str(resource_type)),
        resource_id=None if resource_id is None else parse_id(str(resource_id)),
        reason=exc.code if reason is None else str(reason),
        fields={**context, "error_code": exc.code},
    )


def record_error(exc: TicketLabError, audit_trail: AuditTrail) -> None:
    """Exactly one line per handled error: audit stream, diagnostic log, or none (access only)."""
    if exc.log_event is not None and exc.log_event in AuditAction:
        audit_trail.record(_audit_event(exc, AuditAction(exc.log_event)))
    else:
        log_handled_error(exc)


def error_response(exc: TicketLabError, audit_trail: AuditTrail) -> Response:
    """Record the error once and render it. Shared by the FastAPI handlers and the middlewares."""
    record_error(exc, audit_trail)
    try:
        return problem_response(exc, current_request_id())
    except Exception:  # noqa: BLE001 - rendering an error must never fail (15-errors.md)
        return Response(
            _STATIC_INTERNAL_ERROR,
            status_code=500,
            media_type=PROBLEM_MEDIA_TYPE,
            headers={"Cache-Control": "no-store"},
        )


def _field_name(loc: Sequence[str | int]) -> str:
    parts = list(loc)
    if len(parts) > 1 and parts[0] in _LOCATIONS:
        parts = parts[1:]
    name = ""
    for part in parts:
        if isinstance(part, int):
            name += f"[{part}]"
        else:
            name += f".{part}" if name else part
    return name


def _from_validation(exc: RequestValidationError) -> TicketLabError:
    raw: Sequence[Mapping[str, Any]] = exc.errors()
    if any(error["type"] == "json_invalid" for error in raw):
        return MalformedRequest()
    errors = tuple(
        FieldError(field=_field_name(e["loc"]), code=e["type"], message=e["msg"]) for e in raw
    )
    # An unknown key is text written by the client: it never enters a log line (S-26).
    logged = {
        _field_name([*e["loc"][:-1], "<extra>"] if e["type"] == _EXTRA_FIELD else e["loc"])
        for e in raw
    }
    return InvalidRequest(errors, logged_fields=",".join(sorted(logged)))


def _from_http_exception(exc: HTTPException) -> TicketLabError | None:
    match exc.status_code:
        case 400:
            return MalformedRequest()  # FastAPI could not read or parse the body
        case 404:
            return NotFound()
        case 405:
            return MethodNotAllowed((exc.headers or {}).get("Allow"))
        case _:
            return None


def register_error_handlers(app: FastAPI, audit_trail: AuditTrail) -> None:
    # Each handler is registered for one type; the explicit checks replace asserts (-O strips them).
    async def handle_ticketlab_error(_request: Request, exc: Exception) -> Response:
        if not isinstance(exc, TicketLabError):
            raise exc
        return error_response(exc, audit_trail)

    async def handle_validation_error(_request: Request, exc: Exception) -> Response:
        if not isinstance(exc, RequestValidationError):
            raise exc
        return error_response(_from_validation(exc), audit_trail)

    async def handle_http_exception(_request: Request, exc: Exception) -> Response:
        translated = _from_http_exception(exc) if isinstance(exc, HTTPException) else None
        if translated is None:
            # TicketLab never raises HTTPException: an unmapped one is a bug (error.unhandled).
            raise exc
        return error_response(translated, audit_trail)

    app.add_exception_handler(TicketLabError, handle_ticketlab_error)
    app.add_exception_handler(RequestValidationError, handle_validation_error)
    app.add_exception_handler(HTTPException, handle_http_exception)
