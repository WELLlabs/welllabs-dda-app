"""OAuth callback URL helpers — align Google redirect_uri with the browser origin."""

from __future__ import annotations

from contextvars import ContextVar
from urllib.parse import urlparse

import jwt
from fastapi_users.jwt import decode_jwt
from fastapi_users.router.oauth import STATE_TOKEN_AUDIENCE
from httpx_oauth.integrations.fastapi import OAuth2AuthorizeCallback
from starlette.requests import Request

from app.shared.config import settings


def _hostname(host: str) -> str:
    return host.split(",")[0].strip().split(":")[0].lower()


def _is_local_hostname(host: str) -> bool:
    return _hostname(host) in ("localhost", "127.0.0.1")


def _is_local_dev_deployment() -> bool:
    return _is_local_hostname(urlparse(settings.public_app_origin).netloc or "")


def _request_host(request: Request) -> str | None:
    """Public host from nginx / proxy headers or Host."""
    for header in ("x-wst-public-host", "x-forwarded-host", "host"):
        raw = request.headers.get(header)
        if not raw:
            continue
        host = raw.split(",")[0].strip()
        if host:
            return host
    return None


def _request_proto(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-proto")
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.url.scheme:
        return request.url.scheme
    return "https"


def _callback_path() -> str:
    return f"{settings.api_public_prefix}/accounts/auth/google/callback"


# Key in the signed OAuth state that remembers the browser origin sign-in started on.
STATE_ORIGIN_KEY = "origin"

# Browser origin to send the user back to after a successful OAuth callback.
oauth_return_origin: ContextVar[str | None] = ContextVar("oauth_return_origin", default=None)


def _origin_of(url: str | None) -> str | None:
    """scheme://host[:port] of an absolute http(s) URL, else None."""
    if not url:
        return None
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc.lower()}"


def _origin_allowed(origin: str, request: Request) -> bool:
    """Only the configured app origin, the host this request reached, or local dev."""
    host = _hostname(urlparse(origin).netloc)
    if _is_local_hostname(host):
        return True
    allowed = {_hostname(urlparse(settings.public_app_origin).netloc)}
    request_host = _request_host(request)
    if request_host:
        allowed.add(_hostname(request_host))
    allowed.discard("")
    return host in allowed


def browser_origin(request: Request, hint: str | None = None) -> str | None:
    """Origin the browser is actually on when it starts OAuth.

    Behind Cloudflare, ai.welllabs.org reaches nginx with Host dda.welllabs.org, so the
    request Host alone names the wrong site: cookies set there are invisible on the
    browser's host. Prefer the origin the frontend reports (``hint``), then the
    Origin / Referer headers; accept only known hosts.
    """
    for candidate in (hint, request.headers.get("origin"), request.headers.get("referer")):
        origin = _origin_of(candidate)
        if origin and _origin_allowed(origin, request):
            return origin
    return None


def state_origin(state: str | None) -> str | None:
    """Origin recorded in a signed OAuth state token (None if absent or not ours)."""
    if not state:
        return None
    try:
        data = decode_jwt(state, settings.auth_jwt_secret, [STATE_TOKEN_AUDIENCE])
    except jwt.PyJWTError:
        return None
    return _origin_of(data.get(STATE_ORIGIN_KEY))


def oauth_callback_redirect_uri(request: Request | None = None, origin: str | None = None) -> str:
    """Public Google OAuth callback URL (must match token exchange redirect_uri).

    Deployed environments: ``FRONTEND_ORIGIN`` in Secrets Manager / .env is the
    default (``settings.api_public_origin``). Local Vite and shared nginx boxes
    that serve multiple public hostnames use the incoming request Host instead.
    """
    path = _callback_path()
    if origin:
        return f"{origin}{path}"
    configured = settings.api_public_origin

    if request is not None:
        host = _request_host(request)
        if host:
            proto = _request_proto(request)
            if _is_local_dev_deployment() or _is_local_hostname(host):
                return f"{proto}://{host}{path}"
            configured_host = urlparse(settings.public_app_origin).netloc
            if configured_host and _hostname(host) != _hostname(configured_host):
                return f"{proto}://{host}{path}"

    return f"{configured}/accounts/auth/google/callback"


def request_public_app_base(request: Request) -> str:
    """Browser-visible app base (origin + /wst) for redirects after OAuth errors."""
    origin = state_origin(request.query_params.get("state"))
    if origin:
        return f"{origin}{settings.frontend_base_path}"
    callback = oauth_callback_redirect_uri(request)
    prefix = _callback_path()
    if callback.endswith(prefix):
        return callback[: -len(prefix)]
    return settings.public_app_base


class RequestAwareOAuth2AuthorizeCallback(OAuth2AuthorizeCallback):
    """Token exchange uses the same redirect_uri as /google/start."""

    async def __call__(
        self,
        request: Request,
        code: str | None = None,
        code_verifier: str | None = None,
        state: str | None = None,
        error: str | None = None,
    ):
        # Must equal the redirect_uri sent at start, which used the browser origin.
        self.redirect_url = oauth_callback_redirect_uri(request, state_origin(state))
        return await super().__call__(request, code, code_verifier, state, error)
