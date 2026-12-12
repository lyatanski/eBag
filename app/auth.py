"""Authentication for write endpoints with OAuth2 access tokens from an OpenID Connect provider.

Clients send ``Authorization: Bearer <access token>``. The token must be a JWT that:

* is signed by a key from the provider's JWKS, with an allowed asymmetric algorithm,
* has the configured issuer and audience and has not expired,
* carries the write role in the configured roles claim.

Nothing here is specific to one provider: Keycloak, Entra ID, Okta, Auth0 and others differ
only in configuration (issuer, audience, roles claim).
"""

import http.client
import json
import logging
import threading
import time
import urllib.request
from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated, Any

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)
audit_logger = logging.getLogger("app.audit")

_MAX_METADATA_BYTES = 1024 * 1024
# A token with an unknown key id triggers a JWKS refresh (the IdP may have rotated keys), but
# not more often than this, so forged tokens cannot make us hammer the IdP.
_MIN_JWKS_REFRESH_SECONDS = 60
# Keys are re-fetched at least this often so revoked keys stop being trusted.
_MAX_JWKS_AGE_SECONDS = 3600
# With no keys at all (e.g. the IdP was down at startup), retry this often.
_RETRY_WITHOUT_KEYS_SECONDS = 5


class IdentityProviderUnavailable(Exception):
    """The IdP's metadata or keys could not be fetched."""


@dataclass(frozen=True)
class Principal:
    subject: str
    client_id: str | None
    username: str | None


def fetch_json(url: str, timeout: float) -> dict[str, Any]:
    if not url.startswith(("https://", "http://")):
        raise IdentityProviderUnavailable(f"refusing to fetch non-HTTP URL {url!r}")
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 (scheme checked)
            body = response.read(_MAX_METADATA_BYTES + 1)
    # HTTPException covers truncated bodies and malformed responses; ValueError, URLs that
    # urllib cannot parse.
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise IdentityProviderUnavailable(f"could not fetch {url}: {exc}") from exc
    if len(body) > _MAX_METADATA_BYTES:
        raise IdentityProviderUnavailable(f"response from {url} is too large")
    try:
        data = json.loads(body)
    except (ValueError, RecursionError) as exc:  # RecursionError: very deeply nested JSON
        raise IdentityProviderUnavailable(f"invalid JSON from {url}") from exc
    if not isinstance(data, dict):
        raise IdentityProviderUnavailable(f"unexpected JSON from {url}")
    return data


class JwksCache:
    """Signing keys (JWK dicts) by key id, refreshed when old or (rate-limited) on an unknown key id.

    If a refresh fails, the previously fetched keys stay in use, so a short IdP outage does
    not block writes. The lock also ensures concurrent requests trigger a single fetch.
    """

    def __init__(self, settings: Settings):
        self._settings = settings
        self._lock = threading.Lock()
        self._keys: dict[str, dict[str, Any]] = {}
        self._fetched_at = float("-inf")
        self._attempted_at = float("-inf")
        self._jwks_url = settings.oidc_jwks_url

    def get(self, kid: str) -> dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            if self._should_refresh(kid, now):
                self._attempted_at = now
                try:
                    self._refresh(now)
                except IdentityProviderUnavailable:
                    if not self._keys:
                        raise
                    logger.warning("JWKS refresh failed; using cached keys", exc_info=True)
            key = self._keys.get(kid)
            have_keys = bool(self._keys)
        if not have_keys:
            raise IdentityProviderUnavailable("no signing keys available yet")
        if key is None:
            raise jwt.InvalidTokenError("token signed with an unknown key")
        return key

    def _should_refresh(self, kid: str, now: float) -> bool:
        since_attempt = now - self._attempted_at
        if not self._keys:
            return since_attempt >= _RETRY_WITHOUT_KEYS_SECONDS
        if since_attempt < _MIN_JWKS_REFRESH_SECONDS:
            return False
        return kid not in self._keys or now - self._fetched_at >= _MAX_JWKS_AGE_SECONDS

    def _refresh(self, now: float) -> None:
        timeout = self._settings.oidc_http_timeout_seconds
        if self._jwks_url is None:
            issuer = self._settings.oidc_issuer.rstrip("/")
            metadata = fetch_json(f"{issuer}/.well-known/openid-configuration", timeout)
            # OpenID Connect Discovery: the document must name the issuer we were configured with.
            if metadata.get("issuer") != self._settings.oidc_issuer:
                raise IdentityProviderUnavailable("discovery document issuer does not match OIDC_ISSUER")
            if not isinstance(metadata.get("jwks_uri"), str):
                raise IdentityProviderUnavailable("discovery document has no jwks_uri")
            self._jwks_url = metadata["jwks_uri"]

        jwks = fetch_json(self._jwks_url, timeout)
        entries = jwks.get("keys")
        if not isinstance(entries, list):
            raise IdentityProviderUnavailable("JWKS has no list of keys")
        keys: dict[str, dict[str, Any]] = {}
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("use", "sig") != "sig":
                continue
            if not isinstance(entry.get("kid"), str):
                continue
            try:
                jwt.PyJWK(entry)
            except (jwt.PyJWTError, ValueError, TypeError):
                continue  # malformed, or a key type this service doesn't use
            keys[entry["kid"]] = entry
        if not keys:
            raise IdentityProviderUnavailable("JWKS contains no usable signing keys")
        self._keys = keys
        self._fetched_at = now


