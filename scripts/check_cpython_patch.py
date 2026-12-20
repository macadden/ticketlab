"""Fail when python.org has a newer CPython 3.14.x than backend/.python-version (13-runtime.md).

Run by .github/workflows/runtime-watch.yml ("Watch procedure", outside Claude Code sessions). Reads
the list of published releases from the python.org downloads API, keeps final 3.14.x releases, and
exits 1 naming both versions when the pinned patch is behind, so GitHub emails the owner. It never
edits files: a newer patch is a watch finding, handled as in "Handling a finding".
"""

import json
import re
import sys
import urllib.request
from collections.abc import Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RELEASES_URL = "https://www.python.org/api/v2/downloads/release/?is_published=true"
MINOR = (3, 14)
_NAME = re.compile(r"^Python (\d+)\.(\d+)\.(\d+)$")

type Version = tuple[int, int, int]


def parse_version(text: str) -> Version:
    major, minor, patch = (int(part) for part in text.strip().split("."))
    return major, minor, patch


def latest_patch(releases: Iterable[dict[str, object]], minor: tuple[int, int] = MINOR) -> Version:
    """Highest final (not pre-release) published version of `minor` in the API payload."""
    found: list[Version] = []
    for release in releases:
        match = _NAME.fullmatch(str(release.get("name", "")))
        if match is None or release.get("pre_release") or not release.get("is_published", True):
            continue
        version = (int(match[1]), int(match[2]), int(match[3]))
        if version[:2] == minor:
            found.append(version)
    if not found:
        raise ValueError(f"no published {minor[0]}.{minor[1]}.x release in the payload")
    return max(found)


def _format(version: Version) -> str:
    return ".".join(str(part) for part in version)


def main() -> int:
    pinned = parse_version((ROOT / "backend" / ".python-version").read_text())
    with urllib.request.urlopen(RELEASES_URL, timeout=30) as response:
        releases = json.load(response)
    latest = latest_patch(releases)
    if latest > pinned:
        sys.stdout.write(
            f"CPython {_format(latest)} is available; backend/.python-version pins "
            f"{_format(pinned)}. Run /runtime-watch and raise the floor once agreed "
            "(docs/spec/13-runtime.md).\n"
        )
        return 1
    sys.stdout.write(f"CPython {_format(pinned)} is the latest 3.14.x release.\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
