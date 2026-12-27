"""ip_hash on the access line (docs/spec/14-logging.md, "Line schema"; S-26)."""

import hashlib
import hmac

import pytest

from app.main import create_app
from tests.conftest import running_client
from tests.factories import TEST_ORIGIN_SECRET, TEST_PASSWORDS, make_settings
from tests.logging.conftest import JsonLineReader, LineReader

pytestmark = pytest.mark.logging


def _expected(ip: str) -> str:
    key = TEST_PASSWORDS["identity_pepper"].encode()
    return hmac.new(key, f"ip:{ip}".encode(), hashlib.sha256).hexdigest()[:16]


async def test_local_uses_the_socket_peer(json_lines: JsonLineReader) -> None:
    app = create_app(make_settings("local", log_format="json"))
    async with running_client(app, peer=("198.51.100.4", 1)) as client:
        await client.get("/api/v1/nope", headers={"X-Forwarded-For": "203.0.113.1"})
    [line] = [line for line in json_lines() if line["event"] == "http.request.completed"]
    assert line["ip_hash"] == _expected("198.51.100.4")


@pytest.mark.parametrize(
    ("header", "ip"),
    [
        ("203.0.113.9:46532", "203.0.113.9"),
        ("2001:db8:1:2::1:46532", "2001:db8:1:2::/64"),
        ("[2001:db8:1:2:a:b:c:d]:46532", "2001:db8:1:2::/64"),
        ("::ffff:203.0.113.9:46532", "203.0.113.9"),
    ],
)
async def test_aws_uses_the_viewer_address(
    header: str, ip: str, json_lines: JsonLineReader
) -> None:
    app = create_app(make_settings("aws"))
    headers = {"X-Origin-Verify": TEST_ORIGIN_SECRET, "CloudFront-Viewer-Address": header}
    async with running_client(app) as client:
        await client.get("/api/v1/nope", headers=headers)
    [line] = [line for line in json_lines() if line["event"] == "http.request.completed"]
    assert line["ip_hash"] == _expected(ip)


async def test_a_refused_origin_logs_no_client_address(raw_lines: LineReader) -> None:
    # The viewer header is client-controlled until the origin check passes.
    async with running_client(create_app(make_settings("aws"))) as client:
        await client.get("/api/v1/nope", headers={"CloudFront-Viewer-Address": "203.0.113.9:1"})
    output = "\n".join(raw_lines())
    assert "origin.rejected" in output
    assert "ip_hash" not in output and "203.0.113.9" not in output
