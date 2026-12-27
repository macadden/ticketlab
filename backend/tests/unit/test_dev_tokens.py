"""Local tokens (docs/spec/06-api.md, "Authentication and authorisation"; S-28)."""

import ast
import uuid
from datetime import UTC, datetime
from pathlib import Path

import jwt

from app.adapters.local.dev_tokens import DevTokenIssuer, dev_subject
from tests.factories import TEST_JWT_DEV_SECRET

APP_DIR = Path(__file__).resolve().parents[2] / "app"


def test_dev_subject_is_stable_and_uses_the_stored_form() -> None:
    assert dev_subject("ana@example.com") == dev_subject("  ANA@Example.com ")
    # Not the S-22 canonical form: these are two accounts, and provisioning refuses the second.
    assert dev_subject("ana@gmail.com") != dev_subject("a.na+2@gmail.com")
    # Pinned: changing the namespace would orphan every local user.
    assert dev_subject("ana@example.com") == str(
        uuid.uuid5(uuid.UUID("e0386be3-c7a8-4ec5-8317-40516bbe7725"), "ana@example.com")
    )


def test_token_claims_match_the_spec() -> None:
    now = datetime(2026, 12, 27, 12, tzinfo=UTC)
    token = DevTokenIssuer(TEST_JWT_DEV_SECRET).issue("Ana@example.com", ["organizer"], now=now)
    assert jwt.decode(token, options={"verify_signature": False}) == {
        "iss": "urn:ticketlab:dev",
        "sub": dev_subject("ana@example.com"),
        "token_use": "access",
        "client_id": "ticketlab-dev",
        "email": "ana@example.com",
        "email_verified": True,
        "cognito:groups": ["organizer"],
        "iat": int(now.timestamp()),
        "exp": int(now.timestamp()) + 900,
    }


def test_uuid5_is_called_only_by_dev_subject() -> None:
    callers = [
        source.relative_to(APP_DIR).as_posix()
        for source in APP_DIR.rglob("*.py")
        for node in ast.walk(ast.parse(source.read_text()))
        if (isinstance(node, ast.Attribute) and node.attr == "uuid5")
        or (isinstance(node, ast.alias) and node.name == "uuid5")
    ]
    assert callers == ["adapters/local/dev_tokens.py"]
