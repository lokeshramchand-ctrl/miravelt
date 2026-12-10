<div align="center">

![Miravelt](/assets/banner.png)

**A financial analyst in your pocket.**

Miravelt turns a Google Pay statement PDF into a period-by-period picture of where your money went:
named merchants, spending categories, recurring payments, unusual spend and plain-language signals.
Every figure is computed from your own transactions; the language model may only explain what the
data already shows.

[![Python](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.140-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Flutter](https://img.shields.io/badge/Flutter-mobile-02569B?logo=flutter&logoColor=white)](https://flutter.dev/)
[![Next.js](https://img.shields.io/badge/Next.js-16-000000?logo=nextdotjs&logoColor=white)](https://nextjs.org/)
[![MongoDB](https://img.shields.io/badge/MongoDB-Motor-47A248?logo=mongodb&logoColor=white)](https://www.mongodb.com/)
[![Celery](https://img.shields.io/badge/Celery-Redis-37814A?logo=celery&logoColor=white)](https://docs.celeryq.dev/)

[Documentation](./docs/README.md) · [Architecture](./ARCHITECTURE.md) · [Design system](./DESIGN_SYSTEM.md) · [Product](./PRD.md) · [Known issues](./docs/16-known-issues-tech-debt.md)

</div>

---

## Contents

1. [What's in this repository](#whats-in-this-repository)
2. [How it works](#how-it-works)
3. [Low-level design](#low-level-design)
   - [Backend layers](#31-backend-layers)
   - [Domain model](#32-domain-model)
   - [Data model (MongoDB)](#33-data-model-mongodb)
   - [Statement processing](#34-statement-processing)
   - [Authentication and sessions](#35-authentication-and-sessions)
   - [Grounded explanations (RAG)](#36-grounded-explanations-rag)
   - [State machines](#37-state-machines)
   - [Background jobs](#38-background-jobs)
   - [Mobile app](#39-mobile-app)
   - [Admin dashboard](#310-admin-dashboard)
   - [Deployment](#311-deployment)
4. [Features](#features)
5. [Tech stack](#tech-stack)
6. [Repository layout](#repository-layout)
7. [Getting started](#getting-started)
8. [Testing and CI](#testing-and-ci)
9. [API overview](#api-overview)
10. [Security model](#security-model)
11. [Known limitations](#known-limitations)
12. [Contributing](#contributing)
13. [License](#license)

---

## What's in this repository

Three deployables share one backend contract:

| Part | Path | What it is |
|---|---|---|
| **Backend** | repo root (`app.py`) | FastAPI service: auth, statement ingestion, categorisation, analytics, grounded explanations. MongoDB is the system of record; Redis + Celery run statement processing and scheduled pipelines; Milvus and Ollama power vector search and generation. |
| **Mobile app** | [`frontend/`](./frontend) | Flutter client — the product surface end users touch. Light and dark themes, period-based Overview, Signals and Activity. |
| **Admin dashboard** | [`admin-dashboard/`](./admin-dashboard) | Next.js backend-for-frontend for operators: users, jobs, statements, app releases. Holds every credential server-side. |

## How it works

```mermaid
flowchart LR
    subgraph Clients
        App["Flutter app"]
        Admin["Admin dashboard<br/>(Next.js BFF)"]
    end

    subgraph Backend["FastAPI backend · N replicas"]
        API["Routers<br/>auth · statements · jobs · analytics · explain"]
    end

    subgraph Async["Background processing"]
        Redis[("Redis<br/>broker + cache")]
        WS["Celery worker<br/>statements queue"]
        WP["Celery worker<br/>pipelines queue"]
        Beat["Celery beat<br/>(singleton)"]
    end

    subgraph Data["Data and models"]
        Mongo[("MongoDB<br/>system of record + GridFS")]
        Milvus[("Milvus<br/>vector search")]
        Ollama[["Ollama<br/>embeddings + LLM"]]
    end

    App -- "API key + JWT" --> API
    Admin -- "API key + admin key + JWT<br/>(server-side only)" --> API
    API --> Mongo
    API -- "enqueue" --> Redis
    Redis --> WS
    Redis --> WP
    Beat -- "schedule" --> Redis
    WS --> Mongo
    WS --> Milvus
    WS --> Ollama
    WP --> Mongo
    WP --> Milvus
    API --> Milvus
    API --> Ollama
```

A user adds a statement in the app. The API validates the PDF and returns `202` straight away;
a Celery worker parses it, categorises every transaction, refreshes merchant profiles, writes
embeddings, computes analytics and writes insights, while the app polls the job and shows
progress. Everything after that — Overview, Signals, Activity, category drill-downs — reads the
persisted results.

Three rules shape the design (the full reasoning is in [`ARCHITECTURE.md`](./ARCHITECTURE.md)):

- **Grounded, never guessed.** `/v1/explain` refuses to call the LLM without retrieved context, and
  statement insights fall back to deterministic text computed from the analytics if Ollama fails.
- **"Unknown" is an honest answer.** Rules decide categories; each transaction stores how confident
  that decision was (alias match, keyword match, no match, or a user correction).
- **One home per responsibility.** Merchant resolution, the trust state machine, scheduling and
  error responses each live in exactly one place.

---

## Low-level design

### 3.1 Backend layers

Routers stay thin: they parse input, call one domain function and return. Business rules live in
engines and services; persistence goes through repositories.

```mermaid
flowchart TB
    subgraph HTTP["HTTP layer"]
        MW["Middleware<br/>HTTPS enforcement · request context · rate limit · body size"]
        DEP["Dependencies<br/>validate_api_key · validate_admin_key · get_current_user"]
        R["routers/*.py<br/>auth · users · devices · statements · jobs · v1 · analytics · rag · memory · pipelines · admin · app_updates"]
    end

    subgraph Domain["Domain layer"]
        STM["statements/<br/>pdf_parser · statement_service"]
        ENG["engines/<br/>rule_engine · confidence wall"]
        RES["services/<br/>merchant_resolver"]
        MEM["memory/<br/>state_machine · decay_engine"]
        BEH["behaviour/ + features/<br/>amount · timing · periodicity"]
        ANA["analytics/<br/>patterns · subscriptions · trends · anomalies"]
        RAG["rag/<br/>retriever → context_builder → generator"]
        INS["insights/<br/>statement_insights"]
    end

    subgraph Persistence["Persistence layer"]
        REPO["repositories/<br/>users · refresh tokens · auth codes · statements · jobs · transactions · profiles · releases"]
        VEC["milvus/ + embeddings/"]
    end

    MW --> DEP --> R
    R --> STM & ENG & RES & ANA & RAG & MEM
    STM --> ENG --> RES
    STM --> BEH & INS & VEC
    MEM --> REPO
    STM & ANA & R --> REPO
    RAG --> VEC
    REPO --> M[("MongoDB")]
    VEC --> V[("Milvus")]
    RAG & INS & VEC --> O[["Ollama"]]
```

### 3.2 Domain model

The persisted shapes in `models/schemas.py`. API responses use separate public models (for
example `UserPublic`), so a field added to a stored document can never leak into a response by
accident.

```mermaid
classDiagram
    direction LR

    class User {
        +str id
        +EmailStr email
        +str hashed_password
        +str full_name
        +bool is_active
        +UserRole role
        +bool email_verified
        +datetime password_changed_at
        +DeviceSession[] devices
        +to_public() UserPublic
    }

    class DeviceSession {
        +str device_id
        +str device_name
        +datetime last_login
        +bool attestation_verified
        +str attestation_type
    }

    class Statement {
        +str id
        +str user_id
        +str original_filename
        +date period_start
        +date period_end
        +float declared_sent_amount
        +float computed_sent_amount
        +bool reconciliation_ok
        +int transaction_count
        +StatementStatus processing_status
        +str current_job_id
        +StatementAnalytics analytics
        +InsightItem[] insights
        +datetime first_viewed_at
    }

    class Job {
        +str id
        +str user_id
        +JobType job_type
        +str resource_id
        +JobStatus status
        +str stage
        +int progress_percent
        +str error_message
    }

    class Transaction {
        +str id
        +str user_id
        +str statement_id
        +str merchant
        +str category
        +float amount
        +TransactionType transaction_type
        +TransactionStatus status
        +str reference_number
        +float categorization_confidence
        +datetime timestamp
    }

    class MerchantProfile {
        +str canonical_name
        +str[] aliases
        +MemoryState memory_state
        +int frequency
        +datetime first_seen
        +datetime last_seen
        +str category
    }

    class Feedback {
        +str transaction_id
        +str prediction
        +str corrected_category
        +float confidence
        +bool is_correction
    }

    class StatementAnalytics {
        +float total_spend
        +float total_income
        +CategoryBreakdown[] category_breakdown
        +TopMerchant[] top_merchants
        +DailyTrend[] daily_trend
        +RecurringPayment[] recurring_payments
    }

    User "1" *-- "0..*" DeviceSession : tracks
    User "1" --> "0..*" Statement : uploads
    Statement "1" *-- "0..1" StatementAnalytics : summarised by
    Statement "1" --> "1..*" Job : processed by
    Statement "1" --> "0..*" Transaction : contains
    Transaction "0..*" --> "0..1" MerchantProfile : resolves to
    Transaction "1" --> "0..*" Feedback : corrected by
```

### 3.3 Data model (MongoDB)

Main collections and how they relate. Original PDFs (when the user keeps them) live in GridFS,
referenced by `statements.gridfs_file_id`; refresh tokens and email codes are stored only as hashes.

```mermaid
erDiagram
    USERS ||--o{ REFRESH_TOKENS : "holds sessions"
    USERS ||--o{ AUTH_CODES : "verify / reset"
    USERS ||--o{ STATEMENTS : uploads
    STATEMENTS ||--o{ JOBS : "processed by"
    STATEMENTS ||--o{ TRANSACTIONS : contains
    TRANSACTIONS ||--o{ FEEDBACK : "corrected by"
    MERCHANT_PROFILES ||--o{ BEHAVIOR_PATTERNS : "profiled as"
    FEEDBACK }o--|| RETRAINING_QUEUE : "batched into"

    USERS {
        ObjectId _id PK
        string email UK
        string hashed_password "Argon2id"
        string role "user | admin"
        bool email_verified
        date password_changed_at
        array devices "embedded DeviceSession"
    }
    REFRESH_TOKENS {
        ObjectId _id PK
        string user_id FK
        string token_hash UK "never the raw token"
        date expires_at
        date revoked_at "set on rotation or logout"
        string device_id
    }
    AUTH_CODES {
        string user_id FK
        string purpose "verify_email | reset_password"
        string code_hash
        date expires_at
    }
    STATEMENTS {
        ObjectId _id PK
        string user_id FK
        string gridfs_file_id "optional original PDF"
        date period_start
        date period_end
        string processing_status
        string current_job_id FK
        object analytics
        array insights
    }
    JOBS {
        ObjectId _id PK
        string user_id FK
        string resource_id FK "statement id"
        string status "QUEUED | RUNNING | COMPLETED | FAILED"
        string stage
        int progress_percent
    }
    TRANSACTIONS {
        ObjectId _id PK
        string user_id FK
        string statement_id FK
        string reference_number "UPI id, dedup key"
        string merchant
        string category
        float amount
        float categorization_confidence
    }
    MERCHANT_PROFILES {
        string canonical_name UK
        string memory_state
        int frequency
        date last_seen
    }
    BEHAVIOR_PATTERNS {
        string merchant_name FK
        object features "amount · timing · periodicity"
    }
    FEEDBACK {
        string transaction_id FK
        string prediction
        string corrected_category
        bool is_correction
    }
    RETRAINING_QUEUE {
        string status "pending | processing"
        int pending_corrections
        int threshold
    }
```

Supporting collections not drawn above: `app_releases` (+ a GridFS bucket for APKs),
`audit_logs`, `request_nonces`, `merchants` and `categories`.

### 3.4 Statement processing

Upload returns quickly; the heavy work runs on a dedicated Celery queue so any number of API
replicas can accept uploads safely.

```mermaid
sequenceDiagram
    autonumber
    actor U as User
    participant App as Flutter app
    participant API as FastAPI
    participant DB as MongoDB
    participant Q as Redis (statements queue)
    participant W as Celery worker
    participant AI as Milvus + Ollama

    U->>App: Pick a Google Pay PDF (and password, if encrypted)
    App->>API: POST /statements/upload (multipart)
    API->>API: Validate and decrypt on a worker thread
    alt Not a valid statement
        API-->>App: 422 with the reason
    else Valid
        API->>DB: Store PDF in GridFS (unless keep_original_pdf=false)
        API->>DB: Insert Statement (PENDING) and Job (QUEUED)
        API->>Q: process_statement_task.delay(statement_id, job_id)
        API-->>App: 202 {statement_id, job_id}
    end

    loop Every 2 seconds until done
        App->>API: GET /jobs/{job_id}
        API-->>App: status, stage, progress_percent
    end

    Q->>W: Deliver task (acks_late)
    W->>DB: Claim job QUEUED → RUNNING (atomic, skips redeliveries)
    W->>W: Parse transactions
    W->>W: Categorise: merchant alias → business keyword → Uncategorized (20%)
    W->>DB: Persist transactions (40%)
    W->>DB: Refresh merchant behaviour profiles (55%)
    W->>AI: Embed and upsert vectors (70%)
    W->>DB: Compute analytics (85%)
    W->>AI: Generate insights, else computed fallback (95%)
    W->>DB: Statement COMPLETED · Job COMPLETED (100%)

    App->>API: GET /statements/{id}/analytics and /insights
    API-->>App: Overview data
```

### 3.5 Authentication and sessions

Two independent layers guard every route: the **API key** says "this is a real Miravelt client",
the **JWT** says "this is that user". Operator routes also require the **admin key**.

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant A as /auth router
    participant L as Rate limiter (Redis)
    participant DB as MongoDB

    C->>A: POST /auth/register {email, password}
    A->>DB: Create user (Argon2id hash, email_verified=false)
    A-->>C: 201 and a one-time code is emailed
    C->>A: POST /auth/verify-email {email, code}
    A->>DB: Check code hash and expiry, set email_verified

    C->>A: POST /auth/login {email, password, device}
    A->>L: Per-IP limit and per-account failure count
    alt Locked out or too many attempts
        A-->>C: 429
    else Credentials and verified email OK
        A->>DB: Store hash of new refresh token (+ device)
        A-->>C: access token (15 min) + refresh token (30 days)
    end

    Note over C,A: Access token expires
    C->>A: POST /auth/refresh {refresh_token}
    A->>DB: Look up token hash
    alt Token already revoked (reuse = likely theft)
        A->>DB: Revoke every session for this user
        A-->>C: 401
    else Valid
        A->>DB: Revoke presented token atomically (single use)
        A->>DB: Store hash of the replacement
        A-->>C: New token pair
    end
```

A password reset sets `password_changed_at`, which invalidates every access token issued before
it and revokes all refresh tokens, so other sessions end immediately rather than at expiry.

### 3.6 Grounded explanations (RAG)

```mermaid
sequenceDiagram
    autonumber
    participant App as Flutter app
    participant API as POST /v1/explain
    participant R as rag/retriever
    participant O as Ollama
    participant V as Milvus
    participant DB as MongoDB
    participant G as rag/generator

    App->>API: transaction_text (+ optional question)
    API->>R: retrieve(text)
    R->>O: Embed the query
    R->>V: Similar behaviour vectors
    alt No matches
        R-->>API: NO_CONTEXT_AVAILABLE
        API-->>App: "No history to explain this yet" (the LLM is never called)
    else Matches found
        R->>DB: Merchant profile, behaviour pattern, recent feedback per match
        R-->>API: Grounded context
        API->>G: context_builder → XML-tagged prompt
        G->>O: /api/generate
        O-->>G: JSON answer
        G-->>App: explanation + confidence
    end
```

### 3.7 State machines

**Merchant memory** (`memory/state_machine.py`, `memory/decay_engine.py`): trust is earned by
repeated encounters, not granted on first sight.

```mermaid
stateDiagram-v2
    [*] --> EPHEMERAL: first encounter
    EPHEMERAL --> TEMPORARY: frequency ≥ 3
    TEMPORARY --> PERMANENT: frequency ≥ 10
    EPHEMERAL --> PERMANENT: frequency ≥ 10
    EPHEMERAL --> ARCHIVED: inactive > 180 days
    TEMPORARY --> ARCHIVED: inactive > 180 days
    PERMANENT --> ARCHIVED: inactive > 180 days
    ARCHIVED --> [*]
```

**Statement job** (`repositories/job_repository.py`, `tasks/statement_tasks.py`):

```mermaid
stateDiagram-v2
    [*] --> QUEUED: upload accepted
    QUEUED --> RUNNING: worker claims atomically
    QUEUED --> FAILED: error before claim
    RUNNING --> COMPLETED: all stages done
    RUNNING --> FAILED: stage error
    RUNNING --> FAILED: stale-job sweep (worker died)
    COMPLETED --> [*]
    FAILED --> [*]
```

### 3.8 Background jobs

`tasks/celery_app.py` is the **only** scheduler. Beat must run as a single replica, or every job
fires once per replica.

| Task | Queue | Trigger | What it does |
|---|---|---|---|
| `process_statement_task` | `statements` | Upload | Full statement pipeline (§3.4) |
| `sweep_stale_statement_jobs` | default | Beat | Fails RUNNING jobs whose worker died |
| `run_behavior_profiling_all` | default | Beat · `POST /v1/pipelines/behavior/run-all` | Recompute merchant behaviour features |
| `sync_embeddings` | default | Beat · `POST /v1/pipelines/embeddings/sync` | Embed behaviour patterns into Milvus |
| `run_decay_sweep` | default | Beat · `POST /v1/pipelines/decay/sweep` | Archive merchants idle > 180 days |
| `build_knowledge_graph` | default | Beat · `POST /v1/pipelines/graph/build` | Rebuild the NetworkX merchant graph |
| `run_clustering` | default | Beat · `POST /v1/pipelines/clustering/run` | UMAP + HDBSCAN discovery |
| `check_and_trigger_retraining` | default | Beat | Batch corrections in the retraining queue |

Intervals are configurable through the `PIPELINE_*_INTERVAL_MINUTES` settings in `core/config.py`.

### 3.9 Mobile app

Feature-first Clean Architecture (`lib/features/<feature>/{data,domain,presentation}`) with classic
Riverpod providers and `go_router`.

```mermaid
flowchart TB
    subgraph Presentation["Presentation"]
        Router["app_router.dart<br/>splash → login / onboarding / shell"]
        Shell["AppShell<br/>floating tab bar"]
        Screens["Overview · Signals · Activity<br/>Profile · Category · Recurring · Analysing"]
    end

    subgraph State["State (Riverpod)"]
        Auth["authControllerProvider"]
        Periods["periodsProvider<br/>(keyed on user id)"]
        Current["currentPeriod / analytics / insights providers"]
        Theme["themeModeProvider → AppColors palette"]
    end

    subgraph Data["Data"]
        Repos["Repositories<br/>auth · statements · jobs · analytics · explain · feedback"]
        Client["ApiClient (Dio)"]
        Interceptor["AuthInterceptor<br/>API key + Bearer · single-flight refresh"]
        Storage["TokenStorage<br/>(secure storage)"]
    end

    Router --> Shell --> Screens
    Router -.->|redirects on| Auth & Periods
    Screens --> Current --> Periods
    Screens --> Theme
    Auth & Periods & Current --> Repos --> Client --> Interceptor
    Interceptor --> Storage
    Interceptor -- "HTTPS" --> Backend[("FastAPI")]
```

The router holds on `/splash` while the stored session is checked, then picks Overview (has
periods) or onboarding (none). A 401 triggers exactly one token refresh shared by all in-flight
requests; if that fails, the session is cleared and the app returns to login. The UI follows
[`DESIGN_SYSTEM.md`](./DESIGN_SYSTEM.md): one palette per theme, a semantic type scale,
reduced-motion support, and 44 px minimum touch targets.

### 3.10 Admin dashboard

```mermaid
flowchart LR
    Browser["Operator's browser<br/>(httpOnly encrypted cookie only)"]
    subgraph Next["Next.js server (BFF)"]
        Proxy["proxy.ts<br/>refreshes token before expiry"]
        DAL["dal.ts<br/>requireAdminSession()"]
        SC["Server Components (reads)"]
        SA["Server Actions (writes)"]
        BE["backend.ts · server-only<br/>adds API key, admin key, Bearer JWT"]
    end
    Browser --> Proxy --> SC & SA
    SC & SA --> DAL --> BE
    BE -- "HTTPS" --> API["FastAPI /admin/*"]
```

The browser never sees `MIRAVELT_API_KEY`, the admin key or a raw JWT. Login is confirmed by
calling an admin-only backend route, not by trusting the token's claims.

### 3.11 Deployment

```mermaid
flowchart TB
    Internet((Internet)) -- "HTTPS" --> Traefik["Traefik (Coolify)<br/>TLS termination"]
    subgraph Host["Docker host · coolify network"]
        Traefik --> APIc["miravelt-backend<br/>port bound to 127.0.0.1"]
        APIc --> RedisC[("Redis")]
        RedisC --> W1["celery-worker-statements"]
        RedisC --> W2["celery-worker"]
        BeatC["celery-beat · exactly 1"] --> RedisC
    end
    APIc & W1 & W2 --> MongoC[("MongoDB<br/>auth + TLS")]
    APIc & W1 & W2 --> MilvusC[("Milvus")]
    APIc & W1 --> OllamaC[["Ollama"]]
```

`docker-compose_local.yaml` runs the whole stack (MongoDB, Milvus with etcd + MinIO, Ollama,
Redis, the API, both workers and beat) on one machine; `docker-compose_production.yaml` runs the
API and workers behind Traefik. Operator steps live in
[`HOMELAB_CHECKLIST.md`](./HOMELAB_CHECKLIST.md).

---

## Features

| Area | What it does | Where |
|---|---|---|
| Statement ingestion | Google Pay PDF (including password-protected) → transactions, with reconciliation against the statement's own totals | `POST /statements/upload` |
| Categorisation | Merchant aliases, then business keywords, else "Uncategorized"; confidence stored per transaction; user corrections feed back | `engines/`, `POST /v1/feedback/` |
| Merchant resolution | Noisy UPI / bank text → canonical merchant | `POST /v1/resolve` |
| Period analytics | Spend vs. income, category breakdown, top merchants, daily trend, recurring payments | `GET /statements/{id}/analytics` |
| Signals | Watch / good-news / context insights, generated by Ollama or computed as a fallback | `GET /statements/{id}/insights` |
| Spending patterns | Category and merchant patterns, subscriptions, month-over-month trend, anomaly check | `/v1/analytics/*` |
| Explanations | Grounded "why is this in Food?" answers from your own history | `POST /v1/explain` |
| Accounts | Email verification, password reset, device tracking, rotating refresh tokens | `/auth/*`, `/devices` |
| Operations | User management, job and statement monitoring, APK release publishing | `/admin/*`, admin dashboard |
| Observability | Liveness, readiness, Prometheus metrics, structured security events | `/live`, `/ready`, `/metrics` |

## Tech stack

| Layer | Technology |
|---|---|
| API | FastAPI, Uvicorn, Pydantic v2 |
| Data | MongoDB (Motor, GridFS) |
| Async work | Celery, Redis (broker, rate-limit store, cache) |
| Vectors and LLM | Milvus (`pymilvus`), Ollama |
| Auth | PyJWT, Argon2id, SlowAPI + `limits` |
| ML | scikit-learn, UMAP, HDBSCAN, NetworkX (training scripts: PyTorch, Transformers, PEFT) |
| Mobile | Flutter, Riverpod, go_router, Dio, flutter_secure_storage |
| Admin | Next.js 16, React 19, iron-session |
| Delivery | Docker (non-root, multi-stage), Docker Compose, Coolify + Traefik |
| Quality | pytest, ruff, flutter analyze / test, gitleaks, pip-audit, Trivy |

## Repository layout

```text
.
├── app.py                  # FastAPI entry point: lifespan, middleware, router mounting
├── core/                   # Settings, API-key/admin-key/JWT auth, rate limiting, middleware, logging
├── routers/                # Thin HTTP controllers
├── statements/             # PDF parsing and the statement pipeline
├── engines/  services/     # Rule-based categorisation, confidence wall, merchant resolution
├── memory/                 # Merchant trust state machine and decay
├── behaviour/  features/   # Behavioural feature extraction
├── analytics/  insights/   # Spend analytics and statement insights
├── rag/                    # Retriever → context builder → generator
├── embeddings/  milvus/    # Vector generation and storage
├── clustering/  graphs/    # UMAP + HDBSCAN, NetworkX knowledge graph
├── feedback/               # Corrections and the retraining queue
├── repositories/           # MongoDB data access
├── tasks/                  # Celery app, statement tasks, scheduled pipelines
├── database/               # MongoDB and Milvus connections
├── models/                 # Pydantic schemas
├── frontend/               # Flutter mobile app
├── admin-dashboard/        # Next.js operator dashboard
├── docs/                   # Full documentation set
├── test_api.py             # Backend test suite (real MongoDB + Redis)
├── docker-compose_local.yaml
└── docker-compose_production.yaml
```

## Getting started

### Prerequisites

- Docker and Docker Compose (the easiest path: runs everything)
- Python 3.12, if you run the API on the host
- Flutter SDK `^3.12.1` for the mobile app
- Node.js for the admin dashboard

### 1. Backend

```bash
cp .env.example .env          # fill in MIRAVELT_API_KEY, JWT_SECRET_KEY, EMBED_MODEL, LLM_MODEL
docker compose -f docker-compose_local.yaml up --build

# First run only: pull the models your .env names
docker compose -f docker-compose_local.yaml exec ollama ollama pull nomic-embed-text
docker compose -f docker-compose_local.yaml exec ollama ollama pull llama3

curl http://localhost:9850/live     # interactive docs: http://localhost:9850/docs
```

The app fails fast at startup if a required setting is missing. [`.env.example`](./.env.example)
documents every setting. The ones you must set yourself:

| Variable | Notes |
|---|---|
| `MONGODB_URI` | MongoDB connection string |
| `REDIS_URI` | Celery broker and rate-limit store — statement upload needs it |
| `MILVUS_URI` | Vector store |
| `EMBED_MODEL`, `LLM_MODEL` | Ollama model names, already pulled |
| `MIRAVELT_API_KEY` | Client key sent as `X-Miravelt-API-Key`; never the public placeholder |
| `JWT_SECRET_KEY` | At least 32 characters: `openssl rand -hex 32` |
| `ADMIN_API_KEY` | Optional — leave empty to disable `/admin/*` and pipelines; must differ from the client key |
| `SMTP_HOST` (+ `SMTP_*`) | Optional locally; needed in production, or new users can't receive their verification code |

To run the API on the host instead, start only the infrastructure containers and run
`uvicorn app:app --reload --port 8000` with the `localhost` URIs from `.env.example`.

### 2. Mobile app

```bash
cd frontend
flutter pub get
flutter run --dart-define=MIRAVELT_API_KEY=<same key as the backend>

# Review the UI without a device or backend (canned sample data)
flutter run -d chrome -t tool/preview_main.dart
```

Pick the backend at runtime from Profile → Developer settings → API server (tap the version line
on the login screen five times to unlock it). See [`frontend/README.md`](./frontend/README.md).

### 3. Admin dashboard

```bash
cd admin-dashboard
cp .env.example .env.local     # BACKEND_URL, MIRAVELT_API_KEY, MIRAVELT_ADMIN_KEY, SESSION_SECRET
npm install && npm run dev     # http://localhost:3000

# Bootstrap the first admin from the repo root
python scripts/create_admin.py you@example.com
```

## Testing and CI

```bash
# Backend: needs a real MongoDB and Redis; nothing is mocked
ENFORCE_HTTPS=false ADMIN_API_KEY= MONGODB_DB_NAME=miravelt_test \
  REDIS_URI=redis://localhost:6379/0 pytest test_api.py -v
ruff check .

# Mobile
cd frontend && flutter analyze && flutter test
```

GitHub Actions (`.github/workflows/ci.yml`) runs on every push and pull request: gitleaks secret
scan, ruff, pip-audit, the pytest suite against a real `mongo:6.0` service, `flutter analyze` and
`flutter test`, then hadolint, a Docker build and a Trivy image scan.

## API overview

Every route except `/health`, `/live`, `/ready` and `/metrics` requires `X-Miravelt-API-Key`.
User routes also need `Authorization: Bearer <access token>`; operator routes also need
`X-Miravelt-Admin-Key`.

| Group | Routes |
|---|---|
| Auth | `POST /auth/register` · `/login` · `/refresh` · `/logout` · `/verify-email` · `/resend-verification` · `/forgot-password` · `/reset-password` |
| Account | `GET` / `PATCH /users/me` · `GET` / `POST /devices` · `PATCH` / `DELETE /devices/{id}` |
| Statements | `POST /statements/upload` · `GET /statements` · `GET` / `DELETE /statements/{id}` · `POST /statements/{id}/viewed` · `GET /statements/{id}/transactions` · `/analytics` · `/insights` |
| Jobs | `GET /jobs/{id}` |
| Intelligence | `POST /v1/categorize` · `/v1/resolve` · `/v1/confidence/evaluate` · `/v1/explain` · `/v1/feedback/` |
| Analytics | `GET /v1/analytics/patterns/categories` · `/patterns/merchants` · `/subscriptions` · `/trends/mom` · `POST /v1/analytics/anomaly/check` |
| Merchant memory | `POST /memory/update` · `GET /memory/profile/{name}` · `GET /memory/state/{name}` |
| App updates | `GET /app/latest-version` · `GET /app/releases/{code}/download` · `POST /app/releases` |
| Operator | `/admin/*` (users, roles, jobs, statements, releases, retention) · `/v1/pipelines/*` |
| Health | `GET /health` · `/live` · `/ready` · `/metrics` |

Per-endpoint details (validation, queries, examples) are in [`docs/02-api-reference.md`](./docs/02-api-reference.md)
and [`docs/api/`](./docs/api/README.md).

## Security model

- **Three keys, three jobs.** The client API key identifies the app (it ships inside the binary,
  so it gates nothing sensitive on its own); the JWT identifies the user; the admin key gates
  operator routes and never falls back to the client key.
- **Ownership on every read and write.** User data is always filtered by the signed-in user;
  another user's id returns `404`, not `403`.
- **Sessions.** Argon2id passwords, 15-minute access tokens, single-use refresh tokens with reuse
  detection, email verification, password-reset codes that expire, and per-account lockout.
- **Abuse protection.** A global per-caller rate limit plus tighter limits on login, sign-up,
  uploads and AI explanations; repeated denials from one IP raise a `suspicious_ip` event.
- **Input validation.** Strict Pydantic types and lengths, escaped regex input, PDFs validated by
  parsing before anything is stored, APK uploads checked as ZIP files, uploaded filenames reduced
  to a safe basename.
- **Deployment.** HTTPS enforced behind the proxy, the API port bound to loopback, secrets only
  from the environment, and nothing credentialed in the admin dashboard's browser bundle.

Details: [`docs/22-authentication.md`](./docs/22-authentication.md) and
[`HOMELAB_CHECKLIST.md`](./HOMELAB_CHECKLIST.md).

## Known limitations

The maintained list is [`docs/16-known-issues-tech-debt.md`](./docs/16-known-issues-tech-debt.md). In short:

- **Retraining has no executor.** Corrections are queued and batched, but nothing retrains a model yet.
- **Training scripts use synthetic data.** `training/train.py` and `training/finetune.py` are not
  yet fed from real transactions.
- **Observability endpoints are stubs.** No Evidently or MLflow integration yet.
- **Google Pay statements only.** Other bank formats are not parsed.

## Contributing

1. Branch from `main`: `git checkout -b feature/your-change`.
2. Read [`ARCHITECTURE.md`](./ARCHITECTURE.md) first; its "don't fix these" and "stop and ask"
   sections are there on purpose.
3. Keep routers thin, add data access through `repositories/`, and add tests for behaviour changes.
4. Run what CI runs (above) before opening a pull request, and say in the PR what you tested.

## License

No license file is present yet, so all rights are reserved by default. Add a `LICENSE` before
treating this code as open source.

---

<div align="center">

Start with [`docs/README.md`](./docs/README.md) for the full documentation set.

</div>
