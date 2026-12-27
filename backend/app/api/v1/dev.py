"""Dev-only routes, registered only when runtime=local (06-api.md; S-15)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Response, status

from app.adapters.local.dev_tokens import DEV_TOKEN_LIFETIME, DevTokenIssuer
from app.api.deps import InfrastructureDep, anonymous_limit
from app.api.v1.responses import problems
from app.api.v1.schemas.dev_token import DevTokenRequest, DevTokenResponse
from app.infrastructure.errors import ConfigurationError
from app.infrastructure.local_infrastructure import LocalInfrastructure
from app.infrastructure.rate_limit import RateLimitPolicy

router = APIRouter(tags=["dev"])


def dev_token_issuer(infrastructure: InfrastructureDep) -> DevTokenIssuer:
    if not isinstance(infrastructure, LocalInfrastructure):
        raise ConfigurationError(log_context={"reason": "dev_route_outside_local"})
    return infrastructure.dev_token_issuer()


@router.post(
    "/auth/dev-token",
    response_model=DevTokenResponse,
    status_code=status.HTTP_200_OK,
    responses=problems(400, 403, 422, 429, 503),
    dependencies=[Depends(anonymous_limit(RateLimitPolicy.DEV_TOKEN))],
)
async def issue_dev_token(
    body: DevTokenRequest,
    response: Response,
    issuer: Annotated[DevTokenIssuer, Depends(dev_token_issuer)],
) -> DevTokenResponse:
    """A 15-minute access token for any email; the `sub` is derived, never accepted (CU-01)."""
    response.headers["Cache-Control"] = "no-store"
    return DevTokenResponse(
        access_token=issuer.issue(body.email, body.groups),
        token_type="Bearer",
        expires_in=int(DEV_TOKEN_LIFETIME.total_seconds()),
    )
