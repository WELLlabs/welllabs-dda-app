"""WELL Labs common login (authentik OIDC) ID token verification."""

from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.shared.users import oidc

pytestmark = pytest.mark.asyncio

AUTHORITY = "https://auth.example.org/application/o/wst-beta/"
ISSUER = AUTHORITY
CLIENT_ID = "test-client"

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
    return jwt.encode(claims, _key, algorithm="RS256")


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setattr(oidc.settings, "oidc_authority", AUTHORITY)
    monkeypatch.setattr(oidc.settings, "oidc_client_id", CLIENT_ID)
    signing_key = MagicMock(key=_key.public_key())
    jwk_client = MagicMock()
    jwk_client.get_signing_key_from_jwt.return_value = signing_key
    monkeypatch.setattr(oidc, "_jwk_client", jwk_client)

    async def fake_discovery():
        return {"issuer": ISSUER, "jwks_uri": f"{AUTHORITY}jwks/"}

    with patch.object(oidc, "_get_discovery", fake_discovery):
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
