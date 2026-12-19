"""FastAPI dependencies. Day 1B: the infrastructure provider; Day 2 adds the auth chain."""

from typing import Annotated

from fastapi import Depends, Request

from app.infrastructure.container import Infrastructure


def get_infrastructure(request: Request) -> Infrastructure:
    # Stored on app.state by the lifespan; never a module-level singleton (10-design.md).
    infrastructure: Infrastructure = request.app.state.infrastructure
    return infrastructure


InfrastructureDep = Annotated[Infrastructure, Depends(get_infrastructure)]
