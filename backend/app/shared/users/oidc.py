"""WELL Labs common login (authentik OIDC) — ID token verification.

The browser signs in at authentik (Authorization Code + PKCE, public client) and
posts the resulting ID token to the backend. We verify it against authentik's
JWKS (signature, issuer, audience = our Client ID, expiry) and then issue the
normal app session cookie, so every existing cookie-authenticated route keeps
working unchanged.

Enabled only when OIDC_AUTHORITY and OIDC_CLIENT_ID are both set.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx
import jwt

from app.shared.config import settings

logger = logging.getLogger(__name__)

_DISCOVERY_TTL_SECONDS = 3600
_JWKS_TTL_SECONDS = 3600
# Minimum gap between refetches triggered by an unknown key id (key rotation).
_JWKS_MIN_REFRESH_SECONDS = 60
# auth.welllabs.org sits behind a proxy that answers 403 to Python's urllib
# (PyJWKClient's fetcher), so all HTTP here goes through httpx.
_USER_AGENT = "welllabs-wst-backend/1.0"

_discovery: dict[str, Any] | None = None
_discovery_fetched_at = 0.0
_jwks: jwt.PyJWKSet | None = None
_jwks_uri: str | None = None
_jwks_fetched_at = 0.0


class OIDCError(Exception):
    """Token could not be verified."""


def oidc_enabled() -> bool:
    return bool(settings.oidc_authority and settings.oidc_client_id)


def _authority() -> str:
    authority = settings.oidc_authority.strip()
    return authority if authority.endswith("/") else f"{authority}/"


async def _fetch_json(url: str) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=10.0, headers={"User-Agent": _USER_AGENT}) as client:
        resp = await client.get(url)
    resp.raise_for_status()
    return resp.json()


async def _get_discovery() -> dict[str, Any]:
    global _discovery, _discovery_fetched_at
    now = time.monotonic()
    if _discovery is not None and now - _discovery_fetched_at < _DISCOVERY_TTL_SECONDS:
        return _discovery
    data = await _fetch_json(f"{_authority()}.well-known/openid-configuration")
    if not data.get("issuer") or not data.get("jwks_uri"):
        raise OIDCError("OIDC discovery document is missing issuer or jwks_uri")
    _discovery = data
    _discovery_fetched_at = now
    return data


async def _get_signing_key(jwks_uri: str, kid: str | None) -> Any:
    """Public key for `kid` from authentik's JWKS, refetching when it rotates."""
    global _jwks, _jwks_uri, _jwks_fetched_at

    def find() -> Any:
        if _jwks is None or _jwks_uri != jwks_uri:
            return None
        keys = _jwks.keys
        if kid is None:
            return keys[0].key if len(keys) == 1 else None
        return next((k.key for k in keys if k.key_id == kid), None)

    now = time.monotonic()
    key = find()
    stale = now - _jwks_fetched_at >= _JWKS_TTL_SECONDS
    if key is not None and not stale:
        return key
    if key is None and _jwks_uri == jwks_uri and now - _jwks_fetched_at < _JWKS_MIN_REFRESH_SECONDS:
        raise OIDCError("Login token is signed with an unknown key")
    try:
        _jwks = jwt.PyJWKSet.from_dict(await _fetch_json(jwks_uri))
    except (httpx.HTTPError, ValueError, jwt.PyJWTError) as exc:
        logger.error("OIDC JWKS fetch failed: %s", exc)
        raise OIDCError("Could not reach the login server") from exc
    _jwks_uri = jwks_uri
    _jwks_fetched_at = now
    key = find()
    if key is None:
        raise OIDCError("Login token is signed with an unknown key")
    return key


async def verify_id_token(id_token: str) -> dict[str, Any]:
    """Verify an authentik ID token and return its claims."""
    if not oidc_enabled():
        raise OIDCError("OIDC login is not configured")
    try:
        discovery = await _get_discovery()
    except (httpx.HTTPError, ValueError) as exc:
        logger.error("OIDC discovery failed: %s", exc)
        raise OIDCError("Could not reach the login server") from exc

    try:
        kid = jwt.get_unverified_header(id_token).get("kid")
    except jwt.PyJWTError as exc:
        raise OIDCError("Login token is invalid or expired") from exc
    signing_key = await _get_signing_key(discovery["jwks_uri"], kid)
    try:
        claims = jwt.decode(
            id_token,
            signing_key,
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
