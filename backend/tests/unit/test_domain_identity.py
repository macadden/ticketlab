"""S-22: one person, one identity_hash (docs/spec/12-bot-defense.md)."""

import pytest

from app.domain.identity import (
    canonical_email,
    client_network,
    identity_hash,
    ip_hash,
    is_storable_email,
    normalise_email,
)

PEPPER = b"unit-test-pepper-0123456789abcdef"


@pytest.mark.parametrize(
    ("email", "canonical"),
    [
        ("ana@gmail.com", "ana@gmail.com"),
        (" A.Na+2@Gmail.com ", "ana@gmail.com"),
        ("a.n.a@googlemail.com", "ana@gmail.com"),
        ("ana.perez+x@example.com", "ana.perez@example.com"),  # dots matter outside Gmail
        ("+x@example.com", "+x@example.com"),
        ("jose\u0301@example.com", "jos\u00e9@example.com"),
    ],
)
def test_canonical_email(email: str, canonical: str) -> None:
    assert canonical_email(email) == canonical


def test_normalised_email_keeps_dots_and_tags() -> None:
    assert normalise_email(" A.Na+2@Gmail.com ") == "a.na+2@gmail.com"


def test_identity_hash_is_keyed_and_shared_by_variants() -> None:
    first = identity_hash(PEPPER, "ana@gmail.com")
    assert len(first) == 64
    assert identity_hash(PEPPER, "a.na+2@gmail.com") == first
    assert identity_hash(PEPPER, "other@gmail.com") != first
    assert identity_hash(b"another-pepper", "ana@gmail.com") != first


@pytest.mark.parametrize(
    "email", ["a@gmail.com.", "a@.gmail.com", "a@gmail", "a b@x.com", "@x.com"]
)
def test_addresses_outside_the_plain_shape_are_not_storable(email: str) -> None:
    assert not is_storable_email(email)


# The same vectors belong to the Lambdas: they must hash the same string (14-logging.md).
@pytest.mark.parametrize(
    ("address", "network"),
    [
        ("203.0.113.9", "203.0.113.9"),
        ("::ffff:203.0.113.9", "203.0.113.9"),
        ("2001:db8:1:2::1", "2001:db8:1:2::/64"),
        ("2001:0DB8:0001:0002:ffff:ffff:ffff:ffff", "2001:db8:1:2::/64"),
        ("2001:db8::1", "2001:db8::/64"),
        ("fe80::1%eth0", "fe80::/64"),
        ("::1", "::/64"),
        ("not-an-ip", None),
        ("203.0.113.9/24", None),
        ("", None),
    ],
)
def test_client_network_is_canonical(address: str, network: str | None) -> None:
    assert client_network(address) == network


def test_ip_hash_vector_is_pinned() -> None:
    assert ip_hash(PEPPER, "203.0.113.9") == "43c157dd5662b187"
    assert ip_hash(PEPPER, "2001:db8:1:2::/64") == "d92a06ef412e4b39"
