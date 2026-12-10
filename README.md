<div align="center">

![Miravelt](/assets/banner.png)

**A financial analyst in your pocket.**

Miravelt turns a Google Pay statement PDF into a clear picture of where your money went: named
merchants, categories, recurring payments and plain-language signals, all computed from your own
transactions.

[Documentation](./docs/README.md) · [Low-level design](./docs/24-low-level-design.md) · [Architecture notes](./ARCHITECTURE.md) · [Design system](./DESIGN_SYSTEM.md)

</div>

---

## Architecture

```mermaid
flowchart LR
    App[Flutter app] -->|API key and JWT| API[FastAPI backend]
    Admin[Admin dashboard] -->|API key, admin key and JWT| API
    API --> Mongo[(MongoDB)]
    API -->|enqueue| Redis[(Redis)]
    Redis --> Workers[Celery workers]
    Beat[Celery beat] --> Redis
    Workers --> Mongo
    Workers --> Milvus[(Milvus)]
    Workers --> Ollama[[Ollama]]
    API --> Milvus
    API --> Ollama
```

| Part | Path | Role |
|---|---|---|
| Backend | repo root | FastAPI: auth, statement upload, analytics, explanations |
| Workers | `tasks/` | Celery: statement processing and scheduled pipelines |
| Mobile app | `frontend/` | Flutter client for end users |
| Admin dashboard | `admin-dashboard/` | Next.js backend-for-frontend for operators |

Three rules shape the system:

- **Grounded, never guessed.** The LLM only explains data that was retrieved; with no context it is
  not called at all.
- **"Unknown" is an honest answer.** Rules pick categories, and each transaction records how
  confident that choice was.
- **One home per responsibility.** Each concern (merchant resolution, trust state, scheduling) lives
  in exactly one place.

## Low-level design

```mermaid
flowchart TB
    R[Routers] --> STM[Statement pipeline]
    R --> ANA[Analytics]
    R --> RAG[RAG: retrieve, build, generate]
    STM --> ENG[Rule engine and merchant resolver]
    STM --> BEH[Behaviour features]
    STM --> INS[Insights]
    STM --> REPO[Repositories]
    ANA --> REPO
    RAG --> VEC[Embeddings]
    REPO --> Mongo[(MongoDB)]
    VEC --> Milvus[(Milvus)]
    RAG --> Ollama[[Ollama]]
    INS --> Ollama
```

Routers stay thin; rules live in engines and services; persistence goes through repositories.
Statement processing runs on a Celery queue, and the app polls the job until it completes.

The full set of diagrams is in [`docs/24-low-level-design.md`](./docs/24-low-level-design.md):

| Diagram | Shows |
|---|---|
| [Backend layers](./docs/24-low-level-design.md#1-backend-layers) | HTTP, domain and persistence layers |
| [Domain model](./docs/24-low-level-design.md#2-domain-model) | Core classes and relationships |
| [Data model](./docs/24-low-level-design.md#3-data-model-mongodb) | MongoDB collections |
| [Statement processing](./docs/24-low-level-design.md#4-statement-processing) | Upload, queue, worker and polling |
| [Authentication](./docs/24-low-level-design.md#5-authentication-and-sessions) | Sign-up, login and refresh rotation |
| [Grounded explanations](./docs/24-low-level-design.md#6-grounded-explanations-rag) | The RAG flow and its no-context guard |
| [State machines](./docs/24-low-level-design.md#7-state-machines) | Merchant trust and job status |
| [Background jobs](./docs/24-low-level-design.md#8-background-jobs) | The Celery schedule |
| [Mobile app](./docs/24-low-level-design.md#9-mobile-app), [Admin dashboard](./docs/24-low-level-design.md#10-admin-dashboard), [Deployment](./docs/24-low-level-design.md#11-deployment) | Client and infrastructure structure |

Setup, API reference and operations guides are in [`docs/`](./docs/README.md).
