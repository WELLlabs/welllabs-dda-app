# Authentication

Accounts use **FastAPI Users** with an HttpOnly JWT cookie (`dda_session`). Email/password
sign-up requires verification before login; Google OAuth creates verified users.

## Local entrypoint

Use the Vite app only:

- Primary: [http://localhost:5173](http://localhost:5173)
- Fallback if 5173 is busy: [http://localhost:5174](http://localhost:5174)

Do **not** open the API on `:8080` in the browser. `/wst/backend/*` is proxied by SvelteKit to FastAPI.
CORS allows both Vite ports (and `127.0.0.1` equivalents).

## Sign-up / sign-in

| Method | Flow |
|--------|------|
| Email + password | Register → Brevo verification email → verify link → login (form sets cookie) |
| Google | Authorize → callback via Vite origin → cookie → new users confirm name at `/complete-profile` |

Unverified email users cannot obtain a session (`LOGIN_USER_NOT_VERIFIED`). Authenticated APIs
require an active **and verified** user.

## Environment

Set these in `backend/.env` (see `.env.example`):

| Variable | Purpose |
|----------|---------|
| `AUTH_JWT_SECRET` | JWT signing secret (≥32 characters recommended) |
| `FRONTEND_ORIGIN` | Primary CORS / email-link origin; **also sets Google OAuth redirect URI** on deployed servers (`{origin}/wst/backend/accounts/auth/google/callback`) |
| `SESSION_COOKIE_SECURE` | `true` behind HTTPS in production |
| `BREVO_API_KEY` / `BREVO_SENDER_EMAIL` / `BREVO_SENDER_NAME` | Transactional email (verify / reset / welcome) |
| `GOOGLE_OAUTH_CLIENT_ID` / `GOOGLE_OAUTH_CLIENT_SECRET` | Optional Google button |

### Brevo

- Sender must be a **verified** Brevo sender on a domain with SPF/DKIM.
- Prefer `noreply@welllabs.org` (or similar). Sending as `*@ifmr.ac.in` through Brevo often
  soft-bounces under IFMR DMARC.
- If API calls return `401` unrecognized IP, allowlist your egress IP or disable IP blocking in
  [Brevo → Authorized IPs](https://app.brevo.com/security/authorised_ips).

### Google Cloud Console

Add **Authorized redirect URIs** (exact match):

- `http://localhost:5173/wst/backend/accounts/auth/google/callback`
- `http://localhost:5174/wst/backend/accounts/auth/google/callback`
- `https://beta.welllabs.org/wst/backend/accounts/auth/google/callback` (dev / beta)
- `https://ai.welllabs.org/wst/backend/accounts/auth/google/callback` (production)

Also add **Authorized JavaScript origins**:

- `http://localhost:5173`
- `http://localhost:5174`
- `https://beta.welllabs.org`
- `https://ai.welllabs.org`

### Per-environment Secrets Manager

| Environment | Pipeline branch | `FRONTEND_ORIGIN` in secret |
|-------------|-----------------|----------------------------|
| Beta (dev) | `dev` | `https://beta.welllabs.org` |
| Production | `main` | `https://ai.welllabs.org` |

## WELL Labs common login (authentik) — beta

When `OIDC_AUTHORITY` and `OIDC_CLIENT_ID` are set (beta secret only for now), sign-in goes
through the shared authentik login instead of the built-in forms. Without them, nothing changes.

Flow:

1. `/login` and `/register` fetch `GET /wst/backend/accounts/auth/oidc/config`; if enabled they
   redirect to authentik (Authorization Code + PKCE, public client, `oidc-client-ts`).
   Protected pages already send signed-out users to `/login?next=…`, so they land back on the same page.
2. Authentik returns to `/wst/auth/callback`, which completes the code exchange and posts the
   **ID token** to `POST /wst/backend/accounts/auth/oidc/session`.
3. The backend verifies it against authentik's JWKS (signature, issuer, audience = Client ID,
   expiry), finds or creates the user, and sets the usual `dda_session` cookie. All other APIs are unchanged.

User linking: `oauth_account` row with `oauth_name = 'authentik'`, `account_id = sub` (the authentik
user UUID). On first sign-in an existing account with the same email is linked, so its projects
carry over. New users are created verified, with the name from the token.

Sign out clears the app cookie, then calls authentik's end-session endpoint (invalidation flow),
which returns to `https://beta.welllabs.org/wst/`.

### Authentik application (admin)

| Field | Value |
|-------|-------|
| Name / slug | Water Security Toolbox (beta) / `wst-beta` |
| Client type | Public |
| Authorization flow | `default-provider-authorization-implicit-consent` |
| Invalidation flow | `default-invalidation-flow` |
| Redirect URIs (Strict) | `https://beta.welllabs.org/wst/auth/callback`, `https://beta.welllabs.org/wst/`, plus `http://localhost:5173/wst/auth/callback`, `http://localhost:5173/wst/` for dev |
| Signing key | authentik Self-signed Certificate |
| Subject mode | Based on the User's UUID |

Then add to the beta Secrets Manager secret and redeploy `dev`:

```json
"OIDC_AUTHORITY": "https://auth.welllabs.org/application/o/wst-beta/",
"OIDC_CLIENT_ID": "<client id from admin>"
```

Local dev: put the same two keys in `backend/.env` and use port 5173 (5174 is not registered).

## Schema notes

- `users` — FastAPI Users fields (`email`, `hashed_password`, `is_active`, `is_superuser`,
  `is_verified`) plus `name`
- `oauth_account` — Google (and future) OAuth linkage
- `user_qfield_credentials` — QField tokens (not on `users`)
- Opaque `sessions` table removed; auth is cookie JWT

Clean-slate local reset (destroys users and cascaded project rows):

```bash
docker compose exec -T postgis psql -U geofield -d dda_product \
  -c "TRUNCATE TABLE users CASCADE;"
```

## Related UI routes

| Path | Purpose |
|------|---------|
| `/register` | Email sign-up + Google |
| `/login` | Email login + Google + resend verification |
| `/verify` | Consume email verification token |
| `/forgot-password` / `/reset-password` | Password reset |
| `/complete-profile` | Confirm display name after first Google sign-up |

See [api.md](api.md) for endpoint details and [database.md](database.md) for tables.
