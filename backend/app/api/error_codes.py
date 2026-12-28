"""Every `code` the API can answer, read from the exception registry (15-errors.md).

Feeds the enum of Problem.code in the OpenAPI document, so the generated TypeScript types get a
typed union. Concrete errors live only in app/domain/errors.py, app/ports/errors.py and
app/infrastructure/errors.py, which imports the second (tests/unit/test_errors_registry.py).
"""

import app.infrastructure.errors  # noqa: F401 - registers the infrastructure branch
from app.domain.errors import TicketLabError


def concrete_errors(base: type[TicketLabError] = TicketLabError) -> list[type[TicketLabError]]:
    """Subclasses that declare their own `code`, in definition order."""
    found: list[type[TicketLabError]] = []
    for sub in base.__subclasses__():
        if "code" in vars(sub):
            found.append(sub)
        found.extend(concrete_errors(sub))
    return found


def error_codes() -> list[str]:
    return sorted({cls.code for cls in concrete_errors()})
