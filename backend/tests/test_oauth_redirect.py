"""OAuth redirect URI helpers."""

from __future__ import annotations

from app.shared.config import settings
from app.shared.oauth_redirect import oauth_callback_redirect_uri


class _FakeRequest:
    def __init__(self, headers: dict[str, str]):
        self.headers = headers


def test_oauth_callback_redirect_uri_uses_forwarded_host_for_local_dev(monkeypatch):
    monkeypatch.setattr("app.shared.oauth_redirect.settings.frontend_origin", "http://localhost:5173")
    request = _FakeRequest(
        {
            "x-forwarded-host": "127.0.0.1:5174",
            "x-forwarded-proto": "http",
        }
    )
    uri = oauth_callback_redirect_uri(request)
    assert uri == "http://127.0.0.1:5174/wst/backend/accounts/auth/google/callback"


def test_oauth_callback_redirect_uri_uses_frontend_origin_for_deployed_env(monkeypatch):
    monkeypatch.setattr("app.shared.oauth_redirect.settings.frontend_origin", "https://beta.welllabs.org")
    request = _FakeRequest({"host": "beta.welllabs.org", "x-forwarded-proto": "https"})
    uri = oauth_callback_redirect_uri(request)
    assert uri == "https://beta.welllabs.org/wst/backend/accounts/auth/google/callback"


def test_oauth_callback_redirect_uri_overrides_frontend_origin_when_host_differs(monkeypatch):
    monkeypatch.setattr("app.shared.oauth_redirect.settings.frontend_origin", "https://ai.welllabs.org")
    request = _FakeRequest(
        {
            "x-wst-public-host": "beta.welllabs.org",
            "host": "127.0.0.1:8080",
            "x-forwarded-proto": "https",
        }
    )
    uri = oauth_callback_redirect_uri(request)
    assert uri == "https://beta.welllabs.org/wst/backend/accounts/auth/google/callback"


def test_oauth_callback_redirect_uri_without_request_uses_settings(monkeypatch):
    monkeypatch.setattr("app.shared.oauth_redirect.settings.frontend_origin", "https://ai.welllabs.org")
    uri = oauth_callback_redirect_uri(None)
    assert uri == "https://ai.welllabs.org/wst/backend/accounts/auth/google/callback"


# --- Browser origin kept through Google sign-in (Cloudflare serves ai.welllabs.org with
# Host dda.welllabs.org, so the request Host alone names the wrong site).

from fastapi_users.router.oauth import generate_state_token  # noqa: E402

from app.shared.oauth_redirect import (  # noqa: E402
    STATE_ORIGIN_KEY,
    browser_origin,
    request_public_app_base,
    state_origin,
)


class _FakeQueryRequest(_FakeRequest):
    def __init__(self, headers: dict[str, str], query: dict[str, str] | None = None):
        super().__init__(headers)
        self.query_params = query or {}


_PROD_HEADERS = {"x-wst-public-host": "dda.welllabs.org", "x-forwarded-proto": "https"}


def _prod(monkeypatch):
    monkeypatch.setattr("app.shared.oauth_redirect.settings.frontend_origin", "https://ai.welllabs.org")


def test_browser_origin_prefers_frontend_hint_over_rewritten_host(monkeypatch):
    _prod(monkeypatch)
    request = _FakeRequest(_PROD_HEADERS)
    origin = browser_origin(request, "https://ai.welllabs.org")
    assert origin == "https://ai.welllabs.org"
    assert (
        oauth_callback_redirect_uri(request, origin)
        == "https://ai.welllabs.org/wst/backend/accounts/auth/google/callback"
    )


def test_browser_origin_falls_back_to_referer(monkeypatch):
    _prod(monkeypatch)
    request = _FakeRequest({**_PROD_HEADERS, "referer": "https://ai.welllabs.org/wst/login?next=%2Fwst%2Fhome"})
    assert browser_origin(request) == "https://ai.welllabs.org"


def test_browser_origin_accepts_the_host_the_request_reached(monkeypatch):
    _prod(monkeypatch)
    request = _FakeRequest(_PROD_HEADERS)
    assert browser_origin(request, "https://dda.welllabs.org") == "https://dda.welllabs.org"


def test_browser_origin_rejects_unknown_hosts(monkeypatch):
    _prod(monkeypatch)
    request = _FakeRequest({**_PROD_HEADERS, "referer": "https://evil.example/x"})
    assert browser_origin(request, "https://evil.example") is None
    assert browser_origin(request, "javascript:alert(1)") is None


def test_callback_uses_origin_from_signed_state(monkeypatch):
    _prod(monkeypatch)
    state = generate_state_token({"csrftoken": "t", STATE_ORIGIN_KEY: "https://ai.welllabs.org"}, settings.auth_jwt_secret)
    assert state_origin(state) == "https://ai.welllabs.org"
    request = _FakeQueryRequest(_PROD_HEADERS, {"state": state})
    assert request_public_app_base(request) == "https://ai.welllabs.org/wst"


def test_state_origin_ignores_forged_state(monkeypatch):
    _prod(monkeypatch)
    forged = generate_state_token({STATE_ORIGIN_KEY: "https://evil.example"}, "not-our-secret-at-all-32-chars-long")
    assert state_origin(forged) is None
    assert state_origin(None) is None


def test_google_login_redirects_back_to_the_starting_host(monkeypatch):
    import asyncio

    from app.shared.oauth_redirect import oauth_return_origin
    from app.shared.users.auth_setup import oauth_auth_backend

    _prod(monkeypatch)
    transport = oauth_auth_backend.transport
    token = oauth_return_origin.set("https://dda.welllabs.org")
    try:
        body = asyncio.run(transport.get_login_response("jwt")).body.decode()
    finally:
        oauth_return_origin.reset(token)
    assert '"https://dda.welllabs.org/wst/home"' in body

    # Without a recorded origin the configured app origin is used, as before.
    body = asyncio.run(transport.get_login_response("jwt")).body.decode()
    assert "https://ai.welllabs.org" in body
