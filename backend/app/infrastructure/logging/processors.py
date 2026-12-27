"""structlog processors of the TicketLab chain (docs/spec/14-logging.md, "Implementation").

Order (configure.py): merge_contextvars -> add_log_level -> add_timestamp -> add_service_fields ->
normalise_logger_name -> filter_allowed_keys -> format_exception -> redact -> sanitize -> renderer.

S-26 (CWE-532, CWE-117): the allow-list is the primary control; redact is defence in depth and
also runs over stack traces; sanitize escapes control characters so one call is one line.
"""

import json
import re
import sys
import traceback
from collections.abc import Iterable, MutableMapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from app.infrastructure.logging.events import LogEvent, allowed_keys

type EventDict = MutableMapping[str, Any]

MAX_STRING_CHARS = 256
# Stack traces keep their last part (the exception and the frames nearest to it), so the full
# line stays under Docker's 16 KB line limit (json-file and awslogs split longer lines).
MAX_EXC_INFO_CHARS = 8192
MAX_LINE_CHARS = 15_000
_ERROR_LEVELS = frozenset({"error", "critical"})


class UnknownLogKeyError(ValueError):
    """A log call used a key outside the schema and the event's fields (log_strict=True only)."""

    def __init__(self, keys: Iterable[str]) -> None:
        # Key names only, never values.
        super().__init__("unknown log keys: " + ", ".join(sorted(keys)))


def add_timestamp(_logger: object, _method: str, event_dict: EventDict) -> EventDict:
    # RFC 3339 UTC with milliseconds and Z (ASVS 16.2.2).
    now = datetime.now(UTC).isoformat(timespec="milliseconds")
    event_dict["timestamp"] = now.removesuffix("+00:00") + "Z"
    return event_dict


class AddServiceFields:
    def __init__(self, *, service: str, env: str, version: str) -> None:
        self._fields = {"service": service, "env": env, "version": version}

    def __call__(self, _logger: object, _method: str, event_dict: EventDict) -> EventDict:
        event_dict.update(self._fields)
        return event_dict


def normalise_logger_name(_logger: object, _method: str, event_dict: EventDict) -> EventDict:
    # Modules log with structlog.get_logger(__name__) ("app.api.middleware"); the schema names the
    # stream ticketlab.<module>. Third-party names (uvicorn, celery, sqlalchemy) are kept.
    name = event_dict.get("logger")
    if isinstance(name, str) and (name == "app" or name.startswith("app.")):
        event_dict["logger"] = "ticketlab" + name.removeprefix("app")
    return event_dict


# structlog's ProcessorFormatter bookkeeping; remove_processors_meta deletes them before rendering.
STRUCTLOG_META_KEYS = frozenset({"_record", "_from_structlog"})


def _is_plain_scalar(value: object) -> bool:
    return value is None or isinstance(value, bool | int | float)


class FilterAllowedKeys:
    """Keep only schema keys and the event's declared fields; unknown keys raise when strict."""

    def __init__(self, *, strict: bool) -> None:
        self._strict = strict

    def __call__(self, _logger: object, _method: str, event_dict: EventDict) -> EventDict:
        allowed = allowed_keys(event_dict.get("event"))
        # Only structlog's own bookkeeping keys are exempt (removed before rendering); any other
        # key, underscore-prefixed or not, must be in the allow-list.
        unknown = [k for k in event_dict if k not in allowed and k not in STRUCTLOG_META_KEYS]
        if unknown:
            if self._strict:
                raise UnknownLogKeyError(unknown)
            for key in unknown:
                del event_dict[key]
        return event_dict


def _exc_tuple(value: object) -> tuple[type[BaseException], BaseException, Any] | None:
    if isinstance(value, BaseException):
        return type(value), value, value.__traceback__
    if isinstance(value, tuple) and len(value) == 3 and isinstance(value[1], BaseException):
        return value[0], value[1], value[2]
    if value is True:
        current = sys.exc_info()
        if current[1] is not None:
            return current[0], current[1], current[2]
    return None


def format_exception(_logger: object, _method: str, event_dict: EventDict) -> EventDict:
    """Turn exc_info into exc_type and, at ERROR and above only, a stack trace string.

    Runs before redact and sanitize, so the stack trace (and the exception messages in it) is
    redacted, escaped and capped like any other string (14-logging.md; approved 2026-12-20).
    """
    raw = event_dict.pop("exc_info", None)
    event_dict.pop("exception", None)
    exc = _exc_tuple(raw)
    if exc is None:
        return event_dict
    event_dict.setdefault("exc_type", exc[0].__name__)
    if event_dict.get("level") in _ERROR_LEVELS:
        event_dict["exc_info"] = "".join(traceback.format_exception(exc[1]))
    return event_dict


