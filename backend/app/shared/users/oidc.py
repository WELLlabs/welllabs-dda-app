"""WELL Labs common login (authentik OIDC) — ID token verification.

The browser signs in at authentik (Authorization Code + PKCE, public client) and
posts the resulting ID token to the backend. We verify it against authentik's
JWKS (signature, issuer, audience = our Client ID, expiry) and then issue the
normal app session cookie, so every existing cookie-authenticated route keeps
working unchanged.

Enabled only when OIDC_AUTHORITY and OIDC_CLIENT_ID are both set.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx
import jwt

from app.shared.config import settings

logger = logging.getLogger(__name__)

_DISCOVERY_TTL_SECONDS = 3600
_discovery: dict[str, Any] | None = None
_discovery_fetched_at = 0.0
_jwk_client: jwt.PyJWKClient | None = None


class OIDCError(Exception):
    """Token could not be verified."""


def oidc_enabled() -> bool:
    return bool(settings.oidc_authority and settings.oidc_client_id)


def _authority() -> str:
    authority = settings.oidc_authority.strip()
    return authority if authority.endswith("/") else f"{authority}/"


async def _get_discovery() -> dict[str, Any]:
    global _discovery, _discovery_fetched_at, _jwk_client
    now = time.monotonic()
    if _discovery is not None and now - _discovery_fetched_at < _DISCOVERY_TTL_SECONDS:
        return _discovery
    url = f"{_authority()}.well-known/openid-configuration"
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(url)
    resp.raise_for_status()
    data = resp.json()
    if not data.get("issuer") or not data.get("jwks_uri"):
        raise OIDCError("OIDC discovery document is missing issuer or jwks_uri")
    if _discovery is None or data["jwks_uri"] != _discovery.get("jwks_uri"):
        _jwk_client = jwt.PyJWKClient(data["jwks_uri"], cache_keys=True, lifespan=3600)
    _discovery = data
    _discovery_fetched_at = now
    return data


async def verify_id_token(id_token: str) -> dict[str, Any]:
    """Verify an authentik ID token and return its claims."""
    if not oidc_enabled():
        raise OIDCError("OIDC login is not configured")
    try:
        discovery = await _get_discovery()
    except (httpx.HTTPError, ValueError) as exc:
        logger.error("OIDC discovery failed: %s", exc)
        raise OIDCError("Could not reach the login server") from exc

    assert _jwk_client is not None
    try:
        # PyJWKClient does blocking HTTP on a cache miss — keep it off the event loop.
        signing_key = await asyncio.to_thread(_jwk_client.get_signing_key_from_jwt, id_token)
        claims = jwt.decode(
            id_token,
            signing_key.key,
            algorithms=discovery.get("id_token_signing_alg_values_supported") or ["RS256"],
            audience=settings.oidc_client_id,
            issuer=discovery["issuer"],
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            leeway=30,
        )
    except jwt.PyJWTError as exc:
        logger.warning("OIDC ID token rejected: %s", exc)
        raise OIDCError("Login token is invalid or expired") from exc

    if not claims.get("email"):
        raise OIDCError("Login token has no email — ask the admin to enable the email scope")
    return claims
