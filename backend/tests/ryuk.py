"""One reliable start of ryuk, the container with which testcontainers removes what tests leave.

testcontainers 4.15.0 reads ryuk's host port once, as soon as it is running. If Docker has not
published it yet, that start fails and leaves ryuk behind, so every later container of the session
fails with a 409: the name is taken.
"""

import time

import docker
from docker.errors import APIError
from testcontainers.core import container as core
from testcontainers.core.config import testcontainers_config
from testcontainers.core.container import Reaper

ATTEMPTS = 4
REMOVAL_TIMEOUT_S = 15


def ryuk_name() -> str:
    return f"testcontainers-ryuk-{core.SESSION_ID}"


def ryuk_containers() -> list[str]:
    """Ids of this session's ryuk, in any state."""
    client = docker.from_env()
    try:
        found = client.containers.list(all=True, filters={"name": ryuk_name()}, ignore_removed=True)
        return [str(container.id) for container in found]
    finally:
        client.close()


def _is_conflict(exc: Exception) -> bool:
    return isinstance(exc, APIError) and exc.status_code == 409


def _is_startup_race(exc: Exception) -> bool:
    if type(exc) is ConnectionError:  # not its subclasses, such as a refused connection
        return "Port mapping for container" in str(exc)
    return _is_conflict(exc) and ryuk_name() in str(exc)


def _remove() -> bool:
    """Whether ryuk is gone. Docker can still be removing it when delete_instance() returns."""
    try:
        Reaper.delete_instance()
    except APIError as exc:
        if not _is_conflict(exc):  # 409: its removal is already in progress (auto_remove)
            raise
    deadline = time.monotonic() + REMOVAL_TIMEOUT_S
    while ryuk_containers():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.2)
    return True


def start_ryuk() -> None:
    """Call it before creating a container. Does nothing once ryuk runs."""
    if testcontainers_config.ryuk_disabled:
        return
    for attempt in range(1, ATTEMPTS + 1):
        try:
            Reaper.get_instance()
            return
        except Exception as exc:
            if not _is_startup_race(exc):
                raise
            removed = _remove()
            if attempt == ATTEMPTS or not removed:
                left = "" if removed else f"; {ryuk_name()} could not be removed"
                raise RuntimeError(f"ryuk did not start after {attempt} attempts{left}") from exc
