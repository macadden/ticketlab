import json
import subprocess
import sys
import textwrap

import pytest
from pydantic import ValidationError

from app.infrastructure.aws_infrastructure import AwsInfrastructure
from app.infrastructure.container import build_infrastructure
from app.infrastructure.errors import ConfigurationError
from app.infrastructure.local_infrastructure import LocalInfrastructure
from app.infrastructure.logging.startup import EXIT_CONFIG
from app.infrastructure.settings import Settings
from app.main import create_app
from tests.factories import TEST_PASSWORDS, make_settings, set_required_env


def test_local_runtime_builds_local_infrastructure() -> None:
    assert type(build_infrastructure(make_settings("local"))) is LocalInfrastructure


def test_aws_runtime_builds_aws_infrastructure() -> None:
    assert type(build_infrastructure(make_settings("aws"))) is AwsInfrastructure


def test_unknown_runtime_is_rejected_at_startup() -> None:
    # Fail closed: an unknown runtime never falls back to a default adapter family.
    with pytest.raises(ValidationError):
        Settings(runtime="staging", **TEST_PASSWORDS)  # type: ignore[arg-type]


def test_missing_runtime_fails_app_startup(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Every other required variable is set, so only the missing runtime can fail validation.
    # Day 1C: the factory logs config.invalid (field names only) and exits with EX_CONFIG.
    set_required_env(monkeypatch)
    monkeypatch.delenv("TICKETLAB_RUNTIME", raising=False)
    with pytest.raises(SystemExit) as caught:
        create_app()
    assert caught.value.code == EXIT_CONFIG
    assert json.loads(capsys.readouterr().out)["fields"] == "runtime"


def test_runtime_is_read_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    set_required_env(monkeypatch)
    monkeypatch.setenv("TICKETLAB_RUNTIME", "local")
    assert Settings().runtime == "local"  # type: ignore[call-arg]


def test_unknown_runtime_from_environment_fails_app_startup(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The real deploy path: a wrong TICKETLAB_RUNTIME stops create_app() (fail closed).
    set_required_env(monkeypatch)
    monkeypatch.setenv("TICKETLAB_RUNTIME", "staging")
    with pytest.raises(SystemExit) as caught:
        create_app()
    assert caught.value.code == EXIT_CONFIG
    assert json.loads(capsys.readouterr().out)["fields"] == "runtime"


def test_resources_before_start_fail_closed() -> None:
    infrastructure = build_infrastructure(make_settings("local"))
    with pytest.raises(ConfigurationError):
        _ = infrastructure.resources


async def test_start_and_aclose_manage_shared_resources() -> None:
    infrastructure = build_infrastructure(make_settings("local"))
    await infrastructure.start()
    assert infrastructure.resources.engine is not None
    await infrastructure.aclose()
    with pytest.raises(ConfigurationError):
        _ = infrastructure.resources


def test_aws_process_never_imports_local_adapters() -> None:
    # 10-design.md and S-15: building the aws family must not load app.adapters.local at all.
    # Builds the whole aws app, so a router that imports a local adapter is caught too.
    script = textwrap.dedent(
        """
        import sys
        from app.main import create_app
        from tests.factories import make_settings
        create_app(make_settings("aws"))
        loaded = sorted(m for m in sys.modules if m.startswith("app.adapters.local"))
        print(",".join(loaded))
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == ""
