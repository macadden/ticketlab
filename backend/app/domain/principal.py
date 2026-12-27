"""What a verified session token says about the caller (docs/spec/06-api.md; ADR 0010; S-28).

Both TokenVerifier adapters check the signature and their own issuer, client and token_use, then
build the Principal here, so local and aws accept exactly the same subjects, emails and groups.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from app.domain.errors import TokenRejection, Unauthenticated
from app.domain.identity import is_storable_email, normalise_email

# OpenID Connect Core section 2: at most 255 ASCII characters.
MAX_SUBJECT_CHARS = 255


class Role(StrEnum):
    """Groups that grant something. Every authenticated user is a buyer without any group (S-06)."""

    ORGANIZER = "organizer"


@dataclass(frozen=True, slots=True)
class Principal:
    # repr=False: neither the subject nor the email may reach a log through a repr (S-26, S-28).
    issuer: str
    subject: str = field(repr=False)
    email: str = field(repr=False)  # normalised, always verified
    email_verified: bool
    groups: frozenset[str]


def principal_from_claims(claims: Mapping[str, object]) -> Principal:
    """Raise Unauthenticated unless subject, verified email and groups are usable (fail closed)."""
    issuer, subject = claims.get("iss"), claims.get("sub")
    if not isinstance(issuer, str) or not issuer:
        raise Unauthenticated(TokenRejection.CLAIMS)
    # Opaque and case-sensitive: checked for length and characters only, never parsed (S-28).
    if (
        not isinstance(subject, str)
        or not 1 <= len(subject) <= MAX_SUBJECT_CHARS
        or not (subject.isascii() and subject.isprintable())
    ):
        raise Unauthenticated(TokenRejection.SUBJECT_FORMAT)
    email = claims.get("email")
    if not isinstance(email, str) or claims.get("email_verified") is not True:
        raise Unauthenticated(TokenRejection.EMAIL_CLAIM)
    email = normalise_email(email)
    if not is_storable_email(email):
        raise Unauthenticated(TokenRejection.EMAIL_CLAIM)
    groups = claims.get("cognito:groups", [])
    if not isinstance(groups, list) or not all(isinstance(group, str) for group in groups):
        raise Unauthenticated(TokenRejection.CLAIMS)
    return Principal(
        issuer=issuer,
        subject=subject,
        email=email,
        email_verified=True,
        groups=frozenset(groups),
    )
