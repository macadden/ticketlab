"""A transaction that writes goes through audited_change (10-design.md, "Use cases"; S-16).

AST scan of app/services. A use case that opens a plain transaction must be listed here with its
reason, Outcome.SUCCESS is only written inside change.stores(...), and every block opened with
audited_change declares an event, written out where the scan can read it. Not covered: a branch that
writes without declaring its event while another branch of the same block does.
"""

import ast
from collections.abc import Iterator
from pathlib import Path

SERVICES = Path(__file__).resolve().parents[2] / "app" / "services"

# One plain transaction each. The value says why it needs no audited_change.
PLAIN_TRANSACTIONS = {
    "callers.CompleteDoorAssignments.execute": "writes staff_id unaudited until Day 5",
    "organizer_events.GetOrganizerEvent.execute": "read only",
    "organizer_events.ListOrganizerEvents.execute": "read only",
    "recovery.SweepExpiredReservations.execute": "periodic task: only reads PostgreSQL",
    "recovery.SweepUnappliedPayments.execute": "periodic task: reads the due payments",
    "recovery.SweepUnappliedPayments._move_back": "writes only when to look again (ADR 0019)",
    "recovery.ReconcileStock.execute": "periodic task: only reads PostgreSQL",
    "recovery.ReconcileStock._reconcile": "periodic task: only reads PostgreSQL",
    "reservations.GetReservation.execute": "read only",
    "reservations.ReserveTickets.execute": "the first lookup; the hold uses audited_change",
    "reservations.ReserveTickets._take": "read only: loads a cold counter",
}
# A replay reports what is already stored, a payment or a reservation: it changes nothing.
SUCCESS_WITHOUT_A_CHANGE = [
    "payments.StartCheckout.execute",
    "reservations.ReserveTickets._replay",
]

HELPER = "changes"  # app/services/changes.py defines audited_change


def _nodes(tree: ast.AST, scope: str) -> Iterator[tuple[str, ast.AST, list[ast.AST]]]:
    """Every node with its qualified scope and its ancestors, nearest first."""

    def walk(
        node: ast.AST, scope: str, above: list[ast.AST]
    ) -> Iterator[tuple[str, ast.AST, list[ast.AST]]]:
        yield scope, node, above
        if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            scope = f"{scope}.{node.name}"
        for child in ast.iter_child_nodes(node):
            yield from walk(child, scope, [node, *above])

    yield from walk(tree, scope, [])


def _called(node: ast.AST) -> str:
    if not isinstance(node, ast.Call):
        return ""
    return ast.unparse(node.func)


def _plain_transactions(sources: dict[str, str]) -> list[str]:
    """Scopes that use a Transactions other than to store it or to hand it to audited_change.

    It follows the type, not a name: every parameter annotated Transactions, and every attribute
    one is assigned to. An alias or a call to another helper is therefore reported too.
    """
    trees = {name: ast.parse(source) for name, source in sources.items() if name != HELPER}
    nodes = [found for name, tree in trees.items() for found in _nodes(tree, name)]
    parameters = {
        node.arg
        for _, node, _ in nodes
        if isinstance(node, ast.arg)
        and node.annotation is not None
        and "Transactions" in ast.unparse(node.annotation)
    }
    attributes = {
        target.attr
        for _, node, _ in nodes
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Name)
        and node.value.id in parameters
        for target in node.targets
        if isinstance(target, ast.Attribute)
    }
    found = []
    for scope, node, above in nodes:
        if isinstance(node, ast.Name) and node.id in parameters:
            stored = isinstance(above[0], ast.Assign) and all(
                isinstance(target, ast.Attribute) for target in above[0].targets
            )
            if stored or _called(above[0]) == "super().__init__":
                continue
        elif not (
            isinstance(node, ast.Attribute)
            and node.attr in attributes
            and isinstance(node.ctx, ast.Load)
        ):
            continue
        if _called(above[0]) != "audited_change":
            found.append(scope)
    return sorted(found)


def _undeclared_successes(sources: dict[str, str]) -> list[str]:
    return [
        scope
        for name, source in sources.items()
        if name != HELPER  # it compares outcomes and creates no event
        for scope, node, above in _nodes(ast.parse(source), name)
        if isinstance(node, ast.Attribute)
        and ast.unparse(node) == "Outcome.SUCCESS"
        and not any(_called(ancestor).endswith(".stores") for ancestor in above)
    ]


