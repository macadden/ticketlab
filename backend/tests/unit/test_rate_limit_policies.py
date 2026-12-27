"""The policies are the rows of the 06-api.md rate limit table (S-05)."""

import re
from pathlib import Path

from app.infrastructure.rate_limit import Quota, RateLimitPolicy

SPEC = Path(__file__).resolve().parents[3] / "docs" / "spec" / "06-api.md"
_PERIODS = {"min": 60, "hour": 3600, "day": 86400}


def _quota(cell: str) -> Quota | None:
    found = re.match(r"(\d+)/(min|hour|day)", cell)
    return None if found is None else Quota(int(found[1]), _PERIODS[found[2]])


def test_policies_match_the_spec_table() -> None:
    table = SPEC.read_text().split("## Rate limits")[1].split("\n## ")[0]
    rows = {}
    for line in table.splitlines():
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) == 4 and re.fullmatch(r"`\w+`", cells[1]):
            rows[cells[1].strip("`")] = (_quota(cells[2]), _quota(cells[3]))
    assert len(rows) > 5, "the table was not parsed"
    for policy in RateLimitPolicy:
        assert rows[policy.key] == (policy.per_identity, policy.per_ip), policy
