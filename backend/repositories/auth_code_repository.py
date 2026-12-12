import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta

from pymongo import ReturnDocument

from core.config import settings
from database.mongo import db

# No 0/O/1/I: codes are read out of an email and typed by hand.
_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_CODE_LENGTH = 8  # 32^8 ~ 1.1e12 - with MAX_ATTEMPTS per code, guessing is hopeless
MAX_ATTEMPTS = 5
RESEND_COOLDOWN = timedelta(seconds=60)

PURPOSE_VERIFY_EMAIL = "verify_email"
PURPOSE_RESET_PASSWORD = "reset_password"  # noqa: S105 - a purpose label, not a credential


def normalize_code(code: str) -> str:
    return code.strip().upper().replace("-", "").replace(" ", "")


def _hash_code(code: str) -> str:
    # Keyed, so a leaked auth_codes collection alone can't be brute-forced
    # offline (an unkeyed hash of a short code would fall instantly).
    return hmac.new(settings.JWT_SECRET_KEY.encode(), normalize_code(code).encode(), hashlib.sha256).hexdigest()


class AuthCodeRepository:
    """Single-use, short-lived codes for email verification and password
    reset. At most one live code per (user, purpose): issuing a new one
    replaces the old. Expired documents are swept by a TTL index
    (database/mongo.py::ensure_indexes)."""

    async def issue(self, user_id: str, purpose: str, ttl: timedelta) -> str | None:
        """Returns the new code, or None if one was issued for this user and
        purpose within RESEND_COOLDOWN - caps how often an inbox can be
        mailed and how fast an attacker can cycle fresh attempt budgets."""
        now = datetime.now(UTC)
        recent = await db.auth_codes.find_one(
            {"user_id": user_id, "purpose": purpose, "created_at": {"$gt": now - RESEND_COOLDOWN}}
        )
        if recent is not None:
            return None
        code = "".join(secrets.choice(_ALPHABET) for _ in range(_CODE_LENGTH))
        await db.auth_codes.replace_one(
            {"user_id": user_id, "purpose": purpose},
            {
                "user_id": user_id,
                "purpose": purpose,
                "code_hash": _hash_code(code),
                "attempts": 0,
                "created_at": now,
                "expires_at": now + ttl,
            },
            upsert=True,
        )
        return code

    async def consume(self, user_id: str, purpose: str, code: str) -> bool:
        """True exactly once for the right, unexpired code. Every attempt -
        right or wrong - spends one of MAX_ATTEMPTS, counted atomically so
        concurrent guesses can't exceed the budget."""
        doc = await db.auth_codes.find_one_and_update(
            {
                "user_id": user_id,
                "purpose": purpose,
                "expires_at": {"$gt": datetime.now(UTC)},
                "attempts": {"$lt": MAX_ATTEMPTS},
            },
            {"$inc": {"attempts": 1}},
            return_document=ReturnDocument.AFTER,
        )
        if doc is None or not hmac.compare_digest(doc["code_hash"], _hash_code(code)):
            return False
        # deleted_count guards the race where two correct submissions both
        # pass the compare above - only the one that deletes the code wins.
        result = await db.auth_codes.delete_one({"_id": doc["_id"]})
        return result.deleted_count == 1


auth_code_repo = AuthCodeRepository()
