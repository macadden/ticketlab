"""Adapter family for runtime=aws. Never imports app.adapters.local (10-design.md, S-15)."""

from app.infrastructure.container import Infrastructure


class AwsInfrastructure(Infrastructure):
    @property
    def docs_enabled(self) -> bool:
        # S-15: no interactive docs or OpenAPI document in aws.
        return False
