import hashlib
import io
import logging
import os
import random
import re
import urllib.parse
import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pymongo
import pytest
from bson import ObjectId
from fastapi.testclient import TestClient
from pypdf import PdfWriter

from app import app
from core.config import settings
from core.jwt_auth import create_access_token
from core.rate_limiter import limiter
from statements.pdf_parser import statement_parser
from statements.statement_service import statement_service

MOCK_STATEMENT_PATH = os.path.join(os.path.dirname(__file__), "mock", "gpay_statement_20260101_20260630.pdf")

# =====================================================================
# TEST LOGGER CONFIGURATION
# =====================================================================
# Configured to output beautiful, narrative logs during test execution
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s 🧪 [TEST] %(levelname)s: %(message)s",
    datefmt="%H:%M:%S"
)
logger = logging.getLogger("miravelt_test_suite")

# The required Phase 15 authorization header - whatever key this run's
# environment configured (CI sets its own; a local .env has another).
VALID_API_KEY = settings.MIRAVELT_API_KEY
HEADERS = {
    "X-Miravelt-API-Key": VALID_API_KEY,
    "Content-Type": "application/json"
}

def _craft_token(user_id: str, expires_delta: timedelta, secret: str = None, token_type: str = "access") -> str:
    """Hand-builds a JWT outside the normal create_access_token() path, so
    tests can produce deliberately expired/mis-typed/wrong-signature tokens
    that the real helper would never emit."""
    now = datetime.now(UTC)
    payload = {"sub": user_id, "type": token_type, "iat": now, "exp": now + expires_delta}
    return jwt.encode(payload, secret or settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)

@pytest.fixture(scope="module")
def client():
    """Triggers FastAPI's lifespan events (MongoDB & Milvus connections)."""
    logger.info("Initializing TestClient and spinning up databases...")
    with TestClient(app) as c:
        yield c
    logger.info("TestClient teardown complete.")

@pytest.fixture(autouse=True)
def sent_emails(monkeypatch):
    """Captures what routers/auth.py would email instead of needing an SMTP
    server - everything up to the send itself (code issue, hashing, Mongo,
    BackgroundTasks) still runs for real."""
    sent = []

    async def capture(to, subject, body):
        sent.append({"to": to, "subject": subject, "body": body})

    monkeypatch.setattr("routers.auth.send_email", capture)
    return sent


@pytest.fixture(autouse=True)
def _fresh_rate_limits():
    """Every test shares one client IP and mostly one user, so without this
    the app-wide budget would leak from one test into the next."""
    limiter.reset()


def _code_sent_to(sent_emails, email: str) -> str:
    body = next(m["body"] for m in reversed(sent_emails) if m["to"] == email)
    return re.search(r"is: ([A-Z2-9]{8})", body).group(1)


def _register_and_token(client) -> dict:
    """A fresh user's API key + bearer headers (token minted directly, like auth_user)."""
    email = f"user_{uuid.uuid4().hex[:10]}@example.com"
    res = client.post("/auth/register", json={"email": email, "password": "StrongPassword123!"}, headers=HEADERS)
    assert res.status_code == 201, res.text
    token, _ = create_access_token(res.json()["id"])
    return {**HEADERS, "Authorization": f"Bearer {token}"}


@pytest.fixture(scope="module")
def auth_user(client):
    """Registers one throwaway user for this test module and mints its
    access token directly via create_access_token() (the same code path
    POST /auth/login uses internally) rather than logging in - keeps the
    many unrelated tests that just need *some* valid bearer token from
    eating into /auth/login's rate limit, which is tested in its own right
    further down."""
    email = f"testuser_{uuid.uuid4().hex[:10]}@example.com"
    password = "StrongPassword123!"
    response = client.post("/auth/register", json={"email": email, "password": password}, headers=HEADERS)
    assert response.status_code == 201, response.text
    user_id = response.json()["id"]
    token, _ = create_access_token(user_id)
    return {"user_id": user_id, "email": email, "password": password, "access_token": token}

@pytest.fixture(scope="module")
def auth_headers(auth_user):
    """API key + JWT bearer token - the 'both' auth combination required by
    user-scoped endpoints (POST /v1/categorize, /v1/analytics/*, /v1/feedback/)."""
    return {**HEADERS, "Authorization": f"Bearer {auth_user['access_token']}"}

# =====================================================================
# PHASE 0 & 15: SYSTEM HEALTH & SECURITY
# =====================================================================

def test_health_check(client):
    logger.info("Pinging /health endpoint to verify DB connections.")
    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] in ["healthy", "degraded"]
    logger.info(f"Health status: {data['status'].upper()}")

def test_categorize_malformed_amount_does_not_500(client, auth_headers):
    for text in ("swiggy \u20b9 .", "swiggy \u20b9,", "swiggy \u20b91.2.3"):
        response = client.post("/v1/categorize", json={"text": text}, headers=auth_headers)
        assert response.status_code == 200, (text, response.text)

def test_security_missing_key(client):
    logger.info("Testing security bypass: Missing API Key.")
    response = client.post("/v1/categorize", json={"text": "swiggy"})
    assert response.status_code in [401, 403]
    logger.info("System successfully blocked unauthorized access.")

def test_security_valid_key_missing_jwt(client):
    """A valid API key alone is not enough for a user-scoped endpoint - it
    proves the calling application is trusted, not who the end user is."""
    logger.info("Testing security bypass: valid API key but no JWT on a user-scoped endpoint.")
    response = client.post("/v1/categorize", json={"text": "swiggy"}, headers=HEADERS)
    assert response.status_code == 401
    logger.info("System correctly required a JWT in addition to the API key.")

def test_pipeline_endpoints_disabled_without_admin_key(client):
    """routers/pipelines.py (behavior profiling, embedding sync, decay
    sweep, clustering, graph rebuild) run expensive, system-wide batch jobs
    with no per-user scope - MIRAVELT_API_KEY alone can't gate them, since it
    ships inside every client app binary and is trivially extractable. With
    ADMIN_API_KEY unset (the default), they must be unreachable - not fall
    back to being open to anyone holding the app's API key."""
    logger.info("Testing that pipeline endpoints are unreachable with no ADMIN_API_KEY configured.")
    response = client.post("/v1/pipelines/decay/sweep", headers=HEADERS)
    assert response.status_code == 503
    logger.info("Pipeline endpoint correctly disabled (503) with no admin key configured.")

def test_pipeline_endpoint_requires_correct_admin_key(client, monkeypatch):
    logger.info("Testing pipeline endpoint access once an admin key is configured.")
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "test-admin-key-for-pipelines")

    wrong_key_res = client.post(
        "/v1/pipelines/decay/sweep", headers={**HEADERS, "X-Miravelt-Admin-Key": "wrong-key"}
    )
    assert wrong_key_res.status_code == 403
    logger.info("Wrong admin key correctly rejected with 403.")

    missing_key_res = client.post("/v1/pipelines/decay/sweep", headers=HEADERS)
    assert missing_key_res.status_code == 403
    logger.info("Missing admin key (API key alone) correctly rejected with 403.")

    correct_key_res = client.post(
        "/v1/pipelines/decay/sweep", headers={**HEADERS, "X-Miravelt-Admin-Key": "test-admin-key-for-pipelines"}
    )
    assert correct_key_res.status_code == 200
    logger.info("Correct admin key accepted; pipeline endpoint ran.")

def test_rate_limiter_defense(client, auth_headers):
    """Fires 55 rapid requests to trigger the 50/minute SlowAPI limit."""
    logger.info("Firing rapid requests to test Rate Limiter defense...")
    blocked = False

    # Mock a real IP address so SlowAPI has something to track in memory
    headers_with_ip = {**auth_headers, "X-Forwarded-For": "192.168.1.100"}

    try:
        for _i in range(55):
            res = client.post("/v1/categorize", json={"text": "test"}, headers=headers_with_ip)
            if res.status_code == 429: # Too Many Requests
                blocked = True
                break

        assert blocked is True
        logger.info("Rate limiter successfully caught and blocked spam traffic (HTTP 429).")
    finally:
        # TestClient's remote address is identical for every request in this session
        # (no real per-client IPs), so without a reset this test's hits would count
        # against every other test sharing the module-scoped `client` fixture.
        limiter.reset()

# =====================================================================
# PHASE 1-3: INGESTION & RESOLUTION (PARAMETERIZED)
# =====================================================================

@pytest.mark.parametrize("raw_string, expected_match", [
    ("UPI/CR/3152671239/BUNDL TECHNOLOGIES/HDFC", "cleaned_text"),
    ("NEFT-SBIN0000123-UBER INDIA-MUMBAI", "cleaned_text"),
    ("POS XX9912 STARBUCKS STORE 12", "cleaned_text"),
    ("IMPS/P2A/123456/ZOMATO MEDIA", "cleaned_text")
])
def test_resolution_regex_engine(client, auth_headers, raw_string, expected_match):
    """Tests the resolution engine against multiple transaction formats."""
    logger.info(f"Testing Resolution Engine with raw string: '{raw_string}'")
    response = client.post("/v1/resolve", json={"text": raw_string}, headers=auth_headers)
    assert response.status_code == 200
    assert expected_match in response.json()

def test_categorize_valid_payload(client, auth_headers):
    response = client.post("/v1/categorize", json={"text": "paid 500 to swiggy"}, headers=auth_headers)
    assert response.status_code == 200
    data = response.json()
    assert "merchant" in data
    assert "category" in data
    assert "confidence" in data
    logger.info(f"Categorization Success -> Merchant: {data['merchant']}, Cat: {data['category']}")

def test_categorize_unmatched_falls_back_to_raw_text(client, auth_headers):
    """No rule matches this text - the merchant should be the statement's
    own printed text, not the placeholder string "Unknown" (which would
    discard a real, if unrecognized, vendor name)."""
    text = "paid 250 to make my choice"
    response = client.post("/v1/categorize", json={"text": text}, headers=auth_headers)
    assert response.status_code == 200
    data = response.json()
    assert data["merchant"] == text
    assert data["category"] == "Uncategorized"
    assert data["confidence"] == 0.0


