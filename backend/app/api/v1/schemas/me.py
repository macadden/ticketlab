import uuid

from pydantic import BaseModel, ConfigDict

from app.domain.principal import Role


class MeResponse(BaseModel):
    """The caller only; never auth_issuer or auth_subject (S-28)."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    email: str
    roles: list[Role]
