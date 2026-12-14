"""Idempotent data migrations, run at startup before index creation.

Each step is safe to run on every boot: it only touches documents still in
the old shape. Failures are logged and skipped, like ensure_indexes - an app
that starts with a half-migrated collection is better than one that does not
start - but every step is written so the next boot finishes the job.
"""
import logging

from pymongo.errors import OperationFailure

from database.mongo import LEGACY_STATEMENT_CONTENT_INDEX, STATEMENT_CONTENT_INDEX, db

logger = logging.getLogger(__name__)


async def _backfill_transaction_sources() -> None:
    """A1: rows written before the timeline model have `statement_id` only."""
    result = await db.transactions.update_many(
        {"statement_id": {"$ne": None}, "source_statement_ids": {"$exists": False}},
        [{"$set": {"source_statement_ids": ["$statement_id"]}}],
    )
    if result.modified_count:
        logger.info("Migration: backfilled source_statement_ids on %d transactions.", result.modified_count)


async def _mark_user_corrections() -> None:
    """F2: before `categorization_source`, a correction was confidence 1.0."""
    result = await db.transactions.update_many(
        {"categorization_confidence": 1.0, "categorization_source": {"$exists": False}},
        {"$set": {"categorization_source": "user"}},
    )
    if result.modified_count:
        logger.info("Migration: marked %d corrected transactions as user-set.", result.modified_count)


async def _per_user_behavior_patterns() -> None:
    """A2/F5: profiles pooled across users are wrong for everyone and leak
    private payees between accounts. Drop them and the global unique index;
    they are rebuilt per user by the next statement or the behaviour pipeline."""
    try:
        indexes = await db.behavior_patterns.index_information()
    except OperationFailure:
        indexes = {}
    if "merchant_name_1" in indexes:
        await db.behavior_patterns.drop_index("merchant_name_1")
        logger.info("Migration: dropped global behavior_patterns.merchant_name index.")
    result = await db.behavior_patterns.delete_many({"user_id": {"$exists": False}})
    if result.deleted_count:
        logger.info("Migration: deleted %d pooled (cross-user) behaviour profiles.", result.deleted_count)


async def _canonical_uncategorized() -> None:
    """F4: "Unknown" and "Uncategorized" were two names for one thing."""
    result = await db.transactions.update_many({"category": "Unknown"}, {"$set": {"category": "Uncategorized"}})
    if result.modified_count:
        logger.info("Migration: renamed %d 'Unknown' categories to 'Uncategorized'.", result.modified_count)


async def _unique_statement_content() -> None:
    """A1 race: makes every existing statement fit the unique partial index on
    (user_id, content_sha256) that database/mongo.py builds right after this.
    Nothing is deleted - a row only loses its hash, which just means it no
    longer blocks (or answers) a duplicate upload.

    1. FAILED statements give up their hash, as mark_failed now does, so
       a file that failed once can be uploaded again.
    2. Where one user has several live statements with the same hash (made
       by the race this index closes), the first COMPLETED one, else the
       oldest, keeps it; the others lose it. Skipped once the unique index
       exists, since it already guarantees there are none.
    3. The old non-unique index on the same keys is dropped.
    """
    failed = await db.statements.update_many(
        {"processing_status": "FAILED", "content_sha256": {"$type": "string"}},
        {"$unset": {"content_sha256": ""}},
    )
    if failed.modified_count:
        logger.info("Migration: released the content hash of %d failed statements.", failed.modified_count)

    try:
        indexes = await db.statements.index_information()
    except OperationFailure:
        indexes = {}

    if not indexes.get(STATEMENT_CONTENT_INDEX, {}).get("unique"):
        released = 0
        groups = db.statements.aggregate(
            [
                {"$match": {"content_sha256": {"$type": "string"}}},
                {"$sort": {"uploaded_at": 1, "_id": 1}},
                {
                    "$group": {
                        "_id": {"user_id": "$user_id", "content_sha256": "$content_sha256"},
                        "statements": {"$push": {"id": "$_id", "status": "$processing_status"}},
                        "count": {"$sum": 1},
                    }
                },
                {"$match": {"count": {"$gt": 1}}},
            ],
            allowDiskUse=True,
        )
        async for group in groups:
            statements = group["statements"]
            keep = next((s for s in statements if s["status"] == "COMPLETED"), statements[0])
            extra = [s["id"] for s in statements if s["id"] != keep["id"]]
            result = await db.statements.update_many({"_id": {"$in": extra}}, {"$unset": {"content_sha256": ""}})
            released += result.modified_count
        if released:
            logger.info("Migration: released the content hash of %d duplicate statements.", released)

    if LEGACY_STATEMENT_CONTENT_INDEX in indexes:
        await db.statements.drop_index(LEGACY_STATEMENT_CONTENT_INDEX)
        logger.info("Migration: dropped the non-unique statements.%s index.", LEGACY_STATEMENT_CONTENT_INDEX)


MIGRATIONS = (
    _backfill_transaction_sources,
    _mark_user_corrections,
    _per_user_behavior_patterns,
    _canonical_uncategorized,
    _unique_statement_content,
)


async def run_migrations() -> None:
    for step in MIGRATIONS:
        try:
            await step()
        except Exception:
            logger.warning("Migration step %s failed - will retry next start.", step.__name__, exc_info=True)