def test_categorize_unknown_merchant_uses_business_keyword(client, auth_headers):
    """An unknown vendor whose printed name says what it is ("... CANTEEN")
    gets that category at reduced confidence; the merchant stays the raw text."""
    text = "paid 60 to S.H.S CANTEEN 1"
    response = client.post("/v1/categorize", json={"text": text}, headers=auth_headers)
    assert response.status_code == 200
    data = response.json()
    assert data["merchant"] == text
    assert data["category"] == "Food"
    assert data["confidence"] == 0.6


def test_statement_insights_accept_wrapped_json_and_fall_back_to_computed():
    """Ollama's format=json yields an object, so the requested array arrives
    wrapped; and with nothing usable from the LLM, insights come from the
    already-computed analytics rather than being empty."""
    from insights.statement_insights import StatementInsightGenerator
    from models.schemas import StatementAnalytics

    wrapped = {"insights": [{"type": "x", "message": "m", "severity": "INFO"}]}
    assert [i.type for i in StatementInsightGenerator._to_insight_items(wrapped)] == ["x"]

    analytics = StatementAnalytics(
        total_spend=1000.0,
        total_income=400.0,
        net=-600.0,
        average_transaction_value=100.0,
        transaction_count=10,
        category_breakdown=[
            {"category": "Income", "total_amount": 400.0, "count": 2},
            {"category": "Food", "total_amount": 300.0, "count": 5},
        ],
        top_merchants=[{"merchant": "Zomato", "total_amount": 300.0, "count": 5}],
    )
    computed = StatementInsightGenerator._computed_insights(analytics)
    types = [i.type for i in computed]
    assert types == ["top_category", "top_merchant", "net_flow"]
    assert "Food" in computed[0].message and "30%" in computed[0].message
    assert computed[-1].severity.value == "WARNING"


def test_recurring_change_insights_detect_price_change_and_new_subscription():
    """Pure diff against a previous statement's recurring_payments - no
    LLM, no Mongo, every figure read straight off the two StatementAnalytics
    objects (see insights/statement_insights.py::_recurring_change_insights)."""
    from insights.statement_insights import StatementInsightGenerator
    from models.schemas import RecurringPaymentItem, StatementAnalytics

    previous = StatementAnalytics(
        recurring_payments=[
            RecurringPaymentItem(merchant="Netflix", estimated_monthly_cost=199.0, periodicity_score=0.95, occurrences=3),
            RecurringPaymentItem(merchant="Gym", estimated_monthly_cost=1000.0, periodicity_score=0.9, occurrences=3),
        ],
    )
    current = StatementAnalytics(
        recurring_payments=[
            # +50%: a real price change, must surface as WARNING.
            RecurringPaymentItem(merchant="Netflix", estimated_monthly_cost=299.0, periodicity_score=0.95, occurrences=3),
            # Unchanged: below threshold, must not surface.
            RecurringPaymentItem(merchant="Gym", estimated_monthly_cost=1000.0, periodicity_score=0.9, occurrences=3),
            # Wasn't in the previous statement at all: a new subscription.
            RecurringPaymentItem(merchant="Spotify", estimated_monthly_cost=119.0, periodicity_score=0.92, occurrences=3),
        ],
    )

    insights = StatementInsightGenerator._recurring_change_insights(previous, current)
    by_type = {i.type: i for i in insights}

    assert set(by_type) == {"recurring_change", "new_recurring"}
    assert "Netflix" in by_type["recurring_change"].message
    assert "+50%" in by_type["recurring_change"].message
    assert by_type["recurring_change"].severity.value == "WARNING"
    assert "Spotify" in by_type["new_recurring"].message
    assert by_type["new_recurring"].severity.value == "INFO"

    assert StatementInsightGenerator._recurring_change_insights(None, current) == []

# =====================================================================
# PHASE 4: MEMORY ENGINE (STATE PROMOTION)
# =====================================================================

def test_memory_engine_lifecycle(client, auth_headers, monkeypatch):
    """Tests the entire lifecycle from EPHEMERAL to TEMPORARY state in one flow."""
    unique_merchant = f"Target_{uuid.uuid4().hex[:6]}"
    payload = {"canonical_name": unique_merchant, "raw_text": f"paid {unique_merchant}"}

    logger.info(f"Testing Memory State Machine for new entity: {unique_merchant}")

    # Writes to shared merchant memory are operator-only: a signed-in user
    # holding just the app key is refused.
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "test-admin-key-for-memory")
    assert client.post("/memory/update", json=payload, headers=auth_headers).status_code == 403
    admin_headers = {**auth_headers, "X-Miravelt-Admin-Key": "test-admin-key-for-memory"}

    # Encounter 1: Should be EPHEMERAL
    res1 = client.post("/memory/update", json=payload, headers=admin_headers)
    assert res1.json()["memory_state"] == "EPHEMERAL"
    logger.info("Encounter 1: State logged as EPHEMERAL")

    # Encounter 2
    client.post("/memory/update", json=payload, headers=admin_headers)

    # Encounter 3: Should promote to TEMPORARY
    res3 = client.post("/memory/update", json=payload, headers=admin_headers)
    assert res3.json()["memory_state"] == "TEMPORARY"
    logger.info("Encounter 3: Successfully promoted to TEMPORARY")

    # Reads need a signed-in user and never expose aliases (other users' raw text).
    assert client.get(f"/memory/profile/{unique_merchant}", headers=HEADERS).status_code == 401
    profile = client.get(f"/memory/profile/{unique_merchant}", headers=auth_headers)
    assert profile.status_code == 200
    assert "aliases" not in profile.json()
    assert "aliases" not in res3.json()


def test_devices_are_scoped_to_the_signed_in_user(client):
    """Each user only ever sees and edits their own device list."""
    owner = _register_and_token(client)
    other = _register_and_token(client)

    created = client.post("/devices", json={"device_id": "phone-1", "device_name": "Pixel"}, headers=owner)
    assert created.status_code == 201, created.text
    assert [d["device_id"] for d in client.get("/devices", headers=owner).json()] == ["phone-1"]

    assert client.get("/devices", headers=other).json() == []
    assert client.patch("/devices/phone-1", json={"is_trusted": True}, headers=other).status_code == 404
    assert client.delete("/devices/phone-1", headers=other).status_code == 404
    assert client.get("/devices", headers=owner).json()[0]["is_trusted"] is False


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("post", "/v1/explain", {"json": {"transaction_text": "uber ride"}}),
        ("post", "/v1/resolve", {"json": {"text": "uber ride"}}),
        ("post", "/v1/confidence/evaluate", {"json": {"predicted_category": "Travel", "raw_confidence": 0.9}}),
        ("post", "/v1/analytics/anomaly/check?merchant=Uber&amount=1", {}),
        ("get", "/memory/state/Uber", {}),
        ("post", "/v1/observability/drift/analyze", {}),
    ],
)
def test_client_key_alone_is_not_enough(client, method, path, kwargs):
    """The app key ships in every binary - every non-auth route also needs a user."""
    assert getattr(client, method)(path, headers=HEADERS, **kwargs).status_code == 401

# =====================================================================
# PHASE 5: CONFIDENCE WALL
# =====================================================================

def test_confidence_evaluator_blocks_hallucinations(client, auth_headers):
    logger.info("Testing Confidence Wall with a risky prediction (40% confidence).")
    payload = {"predicted_category": "Travel", "raw_confidence": 0.40}
    response = client.post("/v1/confidence/evaluate", json=payload, headers=auth_headers)

    data = response.json()
    assert data["final_category"] == "Unknown"
    assert data["is_hallucination_risk"] is True
    logger.info("Confidence Wall successfully intercepted and blocked hallucination.")

# =====================================================================
# PHASE 13: ANALYTICS ENGINE (EDGE CASES)
# =====================================================================

def test_analytics_categories_negative_days(client, auth_headers):
    logger.info("Testing Analytics Engine boundary handling (negative lookback days).")
    response = client.get("/v1/analytics/patterns/categories?days=-5", headers=auth_headers)
    # The API should gracefully handle it or Pydantic should catch it.
    assert response.status_code in [200, 422]

def test_analytics_anomaly_check(client, auth_headers):
    logger.info("Testing Anomaly Detection (Z-Score) for unusual spending.")
    response = client.post("/v1/analytics/anomaly/check?merchant=Uber&amount=99999", headers=auth_headers)
    assert response.status_code == 200
    is_anomaly = response.json().get("is_anomaly")
    logger.info(f"Anomaly Engine flagged ₹99,999 Uber ride as anomaly: {is_anomaly}")

# =====================================================================
# PHASE 10: FEEDBACK & ACTIVE LEARNING
# =====================================================================

def test_feedback_triggers_retraining_queue(client, auth_headers):
    logger.info("Simulating human feedback correction to trigger Active Learning queue.")
    payload = {
        "transaction_id": f"tx_{random.randint(1000, 9999)}",
        "original_prediction": "Unknown",
        "corrected_category": "Travel",
        "confidence": 0.40
    }
    response = client.post("/v1/feedback/", json=payload, headers=auth_headers)
    if response.status_code == 200:
        assert response.json()["feedback_recorded"] is True
        logger.info("Correction accepted and queued for Retraining.")

# =====================================================================
# PHASE 12 & 14: RAG & MLOPS
# =====================================================================

def test_rag_explanation_safety(client, auth_headers):
    logger.info("Testing RAG Explainability Pipeline formatting.")
    payload = {"transaction_text": "Swiggy order", "target_question": "Why?"}
    response = client.post("/v1/explain", json=payload, headers=auth_headers)
    assert response.status_code in [200, 404, 500]

