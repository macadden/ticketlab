"""FailureLog contract: the structlog adapter (both runtimes) and the in-memory fake agree."""

import json
from collections.abc import Callable

import pytest

from app.adapters.structlog_failure_log import StructlogFailureLog
from app.infrastructure.logging import configure_logging
from app.ports.errors import DependencyUnavailable
from app.ports.failures import FailureLog
from tests.factories import make_settings
from tests.fakes.failures import InMemoryFailureLog

type Seen = Callable[[], list[tuple[str, str]]]


@pytest.fixture(params=["structlog", "in_memory"])
def log_and_seen(
    request: pytest.FixtureRequest, capsys: pytest.CaptureFixture[str]
) -> tuple[FailureLog, Seen]:
    if request.param == "in_memory":
        fake = InMemoryFailureLog()
        return fake, lambda: [
            (str(e.log_event), str(e.log_context["dependency"])) for e in fake.errors
        ]
    configure_logging(make_settings("local", log_format="json"))

    def lines() -> list[tuple[str, str]]:
        records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert all(r["level"] == "error" and r["outcome"] == "error" for r in records)
        assert all("exc_info" not in r for r in records)
        return [(r["event"], r["dependency"]) for r in records]

    return StructlogFailureLog(), lines


def test_an_absorbed_failure_is_logged_exactly_once(
    log_and_seen: tuple[FailureLog, Seen],
) -> None:
    failure_log, seen = log_and_seen
    failure_log.handled(DependencyUnavailable(log_context={"dependency": "redis"}))
    assert seen() == [("dependency.unavailable", "redis")]
