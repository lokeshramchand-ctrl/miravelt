import asyncio
import hashlib
import logging
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, status
from limits import parse as parse_limit
from pymongo.errors import DuplicateKeyError

from core.config import settings
from core.device_attestation import device_attestation_verifier
from core.email import send_email
from core.jwt_auth import create_access_token, generate_refresh_token
from core.rate_limiter import limiter
from core.request_context import get_client_ip, security_event
from core.security import DUMMY_PASSWORD_HASH, hash_password, verify_password
from models.schemas import (
    EmailRequest,
    LoginRequest,
    LogoutRequest,
    RefreshRequest,
    RegisterRequest,
    ResetPasswordRequest,
    TokenResponse,
    UserPublic,
    UserRole,
    VerifyEmailRequest,
)
from repositories.auth_code_repository import PURPOSE_RESET_PASSWORD, PURPOSE_VERIFY_EMAIL, auth_code_repo
from repositories.refresh_token_repository import refresh_token_repo
from repositories.user_repository import user_repo

logger = logging.getLogger(__name__)

# Purely about token lifecycle (register/login/refresh/logout) - "who is the
# currently authenticated user" lives at GET/PATCH /users/me
# (routers/users.py) instead, a more RESTful home for profile access than an
# auth/token router.
router = APIRouter(prefix="/auth", tags=["Authentication"])


# Clients match on this exact detail to route the user to code entry.
EMAIL_NOT_VERIFIED_DETAIL = "Email address is not verified"
INVALID_CODE_DETAIL = "Invalid or expired code"

_LOGIN_FAILURE_LIMIT = parse_limit(settings.LOGIN_FAILURE_LIMIT)
_LOGIN_FAILURE_LIMIT_ANY_IP = parse_limit(settings.LOGIN_FAILURE_LIMIT_ANY_IP)


def _hash_refresh_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode()).hexdigest()


def _login_failure_key(email: str) -> str:
    # Hashed so raw addresses never land in Redis keys.
    return hashlib.sha256(email.encode()).hexdigest()


def _login_failure_buckets(email: str, request: Request):
    """(limit, key) pairs. The strict budget is per (email, IP), so someone
    hammering a victim's address only locks out their own IP; the looser
    per-email one still caps a guessing run spread across many IPs."""
    key = _login_failure_key(email)
    return [
        (_LOGIN_FAILURE_LIMIT, f"{key}:{get_client_ip(request)}"),
        (_LOGIN_FAILURE_LIMIT_ANY_IP, key),
    ]


async def _login_budget_ok(buckets) -> bool:
    for limit, key in buckets:
        if not await asyncio.to_thread(limiter.limiter.test, limit, "login-failure", key):
            return False
    return True


async def _hash(password: str) -> str:
    # Argon2 is deliberately CPU-heavy - keep it off the event loop.
    return await asyncio.to_thread(hash_password, password)


async def _send_code(background_tasks: BackgroundTasks, user, purpose: str) -> None:
    """Issues a fresh code and emails it after the response is sent. A no-op
    inside the resend cooldown (auth_code_repository.RESEND_COOLDOWN)."""
    if purpose == PURPOSE_VERIFY_EMAIL:
        minutes = settings.EMAIL_VERIFICATION_CODE_EXPIRE_MINUTES
        subject, action = "Verify your Miravelt email", "verify your email address"
    else:
        minutes = settings.PASSWORD_RESET_CODE_EXPIRE_MINUTES
        subject, action = "Reset your Miravelt password", "reset your password"
    code = await auth_code_repo.issue(user.id, purpose, timedelta(minutes=minutes))
    if code is None:
        return
    body = (
        f"Your code to {action} is: {code}\n\n"
        f"It expires in {minutes} minutes and can be used once.\n"
        "If you didn't request this, you can ignore this email."
    )
    background_tasks.add_task(send_email, user.email, subject, body)


def _scopes_for(user) -> list[str]:
    """Every authenticated user gets "user"; role == admin (routers/admin.py's
    role-management endpoint, or scripts/create_admin.py for the first one)
    additionally gets "admin" - checked by core.jwt_auth.require_scope on
    every /admin/* route. Recomputed fresh on every login *and* refresh
    (not just login) so a role change takes effect the next time the
    client's access token is renewed, without needing to force a re-login."""
    scopes = ["user"]
    if user.role == UserRole.ADMIN:
        scopes.append("admin")
    return scopes


async def _issue_token_pair(
    user_id: str,
    device_id: str | None = None,
    device_name: str | None = None,
    user_agent: str | None = None,
    ip_address: str | None = None,
    scopes: list[str] | None = None,
) -> TokenResponse:
    access_token, expires_in = create_access_token(user_id, scopes=scopes or [])
    refresh_token, refresh_expires_at = generate_refresh_token()
    await refresh_token_repo.store(
        user_id=user_id,
        token_hash=_hash_refresh_token(refresh_token),
        expires_at=refresh_expires_at,
        device_id=device_id,
        device_name=device_name or "Unknown Device",
        user_agent=user_agent,
        ip_address=ip_address,
    )
    return TokenResponse(access_token=access_token, refresh_token=refresh_token, expires_in=expires_in)