def test_observability_endpoints(client, auth_headers):
    logger.info("Pinging Observability (Evidently AI) endpoints.")
    res1 = client.post("/v1/observability/drift/analyze", headers=auth_headers)
    res2 = client.get("/v1/observability/reports/latest", headers=auth_headers)
    assert res1.status_code == 200
    assert res2.status_code in [200, 404]
    logger.info("MLOps endpoints are active and routing correctly.")

# =====================================================================
# PHASE 16: JWT AUTHENTICATION
# =====================================================================

def test_auth_full_lifecycle(client, sent_emails):
    """End-to-end: register -> login -> authenticated /me -> refresh
    (rotation) -> reuse of the rotated-out token rejected -> logout ->
    the logged-out token rejected. Uses its own user (not the shared
    `auth_user` fixture) since this test consumes it via the real
    /auth/login and /auth/refresh endpoints, not the create_access_token()
    shortcut the other tests use."""
    logger.info("Testing full auth lifecycle: register -> login -> refresh -> logout.")
    email = f"lifecycle_{uuid.uuid4().hex[:10]}@example.com"
    password = "StrongPassword123!"

    register_res = client.post("/auth/register", json={"email": email, "password": password}, headers=HEADERS)
    assert register_res.status_code == 201
    body = register_res.json()
    assert body["email"] == email
    assert "hashed_password" not in body
    assert "password" not in body
    logger.info("Registration succeeded and response contains no password material.")

    assert body["email_verified"] is False

    duplicate_res = client.post("/auth/register", json={"email": email, "password": password}, headers=HEADERS)
    assert duplicate_res.status_code == 409
    logger.info("Duplicate registration correctly rejected with 409.")

    unverified_res = client.post("/auth/login", json={"email": email, "password": password}, headers=HEADERS)
    assert unverified_res.status_code == 403
    assert unverified_res.json()["error"]["detail"] == "Email address is not verified"

    wrong_code_res = client.post("/auth/verify-email", json={"email": email, "code": "AAAAAAAA"}, headers=HEADERS)
    assert wrong_code_res.status_code == 400
    verify_res = client.post(
        "/auth/verify-email", json={"email": email, "code": _code_sent_to(sent_emails, email)}, headers=HEADERS
    )
    assert verify_res.status_code == 204
    logger.info("Login blocked until the emailed verification code was redeemed.")

    login_res = client.post("/auth/login", json={"email": email, "password": password}, headers=HEADERS)
    assert login_res.status_code == 200
    tokens = login_res.json()
    assert tokens["token_type"] == "bearer"
    assert tokens["expires_in"] > 0
    access_token, refresh_token = tokens["access_token"], tokens["refresh_token"]
    logger.info("Login succeeded; access + refresh token pair issued.")

    wrong_password_res = client.post("/auth/login", json={"email": email, "password": "WrongPassword!"}, headers=HEADERS)
    assert wrong_password_res.status_code == 401

    me_res = client.get("/users/me", headers={**HEADERS, "Authorization": f"Bearer {access_token}"})
    assert me_res.status_code == 200
    assert me_res.json()["email"] == email
    logger.info("Authenticated /users/me returned the correct identity.")

    refresh_res = client.post("/auth/refresh", json={"refresh_token": refresh_token}, headers=HEADERS)
    assert refresh_res.status_code == 200
    rotated = refresh_res.json()
    assert rotated["refresh_token"] != refresh_token
    assert rotated["access_token"] != access_token
    logger.info("Refresh rotated both the access and refresh tokens.")

    reused_res = client.post("/auth/refresh", json={"refresh_token": refresh_token}, headers=HEADERS)
    assert reused_res.status_code == 401
    logger.info("Reuse of the rotated-out refresh token correctly rejected.")

    logout_res = client.post("/auth/logout", json={"refresh_token": rotated["refresh_token"]}, headers=HEADERS)
    assert logout_res.status_code == 204
    logger.info("Logout succeeded.")

    after_logout_res = client.post("/auth/refresh", json={"refresh_token": rotated["refresh_token"]}, headers=HEADERS)
    assert after_logout_res.status_code == 401
    logger.info("Logged-out refresh token correctly rejected on subsequent use.")

def _register_verified(client, sent_emails, email: str, password: str) -> str:
    res = client.post("/auth/register", json={"email": email, "password": password}, headers=HEADERS)
    assert res.status_code == 201, res.text
    verify = client.post(
        "/auth/verify-email", json={"email": email, "code": _code_sent_to(sent_emails, email)}, headers=HEADERS
    )
    assert verify.status_code == 204
    return res.json()["id"]


def test_auth_password_reset_ends_every_session(client, sent_emails):
    limiter.reset()
    email = f"reset_{uuid.uuid4().hex[:10]}@example.com"
    old_password, new_password = "OldPassword123!", "NewPassword456!"
    _register_verified(client, sent_emails, email, old_password)
    tokens = client.post("/auth/login", json={"email": email, "password": old_password}, headers=HEADERS).json()
    old_access = {**HEADERS, "Authorization": f"Bearer {tokens['access_token']}"}

    # Unknown address: same 202, nothing sent - no account enumeration.
    before = len(sent_emails)
    ghost = client.post("/auth/forgot-password", json={"email": f"ghost_{uuid.uuid4().hex}@example.com"}, headers=HEADERS)
    assert ghost.status_code == 202 and len(sent_emails) == before

    assert client.post("/auth/forgot-password", json={"email": email}, headers=HEADERS).status_code == 202
    code = _code_sent_to(sent_emails, email)
    bad = client.post(
        "/auth/reset-password", json={"email": email, "code": "AAAAAAAA", "new_password": new_password}, headers=HEADERS
    )
    assert bad.status_code == 400
    ok = client.post(
        "/auth/reset-password", json={"email": email, "code": code.lower(), "new_password": new_password}, headers=HEADERS
    )
    assert ok.status_code == 204
    replay = client.post(
        "/auth/reset-password", json={"email": email, "code": code, "new_password": "Another789!"}, headers=HEADERS
    )
    assert replay.status_code == 400

    # Every pre-reset session is dead: refresh token revoked, access token rejected.
    assert client.post("/auth/refresh", json={"refresh_token": tokens["refresh_token"]}, headers=HEADERS).status_code == 401
    assert client.get("/users/me", headers=old_access).status_code == 401
    assert client.post("/auth/login", json={"email": email, "password": old_password}, headers=HEADERS).status_code == 401
    assert client.post("/auth/login", json={"email": email, "password": new_password}, headers=HEADERS).status_code == 200
    limiter.reset()


def test_auth_verification_code_attempts_are_capped(client, sent_emails):
    email = f"capped_{uuid.uuid4().hex[:10]}@example.com"
    client.post("/auth/register", json={"email": email, "password": "StrongPassword123!"}, headers=HEADERS)
    code = _code_sent_to(sent_emails, email)
    for _ in range(5):
        client.post("/auth/verify-email", json={"email": email, "code": "AAAAAAAA"}, headers=HEADERS)
    # The right code no longer works once the attempt budget is spent.
    res = client.post("/auth/verify-email", json={"email": email, "code": code}, headers=HEADERS)
    assert res.status_code == 400

    # And a resend inside the cooldown doesn't mint a fresh budget.
    before = len(sent_emails)
    assert client.post("/auth/resend-verification", json={"email": email}, headers=HEADERS).status_code == 202
    assert len(sent_emails) == before


def test_auth_login_locks_per_email_after_repeated_failures(client, sent_emails):
    """The per-email budget is what stops a guessing run spread across many
    IPs; once spent, even the right password is refused until it resets."""
    limiter.reset()
    try:
        email = f"lockout_{uuid.uuid4().hex[:10]}@example.com"
        _register_verified(client, sent_emails, email, "StrongPassword123!")
        for _ in range(5):
            res = client.post("/auth/login", json={"email": email, "password": "WrongPassword!"}, headers=HEADERS)
            assert res.status_code == 401
        locked = client.post("/auth/login", json={"email": email, "password": "StrongPassword123!"}, headers=HEADERS)
        assert locked.status_code == 429
    finally:
        limiter.reset()


def test_security_log_records_failures_and_flags_repeat_offenders(client, caplog, monkeypatch):
    """Failed logins and denials land on the miravelt.security logger, and an
    IP that keeps getting denied raises exactly one suspicious_ip alert."""
    from limits import parse as parse_limit

    import core.request_context as request_context

    limiter.reset()
    monkeypatch.setattr(request_context, "_SUSPICIOUS_IP_LIMIT", parse_limit("3/minute"))
    caplog.set_level(logging.INFO, logger="miravelt.security")
    try:
        email = f"ghost_{uuid.uuid4().hex[:10]}@example.com"
        client.post("/auth/login", json={"email": email, "password": "WrongPassword!"}, headers=HEADERS)
        for _ in range(4):
            client.get("/users/me", headers={**HEADERS, "Authorization": "Bearer not.a.jwt"})
    finally:
        limiter.reset()

    lines = [r.getMessage() for r in caplog.records if r.name == "miravelt.security"]
    assert any("security_event=login_failed" in line and "known_user=False" in line for line in lines)
    assert email not in "\n".join(lines)  # only a hash of the account is logged
    assert sum("security_event=denied" in line for line in lines) == 5
    assert sum("security_event=suspicious_ip" in line for line in lines) == 1


def test_default_rate_limit_applies_per_account(client):
    """Every route counts against one app-wide budget (RATE_LIMIT_API_CALLS),
    counted per signed-in account: one user hammering an endpoint is cut off
    without affecting another user behind the same IP."""
    limiter.reset()
    try:
        greedy, polite = _register_and_token(client), _register_and_token(client)
        budget = int(settings.RATE_LIMIT_API_CALLS.split("/")[0])
        statuses = [client.get("/users/me", headers=greedy).status_code for _ in range(budget + 1)]
        assert statuses[:budget] == [200] * budget
        assert statuses[budget] == 429
        assert client.get("/users/me", headers=polite).status_code == 200
    finally:
        limiter.reset()