# Each pattern is replaced by [REDACTED:<kind>] (S-26). Order matters: a DSN or a presigned URL can
# contain something email-shaped, so they run before the email pattern.
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # PostgreSQL's DETAIL quotes the row ("Failing row contains (...)"), which may span lines: drop
    # everything up to the next part of the traceback.
    (
        re.compile(
            r"\bDETAIL:.*?(?=\n\[SQL:|\n\nThe above exception|\n\nDuring handling|\Z)", re.DOTALL
        ),
        "DETAIL: [REDACTED:detail]",
    ),
    (re.compile(r"\beyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*"), "[REDACTED:jwt]"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer [REDACTED:bearer]"),
    # Query parameters of presigned URLs (X-Amz-Signature=...) and the same names as presigned-POST
    # form fields ('x-amz-signature': '...').
    (
        re.compile(
            r"(?i)(X-Amz-(?:Signature|Credential|Security-Token)[\"']?\s*[=:]\s*[\"']?)"
            r"[^&\s\"'<>,}]+"
        ),
        r"\1[REDACTED:presigned]",
    ),
    (re.compile(r"(?i)\bsha256=[0-9a-f]{16,}"), "sha256=[REDACTED:signature]"),
    (
        # The user part may be empty (redis://:password@host).
        re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^\s:/@]*:)[^\s@/]+@"),
        r"\1[REDACTED:dsn]@",
    ),
    (
        re.compile(
            r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"
        ),
        "[REDACTED:email]",
    ),
)


class Redact:
    """Replace secrets and personal data in every string value (S-26, defence in depth)."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        # Exact values known to the process (passwords, X-Origin-Verify from Day 9), plus the forms
        # they take inside URLs (percent-encoded, as broker.py builds them) and inside repr()
        # output; longest first so a secret that contains another is replaced whole.
        variants = {
            form
            for secret in secrets
            if secret
            for form in (secret, quote(secret, safe=""), repr(secret)[1:-1])
        }
        self._secrets = tuple(sorted(variants, key=len, reverse=True))

    def text(self, value: str) -> str:
        for secret in self._secrets:
            value = value.replace(secret, "[REDACTED:secret]")
        for pattern, replacement in _PATTERNS:
            value = pattern.sub(replacement, value)
        return value

    def __call__(self, _logger: object, _method: str, event_dict: EventDict) -> EventDict:
        for key, value in event_dict.items():
            if key in STRUCTLOG_META_KEYS or _is_plain_scalar(value):
                continue
            # Dicts, lists, exceptions and any other object are rendered as text here, before
            # matching, so nothing reaches sanitize (which calls str()) unredacted.
            text = value if isinstance(value, str) else str(value)
            event_dict[key] = self.text(text)
        return event_dict


_CONTROL_ESCAPES = {"\r": "\\r", "\n": "\\n", "\t": "\\t"}
# C0 controls, DEL, C1 controls and the Unicode line and paragraph separators (CWE-117).
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def _escape_control(match: re.Match[str]) -> str:
    char = match.group()
    if char in _CONTROL_ESCAPES:
        return _CONTROL_ESCAPES[char]
    return f"\\x{ord(char):02x}" if ord(char) < 0x100 else f"\\u{ord(char):04x}"


def sanitize_text(value: str, *, limit: int = MAX_STRING_CHARS, keep_tail: bool = False) -> str:
    value = _CONTROL.sub(_escape_control, value)
    if len(value) <= limit:
        return value
    if keep_tail:
        return "..." + value[-(limit - 3) :]
    return value[: limit - 3] + "..."


def sanitize(_logger: object, _method: str, event_dict: EventDict) -> EventDict:
    """Escape control characters and cap every string; values become JSON-safe scalars."""
    for key, value in event_dict.items():
        if key in STRUCTLOG_META_KEYS or _is_plain_scalar(value):
            continue
        text = value.value if isinstance(value, LogEvent) else str(value)
        if key == "exc_info":
            event_dict[key] = sanitize_text(text, limit=MAX_EXC_INFO_CHARS, keep_tail=True)
        else:
            event_dict[key] = sanitize_text(text)
    return event_dict


def minimal_line(event_dict: EventDict, redact: Redact) -> str:
    """Fallback line when a processor fails; never raises (timestamp, level, event, request_id)."""
    line: dict[str, str] = {}
    for key in ("timestamp", "level", "event", "request_id"):
        value = event_dict.get(key)
        if value is None:
            continue
        try:
            line[key] = sanitize_text(redact.text(str(value)))
        except Exception:  # noqa: BLE001 - the fallback itself must never raise into app code
            line[key] = "[unrenderable]"
    return json.dumps(line)