@router.post("/register", response_model=UserPublic, status_code=status.HTTP_201_CREATED)
@limiter.limit("5/minute;20/day")
async def register(request: Request, payload: RegisterRequest, background_tasks: BackgroundTasks):
    """Creates a new, unverified user account and emails it a verification
    code; POST /auth/verify-email must succeed before /auth/login will.
    Gated behind the same X-Miravelt-API-Key dependency as every other
    router (app.py) - the API key authenticates the calling application; a
    JWT for the new user doesn't exist yet at this point, since the account
    doesn't exist yet either."""
    existing = await user_repo.get_by_email(payload.email)
    if existing is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email is already registered")

    hashed = await _hash(payload.password)
    try:
        user = await user_repo.create_user(email=payload.email, hashed_password=hashed)
    except DuplicateKeyError as e:
        # The pre-check above is the fast common-case path; the unique index
        # on users.email is what actually closes the race between two
        # concurrent registrations for the same address.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email is already registered") from e

    security_event(request, "register", user_id=user.id)
    await _send_code(background_tasks, user, PURPOSE_VERIFY_EMAIL)
    return user.to_public()


@router.post("/login", response_model=TokenResponse)
@limiter.limit("10/minute")
async def login(request: Request, payload: LoginRequest, background_tasks: BackgroundTasks):
    # The per-IP limit above can't stop a password-guessing run spread over
    # many IPs; this per-email budget can. Counted for unknown emails too, so
    # hitting it reveals nothing about whether an account exists.
    failure_key = _login_failure_key(payload.email)
    buckets = _login_failure_buckets(payload.email, request)
    if not await _login_budget_ok(buckets):
        security_event(request, "login_locked", logging.WARNING, account=failure_key[:16])
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed sign-in attempts. Try again later or reset your password.",
        )

    user = await user_repo.get_by_email(payload.email)

    # Verify against a real hash even when no user was found, so response
    # timing doesn't reveal whether the email is registered (a hasher call
    # takes measurably longer than skipping straight to the 401).
    password_ok = await asyncio.to_thread(
        verify_password, payload.password, user.hashed_password if user else DUMMY_PASSWORD_HASH
    )

    if user is None or not password_ok:
        for limit, key in buckets:
            await asyncio.to_thread(limiter.limiter.hit, limit, "login-failure", key)
        security_event(request, "login_failed", logging.WARNING, account=failure_key[:16], known_user=user is not None)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password")

    # A correct login clears only this IP's budget; the any-IP ceiling keeps counting.
    strict_limit, strict_key = buckets[0]
    await asyncio.to_thread(limiter.limiter.clear, strict_limit, "login-failure", strict_key)

    if not user.is_active:
        security_event(request, "login_disabled_account", logging.WARNING, user_id=user.id)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account is disabled")

    if not user.email_verified:
        # Password was right, so this reveals nothing new; send a fresh code
        # in case the one from registration expired.
        await _send_code(background_tasks, user, PURPOSE_VERIFY_EMAIL)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=EMAIL_NOT_VERIFIED_DETAIL)

    # Observed by the server, never taken from the request body.
    ip_address = get_client_ip(request)

    # Verify device attestation if provided/required
    attestation_result = None
    if payload.attestation_token and payload.attestation_type:
        if payload.attestation_type == "play_integrity":
            attestation_result = await device_attestation_verifier.verify_play_integrity(
                payload.attestation_token,
                payload.attestation_nonce or ""
            )
        else:  # "app_attest" - LoginRequest admits no other value
            attestation_result = await device_attestation_verifier.verify_app_attest(
                payload.attestation_token,
                payload.attestation_nonce or ""
            )

        if not attestation_result.is_valid and settings.DEVICE_ATTESTATION_REQUIRED:
            security_event(request, "attestation_failed", logging.WARNING, user_id=user.id)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Device attestation failed"
            )

    # Track device on login if provided
    from models.schemas import DeviceSession
    if payload.device_id:
        # Update or create device session
        device = next((d for d in user.devices if d.device_id == payload.device_id), None)
        if device:
            device.last_login = datetime.now(UTC)
            device.user_agent = payload.user_agent or device.user_agent
            device.ip_address = ip_address
        else:
            device = DeviceSession(
                device_id=payload.device_id,
                device_name=payload.device_name or "Unknown Device",
                user_agent=payload.user_agent,
                ip_address=ip_address,
                last_login=datetime.now(UTC),
            )
            user.devices.append(device)

        # Store attestation result if verification completed
        if attestation_result:
            device.attestation_verified = attestation_result.is_valid
            device.attestation_type = attestation_result.attestation_type
            if attestation_result.is_valid:
                device.attestation_at = attestation_result.timestamp

        await user_repo.update_user(user.id, {"devices": [d.model_dump() for d in user.devices]})

    security_event(request, "login_success", user_id=user.id, device_id=payload.device_id)
    return await _issue_token_pair(
        user.id,
        device_id=payload.device_id,
        device_name=payload.device_name or "Unknown Device",
        user_agent=payload.user_agent,
        ip_address=ip_address,
        scopes=_scopes_for(user),
    )


