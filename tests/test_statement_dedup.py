"""Duplicate statement uploads (PROJECT_AUDIT.md A1) - against a live MongoDB.

The app-level find_duplicate() check is only the fast path: two concurrent
uploads of one file both pass it. The unique partial index on
statements.(user_id, content_sha256) is the guarantee, and these tests pin
both, plus the startup migration that makes existing data fit that index.
"""
import asyncio
import os
import uuid
from datetime import UTC, date, datetime

import pytest
from bson import ObjectId

from tests.conftest import API_HEADERS

MOCK_STATEMENT_PATH = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "mock", "gpay_statement_20260101_20260630.pdf"
)


def _upload(client, user, pdf_bytes: bytes):
    headers = {k: v for k, v in user["headers"].items() if k.lower() != "content-type"}
    files = {"file": ("gpay_statement.pdf", pdf_bytes, "application/pdf")}
    return client.post("/statements/upload", files=files, headers=headers)


@pytest.fixture(scope="module")
def pdf_bytes():
    with open(MOCK_STATEMENT_PATH, "rb") as f:
        return f.read()


def _statement(user_id: str, content_sha256: str | None):
    from models.schemas import Statement

    return Statement(
        user_id=user_id,
        original_filename="dedup.pdf",
        file_size_bytes=1,
        period_start=date(2026, 1, 1),
        period_end=date(2026, 1, 31),
        content_sha256=content_sha256,
    )


def _pdf_count(client) -> int:
    from database.mongo import db

    async def _count():
        return await db.db["statement_pdfs.files"].count_documents({})

    return client.portal.call(_count)


def test_same_pdf_twice_is_refused_with_a_pointer_to_the_first(client, make_user, pdf_bytes):
    user = make_user()
    first = _upload(client, user, pdf_bytes)
    assert first.status_code == 202, first.text

    again = _upload(client, user, pdf_bytes)
    assert again.status_code == 409, again.text
    error = again.json()["error"]
    assert error["code"] == "duplicate_statement"
    assert error["statement_id"] == first.json()["statement_id"]


def test_same_pdf_from_another_user_is_accepted(client, make_user, pdf_bytes):
    a, b = make_user(), make_user()
    assert _upload(client, a, pdf_bytes).status_code == 202
    assert _upload(client, b, pdf_bytes).status_code == 202


def test_upload_that_loses_the_race_gets_409_and_leaves_no_orphan_pdf(client, make_user, pdf_bytes, monkeypatch):
    """Both requests pass the fast-path check (as two concurrent uploads
    would); the database refuses the second insert, the client still gets
    the same 409, and the PDF that request stored is removed again."""
    from repositories.statement_repository import statement_repo

    user = make_user()
    first = _upload(client, user, pdf_bytes)
    assert first.status_code == 202, first.text

    real_find_duplicate = statement_repo.find_duplicate
    calls = {"n": 0}

    async def _miss_first_lookup(*args, **kwargs):
        # The handler's pre-check misses; the repository's own lookup after
        # the conflict must still find the winner.
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        return await real_find_duplicate(*args, **kwargs)

    monkeypatch.setattr(statement_repo, "find_duplicate", _miss_first_lookup)
    pdfs_before = _pdf_count(client)

    again = _upload(client, user, pdf_bytes)
    assert again.status_code == 409, again.text
    assert again.json()["error"]["code"] == "duplicate_statement"
    assert again.json()["error"]["statement_id"] == first.json()["statement_id"]
    assert _pdf_count(client) == pdfs_before


def test_concurrent_creates_of_one_file_yield_exactly_one_statement(client, make_user):
    from database.mongo import db
    from repositories.statement_repository import DuplicateStatementError, statement_repo

    user = make_user()
    content_sha256 = uuid.uuid4().hex

    async def _race():
        results = await asyncio.gather(
            *(statement_repo.create(_statement(user["id"], content_sha256)) for _ in range(8)),
            return_exceptions=True,
        )
        count = await db.statements.count_documents({"user_id": user["id"], "content_sha256": content_sha256})
        return results, count

    results, count = client.portal.call(_race)
    created = [r for r in results if not isinstance(r, BaseException)]
    refused = [r for r in results if isinstance(r, BaseException)]

    assert count == 1
    assert len(created) == 1
    assert len(refused) == 7
    assert all(isinstance(r, DuplicateStatementError) for r in refused), refused
    assert {r.existing.id for r in refused} == {created[0].id}


