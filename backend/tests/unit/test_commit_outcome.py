"""When a database error means "unknown outcome" (15-errors.md, CommitOutcomeUnknown)."""

import pytest
import sqlalchemy.exc

from app.infrastructure.db.unit_of_work import _translate
from app.infrastructure.errors import (
    CommitOutcomeUnknown,
    DependencyUnavailable,
    TransactionAborted,
)


def _error(sqlstate: str, *, lost: bool = False) -> sqlalchemy.exc.DBAPIError:
    orig = Exception()
    orig.sqlstate = sqlstate  # type: ignore[attr-defined]
    return sqlalchemy.exc.DBAPIError("", None, orig, connection_invalidated=lost)


@pytest.mark.parametrize(
    ("sqlstate", "after_commit"),
    [
        ("08003", CommitOutcomeUnknown),
        ("57P01", CommitOutcomeUnknown),  # the server shut down while committing
        ("58030", CommitOutcomeUnknown),
        ("53100", DependencyUnavailable),  # refused: nothing stored
        ("40001", TransactionAborted),
        ("40P01", TransactionAborted),
    ],
)
def test_only_a_sent_commit_can_have_an_unknown_outcome(
    sqlstate: str, after_commit: type[Exception]
) -> None:
    assert type(_translate(_error(sqlstate), commit_sent=True)) is after_commit
    assert type(_translate(_error(sqlstate))) is not CommitOutcomeUnknown


def test_a_connection_lost_during_commit_is_unknown_whatever_the_code() -> None:
    assert type(_translate(_error("", lost=True), commit_sent=True)) is CommitOutcomeUnknown
    assert type(_translate(_error("", lost=True))) is not CommitOutcomeUnknown


def test_a_statement_timeout_is_definite() -> None:
    assert type(_translate(_error("57014"))) is DependencyUnavailable
