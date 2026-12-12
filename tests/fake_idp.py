"""An in-process stand-in for an OpenID Connect provider: signs tokens and serves its
discovery document and JWKS through ``app.auth.fetch_json``."""

import time
from functools import cache
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from app.auth import IdentityProviderUnavailable

ISSUER = "https://idp.test/realms/ebag"
AUDIENCE = "ebag-catalog"
WRITE_ROLE = "catalog-writer"
DISCOVERY_URL = f"{ISSUER}/.well-known/openid-configuration"
JWKS_URL = f"{ISSUER}/protocol/openid-connect/certs"


@cache
def rsa_key(name: str) -> rsa.RSAPrivateKey:
    # Key generation is slow; reuse one key per name across the test session.
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeIdP:
    def __init__(self) -> None:
        self.published = {"key-1": rsa_key("key-1")}
        self.available = True
        self.discovery_issuer = ISSUER
        self.jwk_alg: str | None = "RS256"  # None publishes keys without "alg", like Entra ID
        self.requests: list[str] = []

    def fetch_json(self, url: str, timeout: float) -> dict[str, Any]:
        self.requests.append(url)
        if not self.available:
            raise IdentityProviderUnavailable("connection refused")
        if url == DISCOVERY_URL:
            return {"issuer": self.discovery_issuer, "jwks_uri": JWKS_URL}
        if url == JWKS_URL:
            return {"keys": [self._jwk(kid, key, self.jwk_alg) for kid, key in self.published.items()]}
        raise IdentityProviderUnavailable(f"404 for {url}")

    @property
    def jwks_requests(self) -> int:
        return self.requests.count(JWKS_URL)

    @staticmethod
    def _jwk(kid: str, key: rsa.RSAPrivateKey, alg: str | None) -> dict[str, Any]:
        jwk = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
        return jwk | {"kid": kid, "use": "sig"} | ({"alg": alg} if alg else {})

    def token(
        self,
        *,
        kid: str = "key-1",
        signing_key: rsa.RSAPrivateKey | None = None,
        roles: Any = (WRITE_ROLE,),
        algorithm: str = "RS256",
        **claims: Any,
    ) -> str:
        now = int(time.time())
        payload = {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "sub": "service-account-importer",
            "azp": "ebag-importer",
            "iat": now,
            "exp": now + 300,
            "roles": list(roles) if isinstance(roles, (list, tuple)) else roles,
        }
        payload.update(claims)
        payload = {k: v for k, v in payload.items() if v is not None}
        key = signing_key or rsa_key(kid)
        return jwt.encode(payload, key, algorithm=algorithm, headers={"kid": kid})