def test_concurrent_sample_requests_add_one_sample(client, make_user):
    """POST /statements/sample has the same check-then-insert shape."""
    from database.mongo import db
    from repositories.statement_repository import DuplicateStatementError, statement_repo

    user = make_user()
    content_sha256 = uuid.uuid4().hex

    async def _race():
        stmts = []
        for _ in range(4):
            s = _statement(user["id"], content_sha256)
            s.is_sample = True
            stmts.append(s)
        results = await asyncio.gather(*(statement_repo.create(s) for s in stmts), return_exceptions=True)
        count = await db.statements.count_documents({"user_id": user["id"], "is_sample": True})
        return results, count

    results, count = client.portal.call(_race)
    assert count == 1
    assert sum(isinstance(r, DuplicateStatementError) for r in results) == 3


def test_failed_statement_releases_its_hash_so_the_file_can_be_retried(client, make_user):
    from database.mongo import db
    from repositories.statement_repository import statement_repo

    user = make_user()
    content_sha256 = uuid.uuid4().hex

    async def _flow():
        failed = await statement_repo.create(_statement(user["id"], content_sha256))
        await statement_repo.mark_failed(failed.id, "boom")
        failed_doc = await db.statements.find_one({"_id": ObjectId(failed.id)})
        retry = await statement_repo.create(_statement(user["id"], content_sha256))
        return failed_doc, retry

    failed_doc, retry = client.portal.call(_flow)
    assert failed_doc["processing_status"] == "FAILED"
    assert "content_sha256" not in failed_doc
    assert retry.id is not None


def test_upload_after_a_failed_upload_of_the_same_pdf_is_accepted(client, make_user, pdf_bytes):
    from repositories.statement_repository import statement_repo

    user = make_user()
    first = _upload(client, user, pdf_bytes)
    assert first.status_code == 202, first.text
    client.portal.call(statement_repo.mark_failed, first.json()["statement_id"], "boom")

    retry = _upload(client, user, pdf_bytes)
    assert retry.status_code == 202, retry.text
    assert retry.json()["statement_id"] != first.json()["statement_id"]


def test_failed_statement_that_kept_its_hash_does_not_block_a_retry(client, make_user):
    """A statement failed by a replica from before mark_failed's $unset
    still holds the hash in the unique index; create() releases it."""
    from database.mongo import db
    from repositories.statement_repository import statement_repo

    user = make_user()
    content_sha256 = uuid.uuid4().hex

    async def _flow():
        legacy = await db.statements.insert_one({
            "user_id": user["id"],
            "content_sha256": content_sha256,
            "processing_status": "FAILED",
            "original_filename": "legacy.pdf",
            "file_size_bytes": 1,
            "uploaded_at": datetime.now(UTC),
        })
        retry = await statement_repo.create(_statement(user["id"], content_sha256))
        legacy_doc = await db.statements.find_one({"_id": legacy.inserted_id})
        return retry, legacy_doc

    retry, legacy_doc = client.portal.call(_flow)
    assert retry.id is not None
    assert "content_sha256" not in legacy_doc


def test_statements_without_a_hash_never_conflict(client, make_user):
    """Statements from before A1 have content_sha256 null - the index is
    partial, so any number of them can exist for one user."""
    from repositories.statement_repository import statement_repo

    user = make_user()

    async def _flow():
        return [await statement_repo.create(_statement(user["id"], None)) for _ in range(3)]

    assert len({s.id for s in client.portal.call(_flow)}) == 3


def test_unique_content_index_is_in_place(client):
    from database.mongo import LEGACY_STATEMENT_CONTENT_INDEX, STATEMENT_CONTENT_INDEX, db

    indexes = client.portal.call(db.statements.index_information)
    index = indexes[STATEMENT_CONTENT_INDEX]
    assert index["unique"] is True
    assert index["key"] == [("user_id", 1), ("content_sha256", 1)]
    assert index["partialFilterExpression"] == {"content_sha256": {"$type": "string"}}
    assert LEGACY_STATEMENT_CONTENT_INDEX not in indexes


