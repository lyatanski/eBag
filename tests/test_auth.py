import base64
import http.client
import json
import logging
import time

import pytest
from cryptography.hazmat.primitives import serialization
from pydantic import ValidationError

from app import auth
from app.config import Settings
from tests.fake_idp import AUDIENCE, ISSUER, WRITE_ROLE, rsa_key

API = "/api/v1"
# The real function: the autouse ``idp`` fixture replaces auth.fetch_json with the fake IdP.
real_fetch_json = auth.fetch_json


@pytest.fixture
def category(client):
    return client.post(f"{API}/categories", json={"name": "Clothing"}).json()


@pytest.fixture
def product(client, category):
    body = {"sku": "P-1", "title": "Tee", "price": "1.00", "category_id": category["id"]}
    return client.post(f"{API}/products", json=body).json()


@pytest.fixture
def clock(monkeypatch):
    """Controls the monotonic clock the JWKS cache uses."""

    class Clock:
        now = 1_000.0

        def advance(self, seconds: float) -> None:
            self.now += seconds

    fake = Clock()
    monkeypatch.setattr(auth.time, "monotonic", lambda: fake.now)
    return fake


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def create_category(anon_client, token: str, name: str = "New"):
    return anon_client.post(f"{API}/categories", json={"name": name}, headers=bearer(token))


def write_requests(category, product):
    product_body = {"sku": "P-2", "title": "x", "price": "1", "category_id": category["id"]}
    return [
        ("POST", f"{API}/categories", {"name": "New"}),
        ("PATCH", f"{API}/categories/{category['id']}", {"name": "Renamed"}),
        ("DELETE", f"{API}/categories/{category['id']}", None),
        ("POST", f"{API}/products", product_body),
        ("PATCH", f"{API}/products/{product['id']}", {"title": "Renamed"}),
        ("DELETE", f"{API}/products/{product['id']}", None),
    ]


def unsigned(payload: dict, header: dict) -> str:
    encode = lambda part: base64.urlsafe_b64encode(json.dumps(part).encode()).rstrip(b"=").decode()  # noqa: E731
    return f"{encode(header)}.{encode(payload)}."


# --- Who may write ------------------------------------------------------------------------


def test_valid_token_with_write_role_can_write(anon_client, idp):
    assert create_category(anon_client, idp.token()).status_code == 201


def test_every_write_endpoint_requires_a_token(anon_client, category, product):
    for method, url, body in write_requests(category, product):
        response = anon_client.request(method, url, json=body)
        assert response.status_code == 401, (method, url)
        assert response.headers["WWW-Authenticate"] == "Bearer"
    assert anon_client.get(f"{API}/products/{product['id']}").json()["title"] == "Tee"


def test_reads_are_public(anon_client, category, product):
    assert anon_client.get(f"{API}/categories").status_code == 200
    assert anon_client.get(f"{API}/categories/{category['id']}").status_code == 200
    assert anon_client.get(f"{API}/products").status_code == 200
    assert anon_client.get(f"{API}/products/{product['id']}").status_code == 200
    assert anon_client.get(f"{API}/products/search", params={"q": "tee"}).status_code == 200


def test_token_without_write_role_is_forbidden(anon_client, idp):
    response = create_category(anon_client, idp.token(roles=["catalog-reader"]))
    assert response.status_code == 403
    assert response.headers["WWW-Authenticate"] == 'Bearer error="insufficient_scope"'


@pytest.mark.parametrize(
    "make_token",
    [
        pytest.param(lambda idp: "not-a-jwt", id="garbage"),
        pytest.param(lambda idp: idp.token(signing_key=rsa_key("attacker")), id="forged-signature"),
        pytest.param(lambda idp: idp.token(exp=int(time.time()) - 120), id="expired"),
        pytest.param(lambda idp: idp.token(iss="https://evil.test/realms/ebag"), id="wrong-issuer"),
        pytest.param(lambda idp: idp.token(aud="some-other-api"), id="wrong-audience"),
        pytest.param(lambda idp: idp.token(aud=None), id="no-audience"),
        pytest.param(lambda idp: idp.token(sub=None), id="no-subject"),
        pytest.param(lambda idp: idp.token(exp=None), id="no-expiry"),
        pytest.param(lambda idp: idp.token(kid="unknown-key"), id="unknown-key-id"),
        pytest.param(
            lambda idp: unsigned(
                {"iss": ISSUER, "aud": AUDIENCE, "sub": "x", "exp": int(time.time()) + 300,
                 "iat": int(time.time()), "roles": [WRITE_ROLE]},
                {"alg": "none", "kid": "key-1"},
            ),
            id="alg-none",
        ),
        # Algorithm confusion: HMAC "signed" with the IdP's public key as the secret.
        pytest.param(lambda idp: _hs256_with_public_key(), id="hs256-with-public-key"),
    ],
)
def test_invalid_tokens_are_rejected(anon_client, idp, make_token):
    response = create_category(anon_client, make_token(idp))
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == 'Bearer error="invalid_token"'


