# 22 · Authentication

## 22.1 Two independent layers

This system authenticates two different things, checked independently:

| Layer | Proves | Mechanism | Where enforced |
|---|---|---|---|
| API key | Which **application** is calling | `X-Miravelt-API-Key` header, compared against `settings.MIRAVELT_API_KEY` via `secrets.compare_digest` (`core/security.py::validate_api_key`) | `dependencies=[Depends(validate_api_key)]` on every `include_router(...)` call in `app.py` — unchanged from before this feature existed |
| JWT | Which **end user** is calling, within that application | `Authorization: Bearer <access token>` header, verified against `settings.JWT_SECRET_KEY` (`core/jwt_auth.py::get_current_user`) | `current_user: User = Depends(get_current_user)` bound explicitly as a handler parameter, only where the resolved identity is actually used |

These compose, not substitute for each other. A router-mounted API-key dependency runs for *every* request to that router regardless of what an individual handler additionally declares — so a genuine, unexpired JWT presented without the API key is rejected before any handler body runs, and a valid API key alone is never sufficient on a handler that also requires `get_current_user`. See `test_categorize_and_analytics_reject_jwt_without_api_key` and `test_security_valid_key_missing_jwt` in `test_api.py`.

The API-key dependency is attached via `dependencies=[...]` (its return value is discarded — see [16 · Known Issues](./16-known-issues-tech-debt.md) for why that's fine for a single shared key with no distinct identity to carry). The JWT dependency is deliberately *not* attached that way: it's bound to a `current_user` parameter precisely because handlers need the resolved identity (to scope a Mongo query by `user_id`, for instance), not just a pass/fail check.

## 22.2 Endpoint protection matrix

| Endpoint | API key | JWT | Why |
|---|---|---|---|
| `GET /health`, `/live`, `/ready`, `/metrics` | — | — | Infrastructure/orchestrator endpoints; unauthenticated by convention (unchanged) |
| `POST /auth/register` | ✅ | — | Onboards a new user on behalf of the calling application; no JWT exists yet |
| `POST /auth/login` | ✅ | — | Same — issues the first JWT for this user. Refused (`403 Email address is not verified`) until the account's email is verified |
| `POST /auth/verify-email`, `/auth/resend-verification`, `/auth/forgot-password`, `/auth/reset-password` | ✅ | — | Emailed one-time-code flows (§22.4a); no session exists yet |
| `POST /auth/refresh` | ✅ | — | Authenticates via the presented refresh token itself, not an access token |
| `POST /auth/logout` | ✅ | — | Revokes a refresh token by value; deliberately works even if the access token already expired |
| `GET /auth/me` | ✅ | ✅ | Returns the calling user's own profile |
| `POST /v1/categorize` | ✅ | ✅ | Persists a transaction attributed to `current_user.id` |
| `GET /v1/analytics/patterns/categories`, `/patterns/merchants`, `/subscriptions`, `/trends/mom` | ✅ | ✅ | All query transactions scoped to `current_user.id` (previously a hardcoded `TEST_USER = "user_123"` — see [16 · Known Issues](./16-known-issues-tech-debt.md)) |
| `POST /v1/feedback/` | ✅ | ✅ | Attributes feedback to `current_user.id` instead of the previous default `"system_user"` |
| `POST /v1/resolve`, `POST /v1/confidence/evaluate`, `POST /v1/explain` | ✅ | ✅ | Utilities / RAG over the shared merchant knowledge base. Login is required anyway (the app key is extractable); RAG context never includes who gave feedback or on which transaction |
| `POST /v1/analytics/anomaly/check` | ✅ | ✅ | Evaluates a merchant/amount pair against that merchant's global behavioral profile, not any one user's history |
| `GET /memory/profile/*`, `GET /memory/state/*` | ✅ | ✅ | Shared merchant profiles; `aliases` and `notes` (raw text from other users) are never returned |
| `POST /memory/update` | ✅ | ✅ + admin key | Writes shared merchant state, so it is operator-only |
| `/devices*` | ✅ | ✅ | Devices live inside the caller's own user document; another user's `device_id` is a 404 |
| `/v1/observability/*` | ✅ | ✅ | Stubs |
| `/v1/pipelines/*` | ✅ | admin key | Batch/admin operations with no per-user semantics |

## 22.3 Token design

**Access tokens** (`core/jwt_auth.py::create_access_token`) are JWTs, HS256-signed with `settings.JWT_SECRET_KEY`, default lifetime 15 minutes (`JWT_ACCESS_TOKEN_EXPIRE_MINUTES`). Claims: `sub` (user id), `type: "access"`, `iat`, `exp`, `jti`. The `type` claim is checked on every decode so a refresh token (even if it were somehow HS256-decodable) can never be used where an access token is expected — see `test_auth_me_wrong_token_type`.

**Refresh tokens** (`core/jwt_auth.py::generate_refresh_token`) are deliberately *not* JWTs — `secrets.token_urlsafe(48)` opaque random values, default lifetime 30 days (`JWT_REFRESH_TOKEN_EXPIRE_DAYS`). Only a SHA-256 hash is ever persisted (`repositories/refresh_token_repository.py`), so a database dump alone can't be replayed as a valid session. A self-contained JWT refresh token can't be individually revoked before its own expiry without a separate blocklist anyway — an opaque, server-stored token gets that for free from the storage model itself.

**Rotation and reuse detection** (`routers/auth.py::refresh`): every `POST /auth/refresh` call revokes the presented token and issues a brand-new pair — a refresh token is single-use. If an already-revoked token is presented again (a strong signal it was stolen and both the legitimate client and an attacker are racing to use it), every other active session for that user is revoked too (`refresh_token_repo.revoke_all_for_user`), not just the replayed token. The revoke is atomic (`refresh_token_repo.revoke` returns whether *this* call revoked it), so two concurrent refreshes with the same token can't both succeed; the loser gets `401` without the revoke-all, since it's a duplicate of a rotation that just happened rather than a replay.

**Password reset ends access tokens too.** `User.password_changed_at` is set on reset, and `get_current_user` rejects any access token whose `iat` is before it (rounded up to the second, since `iat` has whole-second precision). Without this a stolen access token would outlive the reset by up to its 15-minute lifetime.

**Admin scope is re-checked against the live role.** `require_scope` drops the token's `admin` claim if the user's current `role` is no longer `admin`, so a demotion takes effect on the next request, not at access-token expiry.

## 22.4 Password storage

`core/security.py::hash_password` / `verify_password` use Argon2id (`argon2-cffi`, the library's default variant) with its built-in OWASP-aligned cost parameters — salting and constant-time verification are handled internally, not hand-rolled. `POST /auth/login` runs `verify_password` even when no user was found for the given email (against a throwaway hash), so response timing doesn't reveal whether an email is registered. Argon2 is deliberately CPU-heavy, so hashing and verification run via `asyncio.to_thread` - on the event loop, a burst of login attempts would stall every other request.

## 22.4a Email verification and password reset

New accounts start with `email_verified: false` and get an emailed code; `POST /auth/login` returns `403 Email address is not verified` (after checking the password, so it reveals nothing) and emails a fresh code until `POST /auth/verify-email` succeeds. Accounts created before this existed have no `email_verified` field and read as verified. `scripts/create_admin.py` also marks the promoted account verified, so the first admin can be bootstrapped before SMTP is configured.

`POST /auth/forgot-password` emails a reset code; `POST /auth/reset-password` takes `email`, `code`, `new_password`, sets the password, revokes every refresh token, and (via `password_changed_at`, §22.3) every outstanding access token.

Codes (`repositories/auth_code_repository.py`, collection `auth_codes`):
- 8 characters from a 32-symbol alphabet without look-alikes (~10^12 values), case-insensitive.
- Expire after `EMAIL_VERIFICATION_CODE_EXPIRE_MINUTES` (60) / `PASSWORD_RESET_CODE_EXPIRE_MINUTES` (15); a TTL index removes them.
- 5 attempts per code, counted atomically, then the code is dead. One live code per user and purpose; a new one can be issued at most once a minute, so resending can't refill the attempt budget quickly.
- Single-use, and stored as an HMAC keyed with `JWT_SECRET_KEY`, so a database dump alone can't brute-force them offline.

No enumeration: `forgot-password` and `resend-verification` always return `202`, and `verify-email`/`reset-password` give the same `400 Invalid or expired code` for an unknown address. Emails are sent by `core/email.py` (stdlib `smtplib`, STARTTLS or implicit TLS on port 465) as a `BackgroundTask` after the response, so timing doesn't reveal whether an account exists either. With `SMTP_HOST` unset, development logs the email instead; any other environment logs an error at startup and on each attempted send.

## 22.5 Configuration

| Setting | Default | Notes |
|---|---|---|
| `JWT_SECRET_KEY` | *(required)* | No default — `core/config.py` fails app startup if missing **or** shorter than 32 characters, the same "fail fast on a bad mandatory secret" posture as `MIRAVELT_API_KEY`/`MONGODB_URI`, extended to also reject a present-but-weak value |
| `JWT_ALGORITHM` | `HS256` | |
| `JWT_ACCESS_TOKEN_EXPIRE_MINUTES` | `15` | |
| `JWT_REFRESH_TOKEN_EXPIRE_DAYS` | `30` | |
| `LOGIN_FAILURE_LIMIT` | `5/15minutes` | Failed logins per (email, client IP) (§22.6) |
| `LOGIN_FAILURE_LIMIT_ANY_IP` | `50/15minutes` | Failed logins per email across all IPs - the ceiling for guessing spread over many IPs (§22.6) |
| `EMAIL_VERIFICATION_CODE_EXPIRE_MINUTES` | `60` | |
| `PASSWORD_RESET_CODE_EXPIRE_MINUTES` | `15` | |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM` | unset, `587`, unset, unset, `Miravelt <no-reply@localhost>` | Required outside development - without it new accounts can't verify and so can't sign in |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Read by uvicorn, not `Settings`: which proxies may set `X-Forwarded-For` (§22.6) |

## 22.6 Rate limiting

`POST /auth/register`: `5/minute`. `POST /auth/login`: `10/minute`. `POST /auth/refresh`, `POST /auth/logout`: `20/minute`. All per-IP via the same SlowAPI `limiter` (`core/rate_limiter.py`) every other rate-limited endpoint uses — deliberately tighter than the `100/minute` global default, since these are the endpoints a credential-stuffing or account-enumeration attempt would actually hit. `verify-email`/`reset-password`: `10/minute`; `resend-verification`/`forgot-password`: `5/minute`.

**Per-account lockout.** Per-IP limits don't stop a guessing run spread across many IPs, so `POST /auth/login` also counts failures in the same Redis-backed limiter storage, in two budgets: per (email, client IP) (`LOGIN_FAILURE_LIMIT`, default 5 per 15 minutes) and per email across all IPs (`LOGIN_FAILURE_LIMIT_ANY_IP`, default 50). Keying the strict budget on the IP means someone hammering a victim's address only locks out their own IP, while the any-IP ceiling still caps a distributed run. Once a budget is spent, login returns `429` even with the right password, until the window passes or the password is reset. Unknown emails are counted too, so the lockout reveals nothing about which accounts exist. The key is a SHA-256 of the email, so raw addresses never land in Redis.

**Client IPs behind a proxy.** Per-IP limits key on `request.client.host`. Behind Traefik/Coolify that is Traefik's address unless uvicorn is told to trust it: set `FORWARDED_ALLOW_IPS` to the proxy's address (`docker-compose_production.yaml`). Otherwise every user shares one login budget. `core/request_context.py::get_client_ip` deliberately doesn't read `X-Forwarded-For` itself, since any client can forge it.

## 22.7 Data model

See [03 · Data Model §3.1](./03-data-model.md#31-schema-reference) for the `User` schema and `users`/`refresh_tokens` collection document shapes, and [§3.2](./03-data-model.md#32-mongodb-collections) for the Mongo indexes backing them (`users.email` unique, `refresh_tokens.token_hash` unique, `refresh_tokens.user_id`, and a TTL index on `refresh_tokens.expires_at` so MongoDB itself sweeps expired tokens without a separate cleanup job).

## 22.8 OpenAPI / Swagger

Both schemes are registered automatically (FastAPI introspects the `Security()`-based dependencies used across the app) and appear together in Swagger's "Authorize" dialog at `/docs`: `APIKeyHeader` (`X-Miravelt-API-Key`) and `JWT` (HTTP Bearer). Authorizing with both lets `/docs` exercise every endpoint, including the ones that require both layers.
