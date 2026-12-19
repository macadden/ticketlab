"""Run Lambda handler modules in-process when runtime=local (02-architecture.md).

compose mounts ../lambdas read-only at /lambdas; this runner loads /lambdas/<name>/handler.py under
a private module name with importlib, never through sys.path, so Lambda code cannot shadow backend
modules. Only LocalInfrastructure builds it; AwsInfrastructure never imports this module.
Handlers are synchronous, so each call runs in a worker thread (asyncio.to_thread).
"""

import asyncio
import importlib.util
from collections.abc import Callable, Mapping
from pathlib import Path
from types import ModuleType
from typing import Any, Literal, cast

from app.infrastructure.errors import ConfigurationError

# The only handlers the backend may run locally. Names come from code, never from a request.
LambdaName = Literal["checkin", "notifications", "search_indexer"]
LOCAL_LAMBDAS: frozenset[str] = frozenset({"checkin", "notifications", "search_indexer"})

Handler = Callable[[Mapping[str, Any], object | None], Any]


class LocalLambdaRunner:
    def __init__(self, root: Path) -> None:
        self._root = root
        self._handlers: dict[str, Handler] = {}

    async def invoke(
        self, name: LambdaName, event: Mapping[str, Any], context: object | None = None
    ) -> Any:
        handler = self._handler(name)
        return await asyncio.to_thread(handler, event, context)

    def _handler(self, name: str) -> Handler:
        cached = self._handlers.get(name)
        if cached is not None:
            return cached
        if name not in LOCAL_LAMBDAS:
            raise ConfigurationError(log_context={"lambda": "unknown"})
        module = self._load(name)
        candidate: object = getattr(module, "handler", None)
        if not callable(candidate):
            raise ConfigurationError(log_context={"lambda": name, "reason": "no_handler"})
        handler = cast(Handler, candidate)
        self._handlers[name] = handler
        return handler

    def _load(self, name: str) -> ModuleType:
        path = self._root / name / "handler.py"
        spec = importlib.util.spec_from_file_location(f"_ticketlab_local_lambda_{name}", path)
        if spec is None or spec.loader is None or not path.is_file():
            raise ConfigurationError(log_context={"lambda": name, "reason": "missing"})
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