def test_resolve_treats_regex_syntax_as_plain_text(client, auth_headers):
    """User text reaches a Mongo $regex; unescaped, "((((" is an invalid
    pattern (500) and ".*" matches every alias."""
    for text in ["((((((((((", "ZZZZ.*", "[[[[ ****"]:
        res = client.post("/v1/resolve", json={"text": text}, headers=auth_headers)
        assert res.status_code == 200, (text, res.text)
        assert res.json()["is_resolved"] is False


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("patch", "/users/me", {"json": {"full_name": "Eve\u202eevil"}}),
        ("patch", "/users/me", {"json": {"full_name": "line\nbreak"}}),
        ("patch", "/users/me", {"json": {"full_name": "   "}}),
        ("post", "/devices", {"json": {"device_id": "x" * 129}}),
        ("get", "/statements?sort_by=hashed_password", {}),
        ("get", "/v1/analytics/patterns/merchants?limit=100000", {}),
        ("post", "/v1/analytics/anomaly/check?merchant=Uber&amount=inf", {}),
        ("post", "/v1/feedback/", {"json": {"transaction_id": "{\"$ne\": null}", "original_prediction": "A",
                                             "corrected_category": "B", "confidence": 0.5}}),
    ],
)
def test_invalid_input_is_rejected(client, auth_headers, method, path, kwargs):
    assert getattr(client, method)(path, headers=auth_headers, **kwargs).status_code == 422


def test_statement_transactions_reject_bad_dates(client, auth_headers):
    res = client.get(f"/statements/{ObjectId()}/transactions?start_date=yesterday", headers=auth_headers)
    assert res.status_code == 422  # was a 500 from datetime.fromisoformat


def test_upload_filename_is_reduced_to_a_safe_basename():
    from routers.statements import _safe_filename

    assert _safe_filename("../../etc/passwd.pdf") == "passwd.pdf"
    assert _safe_filename("C:\\Users\\me\\stmt\x00\n.pdf") == "stmt.pdf"
    assert _safe_filename("/") == "statement.pdf"
    assert len(_safe_filename("a" * 1000 + ".pdf")) == 255


def test_https_enforcement_ignores_a_forged_forwarded_proto():
    """Only uvicorn may turn X-Forwarded-Proto into scope["scheme"] (and only
    for FORWARDED_ALLOW_IPS peers); a direct client sending it must not pass."""
    from fastapi import FastAPI

    from core.middleware import HTTPSEnforcementMiddleware

    mini = FastAPI()
    mini.add_api_route("/x", lambda: {"ok": True})
    mini.add_middleware(HTTPSEnforcementMiddleware)
    with TestClient(mini, base_url="http://api.example.com") as c:
        assert c.get("/x", headers={"X-Forwarded-Proto": "https"}).status_code == 400
    with TestClient(mini, base_url="https://api.example.com") as c:
        assert c.get("/x").status_code == 200


def test_auth_login_nonexistent_email(client):
    logger.info("Testing login with an email that was never registered.")
    response = client.post(
        "/auth/login",
        json={"email": f"ghost_{uuid.uuid4().hex[:10]}@example.com", "password": "WhateverPassword1!"},
        headers=HEADERS,
    )
    assert response.status_code == 401
    logger.info("Unregistered-email login correctly rejected with a generic 401 (no user enumeration).")

def test_auth_register_requires_api_key(client):
    logger.info("Testing that /auth/register itself is gated by the API key.")
    response = client.post(
        "/auth/register",
        json={"email": f"noapikey_{uuid.uuid4().hex[:10]}@example.com", "password": "StrongPassword123!"},
    )
    assert response.status_code in [401, 403]

def test_auth_register_rejects_weak_input(client):
    logger.info("Testing input validation on registration (short password, malformed email).")
    short_password_res = client.post(
        "/auth/register", json={"email": f"weak_{uuid.uuid4().hex[:10]}@example.com", "password": "short"}, headers=HEADERS
    )
    assert short_password_res.status_code == 422

    bad_email_res = client.post(
        "/auth/register", json={"email": "not-an-email", "password": "StrongPassword123!"}, headers=HEADERS
    )
    assert bad_email_res.status_code == 422
    logger.info("Weak password and malformed email both rejected with 422.")

def test_auth_refresh_invalid_token(client):
    logger.info("Testing /auth/refresh with a refresh token that was never issued.")
    response = client.post("/auth/refresh", json={"refresh_token": "this-was-never-issued"}, headers=HEADERS)
    assert response.status_code == 401

def test_auth_logout_is_idempotent(client):
    logger.info("Testing that logging out an already-unknown refresh token doesn't error.")
    response = client.post("/auth/logout", json={"refresh_token": "never-issued-either"}, headers=HEADERS)
    assert response.status_code == 204

def test_auth_me_missing_token(client):
    logger.info("Testing /users/me with no bearer token at all.")
    response = client.get("/users/me", headers=HEADERS)
    assert response.status_code == 401
    assert response.headers.get("www-authenticate") == "Bearer"

def test_auth_me_valid_token(client, auth_user):
    logger.info("Testing /users/me with a genuinely valid access token.")
    response = client.get("/users/me", headers={**HEADERS, "Authorization": f"Bearer {auth_user['access_token']}"})
    assert response.status_code == 200
    data = response.json()
    assert data["id"] == auth_user["user_id"]
    assert data["email"] == auth_user["email"]
    assert "hashed_password" not in data

def test_auth_me_expired_token(client, auth_user):
    logger.info("Testing /users/me with a signature-valid but expired access token.")
    expired = _craft_token(auth_user["user_id"], timedelta(minutes=-5))
    response = client.get("/users/me", headers={**HEADERS, "Authorization": f"Bearer {expired}"})
    assert response.status_code == 401
    assert "expired" in response.json()["error"]["detail"].lower()
    logger.info("Expired access token correctly rejected.")

def test_auth_me_invalid_signature(client, auth_user):
    logger.info("Testing /users/me with a token signed by the wrong key.")
    forged = _craft_token(auth_user["user_id"], timedelta(minutes=5), secret="a-completely-different-signing-key-xx")
    response = client.get("/users/me", headers={**HEADERS, "Authorization": f"Bearer {forged}"})
    assert response.status_code == 401
    logger.info("Token with an invalid signature correctly rejected.")

def test_auth_me_malformed_token(client):
    logger.info("Testing /users/me with a token that isn't a JWT at all.")
    response = client.get("/users/me", headers={**HEADERS, "Authorization": "Bearer not.a.jwt"})
    assert response.status_code == 401

def test_auth_me_wrong_token_type(client, auth_user):
    """A token that's structurally valid and correctly signed, but issued as
    a non-access type, must still be rejected - proves the `type` claim is
    actually checked, not just the signature."""
    logger.info("Testing /users/me with a correctly-signed non-access token.")
    wrong_type = _craft_token(auth_user["user_id"], timedelta(minutes=5), token_type="refresh")
    response = client.get("/users/me", headers={**HEADERS, "Authorization": f"Bearer {wrong_type}"})
    assert response.status_code == 401

def test_auth_forbidden_disabled_account(client):
    """Exercises the 401-vs-403 distinction: a well-formed, correctly-signed,
    unexpired token that resolves to a real user is *authenticated* (not
    401) - but if that account has been disabled, the request is still
    *forbidden* (403). There's no admin endpoint to disable a user, so this
    flips the flag directly in MongoDB, the same database the running app
    is already connected to."""
    logger.info("Testing 403 Forbidden path: a valid token for a disabled account.")
    email = f"disabled_{uuid.uuid4().hex[:10]}@example.com"
    register_res = client.post(
        "/auth/register", json={"email": email, "password": "StrongPassword123!"}, headers=HEADERS
    )
    assert register_res.status_code == 201
    user_id = register_res.json()["id"]
    token, _ = create_access_token(user_id)

    mongo_client = pymongo.MongoClient(settings.MONGODB_URI)
    try:
        mongo_client[settings.MONGODB_DB_NAME].users.update_one(
            {"_id": ObjectId(user_id)}, {"$set": {"is_active": False}}
        )
    finally:
        mongo_client.close()

    response = client.get("/users/me", headers={**HEADERS, "Authorization": f"Bearer {token}"})
    assert response.status_code == 403
    logger.info("Disabled account correctly rejected with 403 Forbidden (not 401).")

def test_categorize_and_analytics_reject_jwt_without_api_key(client, auth_user):
    """The API key and JWT layers are independent - a genuine JWT alone,
    without the shared API key, must not be enough to reach a user-scoped
    endpoint either."""
    logger.info("Testing that a bare JWT (no API key) is rejected on a user-scoped endpoint.")
    response = client.post(
        "/v1/categorize",
        json={"text": "swiggy"},
        headers={"Authorization": f"Bearer {auth_user['access_token']}", "Content-Type": "application/json"},
    )
    assert response.status_code in [401, 403]
    logger.info("Bare JWT without the API key correctly rejected.")

# =====================================================================
# PHASE 17: STATEMENT INGESTION
# (Google Pay PDF -> Transactions -> Analytics -> AI Insights)
# =====================================================================
#
# mock/gpay_statement_20260101_20260630.pdf is a real, anonymized Google Pay
# statement (19 pages, 184 transactions, 01 Jan - 30 Jun 2026) used directly
# as test data rather than a synthetic fixture - see docs/23-statements-pipeline.md
# for how its exact format shaped statements/pdf_parser.py's regex design.
# Known-good values below (184 transactions, declared totals) come from
# actually parsing this file, not assumptions.

def _auth_headers_no_content_type(auth_user):
    """Multipart uploads must not carry the JSON Content-Type from HEADERS -
    httpx sets the correct multipart boundary header itself."""
    return {"X-Miravelt-API-Key": VALID_API_KEY, "Authorization": f"Bearer {auth_user['access_token']}"}

