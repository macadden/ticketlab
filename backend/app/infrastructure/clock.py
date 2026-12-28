"""The application clock injected into the services (timezone-aware UTC)."""

from datetime import UTC, datetime


def utc_now() -> datetime:
    return datetime.now(UTC)
