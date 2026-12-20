"""S-26 (CWE-532): secrets and personal data never reach a log line (docs/spec/14-logging.md).

Covers every vector in lambdas/tests_shared/log_vectors.json in a field, inside an exception
message at ERROR (stack trace), and in a third-party record, plus the HTTP inputs that must never be
logged at all: Authorization, signatures, query strings and request bodies.
"""

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import structlog
from fastapi import Request

from app.infrastructure.logging import LogEvent
from app.main import create_app
from tests.conftest import running_client
from tests.factories import TEST_PASSWORDS, make_settings
from tests.logging.conftest import LineReader

pytestmark = pytest.mark.logging

VECTORS_PATH = Path(__file__).resolve().parents[3] / "lambdas" / "tests_shared" / "log_vectors.json"
VECTORS: list[dict[str, Any]] = json.loads(VECTORS_PATH.read_text())["vectors"]
ALL_SECRETS = [secret for vector in VECTORS for secret in vector.get("secrets", [])]

log = structlog.get_logger("app.tests.redaction")


def _assert_clean(output: str, vector: dict[str, Any]) -> None:
    for fragment in vector["must_not_contain"]:
        assert fragment not in output, f"{vector['kind']}: {fragment!r} reached the log"


@pytest.mark.parametrize("vector", VECTORS, ids=[v["kind"] for v in VECTORS])
def test_vector_in_a_field_is_redacted(
    vector: dict[str, Any], json_logging: Callable[..., None], raw_lines: LineReader
) -> None:
    json_logging(secrets=ALL_SECRETS)
    log.warning(LogEvent.DEPENDENCY_UNAVAILABLE, reason=vector["text"])
    output = "\n".join(raw_lines())
    _assert_clean(output, vector)
    assert "[REDACTED:" in output


@pytest.mark.parametrize("vector", VECTORS, ids=[v["kind"] for v in VECTORS])
def test_vector_inside_an_exception_message_is_redacted(
    vector: dict[str, Any], json_logging: Callable[..., None], raw_lines: LineReader
) -> None:
    # Approved 2026-12-20: format_exception runs before redact, so stack traces are redacted too.
    json_logging(secrets=ALL_SECRETS)
    try:
        raise RuntimeError(vector["text"])
    except RuntimeError:
        log.exception(LogEvent.ERROR_UNHANDLED, outcome="error")
    lines = raw_lines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["exc_type"] == "RuntimeError"
    assert "RuntimeError" in record["exc_info"]
    _assert_clean(lines[0], vector)


def test_jwt_email_and_presigned_url_in_one_exception_never_reach_the_line(
    json_logging: Callable[..., None], raw_lines: LineReader
) -> None:
    by_kind = {vector["kind"]: vector for vector in VECTORS}
    chosen = [by_kind["jwt"], by_kind["email"], by_kind["presigned_url"]]
    json_logging()
    try:
        raise ValueError(" | ".join(vector["text"] for vector in chosen))
    except ValueError:
        log.exception(LogEvent.ERROR_UNHANDLED, outcome="error")
    output = "\n".join(raw_lines())
    for vector in chosen:
        _assert_clean(output, vector)
    for kind in ("jwt", "email", "presigned"):
        assert f"[REDACTED:{kind}]" in output


def test_chained_driver_error_message_is_redacted(
    json_logging: Callable[..., None], raw_lines: LineReader
) -> None:
    # Driver errors embed offending values; at ERROR they pass through redaction (14-logging.md).
    json_logging()
    try:
        try:
            raise OSError("duplicate key (email)=(ana.perez+tickets@example.com)")
        except OSError as driver_error:
            raise RuntimeError("repository failure") from driver_error
    except RuntimeError:
        log.exception(LogEvent.ERROR_UNHANDLED, outcome="error")
    output = "\n".join(raw_lines())
    assert "ana.perez" not in output
    assert "repository failure" in output


@pytest.mark.parametrize("vector", VECTORS, ids=[v["kind"] for v in VECTORS])
def test_third_party_record_is_redacted(
    vector: dict[str, Any], json_logging: Callable[..., None], raw_lines: LineReader
) -> None:
    json_logging(secrets=ALL_SECRETS)
    logging.getLogger("uvicorn.error").warning("upstream said: %s", vector["text"])
    _assert_clean("\n".join(raw_lines()), vector)


