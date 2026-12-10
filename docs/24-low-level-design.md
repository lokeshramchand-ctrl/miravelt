# 24 · Low-Level Design

Diagrams of how Miravelt is built, one level below [`ARCHITECTURE.md`](../ARCHITECTURE.md). Each
diagram matches the code at the paths named in its section.

- [1. Backend layers](#1-backend-layers)
- [2. Domain model](#2-domain-model)
- [3. Data model (MongoDB)](#3-data-model-mongodb)
- [4. Statement processing](#4-statement-processing)
- [5. Authentication and sessions](#5-authentication-and-sessions)
- [6. Grounded explanations (RAG)](#6-grounded-explanations-rag)
- [7. State machines](#7-state-machines)
- [8. Background jobs](#8-background-jobs)
- [9. Mobile app](#9-mobile-app)
- [10. Admin dashboard](#10-admin-dashboard)
- [11. Deployment](#11-deployment)

## 1. Backend layers

Routers stay thin: parse input, call one domain function, return. Rules live in engines and
services; persistence goes through repositories.

```mermaid
flowchart TB
    subgraph HTTP[HTTP layer]
        MW[Middleware: HTTPS, rate limit, body size]
        DEP[Auth dependencies: API key, admin key, JWT]
        R[Routers]
    end

    subgraph Domain[Domain layer]
        STM[statements: parser and pipeline]
        ENG[engines: rules and confidence wall]
        RES[services: merchant resolver]
        MEM[memory: trust state machine]
        BEH[behaviour and features]
        ANA[analytics]
        RAG[rag: retriever, builder, generator]
        INS[insights]
    end

    subgraph Persistence[Persistence layer]
        REPO[repositories]
        VEC[embeddings and milvus]
    end

    MW --> DEP --> R
    R --> STM
    R --> ANA
    R --> RAG
    R --> MEM
    STM --> ENG --> RES
    STM --> BEH
    STM --> INS
    STM --> VEC
    STM --> REPO
    ANA --> REPO
    MEM --> REPO
    RAG --> VEC
    REPO --> Mongo[(MongoDB)]
    VEC --> Milvus[(Milvus)]
    RAG --> Ollama[[Ollama]]
    INS --> Ollama
```

## 2. Domain model

Persisted shapes from `models/schemas.py`. Responses use separate public models (for example
`UserPublic`), so a new stored field can't leak into an API response by accident.

```mermaid
classDiagram
    class User {
        +str email
        +str hashed_password
        +UserRole role
        +bool email_verified
        +datetime password_changed_at
        +list devices
    }
    class DeviceSession {
        +str device_id
        +str device_name
        +bool attestation_verified
    }
    class Statement {
        +str user_id
        +date period_start
        +date period_end
        +float computed_sent_amount
        +bool reconciliation_ok
        +StatementStatus processing_status
        +str current_job_id
    }
    class StatementAnalytics {
        +float total_spend
        +float total_income
        +list category_breakdown
        +list recurring_payments
    }
    class Job {
        +str resource_id
        +JobStatus status
        +str stage
        +int progress_percent
    }
    class Transaction {
        +str statement_id
        +str merchant
        +str category
        +float amount
        +str reference_number
        +float categorization_confidence
    }
    class MerchantProfile {
        +str canonical_name
        +MemoryState memory_state
        +int frequency
        +datetime last_seen
    }
    class Feedback {
        +str transaction_id
        +str prediction
        +str corrected_category
    }

    User "1" *-- "many" DeviceSession
    User "1" --> "many" Statement : uploads
    Statement "1" *-- "1" StatementAnalytics
    Statement "1" --> "many" Job : processed by
    Statement "1" --> "many" Transaction : contains
    Transaction --> MerchantProfile : resolves to
    Transaction "1" --> "many" Feedback : corrected by
```

## 3. Data model (MongoDB)

Original PDFs, when kept, live in GridFS and are referenced by `statements.gridfs_file_id`.
Refresh tokens and email codes are stored only as hashes. `transactions.reference_number` (the UPI
transaction id) is the dedup key.

```mermaid
erDiagram
    USERS ||--o{ REFRESH_TOKENS : has
    USERS ||--o{ AUTH_CODES : has
    USERS ||--o{ STATEMENTS : uploads
    STATEMENTS ||--o{ JOBS : processed_by
    STATEMENTS ||--o{ TRANSACTIONS : contains
    TRANSACTIONS ||--o{ FEEDBACK : corrected_by
    MERCHANT_PROFILES ||--o{ BEHAVIOR_PATTERNS : profiled_as

    USERS {
        ObjectId _id PK
        string email
        string hashed_password
        string role
        bool email_verified
    }
    REFRESH_TOKENS {
        ObjectId _id PK
        string user_id FK
        string token_hash
        date expires_at
        date revoked_at
    }
    AUTH_CODES {
        string user_id FK
        string purpose
        string code_hash
        date expires_at
    }
    STATEMENTS {
        ObjectId _id PK
        string user_id FK
        string gridfs_file_id
        string processing_status
        string current_job_id FK
    }
    JOBS {
        ObjectId _id PK
        string resource_id FK
        string status
        int progress_percent
    }
    TRANSACTIONS {
        ObjectId _id PK
        string statement_id FK
        string reference_number
        string category
        float amount
    }
    FEEDBACK {
        string transaction_id FK
        string corrected_category
    }
    MERCHANT_PROFILES {
        string canonical_name
        string memory_state
        int frequency
    }
    BEHAVIOR_PATTERNS {
        string merchant_name FK
    }
```

Supporting collections: `retraining_queue`, `app_releases` (plus a GridFS bucket for APKs),
`audit_logs`, `request_nonces`, `merchants`, `categories`.

## 4. Statement processing

Upload returns `202` quickly; a dedicated Celery queue does the work, so any number of API replicas
can accept uploads. Code: `routers/statements.py`, `tasks/statement_tasks.py`,
`statements/statement_service.py`.

```mermaid
sequenceDiagram
    participant App as Flutter app
    participant API as FastAPI
    participant DB as MongoDB
    participant Q as Redis
    participant W as Celery worker
    participant AI as Milvus and Ollama

    App->>API: POST /statements/upload
    API->>API: Validate and decrypt the PDF
    alt Not a valid statement
        API-->>App: 422 with the reason
    else Valid
        API->>DB: Save PDF to GridFS, Statement PENDING, Job QUEUED
        API->>Q: Enqueue process_statement_task
        API-->>App: 202 with statement_id and job_id
    end

    loop Every 2 seconds until done
        App->>API: GET /jobs/job_id
        API-->>App: status, stage, progress
    end

    Q->>W: Deliver task
    W->>DB: Claim job, QUEUED to RUNNING
    W->>W: Parse and categorise transactions
    W->>DB: Save transactions and merchant profiles
    W->>AI: Write embeddings
    W->>DB: Save analytics
    W->>AI: Generate insights, or compute a fallback
    W->>DB: Statement and Job COMPLETED
```

Progress stages: categorizing 20%, persisting 40%, profiling merchants 55%, embeddings 70%,
analytics 85%, insights 95%. Categorisation tries merchant aliases, then business keywords, else
"Uncategorized", and stores the confidence on each transaction.

## 5. Authentication and sessions

Every route needs the client API key; user routes also need a JWT; operator routes also need the
admin key. Code: `routers/auth.py`, `core/jwt_auth.py`, `core/security.py`.

```mermaid
sequenceDiagram
    participant C as Client
    participant A as Auth router
    participant DB as MongoDB

    C->>A: POST /auth/register
    A->>DB: Create user, email not verified
    A-->>C: Code sent by email
    C->>A: POST /auth/verify-email
    A->>DB: Mark email verified

    C->>A: POST /auth/login
    alt Too many attempts or locked
        A-->>C: 429
    else Valid credentials
        A->>DB: Store refresh token hash
        A-->>C: Access token 15 min and refresh token 30 days
    end

    C->>A: POST /auth/refresh
    alt Token already used
        A->>DB: Revoke all of this user's sessions
        A-->>C: 401
    else Token valid
        A->>DB: Revoke old token, store new hash
        A-->>C: New token pair
    end
```

A password reset sets `password_changed_at`, which rejects every older access token, and revokes
all refresh tokens, so other sessions end immediately.

## 6. Grounded explanations (RAG)

`/v1/explain` never calls the LLM without retrieved context. Code: `rag/retriever.py`,
`rag/context_builder.py`, `rag/generator.py`.

```mermaid
sequenceDiagram
    participant App as Flutter app
    participant API as Explain endpoint
    participant O as Ollama
    participant V as Milvus
    participant DB as MongoDB

    App->>API: POST /v1/explain
    API->>O: Embed the transaction text
    API->>V: Find similar behaviour
    alt No matches
        API-->>App: No history yet, LLM not called
    else Matches found
        API->>DB: Load profiles, patterns and feedback
        API->>O: Generate from the grounded prompt
        API-->>App: Explanation and confidence
    end
```

## 7. State machines

Merchant memory (`memory/state_machine.py`, `memory/decay_engine.py`): trust is earned by repeat
encounters.

```mermaid
stateDiagram-v2
    [*] --> EPHEMERAL
    EPHEMERAL --> TEMPORARY: seen 3 times
    TEMPORARY --> PERMANENT: seen 10 times
    EPHEMERAL --> ARCHIVED: idle 180 days
    TEMPORARY --> ARCHIVED: idle 180 days
    PERMANENT --> ARCHIVED: idle 180 days
```

Statement job (`repositories/job_repository.py`, `tasks/statement_tasks.py`):

```mermaid
stateDiagram-v2
    [*] --> QUEUED
    QUEUED --> RUNNING: worker claims it
    QUEUED --> FAILED: error before claim
    RUNNING --> COMPLETED: all stages done
    RUNNING --> FAILED: stage error or stale sweep
    COMPLETED --> [*]
    FAILED --> [*]
```

## 8. Background jobs

`tasks/celery_app.py` is the only scheduler. Run exactly one beat process.

| Task | Trigger | What it does |
|---|---|---|
| `process_statement_task` | Upload (`statements` queue) | Statement pipeline (section 4) |
| `sweep_stale_statement_jobs` | Beat | Fails RUNNING jobs whose worker died |
| `run_behavior_profiling_all` | Beat, or `POST /v1/pipelines/behavior/run-all` | Recompute merchant behaviour |
| `sync_embeddings` | Beat, or `POST /v1/pipelines/embeddings/sync` | Embed behaviour into Milvus |
| `run_decay_sweep` | Beat, or `POST /v1/pipelines/decay/sweep` | Archive idle merchants |
| `build_knowledge_graph` | Beat, or `POST /v1/pipelines/graph/build` | Rebuild the merchant graph |
| `run_clustering` | Beat, or `POST /v1/pipelines/clustering/run` | UMAP and HDBSCAN discovery |
| `check_and_trigger_retraining` | Beat | Batch user corrections |

## 9. Mobile app

Feature-first Clean Architecture (`frontend/lib/features/<feature>/{data,domain,presentation}`),
classic Riverpod, `go_router`.

```mermaid
flowchart TB
    Router[App router] --> Shell[App shell and tab bar]
    Shell --> Screens[Overview, Signals, Activity]
    Router -.->|redirects on| Auth[Auth controller]
    Router -.->|redirects on| Periods[Periods provider]
    Screens --> Providers[Period, analytics and insight providers]
    Providers --> Periods
    Auth --> Repos[Repositories]
    Providers --> Repos
    Repos --> Client[ApiClient]
    Client --> Interceptor[Auth interceptor]
    Interceptor --> Tokens[Secure token storage]
    Interceptor -->|HTTPS| Backend[(FastAPI)]
```

The router waits on a splash screen while the stored session is checked, then opens Overview or
onboarding. A 401 triggers one shared token refresh; if it fails, the app signs out.

## 10. Admin dashboard

A Next.js backend-for-frontend. The browser only holds an encrypted, httpOnly session cookie.

```mermaid
flowchart LR
    Browser[Operator browser] --> Proxy[proxy.ts token refresh]
    Proxy --> Pages[Server Components and Actions]
    Pages --> DAL[dal.ts admin check]
    DAL --> BE[backend.ts adds keys and JWT]
    BE -->|HTTPS| API[FastAPI admin routes]
```

## 11. Deployment

```mermaid
flowchart TB
    Internet((Internet)) -->|HTTPS| Traefik[Traefik on Coolify]
    Traefik --> API[miravelt-backend]
    API --> Redis[(Redis)]
    Redis --> WS[Statements worker]
    Redis --> WP[Pipelines worker]
    Beat[Celery beat, one only] --> Redis
    API --> Mongo[(MongoDB)]
    WS --> Mongo
    WP --> Mongo
    API --> Milvus[(Milvus)]
    WS --> Milvus
    API --> Ollama[[Ollama]]
    WS --> Ollama
```

`docker-compose_local.yaml` runs the whole stack on one machine; `docker-compose_production.yaml`
runs the API and workers behind Traefik. Operator steps: [`HOMELAB_CHECKLIST.md`](../HOMELAB_CHECKLIST.md).