def test_migration_makes_existing_records_fit_the_unique_index(client):
    """The production shape before this change: the old non-unique index,
    FAILED rows still holding a hash, and real duplicates left by the race.
    The migration must clear every conflict without deleting a statement,
    then the unique index must build, and a second run must change nothing."""
    from database.migrations import _unique_statement_content
    from database.mongo import LEGACY_STATEMENT_CONTENT_INDEX, STATEMENT_CONTENT_INDEX, db

    user_id = f"migration_{uuid.uuid4().hex}"
    other_user = f"migration_{uuid.uuid4().hex}"
    dup_hash, failed_hash, solo_hash = (uuid.uuid4().hex for _ in range(3))

    def _doc(user, content_sha256, status, minute):
        return {
            "user_id": user,
            "content_sha256": content_sha256,
            "processing_status": status,
            "original_filename": f"{status}.pdf",
            "file_size_bytes": 1,
            "uploaded_at": datetime(2026, 1, 1, 0, minute, tzinfo=UTC),
        }

    async def _flow():
        await db.statements.drop_index(STATEMENT_CONTENT_INDEX)
        try:
            await db.statements.create_index(
                [("user_id", 1), ("content_sha256", 1)], name=LEGACY_STATEMENT_CONTENT_INDEX
            )
            ids = {}
            # Same file three times: the oldest PENDING, then the COMPLETED
            # one that should keep the hash, then another PENDING.
            ids["dup_pending_old"] = (await db.statements.insert_one(_doc(user_id, dup_hash, "PENDING", 1))).inserted_id
            ids["dup_completed"] = (await db.statements.insert_one(_doc(user_id, dup_hash, "COMPLETED", 2))).inserted_id
            ids["dup_pending_new"] = (await db.statements.insert_one(_doc(user_id, dup_hash, "PENDING", 3))).inserted_id
            # A failed upload and its successful retry.
            ids["failed"] = (await db.statements.insert_one(_doc(user_id, failed_hash, "FAILED", 4))).inserted_id
            ids["retried"] = (await db.statements.insert_one(_doc(user_id, failed_hash, "COMPLETED", 5))).inserted_id
            # Nothing to fix: a single statement, and the same file for someone else.
            ids["solo"] = (await db.statements.insert_one(_doc(user_id, solo_hash, "PENDING", 6))).inserted_id
            ids["other_user"] = (await db.statements.insert_one(_doc(other_user, dup_hash, "PENDING", 7))).inserted_id

            await _unique_statement_content()
            built = await db.ensure_statement_content_index()
            await _unique_statement_content()  # idempotent

            docs = {name: await db.statements.find_one({"_id": oid}) for name, oid in ids.items()}
            indexes = await db.statements.index_information()
            return built, docs, indexes
        finally:
            await db.statements.delete_many({"user_id": {"$in": [user_id, other_user]}})
            # Leave the shared test DB as the app expects it.
            if LEGACY_STATEMENT_CONTENT_INDEX in await db.statements.index_information():
                await db.statements.drop_index(LEGACY_STATEMENT_CONTENT_INDEX)
            await db.ensure_statement_content_index()

    built, docs, indexes = client.portal.call(_flow)

    assert built is True
    assert indexes[STATEMENT_CONTENT_INDEX]["unique"] is True
    assert LEGACY_STATEMENT_CONTENT_INDEX not in indexes
    # Nothing deleted.
    assert all(doc is not None for doc in docs.values())
    # The COMPLETED copy answers future duplicate uploads; the others don't.
    assert docs["dup_completed"]["content_sha256"] == dup_hash
    assert "content_sha256" not in docs["dup_pending_old"]
    assert "content_sha256" not in docs["dup_pending_new"]
    # The failed row gives way to its retry.
    assert "content_sha256" not in docs["failed"]
    assert docs["retried"]["content_sha256"] == failed_hash
    # Untouched.
    assert docs["solo"]["content_sha256"] == solo_hash
    assert docs["other_user"]["content_sha256"] == dup_hash


def test_migration_keeps_the_oldest_when_none_completed(client):
    from database.migrations import _unique_statement_content
    from database.mongo import STATEMENT_CONTENT_INDEX, db

    user_id = f"migration_{uuid.uuid4().hex}"
    content_sha256 = uuid.uuid4().hex

    async def _flow():
        await db.statements.drop_index(STATEMENT_CONTENT_INDEX)
        try:
            base = {"user_id": user_id, "content_sha256": content_sha256, "file_size_bytes": 1}
            old = await db.statements.insert_one(
                {**base, "processing_status": "PROCESSING", "uploaded_at": datetime(2026, 1, 1, tzinfo=UTC)}
            )
            new = await db.statements.insert_one(
                {**base, "processing_status": "PENDING", "uploaded_at": datetime(2026, 2, 1, tzinfo=UTC)}
            )
            await _unique_statement_content()
            return (
                await db.statements.find_one({"_id": old.inserted_id}),
                await db.statements.find_one({"_id": new.inserted_id}),
            )
        finally:
            await db.statements.delete_many({"user_id": user_id})
            await db.ensure_statement_content_index()

    old_doc, new_doc = client.portal.call(_flow)
    assert old_doc["content_sha256"] == content_sha256
    assert "content_sha256" not in new_doc


def test_upload_requires_both_keys_still(client, pdf_bytes):
    """Unchanged auth posture on the endpoint this touches."""
    files = {"file": ("gpay_statement.pdf", pdf_bytes, "application/pdf")}
    assert client.post("/statements/upload", files=files, headers=API_HEADERS).status_code == 401
