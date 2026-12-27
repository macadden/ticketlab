"""Documented error answers of the routes (15-errors.md)."""

from typing import Any

from app.api.v1.schemas.problem import Problem


def problems(*statuses: int) -> dict[int | str, dict[str, Any]]:
    """`responses=` entries; 422 is listed too, replacing FastAPI's own validation schema."""
    return {status: {"model": Problem} for status in statuses}


# Every route behind require_caller(): malformed body, authentication, role or identity conflict,
# rate limit, Redis or PostgreSQL down.
CALLER = (400, 401, 403, 429, 503)
