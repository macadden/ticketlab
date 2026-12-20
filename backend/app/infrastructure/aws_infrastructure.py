"""Adapter family for runtime=aws. Never imports app.adapters.local (10-design.md, S-15)."""

from app.infrastructure.container import Infrastructure
from app.infrastructure.logging.configure import refuse_unsafe_logging
from app.infrastructure.settings import Settings


class AwsInfrastructure(Infrastructure):
    def __init__(self, settings: Settings) -> None:
        # Also checked by configure_logging; kept here so the aws family never runs without it.
        refuse_unsafe_logging(settings)
        super().__init__(settings)

    @property
    def docs_enabled(self) -> bool:
        # S-15: no interactive docs or OpenAPI document in aws.
        return False
