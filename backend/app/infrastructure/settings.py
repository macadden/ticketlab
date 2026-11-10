"""Application settings read from environment variables (prefix TICKETLAB_)."""

from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

Runtime = Literal["local", "aws"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TICKETLAB_", extra="forbid", frozen=True)

    # Selects the adapter family in app/infrastructure/container.py (02-architecture.md).
    # Required with no default: a deploy that forgets TICKETLAB_RUNTIME must not start with
    # the local family (docs on, dev routes from Day 2). Missing or unknown fails startup.
    runtime: Runtime
    service_name: str = "ticketlab-api"
    app_version: str = "0.1.0"