def _silent_changes(sources: dict[str, str]) -> list[str]:
    """Scopes with an audited block, opened directly or through _change(), that declares nothing."""
    return [
        scope
        for name, source in sources.items()
        for scope, node, _ in _nodes(ast.parse(source), name)
        if isinstance(node, ast.AsyncWith)
        and any(
            _called(item.context_expr) in {"audited_change", "self._change"} for item in node.items
        )
        and not any(
            _called(inner).endswith((".stores", "_stores"))
            for statement in node.body
            for inner in ast.walk(statement)
        )
    ]


def _unreadable_declarations(sources: dict[str, str]) -> list[str]:
    """Scopes that call stores(*events): the checks above could not see what is in the list."""
    return [
        scope
        for name, source in sources.items()
        for scope, node, _ in _nodes(ast.parse(source), name)
        if isinstance(node, ast.Call)
        and _called(node).endswith(".stores")
        and (node.keywords or any(isinstance(arg, ast.Starred) for arg in node.args))
    ]


def _services() -> dict[str, str]:
    return {path.stem: path.read_text() for path in sorted(SERVICES.glob("*.py"))}


def test_only_the_listed_use_cases_open_a_plain_transaction() -> None:
    # Equality both ways: a new plain transaction fails, and so does an entry that is gone.
    assert _plain_transactions(_services()) == sorted(PLAIN_TRANSACTIONS)


def test_a_success_is_declared_inside_its_transaction() -> None:
    assert _undeclared_successes(_services()) == SUCCESS_WITHOUT_A_CHANGE


def test_every_audited_transaction_declares_an_event() -> None:
    assert _silent_changes(_services()) == []


def test_every_declared_event_is_written_out() -> None:
    assert _unreadable_declarations(_services()) == []


_OFFENDER = """
class RenameEvent:
    def __init__(self, tx: Transactions, audit_trail: AuditTrail) -> None:
        self._tx = tx
        self._audit_trail = audit_trail

    async def execute(self, event: Event) -> None:
        async with {opened} as {names}:
            await uow.events.save(event)
        {after}
"""


def test_the_scan_finds_a_write_through_a_plain_transaction() -> None:
    plain = _OFFENDER.format(opened="self._tx()", names="uow", after="return")
    assert _plain_transactions({"new": plain}) == ["new.RenameEvent.execute"]
    audited = _OFFENDER.format(
        opened="audited_change(self._tx, self._audit_trail)", names="(uow, change)", after="return"
    )
    assert _plain_transactions({"new": audited}) == []


def test_the_scan_finds_a_success_recorded_by_hand() -> None:
    by_hand = _OFFENDER.format(
        opened="self._tx()",
        names="uow",
        after="self._audit_trail.record(AuditEvent(outcome=Outcome.SUCCESS))",
    )
    assert _undeclared_successes({"new": by_hand}) == ["new.RenameEvent.execute"]
    declared = _OFFENDER.format(
        opened="self._tx()",
        names="uow",
        after="change.stores(AuditEvent(outcome=Outcome.SUCCESS))",
    )
    assert _undeclared_successes({"new": declared}) == []


def test_the_scan_finds_an_audited_write_that_declares_nothing() -> None:
    for opened in ("audited_change(self._tx, self._audit_trail)", "self._change()"):
        # A declaration after the block is too late: the transaction is over.
        silent = _OFFENDER.format(
            opened=opened, names="(uow, change)", after="change.stores(event)"
        )
        assert _silent_changes({"new": silent}) == ["new.RenameEvent.execute"]
        declared = silent.replace("\n        change.stores", "\n            change.stores")
        assert _silent_changes({"new": declared}) == []


def test_the_scan_finds_events_it_cannot_read() -> None:
    listed = _OFFENDER.format(
        opened="self._change()", names="(uow, change)", after="change.stores(*events)"
    )
    assert _unreadable_declarations({"new": listed}) == ["new.RenameEvent.execute"]
    written = listed.replace("*events", "finding, refunded")
    assert _unreadable_declarations({"new": written}) == []
