"""Guard: interpreter and version floors (docs/spec/13-runtime.md, R-01..R-03).

Protected like tests/security: repair the code or the dependency, never the assertion.
"""

import sys
from importlib.metadata import version

import pytest
from packaging.version import Version

pytestmark = pytest.mark.runtime

# Mirror the "Version floors" table in docs/spec/13-runtime.md.
CPYTHON_FLOOR = (3, 14, 11)

FLOORS = {
    "celery": "5.7.0",
    "pydantic": "2.14.2",
    "asyncpg": "0.31",
    "structlog": "26.1.0",
}


def test_interpreter_is_python_3_14() -> None:
    assert sys.version_info[:2] == (3, 14)


def test_interpreter_patch_meets_security_floor() -> None:
    # R-06: pip-audit does not check CPython itself.
    assert sys.version_info[:3] >= CPYTHON_FLOOR


@pytest.mark.parametrize(("package", "floor"), sorted(FLOORS.items()))
def test_installed_version_meets_floor(package: str, floor: str) -> None:
    assert Version(version(package)) >= Version(floor)
