"""Guard: both uv projects stay usable by the uv that Dependabot runs (docs/spec/13-runtime.md,
"uv and Dependabot").

Dependabot's uv is older than the uv the project runs (0.14.0). It refuses a project whose
`required-version` it does not satisfy (`tool_version_not_supported`), and it predates the 0.14.0
refusal to lower a lockfile revision, so on a newer revision it would rewrite the lock and silently
drop fields. Either way, Dependabot version and security updates for uv stop.

Protected like tests/security: repair the lock, the floor or these constants (when GitHub moves
Dependabot to a newer uv, together with DEPENDABOT_UV_VERSION in .github/workflows/ci.yml), never
the assertions.
"""

import tomllib
from pathlib import Path

import pytest

from tests.runtime._modules import BACKEND_DIR, LAMBDAS_DIR

pytestmark = pytest.mark.runtime

# The uv Dependabot supports, from its failed job on 2026-12-21; same value as ci.yml.
DEPENDABOT_UV_VERSION = "0.13.7"
# Highest lockfile revision uv 0.13.7 writes: on 2026-12-21 it rewrote both locks byte for byte.
DEPENDABOT_MAX_LOCK_REVISION = 5

PROJECTS = pytest.mark.parametrize(
    "project", [BACKEND_DIR, LAMBDAS_DIR], ids=["backend", "lambdas"]
)


def _toml(path: Path) -> dict[str, object]:
    return tomllib.loads(path.read_text(encoding="utf-8"))


@PROJECTS
def test_uv_floor_is_dependabot_uv(project: Path) -> None:
    tool = _toml(project / "pyproject.toml")["tool"]
    assert isinstance(tool, dict)
    assert tool["uv"]["required-version"] == f">={DEPENDABOT_UV_VERSION}"


@PROJECTS
def test_lock_revision_readable_by_dependabot_uv(project: Path) -> None:
    lock = _toml(project / "uv.lock")
    assert lock["version"] == 1
    revision = lock["revision"]
    assert isinstance(revision, int)
    assert revision <= DEPENDABOT_MAX_LOCK_REVISION