def _upload_mock_statement(client, auth_user, password=None):
    with open(MOCK_STATEMENT_PATH, "rb") as f:
        files = {"file": ("gpay_statement.pdf", f, "application/pdf")}
        data = {"password": password} if password else {}
        return client.post(
            "/statements/upload", files=files, data=data, headers=_auth_headers_no_content_type(auth_user)
        )

@pytest.fixture(scope="module")
def processed_statement(client, auth_user):
    """Uploads the real mock statement once for this module. Statement
    processing dispatches via Celery now (tasks/statement_tasks.py), not
    in-process BackgroundTasks - the upload call below still exercises that
    real process_statement_task.delay(...) dispatch against the test Redis
    (routers/statements.py would 503 if it couldn't), proving the wiring
    works. What it doesn't do is wait for a real Celery worker to pick the
    task up - no such worker runs in this test suite - so this simulates
    that worker directly, via the same client.portal.call(...) async-bridge
    already used elsewhere in this file, calling the exact function the
    worker would (statement_service.process_statement)."""
    logger.info("Uploading the real mock Google Pay statement for the statement-pipeline test module.")
    response = _upload_mock_statement(client, auth_user)
    assert response.status_code == 202, response.text
    body = response.json()
    statement_id, job_id = body["statement_id"], body["job_id"]

    with open(MOCK_STATEMENT_PATH, "rb") as f:
        full_text = statement_parser.extract_text(f.read(), None)
    client.portal.call(statement_service.process_statement, statement_id, job_id, full_text)

    return {"statement_id": statement_id, "job_id": job_id}

def test_statement_upload_returns_202(client, auth_user):
    logger.info("Testing statement upload accepts the real mock PDF and returns 202.")
    response = _upload_mock_statement(client, auth_user)
    assert response.status_code == 202
    body = response.json()
    assert "statement_id" in body
    assert "job_id" in body
    assert body["status"] in ["PENDING", "PROCESSING", "COMPLETED"]

def test_statement_job_completes(client, auth_user, processed_statement):
    logger.info("Polling GET /jobs/{id} for the processed statement's job.")
    response = client.get(f"/jobs/{processed_statement['job_id']}", headers=_auth_headers_no_content_type(auth_user))
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "COMPLETED"
    assert data["progress_percent"] == 100
    logger.info("Job completed successfully.")

def test_statement_detail_reconciles_against_real_document(client, auth_user, processed_statement):
    logger.info("Verifying parsed statement detail reconciles against the real PDF's declared totals.")
    response = client.get(
        f"/statements/{processed_statement['statement_id']}", headers=_auth_headers_no_content_type(auth_user)
    )
    assert response.status_code == 200
    data = response.json()
    assert data["processing_status"] == "COMPLETED"
    assert data["transaction_count"] == 184
    assert data["reconciliation_ok"] is True
    assert data["period_start"] == "2026-01-01"
    assert data["period_end"] == "2026-06-30"
    assert data["declared_sent_amount"] == 80634.04
    assert data["computed_sent_amount"] == 80634.04
    assert data["declared_received_amount"] == 28975.0
    assert data["computed_received_amount"] == 28975.0
    logger.info("Computed Sent/Received exactly reconcile against the statement's own declared totals.")

def test_statement_transactions_pagination_and_filtering(client, auth_user, processed_statement):
    logger.info("Testing statement transactions pagination and transaction_type filtering.")
    headers = _auth_headers_no_content_type(auth_user)
    statement_id = processed_statement["statement_id"]

    page_res = client.get(f"/statements/{statement_id}/transactions?page=1&page_size=10", headers=headers)
    assert page_res.status_code == 200
    page_data = page_res.json()
    assert len(page_data["items"]) == 10
    assert page_data["total"] == 184
    assert page_data["total_pages"] == 19

    credit_res = client.get(
        f"/statements/{statement_id}/transactions?transaction_type=CREDIT&page_size=100", headers=headers
    )
    assert credit_res.status_code == 200
    credit_data = credit_res.json()
    assert credit_data["total"] > 0
    assert all(item["transaction_type"] == "CREDIT" for item in credit_data["items"])
    logger.info(f"CREDIT filter returned {credit_data['total']} transactions, all correctly typed.")

def test_statement_transactions_report_how_they_were_categorized(client, auth_user, processed_statement):
    """Every debit carries the categorization confidence it was filed with
    (0.95 known merchant, 0.6 name keyword, 0.0 unmatched) so the app can say
    how sure it is; incoming money has none."""
    response = client.get(
        f"/statements/{processed_statement['statement_id']}/transactions",
        params={"page_size": 100},
        headers=_auth_headers_no_content_type(auth_user),
    )
    assert response.status_code == 200
    items = response.json()["items"]
    debits = [t for t in items if t["transaction_type"] == "DEBIT"]
    credits = [t for t in items if t["transaction_type"] == "CREDIT"]
    assert debits and credits
    assert {t["categorization_confidence"] for t in debits} <= {0.0, 0.6, 0.95, 1.0}
    assert all(t["categorization_confidence"] is None for t in credits)
    uncategorized = [t for t in debits if t["category"] == "Uncategorized"]
    assert all(t["categorization_confidence"] == 0.0 for t in uncategorized)

def test_statement_analytics(client, auth_user, processed_statement):
    logger.info("Testing GET /statements/{id}/analytics reflects persisted, precomputed analytics.")
    response = client.get(
        f"/statements/{processed_statement['statement_id']}/analytics", headers=_auth_headers_no_content_type(auth_user)
    )
    assert response.status_code == 200
    data = response.json()
    assert data["transaction_count"] == 184
    assert data["failed_transaction_count"] == 0  # Google Pay statements never encode failures - see pdf_parser
    assert data["total_spend"] > 0
    assert data["total_income"] > 0
    assert len(data["category_breakdown"]) > 0
    logger.info(f"Analytics: total_spend={data['total_spend']}, total_income={data['total_income']}")

def test_feedback_correction_updates_the_transaction(client, auth_user, auth_headers, processed_statement):
    """A "Wrong category" correction must change what the transaction itself
    shows, not just queue the correction for some future retraining run -
    otherwise the app's Edit-category UI records feedback but the user never
    sees any actual effect on the transaction they corrected."""
    logger.info("Verifying a feedback correction is applied to the transaction it targets.")
    headers = _auth_headers_no_content_type(auth_user)
    statement_id = processed_statement["statement_id"]

    txns = client.get(f"/statements/{statement_id}/transactions?page=1&page_size=1", headers=headers)
    assert txns.status_code == 200
    transaction = txns.json()["items"][0]
    original_category = transaction["category"]
    corrected_category = "Travel" if original_category != "Travel" else "Entertainment"

    feedback = client.post(
        "/v1/feedback/",
        json={
            "transaction_id": transaction["id"],
            "original_prediction": original_category or "Unknown",
            "corrected_category": corrected_category,
            "confidence": 1.0,
        },
        headers=auth_headers,
    )
    assert feedback.status_code == 200
    assert feedback.json()["feedback_recorded"] is True

    refetched = client.get(f"/statements/{statement_id}/transactions?page=1&page_size=1", headers=headers)
    assert refetched.json()["items"][0]["category"] == corrected_category
    logger.info(f"Transaction category corrected from '{original_category}' to '{corrected_category}' and persisted.")

def test_feedback_correction_propagates_to_same_merchant(client, auth_user, auth_headers, processed_statement):
    """Correcting one transaction's category should recategorize every
    other transaction from the same merchant too - not leave siblings
    stuck on the old category. Matches the app's own "trains Miravelt's
    merchant memory" framing (transaction_sheet.dart)."""
    logger.info("Verifying a feedback correction propagates to every transaction from the same merchant.")
    headers = _auth_headers_no_content_type(auth_user)
    statement_id = processed_statement["statement_id"]

    # Sample a page to find a repeated-merchant candidate, then ask the
    # merchant-filtered endpoint for the *authoritative* full count for that
    # merchant - the sample page alone may be truncated (page_size caps at
    # 100, this mock statement has 184 transactions).
    sample = client.get(f"/statements/{statement_id}/transactions?page=1&page_size=100", headers=headers).json()["items"]
    counts: dict[str, int] = {}
    for txn in sample:
        if txn["merchant"]:
            counts[txn["merchant"]] = counts.get(txn["merchant"], 0) + 1
    candidate_merchant = max(counts, key=counts.get)
    assert counts[candidate_merchant] >= 2, "expected at least one repeated merchant in the mock statement to test propagation"

    merchant = candidate_merchant
    siblings = client.get(
        f"/statements/{statement_id}/transactions?merchant={urllib.parse.quote(merchant)}&page_size=100", headers=headers
    ).json()["items"]
    logger.info(f"Using merchant '{merchant}' with {len(siblings)} transactions.")

    target = siblings[0]
    original_category = target["category"]
    corrected_category = "Travel" if original_category != "Travel" else "Entertainment"

    feedback = client.post(
        "/v1/feedback/",
        json={
            "transaction_id": target["id"],
            "original_prediction": original_category or "Unknown",
            "corrected_category": corrected_category,
            "confidence": 1.0,
        },
        headers=auth_headers,
    )
    assert feedback.status_code == 200
    assert feedback.json()["feedback_recorded"] is True

    refreshed = client.get(
        f"/statements/{statement_id}/transactions?merchant={urllib.parse.quote(merchant)}&page_size=100", headers=headers
    ).json()["items"]
    assert len(refreshed) == len(siblings)
    assert all(t["category"] == corrected_category for t in refreshed)
    logger.info(f"All {len(refreshed)} '{merchant}' transactions now show corrected category '{corrected_category}'.")

