"""scripts/check_cpython_patch.py: the comparison used by runtime-watch.yml (13-runtime.md)."""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check_cpython_patch.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_cpython_patch", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _release(name: str, *, pre: bool = False, published: bool = True) -> dict[str, object]:
    return {"name": name, "pre_release": pre, "is_published": published}


def test_latest_patch_ignores_other_minors_and_pre_releases() -> None:
    script = _load()
    releases = [
        _release("Python 3.14.9"),
        _release("Python 3.14.11"),
        _release("Python 3.14.12rc1", pre=True),
        _release("Python 3.14.13", pre=True),
        _release("Python 3.15.2"),
        _release("Python 3.14.14", published=False),
        _release("Python 2.7.18"),
    ]
    assert script.latest_patch(releases) == (3, 14, 11)


def test_patches_compare_numerically() -> None:
    script = _load()
    assert script.latest_patch([_release("Python 3.14.9"), _release("Python 3.14.10")]) == (
        3,
        14,
        10,
    )


def test_payload_without_314_fails_loudly() -> None:
    script = _load()
    with pytest.raises(ValueError):
        script.latest_patch([_release("Python 3.15.2")])


def test_pinned_version_file_parses() -> None:
    script = _load()
    pinned = script.parse_version((SCRIPT.parents[1] / "backend" / ".python-version").read_text())
    assert pinned[:2] == (3, 14)
