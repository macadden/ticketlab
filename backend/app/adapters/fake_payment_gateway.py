"""PaymentGateway over the simulated provider (docs/spec/02-architecture.md; F2; S-27).

The same adapter serves both runtimes, so it lives outside adapters/local: an aws process never
imports that package (S-15).
"""

import uuid

from app.ports.errors import DependencyUnavailable


class FakePaymentGateway:
    def __init__(self, *, enabled: bool) -> None:
        self._enabled = enabled

    def redirect_url(self, payment_id: uuid.UUID) -> str:
        if not self._enabled:
            raise DependencyUnavailable(log_context={"dependency": "payment_gateway"})
        return f"/fake-gateway/{payment_id}"
