# Deploying Deepfield

## Process layout

The web image serves the FastAPI API and bundled React frontend. Its default command starts `uvicorn main:app` on `0.0.0.0` using the configured `PORT` (default 8000). Start the API first and wait for `GET /health` to succeed after schema initialization.

- Server-credential `deep` writes Report and Task in one PostgreSQL transaction and returns HTTP 201. An independent process started with `python -m worker` claims and executes the Task. Run that command from `backend/` on a host, or from the image’s `/app` working directory with its default command overridden.
- `basic`, BYOK `deep`, and `chat` still run through FastAPI `BackgroundTasks` in the API process. These paths retain process-local WebSocket progress.

The API and Worker must connect to the same pgvector-enabled PostgreSQL database and application schema. Configure `DATABASE_URL` in each process, including any required TLS settings. The Worker needs server provider keys. The API also needs provider keys when it serves compatibility modes using server credentials. Keep `JWT_SECRET` stable on the API and across its instances.

The hosting examples below describe the web service and database. With those components alone, the API can accept queued requests and return 201, and those requests stay `pending` while no Worker is polling. Run a separate process on the chosen platform with the Worker command and database settings above. The included Render Blueprint and Fly configuration define the web service. Worker deployment on the listed platforms remains unverified.

For local Compose, check the database port binding before startup. The default `5432:5432` mapping publishes PostgreSQL on all host network interfaces. Make a local copy of `docker-compose.yml` named `compose.local.yaml` in the repository root. In that copy, remove the database port mapping if only containers need access, or replace it with `127.0.0.1:5432:5432` for access from the host. The API and Worker still reach PostgreSQL at `db:5432` inside the Compose network.

```bash
docker compose -f compose.local.yaml up -d --build
curl --fail http://localhost:8000/health
# Run in a separate terminal after /health succeeds.
docker compose -f compose.local.yaml run --rm --no-deps backend python -m worker
```

See the [queue runbook](docs/durable-queue-runbook.md) for local database isolation and offline acceptance.

