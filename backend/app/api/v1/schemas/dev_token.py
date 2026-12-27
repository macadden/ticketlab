from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from app.domain.identity import MAX_EMAIL_CHARS, is_storable_email, normalise_email
from app.domain.principal import Role


def _email(value: str) -> str:
    email = normalise_email(value)
    if not is_storable_email(email):
        raise ValueError("not a valid email address")
    return email


class DevTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: Annotated[str, Field(max_length=MAX_EMAIL_CHARS), AfterValidator(_email)]
    groups: Annotated[list[Role], Field(max_length=len(Role))] = []


class DevTokenResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    access_token: str
    token_type: Literal["Bearer"]
    expires_in: int