def test_feedback_rejects_transaction_owned_by_another_user(client, auth_user, processed_statement):
    """A client-supplied transaction_id must be verified as belonging to the
    caller before feedback is recorded against it - otherwise any
    authenticated user could reference another user's transaction_id (a
    guessed or leaked ObjectId - Mongo ids aren't secret) and have it
    silently accepted, no ownership check at all."""
    logger.info("Testing that feedback referencing another user's transaction is rejected.")
    headers = _auth_headers_no_content_type(auth_user)
    victim_txn = client.get(
        f"/statements/{processed_statement['statement_id']}/transactions?page=1&page_size=1", headers=headers
    ).json()["items"][0]

    other_email = f"feedback_idor_{uuid.uuid4().hex[:10]}@example.com"
    register_res = client.post(
        "/auth/register", json={"email": other_email, "password": "StrongPassword123!"}, headers=HEADERS
    )
    assert register_res.status_code == 201
    other_token, _ = create_access_token(register_res.json()["id"])
    other_headers = {**HEADERS, "Authorization": f"Bearer {other_token}"}

    response = client.post(
        "/v1/feedback/",
        json={
            "transaction_id": victim_txn["id"],
            "original_prediction": victim_txn["category"] or "Unknown",
            "corrected_category": "Shopping",
            "confidence": 1.0,
        },
        headers=other_headers,
    )
    assert response.status_code == 404
    logger.info("Feedback for another user's transaction correctly rejected with 404.")

def test_statement_insights(client, auth_user, processed_statement):
    logger.info("Testing GET /statements/{id}/insights reads precomputed insights (no live LLM call).")
    response = client.get(
        f"/statements/{processed_statement['statement_id']}/insights", headers=_auth_headers_no_content_type(auth_user)
    )
    assert response.status_code == 200
    data = response.json()
    assert isinstance(data["insights"], list)
    # Insights may legitimately be empty if Ollama isn't reachable in this
    # environment - the pipeline degrades gracefully rather than failing the
    # whole statement (see insights/statement_insights.py).

def test_statement_mark_viewed_is_idempotent(client, auth_user, processed_statement):
    """POST .../viewed is the only backend signal for the activation
    funnel's 'time to insight' metric - the client calls it on every
    Overview mount, so a repeat call must stay a 204 no-op, never error or
    reset the first-seen timestamp (see
    repositories/statement_repository.py::mark_first_viewed)."""
    logger.info("Testing POST /statements/{id}/viewed is safe to call more than once.")
    headers = _auth_headers_no_content_type(auth_user)
    statement_id = processed_statement["statement_id"]

    first = client.post(f"/statements/{statement_id}/viewed", headers=headers)
    assert first.status_code == 204

    second = client.post(f"/statements/{statement_id}/viewed", headers=headers)
    assert second.status_code == 204

def test_statement_mark_viewed_rejects_other_users_statement(client, processed_statement):
    """Same ownership posture as every other /statements/{id}/* route - 404,
    not 403, for a statement that isn't the caller's (see
    routers/statements.py::_get_owned_statement)."""
    logger.info("Testing POST /statements/{id}/viewed 404s for another user's statement.")
    other_email = f"viewed_idor_{uuid.uuid4().hex[:10]}@example.com"
    register_res = client.post(
        "/auth/register", json={"email": other_email, "password": "StrongPassword123!"}, headers=HEADERS
    )
    assert register_res.status_code == 201
    other_token, _ = create_access_token(register_res.json()["id"])
    other_headers = {**HEADERS, "Authorization": f"Bearer {other_token}"}

    response = client.post(f"/statements/{processed_statement['statement_id']}/viewed", headers=other_headers)
    assert response.status_code == 404

def test_activation_metrics_engine_runs_against_live_data(client, auth_user, processed_statement):
    """Smoke test for the engine behind GET /admin/overview's
    activation_metrics block (analytics/activation_metrics.py). Exercised
    directly rather than through the admin route itself, since promoting a
    test user to admin has no self-serve path to script against (see
    admin-dashboard/CLAUDE.md) - this still runs against the same live test
    database the rest of this module has already populated. Runs the engine
    via client.portal.call(...), not asyncio.run() - the Motor client is
    bound to TestClient's own event loop (set up by its lifespan), so a
    fresh loop from asyncio.run() can't use it ("attached to a different
    loop")."""
    from analytics.activation_metrics import activation_metrics_engine

    client.post(f"/statements/{processed_statement['statement_id']}/viewed", headers=_auth_headers_no_content_type(auth_user))

    result = client.portal.call(activation_metrics_engine.compute)
    assert 0.0 <= result["activation_rate_24h"] <= 1.0
    assert 0.0 <= result["return_use_rate"] <= 1.0
    assert result["sample_size"]["total_users"] >= 1
    assert result["sample_size"]["users_with_a_statement"] >= 1
    assert result["median_seconds_to_insight"] is not None

def test_statement_list_pagination(client, auth_user, processed_statement):
    logger.info("Testing GET /statements list pagination.")
    response = client.get("/statements?page=1&page_size=5", headers=_auth_headers_no_content_type(auth_user))
    assert response.status_code == 200
    data = response.json()
    assert data["total"] >= 1
    assert len(data["items"]) <= 5

def test_statement_ownership_enforced(client, processed_statement):
    """A different user must not be able to see someone else's statement -
    404, not 403, so existence isn't confirmed to a non-owner."""
    logger.info("Testing that another user cannot access this statement (expect 404, not 403).")
    other_email = f"otheruser_{uuid.uuid4().hex[:10]}@example.com"
    reg = client.post(
        "/auth/register", json={"email": other_email, "password": "StrongPassword123!"}, headers=HEADERS
    )
    assert reg.status_code == 201
    other_token, _ = create_access_token(reg.json()["id"])
    other_headers = {"X-Miravelt-API-Key": VALID_API_KEY, "Authorization": f"Bearer {other_token}"}

    response = client.get(f"/statements/{processed_statement['statement_id']}", headers=other_headers)
    assert response.status_code == 404
    logger.info("Non-owner correctly received 404, not 403 (no existence leak).")

def test_statement_requires_auth(client, processed_statement):
    logger.info("Testing statement access without a JWT is rejected.")
    response = client.get(f"/statements/{processed_statement['statement_id']}", headers=HEADERS)
    assert response.status_code == 401

def test_statement_upload_can_skip_storing_the_pdf(client, auth_user):
    """keep_original_pdf=false (the app's "Keep original PDFs" switch) keeps
    the parsed statement but never writes the file itself to GridFS."""
    with open(MOCK_STATEMENT_PATH, "rb") as f:
        files = {"file": ("gpay_statement.pdf", f, "application/pdf")}
        response = client.post(
            "/statements/upload",
            files=files,
            data={"keep_original_pdf": "false"},
            headers=_auth_headers_no_content_type(auth_user),
        )
    assert response.status_code == 202, response.text
    statement_id = response.json()["statement_id"]

    mongo_client = pymongo.MongoClient(settings.MONGODB_URI)
    try:
        doc = mongo_client[settings.MONGODB_DB_NAME].statements.find_one({"_id": ObjectId(statement_id)})
    finally:
        mongo_client.close()
    assert doc is not None
    assert doc.get("gridfs_file_id") is None


def test_stale_running_statement_jobs_are_failed_by_the_sweep(client, auth_user):
    """Statement processing now runs in Celery workers, not the API process
    (tasks/statement_tasks.py), so an API restart no longer orphans a job -
    the replacement safety net is time-based, covering two distinct ways a
    job gets abandoned (job_repository.py::fail_stale_running_jobs):
    RUNNING well past the timeout (a worker crashed or got hard-time-limit-
    killed mid-task) and QUEUED well past the timeout (the task message was
    never delivered to any worker at all, so nothing ever ran to raise an
    exception for anything to catch). A job that's merely recent in either
    status must be left alone - this is time-based recovery, not "anything
    not COMPLETED is suspect"."""
    from tasks.statement_tasks import _sweep_stale_statement_jobs

    mongo_client = pymongo.MongoClient(settings.MONGODB_URI)
    database = mongo_client[settings.MONGODB_DB_NAME]
    stale_cutoff = datetime.now(UTC) - timedelta(minutes=settings.STATEMENT_STALE_JOB_TIMEOUT_MINUTES + 5)

    def _insert(filename: str, status: str, *, started_at=None, created_at=None):
        statement_id = database.statements.insert_one(
            {"user_id": auth_user["user_id"], "original_filename": filename, "processing_status": "PROCESSING"}
        ).inserted_id
        job_doc = {
            "user_id": auth_user["user_id"],
            "job_type": "STATEMENT_PROCESSING",
            "resource_type": "statement",
            "resource_id": str(statement_id),
            "status": status,
            "progress_percent": 0 if status == "QUEUED" else 70,
            "created_at": created_at or datetime.now(UTC),
        }
        if started_at is not None:
            job_doc["started_at"] = started_at
        job_id = database.jobs.insert_one(job_doc).inserted_id
        return statement_id, job_id

    try:
        stale_running_stmt, stale_running_job = _insert("stale_running.pdf", "RUNNING", started_at=stale_cutoff)
        recent_running_stmt, recent_running_job = _insert("recent_running.pdf", "RUNNING", started_at=datetime.now(UTC))
        stale_queued_stmt, stale_queued_job = _insert("stale_queued.pdf", "QUEUED", created_at=stale_cutoff)
        recent_queued_stmt, recent_queued_job = _insert("recent_queued.pdf", "QUEUED", created_at=datetime.now(UTC))

        client.portal.call(_sweep_stale_statement_jobs)

        for stmt_id, job_id in [(stale_running_stmt, stale_running_job), (stale_queued_stmt, stale_queued_job)]:
            job = database.jobs.find_one({"_id": job_id})
            statement = database.statements.find_one({"_id": stmt_id})
            assert job["status"] == "FAILED", f"expected {job_id} to be failed by the sweep"
            assert "failed" in job["error_message"].lower()
            assert statement["processing_status"] == "FAILED"

        for stmt_id, job_id, expected_status in [
            (recent_running_stmt, recent_running_job, "RUNNING"),
            (recent_queued_stmt, recent_queued_job, "QUEUED"),
        ]:
            job = database.jobs.find_one({"_id": job_id})
            statement = database.statements.find_one({"_id": stmt_id})
            assert job["status"] == expected_status, f"expected {job_id} to be left alone"
            assert statement["processing_status"] == "PROCESSING"
    finally:
        all_statement_ids = [stale_running_stmt, recent_running_stmt, stale_queued_stmt, recent_queued_stmt]
        database.jobs.delete_many({"resource_id": {"$in": [str(sid) for sid in all_statement_ids]}})
        database.statements.delete_many({"_id": {"$in": all_statement_ids}})