- [Fly.io + Neon](#option-a--flyio--neon)
- [Render](#option-b--render)
- [Railway](#option-c--railway)

---

## Option A — Fly.io + Neon

This example pairs the root Docker image on Fly.io with PostgreSQL on Neon.

### 1. Database — Neon

1. Sign up at **[neon.tech](https://neon.tech)** → **Create project**.
2. On the project dashboard, copy the **connection string** — it looks like
   `postgresql://user:pass@ep-xxx.us-east-2.aws.neon.tech/neondb?sslmode=require`.
   Keep it for step 2. Verify pgvector availability and extension permissions for the selected database.

### 2. Web app — Fly.io

1. **Install flyctl** and sign in.
   ```bash
   curl -L https://fly.io/install.sh | sh      # macOS/Linux
   fly auth signup                             # or: fly auth login
   ```
2. From the repo root, create the app (the repo already has `fly.toml`):
   ```bash
   cd /path/to/deepfield
   fly apps create deepfield          # if the name is taken, pick another and
                                      # update `app = ...` in fly.toml
   ```
3. Set your provider keys, a stable `JWT_SECRET`, and the Neon URL through the platform’s secret settings. The example generates the initial JWT secret.
   ```bash
   fly secrets set \
     ANTHROPIC_API_KEY=sk-ant-... \
     TAVILY_API_KEY=tvly-... \
     VOYAGE_API_KEY=pa-... \
     JWT_SECRET=$(python3 -c "import secrets; print(secrets.token_urlsafe(48))") \
     DATABASE_URL="postgresql://...neon.tech/neondb?sslmode=require"
   ```
   (Omit `VOYAGE_API_KEY` to run without the graph.)
4. Before deploying, align `http_service.internal_port` in `fly.toml` with the web process’s `PORT`. The checked-in values are 8080 and 8000 respectively. Then deploy.
   ```bash
   fly deploy
   ```
5. Open the web service.
   ```bash
   fly open
   ```
   Verify `/health` and check the schema initialization logs. Configure the Worker separately before testing server-credential `deep`. View the web service logs with `fly logs`.

---

## Option B — Render

The checked-in [Render Blueprint](render.yaml) declares a Docker web service and a PostgreSQL database.

### Steps

1. Select the repository and branch containing the queue-enabled code.
2. Go to **[dashboard.render.com](https://dashboard.render.com)** → **New → Blueprint**.
3. **Connect the `deepfield` repo.** Render detects `render.yaml` and shows the
   plan: one web service + one Postgres.
4. It will prompt for the three secret env vars (marked `sync: false`). Paste:
   - `ANTHROPIC_API_KEY`
   - `TAVILY_API_KEY`
   - `VOYAGE_API_KEY` *(optional — leave blank to run without the graph)*
   `JWT_SECRET` is generated for you; `DATABASE_URL` is wired automatically.
5. Click **Apply**. Render builds the Docker image and creates the database.
   First boot initializes the schema. If the API role cannot enable pgvector, have a database administrator install the extension before startup.
6. Verify `/health` on the web service URL. Its bundled frontend uses the same origin. Configure the Worker separately before testing server-credential `deep`.

---

## Option C — Railway

1. **New Project → Deploy from GitHub repo** → `deepfield`.
2. Add a **Docker Image** service from `pgvector/pgvector:pg16` (⚠️ *not* the
   default Postgres — it lacks pgvector). Give it a volume at
   `/var/lib/postgresql/data` and `POSTGRES_USER/PASSWORD/DB`.
3. On the app service, set **Root Directory** empty (it builds the root
   `Dockerfile`, the same single-service image), generate a domain, and set the
   env vars below.
4. Deploy the web service and verify `/health`. Configure the Worker separately before testing server-credential `deep`.

---

## Environment variables

| Variable | Process | Purpose |
|---|---|---|
| `DATABASE_URL` | API and Worker | Required for deployment. Point both processes to the same PostgreSQL database and schema. |
| `ANTHROPIC_API_KEY`, `TAVILY_API_KEY` | Worker and API as applicable | Both are required to start the real Worker. Set the server keys needed by any compatible modes that execute in the API. |
| `VOYAGE_API_KEY` | Worker and API as applicable | Optional. Enables embedding-backed graph behavior in the process executing the pipeline. |
| `JWT_SECRET`, `DEEPFIELD_ENV` | API | Set `DEEPFIELD_ENV=production` and a stable `JWT_SECRET`. Generate a deployment secret with `python -c "import secrets; print(secrets.token_urlsafe(48))"`. |
| `ALLOWED_ORIGINS` | API | Set the frontend origin when serving the frontend separately. |
| `DEEPFIELD_FREE_DEEP_RUNS` | API | Monthly per-account run-count threshold for eligible plans, default 3. |
| `DEEPFIELD_GLOBAL_DAILY_DEEP_RUNS` | API | Global daily run-count threshold, default 50. A nonpositive value disables this check. |

---

## Usage checks and provider billing

The API applies its run-count checks to server-credential `deep`. The global threshold applies across accounts. `basic`, BYOK `deep`, and `chat` bypass these checks and may still incur provider charges. The API reads usage before inserting the new report. Concurrent requests can pass against the same count and exceed a threshold. Configure provider-side budgets, billing alerts and any enforced spend limits separately from these application settings.

To exempt an account from the per-account check, an operator can update its plan in PostgreSQL.
```sql
UPDATE users SET plan = 'pro' WHERE email = 'you@example.com';
```
The global daily check still applies to the account.

## Verification scope

The separate API and Worker were exercised with real PostgreSQL, a browser and service substitutes in the local acceptance environment. Production rollout, autoscaling, database failover and high-load behavior remain unverified. See the [acceptance record and risks](docs/specs/durable-task-queue.md#115-phase-f-project-closeout).
