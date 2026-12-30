"""The start of ryuk (tests/ryuk.py), with a ryuk of its own and never the session's."""

import secrets
from collections.abc import Callable, Iterator

import pytest
from docker.api.client import APIClient
from docker.errors import APIError
from requests import Response
from testcontainers.core import container as core
from testcontainers.core.container import Reaper

from tests.containers import redis_server
from tests.integration.conftest import docker_unavailable_reason
from tests.ryuk import ATTEMPTS, ryuk_containers, start_ryuk

RYUK_PORT = 8080


@pytest.fixture
def own_ryuk(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No ryuk yet, as at the start of a session. The session's own keeps running."""
    reason = docker_unavailable_reason()
    if reason is not None:
        pytest.skip(reason)
    monkeypatch.setattr(core, "SESSION_ID", secrets.token_hex(16))
    for name in ("_instance", "_container", "_socket"):
        monkeypatch.setattr(Reaper, name, None)
    yield
    Reaper.delete_instance()  # before monkeypatch gives the session's back


@pytest.fixture
def unpublished(own_ryuk: None, monkeypatch: pytest.MonkeyPatch) -> Callable[[int], list[int]]:
    """Docker has no mapping for ryuk's port the first `times` it is asked. Returns the reads."""
    real = APIClient.port

    def arrange(times: int) -> list[int]:
        reads: list[int] = []

        def port(self: APIClient, container: str, private_port: int) -> object:
            if private_port != RYUK_PORT:
                return real(self, container, private_port)
            reads.append(private_port)
            return None if len(reads) <= times else real(self, container, private_port)

        monkeypatch.setattr(APIClient, "port", port)
        return reads

    return arrange


def test_a_late_port_does_not_break_the_session(unpublished: Callable[[int], list[int]]) -> None:
    # Two containers, because the second one is where the name conflict appeared.
    reads = unpublished(1)
    errors: list[Exception] = []
    for _ in range(2):
        try:
            with redis_server() as server:
                server.wait_ready()
        except Exception as exc:  # noqa: BLE001 - both errors are shown together
            errors.append(exc)
    assert errors == []
    assert len(reads) == 2
    assert len(ryuk_containers()) == 1


def test_a_ryuk_left_by_a_failed_start_is_replaced(
    unpublished: Callable[[int], list[int]],
) -> None:
    unpublished(1)
    with pytest.raises(ConnectionError, match="Port mapping"):
        Reaper.get_instance()  # without the helper: its container stays
    [left] = ryuk_containers()
    start_ryuk()
    [running] = ryuk_containers()
    assert running != left


def test_a_port_that_never_appears_ends_with_a_clear_error(
    unpublished: Callable[[int], list[int]],
) -> None:
    reads = unpublished(1000)
    with pytest.raises(RuntimeError, match=f"ryuk did not start after {ATTEMPTS}") as raised:
        start_ryuk()
    assert "Port mapping for container" in str(raised.value.__cause__)
    assert len(reads) == ATTEMPTS
    assert ryuk_containers() == []


def _api_error(status: int, explanation: str) -> APIError:
    response = Response()
    response.status_code = status
    return APIError("refused", response=response, explanation=explanation)


@pytest.mark.parametrize(
    "error",
    [
        ConnectionRefusedError("refused"),
        ConnectionError("another connection error"),
        _api_error(500, "server error"),
        _api_error(409, "a conflict about something else"),
    ],
    ids=["refused", "connection", "500", "other_409"],
)
def test_another_error_is_raised_at_once(
    own_ryuk: None, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    calls: list[None] = []

    def fail() -> Reaper:
        calls.append(None)
        raise error

    monkeypatch.setattr(Reaper, "_create_instance", fail)
    with pytest.raises(type(error)) as raised:
        start_ryuk()
    assert raised.value is error
    assert len(calls) == 1
