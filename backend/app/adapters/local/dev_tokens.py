"""Local session tokens: issuer, verifier and dev_subject() (docs/spec/06-api.md; S-14, S-15, S-28).

Same claim names as a Cognito access token after pre_token. Never imported by an aws process.
"""

import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

import jwt
from jwt.exceptions import (
    ExpiredSignatureError,
    InvalidAlgorithmError,
    InvalidSubjectError,
    PyJWTError,
)

from app.domain.errors import TokenRejection, Unauthenticated
from app.domain.identity import normalise_email
from app.domain.principal import Principal, principal_from_claims

DEV_ISSUER = "urn:ticketlab:dev"
DEV_CLIENT_ID = "ticketlab-dev"
DEV_TOKEN_LIFETIME = timedelta(minutes=15)
# A fixed random namespace used for nothing else (RFC 9562 section 6.6).
DEV_SUBJECT_NAMESPACE = uuid.UUID("e0386be3-c7a8-4ec5-8317-40516bbe7725")
_ALGORITHM = "HS256"
_REQUIRED_CLAIMS = ["iss", "sub", "iat", "exp", "token_use", "client_id"]


def dev_subject(email: str) -> str:
    """Stable `sub` of a local user: same email, same subject, with no database read."""
    return str(uuid.uuid5(DEV_SUBJECT_NAMESPACE, normalise_email(email)))


class DevTokenIssuer:
    def __init__(self, secret: str) -> None:
        self._secret = secret

    def issue(self, email: str, groups: Iterable[str], *, now: datetime | None = None) -> str:
        issued_at = now or datetime.now(UTC)
        claims = {
            "iss": DEV_ISSUER,
            "sub": dev_subject(email),
            "token_use": "access",
            "client_id": DEV_CLIENT_ID,
            "email": normalise_email(email),
            "email_verified": True,
            "cognito:groups": sorted(set(groups)),
            "iat": issued_at,
            "exp": issued_at + DEV_TOKEN_LIFETIME,
        }
        return jwt.encode(claims, self._secret, algorithm=_ALGORITHM)


class DevTokenVerifier:
    def __init__(self, secret: str) -> None:
        self._secret = secret

    async def verify(self, token: str) -> Principal:
        try:
            claims = jwt.decode(
                token,
                self._secret,
                algorithms=[_ALGORITHM],  # fixed: the token never chooses (S-14)
                issuer=DEV_ISSUER,
                options={"require": _REQUIRED_CLAIMS},
            )
        except ExpiredSignatureError as exc:
            raise Unauthenticated(TokenRejection.EXPIRED) from exc
        except InvalidAlgorithmError as exc:
            raise Unauthenticated(TokenRejection.ALGORITHM) from exc
        except InvalidSubjectError as exc:
            raise Unauthenticated(TokenRejection.SUBJECT_FORMAT) from exc
        except jwt.DecodeError as exc:
            # Wrong signature, or not a JWT at all.
            raise Unauthenticated(TokenRejection.SIGNATURE) from exc
        except PyJWTError as exc:
            raise Unauthenticated(TokenRejection.CLAIMS) from exc
        if claims["token_use"] != "access":
            raise Unauthenticated(TokenRejection.TOKEN_USE)
        if claims["client_id"] != DEV_CLIENT_ID:
            raise Unauthenticated(TokenRejection.CLAIMS)
        return principal_from_claims(claims)
