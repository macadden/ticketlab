"""LocalLambdaRunner loads allow-listed handler modules in-process (02-architecture.md)."""

import sys
import threading
from pathlib import Path

import pytest

from app.adapters.local.lambda_runner import LocalLambdaRunner
from app.infrastructure.errors import ConfigurationError

HANDLER = """
import threading

def handler(event, context):
    return {"echo": event["value"], "thread": threading.get_ident()}
"""


def _write_handler(root: Path, name: str, source: str = HANDLER) -> None:
    (root / name).mkdir()
    (root / name / "handler.py").write_text(source)


async def test_invokes_handler_in_a_worker_thread(tmp_path: Path) -> None:
    _write_handler(tmp_path, "checkin")
    result = await LocalLambdaRunner(tmp_path).invoke("checkin", {"value": 42})
    assert result["echo"] == 42
    # Handlers are synchronous: they must never run on the event loop thread.
    assert result["thread"] != threading.get_ident()


async def test_handler_is_loaded_under_a_private_module_name(tmp_path: Path) -> None:
    _write_handler(tmp_path, "notifications")
    before = set(sys.modules)
    path_before = list(sys.path)
    await LocalLambdaRunner(tmp_path).invoke("notifications", {"value": 1})
    # Never registered as a top-level module and never added to sys.path, so Lambda code cannot
    # shadow backend modules.
    assert "handler" not in set(sys.modules) - before
    assert sys.path == path_before


async def test_unknown_lambda_name_is_refused(tmp_path: Path) -> None:
    _write_handler(tmp_path, "pre_signup")
    with pytest.raises(ConfigurationError):
        await LocalLambdaRunner(tmp_path).invoke("pre_signup", {})  # type: ignore[arg-type]


async def test_missing_handler_file_is_a_configuration_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        await LocalLambdaRunner(tmp_path).invoke("search_indexer", {})


async def test_module_without_handler_is_a_configuration_error(tmp_path: Path) -> None:
    _write_handler(tmp_path, "checkin", source="VALUE = 1\n")
    with pytest.raises(ConfigurationError):
        await LocalLambdaRunner(tmp_path).invoke("checkin", {})


async def test_module_is_loaded_once(tmp_path: Path) -> None:
    source = "COUNT = [0]\nCOUNT[0] += 1\n\n\ndef handler(e, c):\n    return COUNT[0]\n"
    _write_handler(tmp_path, "checkin", source=source)
    runner = LocalLambdaRunner(tmp_path)
    assert await runner.invoke("checkin", {}) == 1
    assert await runner.invoke("checkin", {}) == 1
