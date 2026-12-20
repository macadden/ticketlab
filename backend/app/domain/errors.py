"""Base of the TicketLab exception hierarchy (docs/spec/15-errors.md).

Pure Python: no FastAPI import. Each concrete class declares its metadata as class attributes and
the single handler in app/api/errors.py reads them (open/closed, 10-design.md). Day 1B adds only
the base; Day 2 adds DomainError, AccessError, RequestError and the catalogue.
"""

from collections.abc import Mapping
from typing import ClassVar, Literal

type LogLevelName = Literal["info", "warning", "error", "critical"]


class TicketLabError(Exception):
    code: ClassVar[str]
    http_status: ClassVar[int]
    title: ClassVar[str]  # fixed English title
    detail_template: ClassVar[str | None] = None
    log_event: ClassVar[str]  # event name from 14-logging.md
    log_level: ClassVar[LogLevelName]  # level of that line, per branch of the hierarchy
    retryable: ClassVar[bool] = False  # Celery autoretry only when True
    retry_after_s: ClassVar[int | None] = None  # Retry-After header and extension (429, 503)

    def __init__(
        self,
        *,
        params: Mapping[str, str | int] | None = None,
        log_context: Mapping[str, str | int] | None = None,
    ) -> None:
        # params fill detail_template and reach the client; log_context reaches only the log.
        # Neither may hold personal data, tokens or user-written text.
        self.params: Mapping[str, str | int] = dict(params or {})
        self.log_context: Mapping[str, str | int] = dict(log_context or {})
        super().__init__(self.code)

    @property
    def detail(self) -> str | None:
        if self.detail_template is None:
            return None
        return self.detail_template.format_map(self.params)
