"""config.invalid at startup and the aws logging refusals (14-logging.md; S-16, S-26, S-27)."""

import json

import pytest

from app.infrastructure.aws_infrastructure import AwsInfrastructure
from app.infrastructure.errors import ConfigurationError
from app.infrastructure.logging.startup import EXIT_CONFIG
from app.main import create_app
from tests.factories import TEST_PASSWORDS, make_settings, set_required_env
from tests.logging.conftest import LineReader

pytestmark = pytest.mark.logging


def test_unloadable_settings_log_one_config_invalid_line_and_exit(
    monkeypatch: pytest.MonkeyPatch, raw_lines: LineReader
) -> None:
    set_required_env(monkeypatch)
    monkeypatch.setenv("TICKETLAB_RUNTIME", "staging")
    monkeypatch.setenv("TICKETLAB_REDIS_PASSWORD", "x")  # too short; its value must never appear
    with pytest.raises(SystemExit) as caught:
        create_app()
    assert caught.value.code == EXIT_CONFIG
    [line] = raw_lines()
    record = json.loads(line)
    assert record["event"] == "config.invalid"
    assert record["level"] == "critical"
    assert "runtime" in record["fields"] and "redis_password" in record["fields"]
    assert "staging" not in line
    for password in TEST_PASSWORDS.values():
        assert password not in line


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"log_level": "DEBUG"}, "log_level_debug_in_aws"),
        ({"log_format": "console"}, "log_format_not_json_in_aws"),
        ({"log_strict": True}, "log_strict_in_aws"),
    ],
)
def test_aws_refuses_unsafe_logging(overrides: dict[str, object], reason: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        AwsInfrastructure(make_settings("aws", **overrides))
    assert caught.value.log_context["reason"] == reason


def test_aws_app_with_unsafe_logging_logs_config_invalid_and_exits(raw_lines: LineReader) -> None:
    with pytest.raises(SystemExit) as caught:
        create_app(make_settings("aws", log_level="DEBUG"))
    assert caught.value.code == EXIT_CONFIG
    records = [json.loads(line) for line in raw_lines()]
    [record] = [r for r in records if r["event"] == "config.invalid"]
    assert record["reason"] == "log_level_debug_in_aws"
    assert record["env"] == "aws"


def test_log_strict_defaults_to_false() -> None:
    from app.infrastructure.settings import Settings

    assert Settings.model_fields["log_strict"].default is False
