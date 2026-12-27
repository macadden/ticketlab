"""The user as the rest of the system sees it (docs/spec/03-domain.md; ADR 0010)."""

import uuid
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class User:
    """Never carries auth_issuer or auth_subject: they only resolve the caller (S-28)."""

    id: uuid.UUID
    email: str
    identity_hash: str
