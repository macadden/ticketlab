import pytest
from pydantic import ValidationError

from app.infrastructure.settings import Settings
from tests.factories import TEST_PASSWORDS, make_settings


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
