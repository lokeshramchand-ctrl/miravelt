import logging
from datetime import UTC, date, datetime, time
from typing import Any

from bson import ObjectId
from bson.errors import InvalidId
from pymongo.errors import DuplicateKeyError

from database.mongo import STATEMENT_CONTENT_INDEX, db
from models.schemas import InsightItem, Statement, StatementAnalytics, StatementStatus

logger = logging.getLogger(__name__)

_SORTABLE_FIELDS = {"uploaded_at", "period_start", "period_end", "transaction_count"}


def _bsonify_dates(value: Any) -> Any:
    """MongoDB/BSON has no bare-date type - only datetime. Pydantic's `date`
    fields (Statement.period_start/end, DailyTrendItem.date inside the
    embedded analytics) need converting to midnight-UTC datetimes before an
    insert/update, or pymongo raises InvalidDocument. Reading back needs no
    inverse conversion: Pydantic v2 already coerces a datetime into a `date`
    field automatically when the model is reconstructed."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=UTC)
    if isinstance(value, dict):
        return {k: _bsonify_dates(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_bsonify_dates(v) for v in value]
    return value


class DuplicateStatementError(Exception):
    """The user already has a live (not FAILED) statement with the same
    content_sha256. `existing` is that statement, for the 409's pointer."""

    def __init__(self, existing: Statement):
        super().__init__(f"Duplicate of statement {existing.id}")
        self.existing = existing


def _is_content_conflict(error: DuplicateKeyError) -> bool:
    details = error.details or {}
    if "keyPattern" in details:
        return "content_sha256" in details["keyPattern"]
    return STATEMENT_CONTENT_INDEX in str(error)


