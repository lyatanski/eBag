from functools import lru_cache
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Only asymmetric algorithms: the service holds no shared secret, and refusing HS* rules out
# tokens "signed" with the IdP's public key.
_ALLOWED_JWT_ALGORITHMS = {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"}


def _check_algorithms(value: list[str]) -> list[str]:
    if not value:
        raise ValueError("at least one algorithm is required")
    unsupported = set(value) - _ALLOWED_JWT_ALGORITHMS
    if unsupported:
        raise ValueError(f"unsupported or insecure JWT algorithms: {sorted(unsupported)}")
    return value


def _normalise_hosts(value: list[str]) -> list[str]:
    return [host.strip().lower().rstrip(".") for host in value if host.strip()]


class Settings(BaseSettings):
    """Configuration comes from environment variables only (no .env file), so a missing
    setting in production fails loudly instead of silently picking up a local file."""

    model_config = SettingsConfigDict(extra="ignore")

    # Required: there is deliberately no default, so the service never falls back to
    # well-known credentials.
    database_url: str
    db_pool_size: int = 5
    db_max_overflow: int = 10
    # Upper bound for any single SQL statement; protects the database from expensive queries.
    db_statement_timeout_ms: Annotated[int, Field(ge=0)] = 5_000
    sql_echo: bool = False
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    # JSON lines for log shipping; "text" is easier to read when running locally.
    log_format: Literal["json", "text"] = "json"
    # Prometheus metrics are served on this port, separate from the API; 0 turns them off.
    metrics_port: Annotated[int, Field(ge=0, le=65535)] = 9100

    # OpenID Connect provider that issues access tokens for write endpoints. Unset means every
    # write is rejected (reads stay public).
    oidc_issuer: str | None = None  # e.g. https://sso.example.com/realms/ebag
    oidc_audience: str | None = None  # the "aud" value tokens must carry for this API
    # JWKS location; discovered from the issuer when unset. Set it when the service reaches
    # the IdP at a different (internal) address than the public issuer URL.
    oidc_jwks_url: str | None = None
    # Where the caller's roles live in the token (dotted path) and which role allows writes.
    # The claim may be a list or a space-separated string (as in the standard "scope" claim).
    oidc_roles_claim: str = "roles"
    oidc_write_role: str = "catalog-writer"
    oidc_algorithms: Annotated[list[str], AfterValidator(_check_algorithms)] = ["RS256"]
    oidc_clock_leeway_seconds: Annotated[int, Field(ge=0, le=300)] = 30
    oidc_http_timeout_seconds: Annotated[float, Field(gt=0, le=30)] = 5.0

    # Interactive API docs (/docs, /redoc, /openapi.json). Off unless explicitly enabled.
    docs_enabled: bool = False

    # If non-empty, product image URLs must be on one of these hosts or their subdomains.
    image_allowed_hosts: Annotated[list[str], AfterValidator(_normalise_hosts)] = []

    @model_validator(mode="after")
    def _check_oidc(self) -> Self:
        if self.oidc_issuer and not self.oidc_audience:
            raise ValueError("OIDC_AUDIENCE is required when OIDC_ISSUER is set")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()


