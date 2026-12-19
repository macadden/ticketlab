"""S-16: a configuration error never carries secret values into logs or tracebacks.

Entry points build settings through load_settings(), which turns a ValidationError (whose
errors() still hold the raw environment) into a ConfigurationError with field names only.
"""

import traceback

import pytest

from app.infrastructure.errors import ConfigurationError
from app.infrastructure.settings import load_settings
from tests.factories import TEST_PASSWORDS, set_required_env


def _rendered(exc: ConfigurationError) -> str:
    return "".join(traceback.format_exception(exc)) + str(exc.log_context)


def _load_failing(monkeypatch: pytest.MonkeyPatch, **env: str) -> ConfigurationError:
    set_required_env(monkeypatch)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ConfigurationError) as caught:
        load_settings()
    return caught.value


def test_s16_model_level_error_hides_the_passwords(monkeypatch: pytest.MonkeyPatch) -> None:
    exc = _load_failing(monkeypatch, TICKETLAB_RUNTIME="aws", TICKETLAB_DB_SSLMODE="disable")
    rendered = _rendered(exc)
    assert not any(password in rendered for password in TEST_PASSWORDS.values())
    # The ValidationError, whose errors() hold the raw input, is not chained.
    assert exc.__cause__ is None and exc.__suppress_context__


def test_s16_missing_runtime_hides_the_passwords(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TICKETLAB_RUNTIME", raising=False)
    exc = _load_failing(monkeypatch)
    assert exc.log_context["fields"] == "runtime"
    assert not any(password in _rendered(exc) for password in TEST_PASSWORDS.values())


def test_s16_unknown_variable_is_ignored_and_never_rendered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # pydantic-settings ignores unknown TICKETLAB_* variables (extra="forbid" covers constructor
    # arguments only), so a typo neither fails nor leaks; required variables still fail as missing.
    set_required_env(monkeypatch)
    monkeypatch.setenv("TICKETLAB_RUNTIME", "local")
    monkeypatch.setenv("TICKETLAB_DB_PASSWORD", "leaked-by-a-typo-0123456789")
    settings = load_settings()
    assert "leaked-by-a-typo-0123456789" not in repr(settings)


def test_s16_mistyped_sslmode_in_aws_still_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    # The typo is ignored, db_sslmode keeps its "disable" default, and TB3 rejects it in aws.
    exc = _load_failing(monkeypatch, TICKETLAB_RUNTIME="aws", TICKETLAB_DB_SSL_MODE="verify-full")
    assert "value_error" in str(exc.log_context["types"])