@router.post("/refresh", response_model=TokenResponse)
@limiter.limit("20/minute")
async def refresh(request: Request, payload: RefreshRequest):
    token_hash = _hash_refresh_token(payload.refresh_token)
    stored = await refresh_token_repo.get_by_hash(token_hash)

    if stored is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

    if stored.get("revoked_at") is not None:
        # Reuse of an already-rotated (or already-logged-out) refresh token
        # is a strong signal of token theft - burn every session this user
        # currently has, not just the one being replayed.
        security_event(request, "refresh_token_reuse", logging.CRITICAL, user_id=stored["user_id"])
        await refresh_token_repo.revoke_all_for_user(stored["user_id"])
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

    expires_at = stored["expires_at"]
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if expires_at < datetime.now(UTC):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token has expired")

    user = await user_repo.get_by_id(stored["user_id"])
    if user is None or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

    # Rotation: the presented token is single-use. The revoke is atomic, so
    # of two concurrent refreshes with the same token exactly one wins; the
    # loser gets a 401 rather than a second live token family.
    if not await refresh_token_repo.revoke(token_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

    return await _issue_token_pair(
        user.id,
        device_id=stored.get("device_id"),
        device_name=stored.get("device_name"),
        user_agent=stored.get("user_agent"),
        ip_address=get_client_ip(request),
        scopes=_scopes_for(user),
    )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("20/minute")
async def logout(request: Request, payload: LogoutRequest):
    """Revokes the presented refresh token, ending that session. Idempotent
    (revoking an unknown or already-revoked token is a silent no-op) and
    deliberately doesn't require a still-valid access token - a client whose
    access token already expired must still be able to log out."""
    await refresh_token_repo.revoke(_hash_refresh_token(payload.refresh_token))


@router.post("/verify-email", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("10/minute")
async def verify_email(request: Request, payload: VerifyEmailRequest):
    user = await user_repo.get_by_email(payload.email)
    if user is None or not await auth_code_repo.consume(user.id, PURPOSE_VERIFY_EMAIL, payload.code):
        # Same answer for an unknown email, so this can't enumerate accounts.
        security_event(request, "verification_code_rejected", logging.WARNING)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=INVALID_CODE_DETAIL)
    await user_repo.update_user(user.id, {"email_verified": True})


@router.post("/resend-verification", status_code=status.HTTP_202_ACCEPTED)
@limiter.limit("5/minute")
async def resend_verification(request: Request, payload: EmailRequest, background_tasks: BackgroundTasks):
    """Always 202, whether or not the address has an unverified account."""
    user = await user_repo.get_by_email(payload.email)
    if user is not None and user.is_active and not user.email_verified:
        await _send_code(background_tasks, user, PURPOSE_VERIFY_EMAIL)


@router.post("/forgot-password", status_code=status.HTTP_202_ACCEPTED)
@limiter.limit("5/minute")
async def forgot_password(request: Request, payload: EmailRequest, background_tasks: BackgroundTasks):
    """Always 202, whether or not the address has an account; the email goes
    out after the response, so timing doesn't tell either."""
    user = await user_repo.get_by_email(payload.email)
    if user is not None and user.is_active:
        security_event(request, "password_reset_requested", user_id=user.id)
        await _send_code(background_tasks, user, PURPOSE_RESET_PASSWORD)


@router.post("/reset-password", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("10/minute")
async def reset_password(request: Request, payload: ResetPasswordRequest):
    """Sets a new password and ends every existing session: refresh tokens
    are revoked and access tokens issued before now stop working
    (core/jwt_auth.py checks password_changed_at)."""
    user = await user_repo.get_by_email(payload.email)
    if user is None or not user.is_active or not await auth_code_repo.consume(
        user.id, PURPOSE_RESET_PASSWORD, payload.code
    ):
        security_event(request, "reset_code_rejected", logging.WARNING)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=INVALID_CODE_DETAIL)

    await user_repo.update_user(
        user.id,
        {
            "hashed_password": await _hash(payload.new_password),
            "password_changed_at": datetime.now(UTC),
            # The code arrived by email, so the inbox is proven too.
            "email_verified": True,
        },
    )
    await refresh_token_repo.revoke_all_for_user(user.id)
    for limit, key in _login_failure_buckets(payload.email, request):
        await asyncio.to_thread(limiter.limiter.clear, limit, "login-failure", key)
    security_event(request, "password_reset", logging.WARNING, user_id=user.id)
