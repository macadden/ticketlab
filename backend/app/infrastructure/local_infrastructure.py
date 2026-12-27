"""Adapter family for runtime=local (02-architecture.md, "Local vs AWS mapping")."""

from app.adapters.local.dev_tokens import DevTokenIssuer, DevTokenVerifier
from app.adapters.local.lambda_runner import LocalLambdaRunner
from app.infrastructure.container import Infrastructure
from app.infrastructure.errors import ConfigurationError
from app.ports.tokens import TokenVerifier


class LocalInfrastructure(Infrastructure):
    @property
    def docs_enabled(self) -> bool:
        return True

    @property
    def dev_routes_enabled(self) -> bool:
        return True

    @property
    def behind_edge(self) -> bool:
        return False

    def _dev_secret(self) -> str:
        # Only the API holds it; a worker that asked for it would fail closed (S-15).
        if self.settings.jwt_dev_secret is None:
            raise ConfigurationError(log_context={"reason": "jwt_dev_secret_missing"})
        return self.settings.jwt_dev_secret.get_secret_value()

    def token_verifier(self) -> TokenVerifier:
        return DevTokenVerifier(self._dev_secret())

    def dev_token_issuer(self) -> DevTokenIssuer:
        return DevTokenIssuer(self._dev_secret())

    def lambda_runner(self) -> LocalLambdaRunner:
        """In-process runner for the checkin, notifications and search_indexer handlers.

        Callers arrive on Day 5 (dev check-in shim and local EventPublisher).
        """
        return LocalLambdaRunner(self.settings.lambda_handlers_dir)
