"""Shared bounded field types (06-api.md, "Hardening"; S-09)."""

from datetime import UTC, datetime
from typing import Annotated

from pydantic import AfterValidator, AwareDatetime, StringConstraints

_LINE_BREAKS = frozenset("\n\r\t")


def _single_line(value: str) -> str:
    # NUL would also be refused by PostgreSQL, as a 500.
    if not value.isprintable():
        raise ValueError("must not contain control characters")
    return value


def _multi_line(value: str) -> str:
    if any(not char.isprintable() and char not in _LINE_BREAKS for char in value):
        raise ValueError("must not contain control characters")
    return value


def _to_utc(value: datetime) -> datetime:
    try:
        return value.astimezone(UTC)
    except OverflowError:
        raise ValueError("out of range") from None


type _Trimmed80 = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)
]
type _Trimmed120 = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
]
Line80 = Annotated[_Trimmed80, AfterValidator(_single_line)]
Line120 = Annotated[_Trimmed120, AfterValidator(_single_line)]
Description = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=4000),
    AfterValidator(_multi_line),
]
UtcDatetime = Annotated[AwareDatetime, AfterValidator(_to_utc)]
