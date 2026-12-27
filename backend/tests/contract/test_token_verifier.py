"""Contract of the TokenVerifier port (S-14, S-28; docs/spec/06-api.md).

Parameterised over the adapters. CognitoTokenVerifier joins VERIFIERS on Day 8; each entry says how
to sign a token its verifier accepts, so the same assertions run on both.
"""

import base64
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import jwt
import pytest

from app.adapters.local.dev_tokens import DEV_CLIENT_ID, DEV_ISSUER, DevTokenVerifier
from app.domain.errors import TokenRejection, Unauthenticated
from app.ports.tokens import TokenVerifier
from tests.factories import TEST_JWT_DEV_SECRET

COGNITO_STYLE_SUB = "197e34f8-a0a1-7004-43ff-98fa5e2a412d"


@dataclass(frozen=True)
class Case:
    name: str
    issuer: str
    client_id: str
    verifier: Callable[[], TokenVerifier]
    sign: Callable[[dict[str, Any]], str]


VERIFIERS = [
    Case(
        name="local",
        issuer=DEV_ISSUER,
        client_id=DEV_CLIENT_ID,
        verifier=lambda: DevTokenVerifier(TEST_JWT_DEV_SECRET),
        sign=lambda claims: jwt.encode(claims, TEST_JWT_DEV_SECRET, algorithm="HS256"),
    )
]


@pytest.fixture(params=VERIFIERS, ids=lambda case: case.name)
def case(request: pytest.FixtureRequest) -> Case:
    found: Case = request.param
    return found


def _claims(case: Case, **changes: Any) -> dict[str, Any]:
    now = int(time.time())
    claims = {
        "iss": case.issuer,
        "sub": COGNITO_STYLE_SUB,
        "token_use": "access",
        "client_id": case.client_id,
        "email": "Ana@Example.com",
        "email_verified": True,
        "cognito:groups": ["organizer"],
        "iat": now,
        "exp": now + 900,
        **changes,
    }
    return {name: value for name, value in claims.items() if value is not ...}


async def _reason(case: Case, token: str) -> TokenRejection:
    with pytest.raises(Unauthenticated) as caught:
        await case.verifier().verify(token)
    return caught.value.reason


async def test_a_valid_token_gives_the_principal(case: Case) -> None:
    principal = await case.verifier().verify(case.sign(_claims(case)))
    assert principal.issuer == case.issuer
    assert principal.subject == COGNITO_STYLE_SUB
    assert principal.email == "ana@example.com"
    assert principal.email_verified is True
    assert principal.groups == {"organizer"}
    assert "ana@" not in repr(principal) and COGNITO_STYLE_SUB not in repr(principal)


@pytest.mark.parametrize("subject", ["not-a-uuid", "Case-Sensitive", "x" * 255])
async def test_the_subject_is_opaque_text(case: Case, subject: str) -> None:
    principal = await case.verifier().verify(case.sign(_claims(case, sub=subject)))
    assert principal.subject == subject


async def test_groups_are_optional(case: Case) -> None:
    claims = _claims(case, **{"cognito:groups": ...})
    assert (await case.verifier().verify(case.sign(claims))).groups == frozenset()


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"sub": "x" * 256}, "subject_format"),
        ({"sub": ""}, "subject_format"),
        ({"sub": "nul\x00"}, "subject_format"),
        ({"sub": "ñandú"}, "subject_format"),
        ({"sub": 7}, "subject_format"),
        ({"sub": ...}, "claims"),
        ({"iss": "https://evil.example"}, "claims"),
        ({"iss": ...}, "claims"),
        ({"client_id": "other-app"}, "claims"),
        ({"aud": "ticketlab-door"}, "claims"),
        ({"token_use": "id"}, "token_use"),
        ({"email": ...}, "email_claim"),
        ({"email": "no-at-sign"}, "email_claim"),
        ({"email": "a@b.com\x00"}, "email_claim"),
        ({"email": "x" * 250 + "@b.com"}, "email_claim"),
        ({"email_verified": ...}, "email_claim"),
        ({"email_verified": "true"}, "email_claim"),
        ({"email_verified": False}, "email_claim"),
        ({"cognito:groups": "organizer"}, "claims"),
        ({"exp": ...}, "claims"),
        ({"exp": 1}, "expired"),
    ],
)
async def test_unusable_claims_are_refused(
    case: Case, changes: dict[str, Any], reason: str
) -> None:
    assert await _reason(case, case.sign(_claims(case, **changes))) == reason


async def test_a_tampered_token_is_refused(case: Case) -> None:
    header, _, signature = case.sign(_claims(case)).split(".")
    body = json.dumps(_claims(case, sub="someone-else")).encode()
    forged = base64.urlsafe_b64encode(body).rstrip(b"=").decode()
    assert await _reason(case, f"{header}.{forged}.{signature}") == "signature"


async def test_s14_the_token_never_chooses_the_algorithm(case: Case) -> None:
    unsigned = jwt.encode(_claims(case), "", algorithm="none")
    assert await _reason(case, unsigned) == "algorithm"
    other = jwt.encode(_claims(case), TEST_JWT_DEV_SECRET * 2, algorithm="HS512")
    assert await _reason(case, other) == "algorithm"


@pytest.mark.parametrize("token", ["x", "a.b.c", "é.é.é", "W1tb." * 2000])
async def test_garbage_is_refused(case: Case, token: str) -> None:
    assert await _reason(case, token) == "signature"
