# Deepfield

This checkout extends [Shrish Kapoor’s upstream Deepfield](https://github.com/shrish186/deepfield/tree/2015debb252e4000efdb95e85a8c0c61fb3af1b0) with the PostgreSQL task queue and browser progress described below.

**An AI deep-research engine that reads the web, cross-references what it finds, and surfaces where the sources *disagree* — then remembers it all in a knowledge graph that gets smarter with every question.**

Most AI search tools give you one confident answer and throw away their work. Deepfield treats research as a multi-stage agent pipeline and **persists the structured result**. Deep research with embeddings enabled can contribute evidence to the shared disagreement graph.

<p align="center">
  <img src="docs/hero.png" alt="Deepfield landing" width="800">
</p>

<p align="center">
  <em>Built with</em><br>
  <img alt="Python" src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white">
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-async-009688?logo=fastapi&logoColor=white">
  <img alt="LangGraph" src="https://img.shields.io/badge/LangGraph-pipeline-1C3C3C">
  <img alt="PostgreSQL" src="https://img.shields.io/badge/PostgreSQL-pgvector-4169E1?logo=postgresql&logoColor=white">
  <img alt="React" src="https://img.shields.io/badge/React-Vite-61DAFB?logo=react&logoColor=black">
  <img alt="Docker" src="https://img.shields.io/badge/Docker-compose-2496ED?logo=docker&logoColor=white">
</p>

---

## What makes it different

Run the same question into a normal LLM twice and you get two disconnected, throwaway answers. Deepfield instead:

- **Reads deeply, in parallel.** A fan-out layer reads each source in full and extracts atomic, checkable claims — not a one-shot summary.
- **Cross-references claims.** Semantically identical claims from different sources are clustered, so you see how much independent support an assertion actually has.
- **Surfaces disagreement instead of hiding it.** When sources contradict, Deepfield records the conflict and shows you both sides — the opposite of a single confident answer.
- **Compounds over time.** Deep reports with embeddings enabled can contribute to a persistent **disagreement graph** (Postgres + `pgvector`). New claims are deduplicated by embedding similarity and *merged* into existing nodes; contradictions become edges whose strength grows each time an independent report surfaces them. The more you use it, the more it knows before you even ask.

<p align="center">
  <img src="docs/report.png" alt="A Deepfield report with conflicts and sources" width="800">
</p>

<p align="center">
  <img src="docs/graph.png" alt="The cross-report disagreement graph explorer" width="800">
</p>

---

## Architecture

Server-credential `deep` research creates a Report and Task in one PostgreSQL transaction. A separate Worker claims the Task and invokes the compiled LangGraph. The browser resumes by report ID and reads status and saved agent logs over HTTP. `basic`, BYOK `deep`, and `chat` keep their original FastAPI `BackgroundTasks` execution within the API process.

```
                          ┌─────────────────────────────────────────────┐
   query ──▶  recall  ──▶ search ──▶ read (parallel) ──▶ cross-reference │
              (graph)                  per-source            (cluster)    │
                                       claims                             │
                          │                                              │
                          ▼                                              ▼
                    prior-knowledge                              conflict detection
                    injection                                    (contradictions)
                          │                                              │
                          ▼                                              ▼
                       synthesis  ◀────  graph writer (persist claims + edges)
                          │
                          ▼
                  persisted report ──▶  React UI (status and agent activity)
```

- **Backend** — FastAPI (fully async) + SQLAlchemy 2.0 over Postgres (`asyncpg`).
- **Agents** — a layered pipeline (`backend/agents/layer*.py`) orchestrated by LangGraph (`backend/pipeline/graph.py`). Web + academic source connectors (arXiv / Semantic Scholar / PubMed), credibility scoring, and claim extraction.
- **Knowledge graph** — `canonical_claims` (with 1024-dim embeddings + ANN index), `claim_evidence`, and `claim_links` (contradiction edges). Deduplication via Voyage embeddings + pgvector cosine similarity.
- **Progress** — Polling reads durable status and agent logs. Basic, BYOK deep, and chat also retain an authenticated in-process WebSocket feed.
- **Auth and usage checks** use JWT and bcrypt for account access. The API checks applicable monthly per-account and global daily run counts before accepting server-credential `deep` requests. The count and insert are separate operations, so concurrent requests can exceed those thresholds. Configure billing controls and alerts with the providers separately.
- **Performance** — Prompt caching reuses the shared per-source system prompt where supported, and a token bucket limits request rate.
- **Frontend** — React + Vite + Tailwind, hash-routed, with a live agent feed, report view, and a read-only graph explorer.

**Fail-soft by design:** research can complete without graph contributions when Voyage credentials are unset or the embedding service is unavailable.

---

## Tech stack

| Layer | Tools |
|---|---|
| Backend | Python, FastAPI, async SQLAlchemy 2.0, LangGraph, WebSockets |
| Database | PostgreSQL + pgvector |
| AI | Anthropic Claude (pipeline + synthesis), Voyage embeddings, prompt caching |
| Sources | Tavily web search, arXiv, Semantic Scholar, PubMed |
| Auth | JWT, bcrypt |
| Frontend | React, Vite, Tailwind CSS, react-markdown |
| Infra | Docker, Docker Compose |
| Tests | pytest for backend regression with SQLite and PostgreSQL, plus Playwright for browser acceptance |

---

## Quickstart

> Requires Docker + Docker Compose. For a fresh local setup, follow the [database binding guidance](docs/durable-queue-runbook.md#compose) before starting Compose.

```bash
# From the root of this queue-enabled checkout, prepare local settings
cp .env.example .env
#   edit .env and add your keys:
#     ANTHROPIC_API_KEY   (required)
#     TAVILY_API_KEY      (required — web search)
#     VOYAGE_API_KEY      (optional — enables the disagreement graph; omit to run without it)
#     JWT_SECRET          (recommended — stable login sessions across restarts)

# Start PostgreSQL, API and frontend
docker compose up -d --build
# Once curl --fail http://localhost:8000/health succeeds, run this in another terminal
docker compose run --rm --no-deps backend python -m worker

# Open the app
#   Frontend  →  http://localhost:5173
#   API docs  →  http://localhost:8000/docs
```

The API initializes the schema on startup, including the Task table and queue indexes. Compose gives the API and the Worker the same PostgreSQL `DATABASE_URL` through the `backend` service. Keep the API’s `JWT_SECRET` stable to preserve browser sessions across restarts. A Web service running alone can accept queued requests, which remain `pending` until a Worker claims them. See the [queue runbook](docs/durable-queue-runbook.md) for safe local database binding and credential-free acceptance.

---

## Selected API

Interactive docs at `/docs`. A few of the endpoints:

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/auth/signup`, `/auth/login` | Account creation / login (JWT) |
| `POST` | `/reports` | Start a research run (deep or basic) |
| `GET` | `/reports/{id}` | Owned report status and sections |
| `GET` | `/reports/{id}/progress` | Owned report status and cursor-based durable agent logs |
| `GET` | `/reports/{id}/citations` | Export citations (APA / MLA / BibTeX) |
| `GET` | `/usage` | Remaining monthly deep-run allowance |
| `GET` | `/graph/disagreements` | Top contested claims across all reports |
| `GET` | `/graph/claims/{id}` | A claim, its evidence, and its evolution over time |
| `WS` | `/ws/reports/{id}` | Authenticated live progress for runs executed in the API process |

---

## Project structure

```
backend/
  agents/        # layered research pipeline + embeddings, credibility, graph store
  pipeline/      # LangGraph wiring (deep), plus basic + chat modes
  api/           # FastAPI routes, auth, websocket
  db/            # SQLAlchemy models, schema initialization and queue transactions
  worker.py      # independent queue consumer
  tests/         # pytest suites
frontend/
  src/components # React UI (agent feed, report view, graph explorer, auth)
  src/hooks      # auth, WebSocket and progress polling hooks
docker-compose.yml
```

---

## Running tests

```bash
cd backend
python -m pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q -p no:cacheprovider
```

Set `DEEPFIELD_TEST_POSTGRES_URL` to a dedicated pgvector-enabled test database before running the full backend suite. PostgreSQL cases are skipped when it is unset. From `frontend/`, use `npm ci` and `npm run build`. For `npm run test:browser`, follow the [isolated browser setup](docs/durable-queue-runbook.md#offline-browser-acceptance). The Spec records the [Phase F regression evidence](docs/specs/durable-task-queue.md#115-phase-f-project-closeout).

---

## Deploying

See [deployment instructions](DEPLOY.md) for the web image, PostgreSQL and the separate Worker process. The existing hosted examples configure the web service. A queue-enabled deployment also needs a Worker using the same database. Hosted rollout for this modification remains unverified.

---

## Status & roadmap

This is a working, end-to-end build. Known next steps:

- **Scale** — server-credential deep research uses the PostgreSQL worker queue. Graph write throughput and polling load have not been benchmarked.
- **Evaluation** — the claim-merge similarity threshold is a tuned constant; precision/recall evaluation is planned.
- **Monetization** — application-side usage checks are in place. A paid tier remains a future option.

---

## Self-hosting

Use the [local quickstart](#quickstart) to start Compose and the separate Worker. For a hosted setup, use the [web service examples](DEPLOY.md) and provision a Worker separately. Provider calls are billed to the credentials used for the request. BYOK `deep` uses the supplied credentials and bypasses the shared server-credential deep run checks.

## License

[MIT](LICENSE) © 2026 Shrish Kapoor. Use it, fork it, build on it.

## Note

Deepfield generates AI-assisted research and can be wrong. It's a tool for accelerating and structuring research — verify anything important against the cited primary sources.

---

<p align="center"><sub>Built by <a href="https://github.com/shrish186">Shrish Kapoor</a></sub></p>