class StatementRepository:
    async def store_pdf(self, raw_bytes: bytes, filename: str) -> str:
        """Retains the original upload via GridFS - reuses this app's
        existing Mongo connection, no new storage infrastructure."""
        file_id = await db.gridfs_bucket.upload_from_stream(filename, raw_bytes)
        return str(file_id)

    async def delete_pdf(self, gridfs_file_id: str) -> None:
        try:
            await db.gridfs_bucket.delete(ObjectId(gridfs_file_id))
        except Exception:
            logger.warning("Failed to delete GridFS file %s - continuing.", gridfs_file_id, exc_info=True)

    async def create(self, statement: Statement) -> Statement:
        """Raises DuplicateStatementError if the user already has a live
        statement with this content_sha256. The unique partial index
        STATEMENT_CONTENT_INDEX (database/mongo.py) is what enforces it:
        find_duplicate is only the fast path, and two concurrent uploads of
        the same file can both pass it - the second insert fails here."""
        doc = _bsonify_dates(statement.model_dump(by_alias=True, exclude={"id"}))
        for attempt in range(2):
            try:
                result = await db.statements.insert_one(dict(doc))
                break
            except DuplicateKeyError as e:
                if not statement.content_sha256 or not _is_content_conflict(e):
                    raise
                existing = await self.find_duplicate(statement.user_id, statement.content_sha256)
                if existing is not None:
                    raise DuplicateStatementError(existing) from e
                if attempt:
                    raise
                # No live holder: it is a FAILED statement that kept its hash
                # (failed by a replica older than mark_failed's $unset), or it
                # was deleted in between. Release it and insert once more - a
                # failed upload never blocks a retry.
                await self._release_failed_hash(statement.user_id, statement.content_sha256)
        statement.id = str(result.inserted_id)
        return statement

    async def _release_failed_hash(self, user_id: str, content_sha256: str) -> None:
        await db.statements.update_many(
            {
                "user_id": user_id,
                "content_sha256": content_sha256,
                "processing_status": StatementStatus.FAILED.value,
            },
            {"$unset": {"content_sha256": ""}},
        )

    async def get_by_id(self, statement_id: str) -> Statement | None:
        try:
            oid = ObjectId(statement_id)
        except (InvalidId, TypeError):
            return None
        doc = await db.statements.find_one({"_id": oid})
        if not doc:
            return None
        doc["_id"] = str(doc["_id"])
        return Statement(**doc)

    async def get_previous_completed(self, user_id: str, statement: Statement) -> Statement | None:
        """The completed statement whose period starts most recently before
        this one's - the comparison baseline for period-over-period insights.
        Ordered by period, not upload time (F10): backfilling 2025 after
        2026 must not compare 2025 against 2026. Returns None for a user's
        earliest period."""
        doc = await db.statements.find_one(
            {
                "user_id": user_id,
                "processing_status": StatementStatus.COMPLETED.value,
                "_id": {"$ne": ObjectId(statement.id)},
                "period_start": {"$lt": _bsonify_dates(statement.period_start)},
            },
            sort=[("period_start", -1), ("uploaded_at", -1)],
        )
        if not doc:
            return None
        doc["_id"] = str(doc["_id"])
        return Statement(**doc)

    async def find_duplicate(self, user_id: str, content_sha256: str) -> Statement | None:
        """An earlier upload of byte-identical content that did not fail."""
        doc = await db.statements.find_one({
            "user_id": user_id,
            "content_sha256": content_sha256,
            "processing_status": {"$ne": StatementStatus.FAILED.value},
        })
        if not doc:
            return None
        doc["_id"] = str(doc["_id"])
        return Statement(**doc)

    async def list_completed_by_ids(self, user_id: str, statement_ids: list[str]) -> list[Statement]:
        oids = []
        for sid in statement_ids:
            try:
                oids.append(ObjectId(sid))
            except (InvalidId, TypeError):
                continue
        items = []
        async for doc in db.statements.find({
            "_id": {"$in": oids}, "user_id": user_id, "processing_status": StatementStatus.COMPLETED.value,
        }):
            doc["_id"] = str(doc["_id"])
            items.append(Statement(**doc))
        return items

    async def list_completed_for_user(self, user_id: str) -> list[Statement]:
        items = []
        async for doc in db.statements.find(
            {"user_id": user_id, "processing_status": StatementStatus.COMPLETED.value}
        ).sort("period_start", 1):
            doc["_id"] = str(doc["_id"])
            items.append(Statement(**doc))
        return items

    async def update_analytics(
        self, statement_id: str, analytics: StatementAnalytics, insights: list[InsightItem]
    ) -> None:
        """A recompute after a correction or merge (A4). Bumps the revision
        so clients holding a cached copy know it changed."""
        await db.statements.update_one(
            {"_id": ObjectId(statement_id)},
            {
                "$set": {
                    "analytics": _bsonify_dates(analytics.model_dump()),
                    "insights": [i.model_dump() for i in insights],
                },
                "$inc": {"analytics_revision": 1},
            },
        )

    async def delete_for_user(self, user_id: str) -> int:
        count = 0
        async for doc in db.statements.find({"user_id": user_id}, {"gridfs_file_id": 1}):
            if doc.get("gridfs_file_id"):
                await self.delete_pdf(doc["gridfs_file_id"])
            count += 1
        await db.statements.delete_many({"user_id": user_id})
        return count

    async def mark_first_viewed(self, statement_id: str) -> bool:
        """Idempotent: the `first_viewed_at: None` filter means only the
        first call ever matches, so the client can call this every time the
        Overview screen mounts without it costing a real write or clobbering
        the original timestamp."""
        try:
            oid = ObjectId(statement_id)
        except (InvalidId, TypeError):
            return False
        result = await db.statements.update_one(
            {"_id": oid, "first_viewed_at": None},
            {"$set": {"first_viewed_at": datetime.now(UTC)}},
        )
        return result.modified_count > 0

    async def list_for_user(
        self,
        user_id: str,
        page: int,
        page_size: int,
        status_filter: StatementStatus | None = None,
        sort_by: str = "uploaded_at",
        sort_order: int = -1,
    ) -> tuple[list[Statement], int]:
        query: dict[str, Any] = {"user_id": user_id}
        if status_filter is not None:
            query["processing_status"] = status_filter.value

        sort_field = sort_by if sort_by in _SORTABLE_FIELDS else "uploaded_at"

        total = await db.statements.count_documents(query)
        cursor = (
            db.statements.find(query)
            .sort(sort_field, sort_order)
            .skip((page - 1) * page_size)
            .limit(page_size)
        )
        items = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            items.append(Statement(**doc))
        return items, total

    async def set_job(self, statement_id: str, job_id: str) -> None:
        await db.statements.update_one(
            {"_id": ObjectId(statement_id)},
            {"$set": {"current_job_id": job_id}},
        )

    async def mark_processing(self, statement_id: str) -> None:
        await db.statements.update_one(
            {"_id": ObjectId(statement_id)},
            {
                "$set": {
                    "processing_status": StatementStatus.PROCESSING.value,
                    "processing_started_at": datetime.now(UTC),
                }
            },
        )

    async def mark_completed(
        self,
        statement_id: str,
        *,
        transaction_count: int,
        computed_sent_amount: float,
        computed_received_amount: float,
        reconciliation_ok: bool | None,
        analytics: StatementAnalytics,
        insights: list[InsightItem],
        processing_duration_ms: int,
        record_line_count: int | None = None,
        unparsed_count: int | None = None,
    ) -> None:
        await db.statements.update_one(
            {"_id": ObjectId(statement_id)},
            {
                "$set": {
                    "processing_status": StatementStatus.COMPLETED.value,
                    "transaction_count": transaction_count,
                    "computed_sent_amount": computed_sent_amount,
                    "computed_received_amount": computed_received_amount,
                    "reconciliation_ok": reconciliation_ok,
                    "analytics": _bsonify_dates(analytics.model_dump()),
                    "insights": [i.model_dump() for i in insights],
                    "processing_completed_at": datetime.now(UTC),
                    "processing_duration_ms": processing_duration_ms,
                    "record_line_count": record_line_count,
                    "unparsed_count": unparsed_count,
                }
            },
        )

    async def mark_failed(self, statement_id: str, error_message: str) -> None:
        """Also releases the content hash, in the same atomic update: a
        failed upload must not block re-uploading the same file, and the
        unique index on content_sha256 only covers documents that have one
        (a partial index cannot say "status != FAILED")."""
        await db.statements.update_one(
            {"_id": ObjectId(statement_id)},
            {
                "$set": {
                    "processing_status": StatementStatus.FAILED.value,
                    "error_message": error_message,
                    "processing_completed_at": datetime.now(UTC),
                },
                "$unset": {"content_sha256": ""},
            },
        )

    async def delete(self, statement_id: str) -> None:
        await db.statements.delete_one({"_id": ObjectId(statement_id)})

    async def list_all(
        self,
        page: int,
        page_size: int,
        status_filter: StatementStatus | None = None,
        user_id_filter: str | None = None,
    ) -> tuple[list[Statement], int]:
        """Admin-only, cross-user statement listing - routers/statements.py's
        list_statements() is intentionally scoped to the caller instead."""
        query: dict = {}
        if status_filter is not None:
            query["processing_status"] = status_filter.value
        if user_id_filter is not None:
            query["user_id"] = user_id_filter

        total = await db.statements.count_documents(query)
        cursor = (
            db.statements.find(query)
            .sort("uploaded_at", -1)
            .skip((page - 1) * page_size)
            .limit(page_size)
        )
        items = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            items.append(Statement(**doc))
        return items, total

    async def count_by_status(self) -> dict[str, int]:
        counts = {status.value: 0 for status in StatementStatus}
        async for doc in db.statements.aggregate([{"$group": {"_id": "$processing_status", "count": {"$sum": 1}}}]):
            counts[doc["_id"]] = doc["count"]
        return counts


statement_repo = StatementRepository()
