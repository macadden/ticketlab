"""Adapter family for runtime=local (02-architecture.md, "Local vs AWS mapping")."""

from app.adapters.local.lambda_runner import LocalLambdaRunner
from app.infrastructure.container import Infrastructure


class LocalInfrastructure(Infrastructure):
    @property
    def docs_enabled(self) -> bool:
        return True

    def lambda_runner(self) -> LocalLambdaRunner:
        """In-process runner for the checkin, notifications and search_indexer handlers.

        Callers arrive on Day 4 (dev check-in shim) and Day 5 (local EventPublisher).
        """
        return LocalLambdaRunner(self.settings.lambda_handlers_dir)
