"""TokenVerifier port (docs/spec/06-api.md, "Authentication and authorisation"; S-14, S-28)."""

from typing import Protocol

from app.domain.principal import Principal


class TokenVerifier(Protocol):
    async def verify(self, token: str) -> Principal:
        """Return the caller's Principal, or raise Unauthenticated with the internal reason."""
        ...
