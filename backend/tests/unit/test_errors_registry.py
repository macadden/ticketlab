"""Every TicketLabError declares a catalogued event and a level (15-errors.md, 14-logging.md)."""

import importlib
import pkgutil

import app
from app.domain.errors import TicketLabError
from app.infrastructure.logging import LogEvent


def _all_subclasses(cls: type[TicketLabError]) -> set[type[TicketLabError]]:
    found: set[type[TicketLabError]] = set()
    for sub in cls.__subclasses__():
        found |= {sub, *_all_subclasses(sub)}
    return found


def test_every_concrete_error_has_a_catalogued_event_and_a_level() -> None:
    for module in pkgutil.walk_packages(app.__path__, "app."):
        if ".alembic" in module.name or module.name.endswith(".env"):
            continue
        importlib.import_module(module.name)
    concrete = [cls for cls in _all_subclasses(TicketLabError) if "code" in vars(cls)]
    assert concrete, "no concrete TicketLabError found"
    for cls in concrete:
        assert LogEvent(cls.log_event), cls
        assert cls.log_level in {"info", "warning", "error", "critical"}, cls
