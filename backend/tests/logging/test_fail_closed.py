"""Logging fails closed at process boundaries (14-logging.md, "Implementation"; S-26, S-27).

Regression tests for the Day 1C security review: a log call that raises never keeps a worker
child alive, every aws entry point refuses unsafe logging before it logs, a crash while
configuring logging exits instead of leaving logging unconfigured, and the stdlib never prints a
raw record when a handler fails.
"""

import json
import logging
from collections.abc import Callable

import pytest
from celery.signals import setup_logging, worker_process_init

from app.infrastructure.errors import ConfigurationError, DependencyUnavailable
from app.infrastructure.logging.configure import configure_logging
from app.infrastructure.logging.handled import log_handled_error
from app.infrastructure.logging.startup import EXIT_CONFIG
from app.main import create_app
from tests.factories import make_settings, set_required_env
from tests.logging.conftest import JsonLineReader, LineReader

pytestmark = pytest.mark.logging


def test_log_context_cannot_override_or_break_the_fixed_keys(
    json_logging: Callable[..., None], json_lines: JsonLineReader
) -> None:
    json_logging()
    exc = DependencyUnavailable(
        log_context={"outcome": "success", "error_code": "forged", "dependency": "redis"}
    )
    log_handled_error(exc)  # a duplicate keyword would raise TypeError here
    [line] = json_lines()
    assert line["event"] == "dependency.unavailable"
    assert line["outcome"] == "error"
    assert line["error_code"] == exc.code
    assert line["dependency"] == "redis"


def test_worker_child_exits_even_when_the_error_log_call_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.worker import celery_app as celery_module

    set_required_env(monkeypatch)
    monkeypatch.setenv("TICKETLAB_RUNTIME", "local")

    def failing_start(settings: object) -> None:
        raise DependencyUnavailable(log_context={"dependency": "redis"})

    def failing_log(exc: object) -> None:
        raise TypeError("simulated failure inside the log call")

    monkeypatch.setattr(celery_module, "start_worker_runtime", failing_start)
    monkeypatch.setattr(celery_module, "log_handled_error", failing_log)
    with pytest.raises(SystemExit) as caught:
        worker_process_init.send(sender=None)
    assert caught.value.code == celery_module.EXIT_RUNTIME_NOT_STARTED


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"log_level": "DEBUG"}, "log_level_debug_in_aws"),
        ({"log_format": "console"}, "log_format_not_json_in_aws"),
        ({"log_strict": True}, "log_strict_in_aws"),
    ],
)
def test_configure_logging_refuses_unsafe_aws_settings(
    overrides: dict[str, object], reason: str
) -> None:
    # configure_logging is the one call every entry point makes (API, worker, Beat).
    with pytest.raises(ConfigurationError) as caught:
        configure_logging(make_settings("aws", **overrides))
    assert caught.value.log_context["reason"] == reason


def test_aws_api_with_console_format_still_logs_config_invalid_as_json(
    raw_lines: LineReader,
) -> None:
    # The {$.level = "critical"} metric filter must see this line (14-logging.md, "Alerting").
    with pytest.raises(SystemExit) as caught:
        create_app(make_settings("aws", log_format="console"))
    assert caught.value.code == EXIT_CONFIG
    [line] = raw_lines()
    record = json.loads(line)
    assert record["event"] == "config.invalid"
    assert record["level"] == "critical"
    assert record["reason"] == "log_format_not_json_in_aws"
    assert record["env"] == "aws"


def _aws_env(monkeypatch: pytest.MonkeyPatch, **extra: str) -> None:
    set_required_env(monkeypatch)
    monkeypatch.setenv("TICKETLAB_RUNTIME", "aws")
    monkeypatch.setenv("TICKETLAB_DB_SSLMODE", "verify-full")
    for name, value in extra.items():
        monkeypatch.setenv(f"TICKETLAB_{name.upper()}", value)


def test_celery_main_process_and_beat_refuse_unsafe_aws_logging(
    monkeypatch: pytest.MonkeyPatch, raw_lines: LineReader
) -> None:
    from app.worker import celery_app as celery_module  # noqa: F401 - connects the receivers

    _aws_env(monkeypatch, log_level="DEBUG")
    with pytest.raises(SystemExit) as caught:
        setup_logging.send(sender=None)
    assert caught.value.code == EXIT_CONFIG
    [line] = raw_lines()
    record = json.loads(line)
    assert record["event"] == "config.invalid"
    assert record["reason"] == "log_level_debug_in_aws"


def test_crash_while_configuring_celery_logging_exits(
    monkeypatch: pytest.MonkeyPatch, raw_lines: LineReader
) -> None:
    from app.worker import celery_app as celery_module

    set_required_env(monkeypatch)
    monkeypatch.setenv("TICKETLAB_RUNTIME", "local")

    def broken(settings: object) -> None:
        raise RuntimeError("simulated")

    monkeypatch.setattr(celery_module, "configure_logging", broken)
    with pytest.raises(SystemExit) as caught:
        setup_logging.send(sender=None)
    assert caught.value.code == EXIT_CONFIG
    [line] = raw_lines()
    record = json.loads(line)
    assert record["event"] == "config.invalid"
    assert record["reason"] == "logging_setup_failed"
    assert record["exc_type"] == "RuntimeError"  # the real class, never its message
    assert "simulated" not in line


def test_celery_trace_free_text_is_silenced_and_handler_errors_stay_quiet(
    json_logging: Callable[..., None],
) -> None:
    json_logging()
    # "Task ... succeeded in Xs: <repr(return value)>" is free text; TicketLab logs task.succeeded.
    assert logging.getLogger("celery.app.trace").getEffectiveLevel() == logging.WARNING
    # Handler.handleError would otherwise print the raw, unredacted record to stderr.
    assert logging.raiseExceptions is False
