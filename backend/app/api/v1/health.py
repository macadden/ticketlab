"""Health probes (06-api.md), for the container healthcheck only. In aws OriginVerifyMiddleware lets
the loopback peer in without X-Origin-Verify and answers 404 to anybody else (S-01)."""

from fastapi import APIRouter, status

from app.api.deps import InfrastructureDep
from app.api.v1.schemas.health import HealthResponse, ReadinessResponse
from app.api.v1.schemas.problem import Problem

router = APIRouter(tags=["health"])


@router.get("/health", response_model=HealthResponse, status_code=status.HTTP_200_OK)
async def health() -> HealthResponse:
    """Liveness: the process is up and serving requests."""
    return HealthResponse(status="ok")


@router.get(
    "/health/ready",
    response_model=ReadinessResponse,
    status_code=status.HTTP_200_OK,
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": Problem}},
)
async def ready(infrastructure: InfrastructureDep) -> ReadinessResponse:
    """Readiness: PostgreSQL, Redis and RabbitMQ answer. 503 service_unavailable otherwise."""
    await infrastructure.check_ready()
    return ReadinessResponse(status="ready")
