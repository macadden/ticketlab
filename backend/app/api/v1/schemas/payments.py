"""Response of a checkout (CU-07; S-09)."""

import uuid

from pydantic import BaseModel, ConfigDict


class CheckoutResponse(BaseModel):
    """Never the provider reference, the status or a stored decision."""

    model_config = ConfigDict(extra="forbid")

    payment_id: uuid.UUID
    redirect_url: str
