"""Guard: new_id() returns time-ordered UUIDv7 values (docs/spec/13-runtime.md)."""

import uuid

import pytest

from app.domain.ids import new_id

pytestmark = pytest.mark.runtime


def test_new_id_is_uuid_version_7() -> None:
    value = new_id()
    assert isinstance(value, uuid.UUID)
    assert value.version == 7


def test_consecutive_ids_sort_in_creation_order() -> None:
    ids = [new_id() for _ in range(1000)]
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)
