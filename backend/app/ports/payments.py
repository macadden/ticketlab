"""PaymentGateway port (docs/spec/02-architecture.md, "Ports and adapters"; F2 in 04-flows.md)."""

import uuid
from typing import Protocol


class PaymentGateway(Protocol):
    """Where the buyer goes to pay. The decision comes back later, through the signed webhook."""

    def redirect_url(self, payment_id: uuid.UUID) -> str:
        """The page that takes this payment. No I/O: checkout calls it inside its transaction.

        Raises DependencyUnavailable when no gateway takes payments (fail closed, 503).
        """
        ...
