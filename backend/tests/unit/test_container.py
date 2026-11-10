import pytest
from pydantic import ValidationError

from app.infrastructure.container import (
    AwsInfrastructure,
    LocalInfrastructure,
    build_infrastructure,
)
from app.infrastructure.settings import Settings
from app.main import create_app


def test_local_runtime_builds_local_infrastructure() -> None:
    assert type(build_infrastructure(Settings(runtime="local"))) is LocalInfrastructure


def test_aws_runtime_builds_aws_infrastructure() -> None:
    assert type(build_infrastructure(Settings(runtime="aws"))) is AwsInfrastructure


def test_unknown_runtime_is_rejected_at_startup() -> None:
    # Fail closed: an unknown runtime never falls back to a default adapter family.
    with pytest.raises(ValidationError):
        Settings(runtime="staging")  # type: ignore[arg-type]


def test_missing_runtime_fails_app_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fail closed: no silent fallback to the local family when TICKETLAB_RUNTIME is unset.
    monkeypatch.delenv("TICKETLAB_RUNTIME", raising=False)
    with pytest.raises(ValidationError):
        create_app()


def test_runtime_is_read_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TICKETLAB_RUNTIME", "aws")
    assert Settings().runtime == "aws"


def test_unknown_runtime_from_environment_fails_app_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The real deploy path: a wrong TICKETLAB_RUNTIME stops create_app() (fail closed).
    monkeypatch.setenv("TICKETLAB_RUNTIME", "staging")
    with pytest.raises(ValidationError):
        create_app()