def test_claim_and_mark_running_is_atomic(client, auth_user):
    """A redelivered Celery task (acks_late + task_reject_on_worker_lost,
    tasks/statement_tasks.py) must never reprocess a job another delivery
    already claimed - the first claim_and_mark_running call on a QUEUED job
    must succeed, and every call after it on the same job must return
    False, never re-claim it."""
    from repositories.job_repository import job_repo

    mongo_client = pymongo.MongoClient(settings.MONGODB_URI)
    database = mongo_client[settings.MONGODB_DB_NAME]
    try:
        job_id = database.jobs.insert_one(
            {
                "user_id": auth_user["user_id"],
                "job_type": "STATEMENT_PROCESSING",
                "resource_type": "statement",
                "resource_id": "does-not-matter-for-this-test",
                "status": "QUEUED",
                "progress_percent": 0,
            }
        ).inserted_id

        first_claim = client.portal.call(job_repo.claim_and_mark_running, str(job_id), "parsing")
        second_claim = client.portal.call(job_repo.claim_and_mark_running, str(job_id), "parsing")

        assert first_claim is True
        assert second_claim is False
    finally:
        database.jobs.delete_one({"_id": job_id})
        mongo_client.close()


def test_periodicity_ignores_duplicate_uploads_of_the_same_payment():
    """The same statement uploaded twice stores identical timestamps; those
    zero-day gaps must not read as a perfectly regular (recurring) merchant."""
    from features.periodicity import periodicity_extractor

    one_off = [datetime(2026, 1, 5, 10, 0, tzinfo=UTC)] * 4 + [datetime(2026, 3, 9, 18, 0, tzinfo=UTC)] * 4
    assert periodicity_extractor.calculate_periodicity(one_off)["periodicity_score"] == 0.0

    monthly = [datetime(2026, m, 1, tzinfo=UTC) for m in range(1, 7)] * 2
    result = periodicity_extractor.calculate_periodicity(monthly)
    assert result["periodicity_score"] > 0.85
    assert result["is_likely_subscription"] is True


def test_statement_upload_rejects_non_pdf(client, auth_user):
    logger.info("Testing upload validation: a non-PDF file is rejected.")
    files = {"file": ("not_a_statement.txt", b"hello world", "text/plain")}
    response = client.post("/statements/upload", files=files, headers=_auth_headers_no_content_type(auth_user))
    assert response.status_code == 422

def test_statement_upload_rejects_corrupted_pdf(client, auth_user):
    logger.info("Testing upload validation: a truncated/corrupted PDF is rejected.")
    files = {"file": ("fake.pdf", b"%PDF-1.4 truncated garbage, not a real pdf structure", "application/pdf")}
    response = client.post("/statements/upload", files=files, headers=_auth_headers_no_content_type(auth_user))
    assert response.status_code == 422

def test_statement_upload_rejects_unsupported_statement(client, auth_user):
    """A structurally valid PDF that simply isn't a Google Pay statement."""
    logger.info("Testing upload validation: a valid but unrecognized PDF layout is rejected.")
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    files = {"file": ("random.pdf", buf.getvalue(), "application/pdf")}
    response = client.post("/statements/upload", files=files, headers=_auth_headers_no_content_type(auth_user))
    assert response.status_code == 422

def test_statement_upload_dispatch_failure_leaves_deletable_failed_statement(client, auth_user, monkeypatch):
    from tasks import statement_tasks
    def _boom(*args, **kwargs):
        raise RuntimeError("broker down")
    monkeypatch.setattr(statement_tasks.process_statement_task, "delay", _boom)
    headers = _auth_headers_no_content_type(auth_user)
    before = {s["id"] for s in client.get("/statements", headers=headers).json()["items"]}

    assert _upload_mock_statement(client, auth_user).status_code == 503

    created = [s for s in client.get("/statements", headers=headers).json()["items"] if s["id"] not in before]
    assert len(created) == 1 and created[0]["processing_status"] == "FAILED"
    assert client.delete(f"/statements/{created[0]['id']}", headers=headers).status_code == 204

def test_statement_delete_cascades(client, auth_user, monkeypatch):
    """Uses its own upload (not the shared processed_statement fixture, which
    other tests still depend on) since this test destroys its statement."""
    logger.info("Testing DELETE /statements/{id} cascades to transactions and the job.")
    from tasks import statement_tasks
    monkeypatch.setattr(statement_tasks.process_statement_task, "delay", lambda *a, **k: None)  # no worker races the 409
    upload_res = _upload_mock_statement(client, auth_user)
    statement_id = upload_res.json()["statement_id"]
    headers = _auth_headers_no_content_type(auth_user)

    # Still PENDING (no Celery worker here): deleting mid-processing is refused.
    assert client.delete(f"/statements/{statement_id}", headers=headers).status_code == 409

    with open(MOCK_STATEMENT_PATH, "rb") as f:
        full_text = statement_parser.extract_text(f.read(), None)
    client.portal.call(statement_service.process_statement, statement_id, upload_res.json()["job_id"], full_text)

    delete_res = client.delete(f"/statements/{statement_id}", headers=headers)
    assert delete_res.status_code == 204

    get_res = client.get(f"/statements/{statement_id}", headers=headers)
    assert get_res.status_code == 404

    txn_res = client.get(f"/statements/{statement_id}/transactions", headers=headers)
    assert txn_res.status_code == 404
    logger.info("Deleted statement and its sub-resources are correctly gone.")

def test_users_me_and_patch(client, auth_user):
    logger.info("Testing GET/PATCH /users/me.")
    headers = _auth_headers_no_content_type(auth_user)

    get_res = client.get("/users/me", headers=headers)
    assert get_res.status_code == 200
    assert get_res.json()["email"] == auth_user["email"]

    patch_res = client.patch("/users/me", json={"full_name": "Test User"}, headers={**headers, "Content-Type": "application/json"})
    assert patch_res.status_code == 200
    assert patch_res.json()["full_name"] == "Test User"

# =====================================================================
# APP UPDATER (routers/app_updates.py) - self-hosted OTA release server,
# no Shorebird/Play Store account required.
# =====================================================================

# Multipart uploads must not carry HEADERS' JSON Content-Type: it replaces
# the multipart boundary header httpx sets, and the server then sees no form
# fields at all (422 "Field required" for every one of them).
MULTIPART_HEADERS = {"X-Miravelt-API-Key": VALID_API_KEY}

def _publish_release(client, version_code, version_name="1.0.0", apk_bytes=b"PK\x03\x04fake-apk-bytes-for-testing", filename="app.apk"):
    files = {"apk": (filename, io.BytesIO(apk_bytes), "application/vnd.android.package-archive")}
    data = {"version_code": str(version_code), "version_name": version_name, "release_notes": "Test release"}
    return client.post(
        "/app/releases",
        files=files,
        data=data,
        headers={**MULTIPART_HEADERS, "X-Miravelt-Admin-Key": "test-admin-key-for-app-updates"},
    )

def test_app_updates_latest_version_404_before_any_release(client, monkeypatch):
    """A fresh platform with nothing published yet must 404, not 200 with a
    null/empty body - the client's version-compare logic should never have
    to special-case "no release exists" as a valid response shape."""
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "test-admin-key-for-app-updates")
    logger.info("Testing GET /app/latest-version 404s when nothing has been published for a platform.")
    # ios has no releases in this test run (only android ones get published below).
    response = client.get("/app/latest-version", params={"platform": "ios"}, headers=HEADERS)
    assert response.status_code in (404, 422)  # 422 if "ios" isn't a modeled AppPlatform value

def test_app_updates_publish_requires_admin_key(client, monkeypatch):
    # An admin key must be *configured* for this to be a 403 - with none at
    # all the endpoint is disabled outright (503, see
    # test_pipeline_endpoints_disabled_without_admin_key).
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "test-admin-key-for-app-updates")
    logger.info("Testing POST /app/releases rejects a plain API key with no admin key.")
    files = {"apk": ("app.apk", io.BytesIO(b"bytes"), "application/vnd.android.package-archive")}
    data = {"version_code": "1", "version_name": "1.0.0"}
    response = client.post("/app/releases", files=files, data=data, headers=MULTIPART_HEADERS)
    assert response.status_code == 403
    logger.info("Publish correctly rejected without a valid admin key.")

def test_app_updates_publish_and_fetch_latest(client, monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "test-admin-key-for-app-updates")
    version_code = random.randint(100_000, 999_999)
    apk_bytes = b"PK\x03\x04fake-apk-bytes-" + str(version_code).encode()
    logger.info(f"Publishing release version_code={version_code} and verifying it's returned as latest.")

    publish_res = _publish_release(client, version_code, version_name="9.9.9", apk_bytes=apk_bytes)
    assert publish_res.status_code == 200, publish_res.text
    published = publish_res.json()
    assert published["version_code"] == version_code
    assert published["version_name"] == "9.9.9"
    assert published["sha256"] == hashlib.sha256(apk_bytes).hexdigest()
    assert published["size_bytes"] == len(apk_bytes)
    assert published["download_url"] == f"/app/releases/{version_code}/download"

    latest_res = client.get("/app/latest-version", headers=HEADERS)
    assert latest_res.status_code == 200
    assert latest_res.json()["version_code"] == version_code
    logger.info("Published release correctly surfaced as latest.")

