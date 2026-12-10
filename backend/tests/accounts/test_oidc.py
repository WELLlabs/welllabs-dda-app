"""WELL Labs common login (authentik OIDC) ID token verification."""

from __future__ import annotations

import json
import time
from unittest.mock import patch

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.shared.users import oidc

pytestmark = pytest.mark.asyncio

AUTHORITY = "https://auth.example.org/application/o/wst-beta/"
ISSUER = AUTHORITY
CLIENT_ID = "test-client"
KID = "test-kid"

_real_fetch_json = oidc._fetch_json

_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _token(**overrides) -> str:
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "sub": "user-uuid-1",
        "email": "Person@Example.org",
        "name": "A Person",
        "iat": now,
        "exp": now + 300,
    }
    claims.update(overrides)
    return jwt.encode(claims, _key, algorithm="RS256", headers={"kid": KID})


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setattr(oidc.settings, "oidc_authority", AUTHORITY)
    monkeypatch.setattr(oidc.settings, "oidc_client_id", CLIENT_ID)
    async def fake_discovery():
        return {"issuer": ISSUER, "jwks_uri": f"{AUTHORITY}jwks/"}

    async def fake_fetch_json(url):
        assert url == f"{AUTHORITY}jwks/"
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(_key.public_key()))
        return {"keys": [{**jwk, "kid": KID, "alg": "RS256", "use": "sig"}]}

    monkeypatch.setattr(oidc, "_jwks", None)
    monkeypatch.setattr(oidc, "_jwks_uri", None)
    monkeypatch.setattr(oidc, "_jwks_fetched_at", 0.0)
    with patch.object(oidc, "_get_discovery", fake_discovery), patch.object(
        oidc, "_fetch_json", fake_fetch_json
    ):
        yield


async def test_valid_token_returns_claims():
    claims = await oidc.verify_id_token(_token())
    assert claims["sub"] == "user-uuid-1"
    assert claims["email"] == "Person@Example.org"


@pytest.mark.parametrize(
    "overrides",
    [
        {"aud": "another-app"},
        {"iss": "https://evil.example.org/"},
        {"exp": int(time.time()) - 600},
    ],
)
async def test_rejects_bad_claims(overrides):
    with pytest.raises(oidc.OIDCError):
        await oidc.verify_id_token(_token(**overrides))


async def test_rejects_token_signed_by_other_key():
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = int(time.time())
    forged = jwt.encode(
        {"iss": ISSUER, "aud": CLIENT_ID, "sub": "x", "email": "x@y.z", "iat": now, "exp": now + 60},
        other,
        algorithm="RS256",
        headers={"kid": KID},
    )
    with pytest.raises(oidc.OIDCError):
        await oidc.verify_id_token(forged)


async def test_rejects_token_without_email():
    with pytest.raises(oidc.OIDCError):
        await oidc.verify_id_token(_token(email=None))


async def test_disabled_when_unconfigured(monkeypatch):
    monkeypatch.setattr(oidc.settings, "oidc_client_id", "")
    assert not oidc.oidc_enabled()
    with pytest.raises(oidc.OIDCError):
        await oidc.verify_id_token(_token())


async def test_rejects_token_with_unknown_key_id():
    now = int(time.time())
    token = jwt.encode(
        {"iss": ISSUER, "aud": CLIENT_ID, "sub": "x", "email": "x@y.z", "iat": now, "exp": now + 60},
        _key,
        algorithm="RS256",
        headers={"kid": "rotated-away"},
    )
    with pytest.raises(oidc.OIDCError):
        await oidc.verify_id_token(token)



async def test_fetch_json_sends_custom_user_agent(monkeypatch):
    """auth.welllabs.org answers 403 to Python-urllib; key fetches must not use it."""
    seen = {}

    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"ok": True}

    class FakeClient:
        def __init__(self, **kwargs):
            seen.update(kwargs.get("headers") or {})

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url):
            seen["url"] = url
            return FakeResp()

    monkeypatch.setattr(oidc.httpx, "AsyncClient", FakeClient)
    assert await _real_fetch_json(f"{AUTHORITY}jwks/") == {"ok": True}
    assert seen["url"] == f"{AUTHORITY}jwks/"
    assert "urllib" not in seen.get("User-Agent", "urllib").lower()
