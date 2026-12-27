"""Email normalisation and the S-22 identity hash (docs/spec/12-bot-defense.md, "S-22").

Two different normalisations, on purpose:
- normalise_email(): the stored form (users.email, event_staff.email_normalized, dev_subject()).
- canonical_email(): the anti-Sybil form behind identity_hash; it also folds +tags and Gmail dots.
"""

import hashlib
import hmac
import ipaddress
import unicodedata

MAX_EMAIL_CHARS = 254
# Hex characters kept of the keyed hashes that go to logs and Redis keys (14-logging.md).
_SHORT_HASH_CHARS = 16
# One IPv6 customer holds at least a /64, so a single address says nothing about who is calling.
_IPV6_PREFIX = 64
_GMAIL_DOMAINS = frozenset({"gmail.com", "googlemail.com"})


def normalise_email(email: str) -> str:
    """Trim, lower-case and NFC."""
    return unicodedata.normalize("NFC", email.strip().lower())


def canonical_email(email: str) -> str:
    local, _, domain = normalise_email(email).rpartition("@")
    # An address that is only a tag ("+x@...") keeps it: an empty local part would merge people.
    local = local.partition("+")[0] or local
    if domain in _GMAIL_DOMAINS:
        domain = "gmail.com"
        local = local.replace(".", "") or local
    return f"{local}@{domain}"


def identity_hash(pepper: bytes, email: str) -> str:
    """HMAC-SHA256(identity_pepper, canonical email), hex. Same person, same hash (S-22)."""
    return hmac.new(pepper, canonical_email(email).encode(), hashlib.sha256).hexdigest()


def is_storable_email(email: str) -> bool:
    """Shape check of a normalised address: one @, no blanks or control characters, 254 at most.

    Not a deliverability check: the identity provider verified the address.
    """
    local, _, domain = email.partition("@")
    return (
        len(email) <= MAX_EMAIL_CHARS
        and bool(local)
        and "." in domain
        # "gmail.com." would escape the canonical form and give a second identity (S-22).
        and not domain.startswith(".")
        and not domain.endswith(".")
        and "@" not in domain
        and email.isprintable()
        and " " not in email
    )


def _short_hash(pepper: bytes, prefix: str, value: str) -> str:
    digest = hmac.new(pepper, f"{prefix}:{value}".encode(), hashlib.sha256)
    return digest.hexdigest()[:_SHORT_HASH_CHARS]


def client_network(address: str) -> str | None:
    """Canonical string behind ip_hash (14-logging.md, "Client network"); None if not an IP.

    IPv4 and IPv4-mapped IPv6: the dotted address. Other IPv6: its /64 in RFC 5952 form. The
    Lambdas must build exactly the same string.
    """
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv4Address):
        return str(ip)
    if ip.ipv4_mapped is not None:
        return str(ip.ipv4_mapped)
    # int() drops a zone id (fe80::1%eth0).
    return str(ipaddress.IPv6Network((int(ip), _IPV6_PREFIX), strict=False))


def ip_hash(pepper: bytes, network: str) -> str:
    """The only form in which a client IP reaches a log line or a Redis key (S-26).

    `network` comes from client_network().
    """
    return _short_hash(pepper, "ip", network)


def subject_hash(pepper: bytes, issuer: str, subject: str) -> str:
    """The only form in which a token's iss and sub reach a log line (S-28)."""
    return _short_hash(pepper, "sub", f"{issuer} {subject}")