def _hs256_with_public_key() -> str:
    import hashlib
    import hmac

    header = {"alg": "HS256", "typ": "JWT", "kid": "key-1"}
    payload = {"iss": ISSUER, "aud": AUDIENCE, "sub": "x", "exp": int(time.time()) + 300,
               "iat": int(time.time()), "roles": [WRITE_ROLE]}
    signing_input = unsigned(payload, header)[:-1]
    secret = rsa_key("key-1").public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    signature = hmac.new(secret, signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{base64.urlsafe_b64encode(signature).rstrip(b'=').decode()}"


def test_small_clock_skew_is_tolerated(anon_client, idp):
    token = idp.token(exp=int(time.time()) - 10, iat=int(time.time()) - 310)
    assert create_category(anon_client, token).status_code == 201


# --- Where roles are read from ------------------------------------------------------------


def test_roles_claim_path_is_configurable(anon_client, idp, settings_env):
    # Keycloak's default location for realm roles.
    settings_env(OIDC_ROLES_CLAIM="realm_access.roles")
    nested = idp.token(roles=None, realm_access={"roles": [WRITE_ROLE, "offline_access"]})
    assert create_category(anon_client, nested, "A").status_code == 201
    assert create_category(anon_client, idp.token(), "B").status_code == 403  # top-level roles ignored


def test_space_separated_scope_claim_is_supported(anon_client, idp, settings_env):
    settings_env(OIDC_ROLES_CLAIM="scope", OIDC_WRITE_ROLE="catalog:write")
    assert create_category(anon_client, idp.token(roles=None, scope="openid catalog:write"), "A").status_code == 201
    assert create_category(anon_client, idp.token(roles=None, scope="openid catalog:read"), "B").status_code == 403


def test_role_must_match_exactly(anon_client, idp):
    assert create_category(anon_client, idp.token(roles=f"{WRITE_ROLE}-not")).status_code == 403
    assert create_category(anon_client, idp.token(roles={"nested": WRITE_ROLE})).status_code == 403


# --- Keys, discovery and availability -----------------------------------------------------


def test_keys_are_discovered_once_and_cached(anon_client, idp):
    for name in ("A", "B", "C"):
        assert create_category(anon_client, idp.token(), name).status_code == 201
    assert idp.requests == [
        f"{ISSUER}/.well-known/openid-configuration",
        f"{ISSUER}/protocol/openid-connect/certs",
    ]


def test_explicit_jwks_url_skips_discovery(anon_client, idp, settings_env):
    settings_env(OIDC_JWKS_URL=f"{ISSUER}/protocol/openid-connect/certs")
    assert create_category(anon_client, idp.token()).status_code == 201
    assert idp.requests == [f"{ISSUER}/protocol/openid-connect/certs"]


def test_rotated_key_is_picked_up(anon_client, idp, clock):
    assert create_category(anon_client, idp.token(), "A").status_code == 201
    idp.published["key-2"] = rsa_key("key-2")
    clock.advance(61)
    assert create_category(anon_client, idp.token(kid="key-2"), "B").status_code == 201


def test_unknown_key_ids_cannot_make_us_hammer_the_idp(anon_client, idp, clock):
    assert create_category(anon_client, idp.token(), "A").status_code == 201
    for i in range(20):
        assert create_category(anon_client, idp.token(kid=f"bogus-{i}"), f"X{i}").status_code == 401
    assert idp.jwks_requests == 1
    clock.advance(61)
    create_category(anon_client, idp.token(kid="bogus-late"), "Y")
    assert idp.jwks_requests == 2


def test_cached_keys_are_used_while_the_idp_is_down(anon_client, idp, clock):
    assert create_category(anon_client, idp.token(), "A").status_code == 201
    idp.available = False
    clock.advance(3601)  # keys are due for a refresh, which fails
    assert create_category(anon_client, idp.token(), "B").status_code == 201


def test_idp_unreachable_without_cached_keys_is_503(anon_client, idp, clock):
    idp.available = False
    assert create_category(anon_client, idp.token()).status_code == 503
    # Retries are rate-limited, then succeed once the IdP is back.
    idp.available = True
    assert create_category(anon_client, idp.token()).status_code == 503
    clock.advance(5)
    assert create_category(anon_client, idp.token()).status_code == 201


def test_discovery_document_for_another_issuer_is_rejected(anon_client, idp):
    idp.discovery_issuer = "https://evil.test/realms/ebag"
    assert create_category(anon_client, idp.token()).status_code == 503


def test_writes_are_unavailable_when_oidc_is_not_configured(client, settings_env):
    settings_env(OIDC_ISSUER=None, OIDC_AUDIENCE=None)
    response = client.post(f"{API}/categories", json={"name": "A"})
    assert response.status_code == 503
    assert client.get(f"{API}/categories").status_code == 200


@pytest.mark.parametrize("algorithm", ["PS256", "RS384"])
def test_keys_without_alg_accept_any_configured_rsa_algorithm(anon_client, idp, settings_env, algorithm):
    settings_env(OIDC_ALGORITHMS=f'["{algorithm}"]')
    idp.jwk_alg = None
    assert create_category(anon_client, idp.token(algorithm=algorithm)).status_code == 201


def test_key_alg_is_enforced_when_the_key_names_one(anon_client, idp, settings_env):
    settings_env(OIDC_ALGORITHMS='["RS256", "PS256"]')
    assert create_category(anon_client, idp.token(algorithm="PS256")).status_code == 401
    assert create_category(anon_client, idp.token(), "B").status_code == 201


@pytest.mark.parametrize(
    "jwks",
    [{}, {"keys": 5}, {"keys": {"kid": "key-1"}}, {"keys": [{"kid": ["key-1"], "kty": "RSA"}]}],
)
def test_malformed_jwks_is_503_without_cached_keys(anon_client, idp, monkeypatch, jwks):
    monkeypatch.setattr(auth, "fetch_json", lambda url, timeout: {"issuer": ISSUER, "jwks_uri": "x"} | jwks)
    assert create_category(anon_client, idp.token()).status_code == 503


def test_malformed_jwks_refresh_falls_back_to_cached_keys(anon_client, idp, clock, monkeypatch):
    assert create_category(anon_client, idp.token(), "A").status_code == 201
    monkeypatch.setattr(auth, "fetch_json", lambda url, timeout: {"keys": 5})
    clock.advance(3601)
    assert create_category(anon_client, idp.token(), "B").status_code == 201


class _Response:
    def __init__(self, body: bytes = b"", error: Exception | None = None):
        self._body, self._error = body, error

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def read(self, _size: int) -> bytes:
        if self._error:
            raise self._error
        return self._body


@pytest.mark.parametrize(
    "response",
    [
        _Response(error=http.client.IncompleteRead(b"{")),
        _Response(error=http.client.BadStatusLine("garbage")),
        _Response(b"[" * 100_000),  # nested too deep for the JSON parser
        _Response(b"not json"),
        _Response(b"[]"),
    ],
)
def test_fetch_json_reports_bad_responses_as_unavailable(monkeypatch, response):
    monkeypatch.setattr(auth.urllib.request, "urlopen", lambda url, timeout: response)
    with pytest.raises(auth.IdentityProviderUnavailable):
        real_fetch_json("https://idp.test/jwks", timeout=1)


def test_fetch_json_reports_unparseable_urls_as_unavailable():
    with pytest.raises(auth.IdentityProviderUnavailable):
        real_fetch_json("https://[::1/jwks", timeout=1)


def test_fetch_json_refuses_non_http_urls():
    with pytest.raises(auth.IdentityProviderUnavailable):
        real_fetch_json("file:///etc/passwd", timeout=1)


# --- Configuration ------------------------------------------------------------------------


def test_audience_is_required_with_issuer(monkeypatch):
    monkeypatch.delenv("OIDC_AUDIENCE")
    with pytest.raises(ValidationError, match="OIDC_AUDIENCE"):
        Settings()


@pytest.mark.parametrize("algorithms", ['["HS256"]', '["none"]', "[]"])
def test_symmetric_or_empty_algorithms_are_refused(monkeypatch, algorithms):
    monkeypatch.setenv("OIDC_ALGORITHMS", algorithms)
    with pytest.raises(ValidationError):
        Settings()


# --- Audit trail --------------------------------------------------------------------------


def test_writes_are_logged_with_the_caller(anon_client, idp, caplog):
    caplog.set_level(logging.INFO, logger="app.audit")
    create_category(anon_client, idp.token(sub="user-123", preferred_username="alice"), "A")
    create_category(anon_client, idp.token(sub="user-456", roles=[]), "B")
    messages = [r.getMessage() for r in caplog.records if r.name == "app.audit"]
    assert messages == [
        "write authorized: POST /api/v1/categories sub=user-123 client=ebag-importer user=alice",
        "write denied: POST /api/v1/categories sub=user-456 client=ebag-importer missing role catalog-writer",
    ]