def test_app_updates_publish_supersedes_previous_latest(client, monkeypatch):
    """Publishing a second release must flip is_latest so /latest-version
    always answers with exactly one release, never the union of two."""
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "test-admin-key-for-app-updates")
    first_version = random.randint(100_000, 999_999)
    second_version = first_version + 1
    logger.info(f"Publishing {first_version} then {second_version} to verify latest flips forward.")

    assert _publish_release(client, first_version).status_code == 200
    assert _publish_release(client, second_version).status_code == 200

    latest_res = client.get("/app/latest-version", headers=HEADERS)
    assert latest_res.status_code == 200
    assert latest_res.json()["version_code"] == second_version
    logger.info("Latest release correctly moved to the newer version_code.")

def test_app_updates_rejects_duplicate_version_code(client, monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "test-admin-key-for-app-updates")
    version_code = random.randint(100_000, 999_999)
    logger.info(f"Testing re-publishing version_code={version_code} is rejected.")

    assert _publish_release(client, version_code).status_code == 200
    dup_res = _publish_release(client, version_code)
    assert dup_res.status_code == 409
    logger.info("Duplicate version_code correctly rejected with 409.")

def test_app_updates_rejects_non_apk_file(client, monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "test-admin-key-for-app-updates")
    logger.info("Testing POST /app/releases rejects a non-.apk filename.")
    response = _publish_release(client, random.randint(100_000, 999_999), filename="app.txt")
    assert response.status_code == 400
    # Renaming a non-ZIP file to .apk isn't enough either.
    renamed = _publish_release(client, random.randint(100_000, 999_999), apk_bytes=b"#!/bin/sh\nrm -rf /")
    assert renamed.status_code == 400
    logger.info("Non-APK upload correctly rejected.")

def test_app_updates_download_roundtrip(client, monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "test-admin-key-for-app-updates")
    version_code = random.randint(100_000, 999_999)
    apk_bytes = b"PK\x03\x04" + os.urandom(4096)  # exercises real byte-for-byte GridFS streaming, not just a short literal
    logger.info(f"Testing the full publish -> download round-trip for version_code={version_code}.")

    publish_res = _publish_release(client, version_code, apk_bytes=apk_bytes)
    assert publish_res.status_code == 200, publish_res.text

    download_res = client.get(f"/app/releases/{version_code}/download", headers=HEADERS)
    assert download_res.status_code == 200
    assert download_res.content == apk_bytes
    assert download_res.headers["content-type"] == "application/vnd.android.package-archive"
    assert download_res.headers["x-sha256"] == hashlib.sha256(apk_bytes).hexdigest()
    logger.info("Downloaded APK bytes match the uploaded bytes exactly.")

def test_app_updates_download_requires_api_key(client, monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "test-admin-key-for-app-updates")
    version_code = random.randint(100_000, 999_999)
    assert _publish_release(client, version_code).status_code == 200

    logger.info("Testing GET /app/releases/{version_code}/download rejects a missing API key.")
    response = client.get(f"/app/releases/{version_code}/download")
    assert response.status_code in (401, 403)
    logger.info("Profile updated and reflected correctly.")


# =====================================================================
# REVIEW-LOOP HARDENING: admin guards, pagination, sweep, uploads, re-uploads
# =====================================================================

def _fresh_user(client, role=None):
    email = f"fresh_{uuid.uuid4().hex[:10]}@example.com"
    res = client.post("/auth/register", json={"email": email, "password": "StrongPassword123!"}, headers=HEADERS)
    assert res.status_code == 201, res.text
    user_id = res.json()["id"]
    if role:
        mongo_client = pymongo.MongoClient(settings.MONGODB_URI)
        try:
            mongo_client[settings.MONGODB_DB_NAME].users.update_one({"_id": ObjectId(user_id)}, {"$set": {"role": role}})
        finally:
            mongo_client.close()
    token, _ = create_access_token(user_id, scopes=["admin"] if role == "admin" else None)
    return {"user_id": user_id, "access_token": token}


def test_admin_cannot_deactivate_or_delete_own_account(client, monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "test-admin-key-for-admin-users")
    admin = _fresh_user(client, role="admin")
    headers = {**HEADERS, "Authorization": f"Bearer {admin['access_token']}", "X-Miravelt-Admin-Key": "test-admin-key-for-admin-users"}
    assert client.patch(f"/admin/users/{admin['user_id']}/active?active=false", headers=headers).status_code == 400
    assert client.delete(f"/admin/users/{admin['user_id']}", headers=headers).status_code == 400
    # Reactivating yourself and acting on someone else still work.
    assert client.patch(f"/admin/users/{admin['user_id']}/active?active=true", headers=headers).status_code == 200
    other = _fresh_user(client)
    assert client.patch(f"/admin/users/{other['user_id']}/active?active=false", headers=headers).status_code == 200


def test_admin_users_list_is_paginated(client, monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "test-admin-key-for-admin-users")
    admin = _fresh_user(client, role="admin")
    headers = {**HEADERS, "Authorization": f"Bearer {admin['access_token']}", "X-Miravelt-Admin-Key": "test-admin-key-for-admin-users"}
    body = client.get("/admin/users?page=1&page_size=1", headers=headers).json()
    assert len(body["items"]) == 1 and body["page_size"] == 1
    assert body["total"] >= 1 and body["total_pages"] == body["total"]


def test_sweep_fails_old_unfinished_statements_with_no_job(client, auth_user):
    from tasks.statement_tasks import _sweep_stale_statement_jobs

    mongo_client = pymongo.MongoClient(settings.MONGODB_URI)
    database = mongo_client[settings.MONGODB_DB_NAME]
    old = datetime.now(UTC) - timedelta(minutes=settings.STATEMENT_STALE_JOB_TIMEOUT_MINUTES + 5)
    inserted_ids, queued_job, failed_job = [], None, None
    try:
        stale = database.statements.insert_one(
            {"user_id": auth_user["user_id"], "original_filename": "o.pdf", "processing_status": "PENDING", "uploaded_at": old}
        ).inserted_id
        inserted_ids.append(stale)
        failed_job = database.jobs.insert_one(
            {"user_id": auth_user["user_id"], "job_type": "STATEMENT_PROCESSING", "resource_type": "statement",
             "resource_id": "y", "status": "FAILED", "progress_percent": 0, "created_at": old}
        ).inserted_id
        dead_job = database.statements.insert_one(
            {"user_id": auth_user["user_id"], "original_filename": "d.pdf", "processing_status": "PENDING",
             "uploaded_at": old, "current_job_id": str(failed_job)}
        ).inserted_id
        inserted_ids.append(dead_job)
        fresh = database.statements.insert_one(
            {"user_id": auth_user["user_id"], "original_filename": "f.pdf", "processing_status": "PENDING", "uploaded_at": datetime.now(UTC)}
        ).inserted_id
        # Old statement but a healthy queued job: left to the job-driven sweep.
        queued_job = database.jobs.insert_one(
            {"user_id": auth_user["user_id"], "job_type": "STATEMENT_PROCESSING", "resource_type": "statement",
             "resource_id": "x", "status": "QUEUED", "progress_percent": 0, "created_at": datetime.now(UTC)}
        ).inserted_id
        queued = database.statements.insert_one(
            {"user_id": auth_user["user_id"], "original_filename": "q.pdf", "processing_status": "PENDING",
             "uploaded_at": old, "current_job_id": str(queued_job)}
        ).inserted_id
        inserted_ids += [fresh, queued]
        client.portal.call(_sweep_stale_statement_jobs)
        assert database.statements.find_one({"_id": stale})["processing_status"] == "FAILED"
        assert database.statements.find_one({"_id": dead_job})["processing_status"] == "FAILED"  # its job already FAILED
        assert database.statements.find_one({"_id": fresh})["processing_status"] == "PENDING"
        assert database.statements.find_one({"_id": queued})["processing_status"] == "PENDING"
    finally:
        database.statements.delete_many({"_id": {"$in": inserted_ids}})
        database.jobs.delete_many({"_id": {"$in": [j for j in (queued_job, failed_job) if j]}})
        mongo_client.close()


def test_statement_upload_over_size_limit_is_413_not_buffered(client, auth_user, monkeypatch):
    monkeypatch.setattr(settings, "MAX_STATEMENT_PDF_BYTES", 1024)
    files = {"file": ("big.pdf", b"%PDF-1.4 " + b"0" * 5000, "application/pdf")}
    res = client.post("/statements/upload", files=files, headers=_auth_headers_no_content_type(auth_user))
    assert res.status_code == 413


def test_reupload_refreshes_the_statement_that_lost_its_rows(client, monkeypatch):
    """A re-upload moves shared rows to the newest statement; the older one's
    count/totals must then match what it actually owns (nothing), not go stale."""
    from tasks import statement_tasks
    monkeypatch.setattr(statement_tasks.process_statement_task, "delay", lambda *a, **k: None)
    user = _fresh_user(client)
    with open(MOCK_STATEMENT_PATH, "rb") as f:
        full_text = statement_parser.extract_text(f.read(), None)

    ids = []
    for _ in range(2):
        res = _upload_mock_statement(client, user)
        assert res.status_code == 202, res.text
        ids.append((res.json()["statement_id"], res.json()["job_id"]))
        client.portal.call(statement_service.process_statement, *ids[-1], full_text)

    headers = _auth_headers_no_content_type(user)
    first = client.get(f"/statements/{ids[0][0]}", headers=headers).json()
    second = client.get(f"/statements/{ids[1][0]}", headers=headers).json()
    assert second["transaction_count"] > 0
    assert first["transaction_count"] == 0
    listed = client.get(f"/statements/{ids[0][0]}/transactions", headers=headers).json()
    assert listed["total"] == first["transaction_count"]
