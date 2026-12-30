"""PaymentGateway contract: both runtimes send the buyer to the same simulated provider (F2)."""

import pytest

from app.domain.ids import new_id
from app.infrastructure.container import build_infrastructure
from app.infrastructure.settings import Runtime
from app.ports.errors import DependencyUnavailable
from app.ports.payments import PaymentGateway
from tests.factories import make_settings


@pytest.fixture(params=["local", "aws"])
def runtime(request: pytest.FixtureRequest) -> Runtime:
    name: Runtime = request.param
    return name


def _gateway(runtime: Runtime, *, enabled: bool) -> PaymentGateway:
    return build_infrastructure(
        make_settings(runtime, fake_gateway_enabled=enabled)
    ).payment_gateway


def test_the_redirect_is_a_path_of_the_same_site_with_only_the_payment_id(runtime: Runtime) -> None:
    payment_id = new_id()
    url = _gateway(runtime, enabled=True).redirect_url(payment_id)
    assert url == f"/fake-gateway/{payment_id}"


def test_a_disabled_gateway_takes_no_payment(runtime: Runtime) -> None:
    with pytest.raises(DependencyUnavailable) as caught:
        _gateway(runtime, enabled=False).redirect_url(new_id())
    assert caught.value.log_context == {"dependency": "payment_gateway"}
