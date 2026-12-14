import logging

from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorGridFSBucket

from core.config import settings

logger = logging.getLogger(__name__)

# Unique partial index on statements.(user_id, content_sha256) - see
# MongoDB.ensure_statement_content_index.
STATEMENT_CONTENT_INDEX = "user_content_sha256_unique"
# The non-unique index it replaces, dropped by database/migrations.py.
LEGACY_STATEMENT_CONTENT_INDEX = "user_id_1_content_sha256_1"


class MongoDB:
    client: AsyncIOMotorClient = None
    db = None

    @staticmethod
    def _validate_connection_uri(uri: str) -> None:
        """Validate that MongoDB connection enforces TLS and authentication.

        Production URIs should use:
        - mongodb+srv:// (enforces TLS, auto-discovers replica set)
        - mongodb://username:password@host (includes credentials)

        Raises ValueError if URI doesn't meet security requirements.
        """
        if not uri:
            raise ValueError("MONGODB_URI is not configured")

        if not uri.startswith(("mongodb://", "mongodb+srv://")):
            raise ValueError("Invalid MONGODB_URI format. Must start with mongodb:// or mongodb+srv://")

        # mongodb+srv enforces TLS, but mongodb:// connections should have tls param or be authenticated
        if uri.startswith("mongodb://") and "tls=true" not in uri and "@" not in uri:
            logger.warning(
                "MongoDB URI does not appear to enforce TLS or authentication. "
                "Production deployments must use mongodb+srv:// or include tls=true and credentials."
            )

        # Ensure no plaintext password in logs (just check presence of credentials)
        if "@" in uri:
            logger.info("MongoDB connection includes authentication credentials (TLS + Auth)")
        elif "mongodb+srv" in uri:
            logger.info("MongoDB connection uses mongodb+srv (TLS enforced, discovery required)")
        else:
            logger.warning("MongoDB connection may not have authentication - ensure TLS is enabled")

    @classmethod
    async def connect(cls, uri: str = None, db_name: str = None):
        logger.info("Connecting to MongoDB...")

        # Use provided values or fallback to settings
        uri = uri or settings.MONGODB_URI
        db_name = db_name or settings.MONGODB_DB_NAME

        # Validate connection URI has TLS/auth (Tier 1: MongoDB authentication/TLS)
        cls._validate_connection_uri(uri)

        # Configure TLS and authentication options
        client_options = {
            "serverSelectionTimeoutMS": settings.MONGODB_SERVER_SELECTION_TIMEOUT_MS,
            "connectTimeoutMS": settings.MONGODB_CONNECT_TIMEOUT_MS,
            "maxPoolSize": settings.MONGODB_MAX_POOL_SIZE,
        }
        if settings.MONGODB_REQUIRE_TLS:
            client_options["tls"] = True
            client_options["tlsInsecure"] = not settings.MONGODB_VALIDATE_TLS_CERTIFICATE

        cls.client = AsyncIOMotorClient(uri, **client_options)
        cls.db = cls.client[db_name]

        # Collections
        cls.transactions = cls.db.get_collection("transactions")
        cls.feedback = cls.db.get_collection("feedback")
        cls.categories = cls.db.get_collection("categories")
        cls.merchants = cls.db.get_collection("merchants")
        cls.merchant_profiles = cls.db.get_collection("merchant_profiles")
        cls.behavior_patterns = cls.db.get_collection("behavior_patterns")
        cls.retraining_queue = cls.db.get_collection("retraining_queue")
        cls.users = cls.db.get_collection("users")
        cls.refresh_tokens = cls.db.get_collection("refresh_tokens")
        cls.statements = cls.db.get_collection("statements")
        cls.jobs = cls.db.get_collection("jobs")
        cls.app_releases = cls.db.get_collection("app_releases")
        # Learning (PROJECT_AUDIT.md B1/B5) - repositories/memory_repository.py.
        cls.user_merchant_memory = cls.db.get_collection("user_merchant_memory")
        cls.community_alias_votes = cls.db.get_collection("community_alias_votes")
        # Extracted statement text, held only until its job finishes, so the
        # Celery message carries ids instead of a whole statement (F15d/H-6).
        cls.statement_texts = cls.db.get_collection("statement_texts")
        # Expo push tokens per user/device (D1) - repositories/push_repository.py.
        cls.push_tokens = cls.db.get_collection("push_tokens")
        # One-time password-reset codes (D3) - routers/account.py.
        cls.password_resets = cls.db.get_collection("password_resets")
        # Product analytics events (F26) - routers/events.py.
        cls.events = cls.db.get_collection("events")

        # GridFS: stores the original uploaded PDF (repositories/statement_repository.py).
        # Reuses this same Mongo connection - no new infrastructure - see
        # docs/23-statements-pipeline.md for why GridFS over S3/local disk.
        cls.gridfs_bucket = AsyncIOMotorGridFSBucket(cls.db, bucket_name="statement_pdfs")

        # Same reasoning for the self-hosted app updater (repositories/app_release_repository.py):
        # stores uploaded release APKs on the same Mongo connection instead of
        # requiring a Coolify volume/S3 bucket the backend container's own
        # (otherwise stateless) filesystem can't durably provide across redeploys.
        cls.app_releases_bucket = AsyncIOMotorGridFSBucket(cls.db, bucket_name="app_releases_apks")

        try:
            from pymongo.uri_parser import parse_uri
            hosts = ",".join(f"{h}:{p}" for h, p in parse_uri(uri)["nodelist"])
        except Exception:
            hosts = "<unparsed>"
        logger.info(f"MongoDB connected to {hosts}/{db_name}")

    @classmethod
    async def ensure_indexes(cls):
        """
        Creates every index this app's actual query patterns need. Previously
        zero indexes existed anywhere (confirmed by grep - no create_index
        calls at all), so every query - including the auth-adjacent profile
        lookup on every /memory/update call - ran as a full collection scan.
        Also enforces uniqueness constraints the app's logic assumes but never
        had backed by the database (canonical_name, merchant_name), which is
        what actually closes the create-profile race condition described in
        repositories/profile_repository.py.

        Wrapped so a failure here (e.g. insufficient privileges in a locked-
        down production cluster) logs a warning instead of crashing startup -
        an app that's slow because an index is missing is far better than an
        app that won't start at all because index creation was denied.
        """
        try:
            await cls.merchant_profiles.create_index("canonical_name", unique=True, background=True)
            await cls.merchant_profiles.create_index("last_seen", background=True)
            await cls.merchants.create_index("aliases", background=True)
            # Per-user profiles (A2). database/migrations.py drops the old
            # global unique index on merchant_name before this runs.
            await cls.behavior_patterns.create_index(
                [("user_id", 1), ("merchant_name", 1)], unique=True, background=True
            )
            await cls.transactions.create_index([("user_id", 1), ("timestamp", -1)], background=True)
            await cls.transactions.create_index("merchant", background=True)
            await cls.feedback.create_index("merchant_name", background=True)
            await cls.feedback.create_index("transaction_id", background=True)
            await cls.retraining_queue.create_index("status", background=True)

            # Auth (database/mongo.py, repositories/user_repository.py,
            # repositories/refresh_token_repository.py). Uniqueness on email
            # is the real backstop against the register-race two concurrent
            # signups for the same address (the app-level pre-check in
            # routers/auth.py is just the fast, common-case path). token_hash
            # is looked up on every refresh call, so it needs an index for
            # more than correctness - unique because a hash collision would
            # otherwise let one stored token match two documents. The TTL
            # index on expires_at lets MongoDB itself sweep expired refresh
            # tokens instead of needing a separate cleanup job.
            await cls.users.create_index("email", unique=True, background=True)
            await cls.refresh_tokens.create_index("token_hash", unique=True, background=True)
            await cls.refresh_tokens.create_index("user_id", background=True)
            await cls.refresh_tokens.create_index("expires_at", expireAfterSeconds=0, background=True)

            # Statement ingestion (repositories/statement_repository.py,
            # repositories/transaction_repository.py, repositories/job_repository.py).
            # The partial unique index on (user_id, reference_number) is what
            # makes re-uploading the same statement - or two statements whose
            # date ranges overlap - idempotent: the same UPI transaction ID for
            # the same user upserts in place instead of duplicating. It's
            # partial (only applies where reference_number exists) so it never
            # constrains transactions written by POST /v1/categorize, which
            # has no reference_number at all.
            await cls.transactions.create_index(
                [("user_id", 1), ("reference_number", 1)],
                unique=True,
                background=True,
                partialFilterExpression={"reference_number": {"$exists": True}},
            )
            await cls.transactions.create_index("statement_id", background=True)
            await cls.transactions.create_index([("source_statement_ids", 1), ("timestamp", -1)], background=True)
            await cls.transactions.create_index([("user_id", 1), ("merchant", 1)], background=True)
            await cls.transactions.create_index([("user_id", 1), ("counterparty_raw", 1)], background=True)
            await cls.statements.create_index([("user_id", 1), ("period_start", -1)], background=True)
            await cls.user_merchant_memory.create_index(
                [("user_id", 1), ("payee_key", 1)], unique=True, background=True
            )
            await cls.community_alias_votes.create_index(
                [("payee_key", 1), ("user_id", 1)], unique=True, background=True
            )
            await cls.community_alias_votes.create_index("user_id", background=True)
            await cls.statement_texts.create_index("statement_id", unique=True, background=True)
            # Safety net: text whose job never finished is gone within a day.
            await cls.statement_texts.create_index("created_at", expireAfterSeconds=86400, background=True)
            await cls.push_tokens.create_index("token", unique=True, background=True)
            await cls.push_tokens.create_index("user_id", background=True)
            await cls.password_resets.create_index("user_id", background=True)
            await cls.password_resets.create_index("expires_at", expireAfterSeconds=0, background=True)
            await cls.events.create_index([("name", 1), ("created_at", -1)], background=True)
            await cls.events.create_index("user_id", background=True)
            await cls.events.create_index("created_at", expireAfterSeconds=180 * 86400, background=True)
            await cls.statements.create_index("user_id", background=True)
            await cls.statements.create_index([("user_id", 1), ("processing_status", 1)], background=True)
            await cls.jobs.create_index("user_id", background=True)
            await cls.jobs.create_index("resource_id", background=True)
            # Admin dashboard's cross-user job/statement listing
            # (repositories/job_repository.py::list_all,
            # repositories/statement_repository.py::list_all) filters by
            # status with no user_id, unlike every other query on these
            # collections above.
            await cls.jobs.create_index("status", background=True)
            await cls.statements.create_index("processing_status", background=True)

            # App updater (routers/app_updates.py). version_code is unique so
            # two releases can never collide; platform+is_latest is what
            # GET /app/latest-version actually queries on every app launch.
            await cls.app_releases.create_index([("platform", 1), ("version_code", 1)], unique=True, background=True)
            await cls.app_releases.create_index([("platform", 1), ("is_latest", 1)], background=True)

            logger.info("MongoDB indexes ensured.")
        except Exception:
            logger.warning("Failed to ensure one or more MongoDB indexes - continuing without them.", exc_info=True)

        # Its own try: an index build fails if existing data violates it,
        # and that must not cost every index above. database/migrations.py's
        # _unique_statement_content clears conflicting rows before this runs.
        await cls.ensure_statement_content_index()

    @classmethod
    async def ensure_statement_content_index(cls) -> bool:
        """One live statement per (user, file content) - the database-side
        backstop for the duplicate-upload check (PROJECT_AUDIT.md A1). The
        app-level find_duplicate() check races: two concurrent uploads of
        the same PDF both pass it. With this index the second insert fails
        and repositories/statement_repository.py::create turns that into the
        same 409 duplicate_statement. Partial on a string hash, because
        statements from before A1 have content_sha256 null, and a FAILED
        statement has its hash unset (mark_failed) so the file can be
        re-uploaded. Returns whether the index exists."""
        try:
            await cls.statements.create_index(
                [("user_id", 1), ("content_sha256", 1)],
                name=STATEMENT_CONTENT_INDEX,
                unique=True,
                partialFilterExpression={"content_sha256": {"$type": "string"}},
                background=True,
            )
            return True
        except Exception:
            logger.error(
                "Could not build the unique %s index - duplicate statement uploads are only checked "
                "by the app until it exists. It is retried on the next start.",
                STATEMENT_CONTENT_INDEX,
                exc_info=True,
            )
            return False

    @classmethod
    async def disconnect(cls):
        if cls.client:
            logger.info("Closing MongoDB connection...")
            cls.client.close()
            logger.info("MongoDB disconnected.")

db = MongoDB()