class TokenVerifier:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._jwks = JwksCache(settings)

    def verify(self, token: str) -> dict[str, Any]:
        """Return the token's claims, or raise jwt.PyJWTError / IdentityProviderUnavailable."""
        header = jwt.get_unverified_header(token)
        if header.get("alg") not in self._settings.oidc_algorithms:
            raise jwt.InvalidAlgorithmError("token algorithm is not allowed")
        kid = header.get("kid")
        if not isinstance(kid, str):
            raise jwt.InvalidTokenError("token has no key id")
        jwk = self._jwks.get(kid)
        # Bound per token: many IdPs (Entra ID among them) publish keys without "alg", and
        # PyJWK would then assume RS256 for every RSA key and reject PS256/RS384/... tokens.
        # A key that does name its algorithm keeps it.
        key = jwt.PyJWK(jwk, algorithm=None if jwk.get("alg") else header["alg"])
        return jwt.decode(
            token,
            key=key,
            algorithms=self._settings.oidc_algorithms,
            audience=self._settings.oidc_audience,
            issuer=self._settings.oidc_issuer,
            leeway=self._settings.oidc_clock_leeway_seconds,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )

    def roles(self, claims: dict[str, Any]) -> set[str]:
        value: Any = claims
        for part in self._settings.oidc_roles_claim.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        if isinstance(value, str):
            return set(value.split())
        if isinstance(value, list):
            return {item for item in value if isinstance(item, str)}
        return set()


@lru_cache
def get_verifier() -> TokenVerifier | None:
    settings = get_settings()
    return TokenVerifier(settings) if settings.oidc_issuer else None


_bearer = HTTPBearer(auto_error=False, description="OAuth2 access token from the identity provider")


def _auth_error(code: int, detail: str, error: str | None = None) -> HTTPException:
    challenge = f'Bearer error="{error}"' if error else "Bearer"
    return HTTPException(status_code=code, detail=detail, headers={"WWW-Authenticate": challenge})


def _audit_fields(request: Request, principal: Principal) -> dict[str, str | None]:
    """Fields of an audit record, as separate JSON keys for searching the log store."""
    return {
        "method": request.method,
        "path": request.url.path,
        "subject": principal.subject,
        "client_id": principal.client_id,
        "username": principal.username,
    }


def require_writer(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Principal:
    """Return the authenticated caller, or reject with 401 (no/invalid token), 403 (missing
    role) or 503 (authentication not configured or IdP unreachable)."""
    verifier = get_verifier()
    if verifier is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Write access is not configured")
    if credentials is None:
        raise _auth_error(status.HTTP_401_UNAUTHORIZED, "Missing access token")
    try:
        claims = verifier.verify(credentials.credentials)
    except IdentityProviderUnavailable as exc:
        logger.error("Identity provider unavailable: %s", exc)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Authentication is temporarily unavailable") from exc
    except jwt.PyJWTError as exc:
        raise _auth_error(status.HTTP_401_UNAUTHORIZED, "Invalid or expired access token", "invalid_token") from exc

    principal = Principal(
        subject=claims["sub"],
        client_id=claims.get("azp") or claims.get("client_id"),
        username=claims.get("preferred_username"),
    )
    write_role = get_settings().oidc_write_role
    if write_role not in verifier.roles(claims):
        audit_logger.warning(
            "write denied: %s %s sub=%s client=%s missing role %s",
            request.method, request.url.path, principal.subject, principal.client_id, write_role,
            extra={"event": "write_denied", **_audit_fields(request, principal)},
        )
        raise _auth_error(status.HTTP_403_FORBIDDEN, f"Requires the '{write_role}' role", "insufficient_scope")

    audit_logger.info(
        "write authorized: %s %s sub=%s client=%s user=%s",
        request.method, request.url.path, principal.subject, principal.client_id, principal.username,
        extra={"event": "write_authorized", **_audit_fields(request, principal)},
    )
    return principal


WriteAccess = Depends(require_writer)
