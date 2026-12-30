from typing import Any

import pytest
from pydantic import ValidationError

from app.infrastructure.errors import ConfigurationError
from app.infrastructure.logging.configure import known_secrets
from app.infrastructure.settings import Runtime, Settings, load_settings, require_api_settings
from tests.factories import (
    TEST_JWT_DEV_SECRET,
    TEST_ORIGIN_SECRET,
    TEST_PASSWORDS,
    make_settings,
    set_required_env,
)


def test_aws_requires_verify_full_tls_to_the_database() -> None:
    # TB3 in 11-security.md: fail closed instead of connecting to RDS without verified TLS.
    with pytest.raises(ValidationError, match="verify-full"):
        make_settings("aws", db_sslmode="disable")


def test_aws_accepts_verify_full() -> None:
    assert make_settings("aws").db_sslmode == "verify-full"


REQUIRED_PASSWORDS = sorted(set(TEST_PASSWORDS) - {"db_migrator_password"})


@pytest.mark.parametrize("missing", REQUIRED_PASSWORDS)
def test_every_runtime_password_is_required(missing: str) -> None:
    values = {k: v for k, v in TEST_PASSWORDS.items() if k != missing}
    with pytest.raises(ValidationError, match=missing):
        Settings(runtime="local", **values)


def test_passwords_never_appear_in_repr() -> None:
    rendered = repr(make_settings("local"))
    assert not any(password in rendered for password in TEST_PASSWORDS.values())


@pytest.mark.parametrize("port", [0, 65536])
def test_ports_are_bounded(port: int) -> None:
    with pytest.raises(ValidationError):
        make_settings("local", db_port=port)


def test_unknown_setting_is_rejected() -> None:
    with pytest.raises(ValidationError):
        make_settings("local", db_user="postgres")


def test_migrator_password_is_optional_for_the_app() -> None:
    # S-11 least privilege: the API and workers run without the DDL credential.
    assert make_settings("local", db_migrator_password=None).db_migrator_password is None


@pytest.mark.parametrize(
    "value",
    ["", "short-secret", "change-me", "CHANGE-ME", "contraseña-larga-1234", "tab\there-12345678"],
    ids=["empty", "short", "placeholder", "placeholder-upper", "non-ascii", "control-char"],
)
def test_weak_or_unsafe_secrets_fail_closed(value: str) -> None:
    with pytest.raises(ValidationError):
        make_settings("local", redis_password=value)


@pytest.mark.parametrize("name", ["identity_pepper", "jwt_dev_secret"])
def test_hmac_keys_need_32_characters(name: str) -> None:
    # HS256 needs a 256-bit key (RFC 7518 section 3.2).
    with pytest.raises(ValidationError, match=name):
        make_settings("local", **{name: "x" * 31})
    make_settings("local", **{name: "x" * 32})


def test_s15_aws_refuses_the_dev_token_key() -> None:
    with pytest.raises(ValidationError, match="jwt_dev_secret"):
        make_settings("aws", jwt_dev_secret=TEST_JWT_DEV_SECRET)


@pytest.mark.parametrize("host", ["*", "*.example.com", "a/b", "HOST", "host:8000", ""])
def test_s15_trusted_hosts_are_exact_names(host: str) -> None:
    with pytest.raises(ValidationError):
        make_settings("local", trusted_hosts=("localhost", host))


@pytest.mark.parametrize(
    ("runtime", "overrides", "reason"),
    [
        ("local", {"jwt_dev_secret": None}, "jwt_dev_secret_missing"),
        ("aws", {"origin_verify_secret": ()}, "origin_verify_secret_missing"),
        ("aws", {"trusted_hosts": ("localhost", "api")}, "trusted_hosts_missing_api_gateway"),
    ],
)
def test_the_api_refuses_to_start_without_its_settings(
    runtime: Runtime, overrides: dict[str, Any], reason: str
) -> None:
    # Settings accept them, because the workers and Alembic run without these values.
    settings = make_settings(runtime, **overrides)
    with pytest.raises(ConfigurationError) as caught:
        require_api_settings(settings)
    assert caught.value.log_context == {"reason": reason}


def test_the_api_settings_are_accepted() -> None:
    require_api_settings(make_settings("local"))
    require_api_settings(make_settings("aws"))


def test_origin_secrets_are_read_as_a_json_list(monkeypatch: pytest.MonkeyPatch) -> None:
    set_required_env(monkeypatch)
    monkeypatch.setenv("TICKETLAB_RUNTIME", "local")
    monkeypatch.setenv(
        "TICKETLAB_ORIGIN_VERIFY_SECRET", '["current-origin-secret", "previous-origin-secret"]'
    )
    values = [s.get_secret_value() for s in load_settings().origin_verify_secret]
    assert values == ["current-origin-secret", "previous-origin-secret"]


def test_every_secret_is_known_to_the_log_redactor() -> None:
    secrets = known_secrets(make_settings("aws", jwt_dev_secret=None))
    assert {TEST_ORIGIN_SECRET, TEST_PASSWORDS["identity_pepper"]} <= set(secrets)
    assert TEST_JWT_DEV_SECRET in known_secrets(make_settings("local"))


@pytest.mark.parametrize("name", ["origin_verify_secret", "trusted_hosts"])
def test_a_list_that_is_not_json_names_the_field_only(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    set_required_env(monkeypatch)
    monkeypatch.setenv("TICKETLAB_RUNTIME", "local")
    monkeypatch.setenv(f"TICKETLAB_{name.upper()}", "not-json-secret-value")
    with pytest.raises(ConfigurationError) as caught:
        load_settings()
    assert caught.value.log_context == {"fields": name, "types": "json_invalid"}
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


@pytest.mark.parametrize("runtime", ["local", "aws"])
def test_the_fake_gateway_is_off_unless_asked_for(runtime: Runtime) -> None:
    # S-27: a deploy that forgets it takes no payments, instead of taking fake ones by accident.
    assert make_settings(runtime).fake_gateway_enabled is False
    assert make_settings(runtime, fake_gateway_enabled=True).fake_gateway_enabled is True
