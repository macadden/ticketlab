from typing import Literal

from pydantic import BaseModel, ConfigDict


class HealthResponse(BaseModel):
    """Liveness body: no version or dependency details (06-api.md)."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"]