def test_process_passwords_are_redacted_without_being_listed(
    json_logging: Callable[..., None], raw_lines: LineReader
) -> None:
    json_logging()
    password = TEST_PASSWORDS["redis_password"]
    log.warning(LogEvent.DEPENDENCY_UNAVAILABLE, reason="auth failed for " + password)
    output = "\n".join(raw_lines())
    assert TEST_PASSWORDS["redis_password"] not in output
    assert "[REDACTED:secret]" in output


async def test_http_inputs_never_reach_a_log_line(raw_lines: LineReader) -> None:
    app = create_app(make_settings("local", log_format="json"))

    @app.post("/api/v1/test-echo/{item_id}")
    async def echo(item_id: str, request: Request) -> dict[str, str]:
        await request.body()
        return {"ok": "yes"}

    by_kind = {vector["kind"]: vector for vector in VECTORS}
    body = json.dumps({"email": "body.owner@example.com", "note": by_kind["jwt"]["text"]})
    async with running_client(app) as client:
        response = await client.post(
            "/api/v1/test-echo/body.owner@example.com",
            params={"token": "query-secret-value", "url": by_kind["presigned_url"]["text"]},
            content=body,
            headers={
                "Authorization": "Bearer opaque-access.token_value~123",
                "X-Signature": by_kind["signature"]["text"].split(": ", 1)[1],
                "X-Origin-Verify": "fake-origin-verify-secret-value-42",
                "Content-Type": "application/json",
            },
        )
    assert response.status_code == 200
    output = "\n".join(raw_lines())
    assert "http.request.completed" in output
    for forbidden in (
        "body.owner",
        "query-secret-value",
        "opaque-access.token_value~123",
        "9b74c9897bac770ffc029102a200c5de",
        "fake-origin-verify-secret-value-42",
        "X-Amz-",
        "eyJhbGci",
        "note",
    ):
        assert forbidden not in output
    # Route template, never the raw path (which here carries an email).
    assert "/api/v1/test-echo/{item_id}" in output


# Fake values come from the shared vector file (the only path .gitleaks.toml allow-lists).
_BY_KIND = {vector["kind"]: vector for vector in VECTORS}
_NESTED = [_BY_KIND["jwt"], _BY_KIND["bearer"], _BY_KIND["email"]]


@pytest.mark.parametrize(
    "value",
    [
        {"who": _BY_KIND["email"]["text"], "token": _BY_KIND["jwt"]["text"]},
        [_BY_KIND["bearer"]["text"], _BY_KIND["email"]["text"]],
        ValueError(_BY_KIND["jwt"]["text"] + " " + _BY_KIND["bearer"]["text"]),
    ],
    ids=["dict", "list", "exception-object"],
)
def test_non_string_values_are_redacted(
    value: object, json_logging: Callable[..., None], raw_lines: LineReader
) -> None:
    # Review M1: values that are not str are rendered as text before redaction, not after.
    json_logging()
    log.warning(LogEvent.DEPENDENCY_UNAVAILABLE, reason=value)
    output = "\n".join(raw_lines())
    for vector in _NESTED:
        _assert_clean(output, vector)


def test_percent_encoded_process_password_is_redacted(
    json_logging: Callable[..., None], raw_lines: LineReader
) -> None:
    # Review M3: broker.py builds redis://:<quote(password)>@host; a password with characters that
    # quote() encodes must not survive in its encoded form.
    password = "r3d!s/p@ss+=-aaaaaaaaaaaa"
    json_logging(secrets=[password])
    log.warning(
        LogEvent.DEPENDENCY_UNAVAILABLE,
        reason="dial redis://:r3d%21s%2Fp%40ss%2B%3D-aaaaaaaaaaaa@redis:6379/1",
    )
    log.warning(LogEvent.DEPENDENCY_UNAVAILABLE, reason="settings repr: " + repr(password))
    output = "\n".join(raw_lines())
    assert "r3d%21s" not in output and "r3d!s" not in output


def test_underscore_keys_are_not_exempt_from_the_allow_list(
    json_logging: Callable[..., None], raw_lines: LineReader
) -> None:
    # Review L1: only structlog's own _record and _from_structlog are exempt.
    json_logging(log_strict=False)
    log.info(LogEvent.APP_STOPPED, _leak="ana.perez@example.com", _nl="a\nb")
    [line] = raw_lines()
    assert "_leak" not in line and "_nl" not in line
