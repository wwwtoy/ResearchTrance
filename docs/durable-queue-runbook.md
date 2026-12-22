# Durable research queue operations

## Prepare Docker and PostgreSQL

Run the examples from a Bash shell with Docker Engine or Docker Desktop in Linux-container mode, the Compose plugin, and Node.js with npm. Start in the root of this checkout. Phase F verified Python 3.12, PostgreSQL 16 with pgvector, Node.js 24 and Edge. The backend development image installs runtime and test dependencies.

```bash
docker version
docker compose version
docker build -t deepfield-backend-local ./backend
docker network create deepfield-local
export POSTGRES_PASSWORD="$(docker run --rm deepfield-backend-local python -c 'import secrets; print(secrets.token_hex(24))')"
docker run -d --name deepfield-local-db --network deepfield-local \
  --env POSTGRES_PASSWORD --env POSTGRES_USER=deepfield --env POSTGRES_DB=deepfield_local \
  pgvector/pgvector:pg16
```

Wait until the following command reports that PostgreSQL is accepting connections. The example publishes no database port. Containers on the private Docker network reach PostgreSQL at `deepfield-local-db:5432`.

```bash
docker exec deepfield-local-db pg_isready -h 127.0.0.1 -U deepfield -d deepfield_local
```

The PostgreSQL server image must provide pgvector. API startup runs `CREATE EXTENSION IF NOT EXISTS vector` in the application database before creating vector columns and queue tables. The local container’s bootstrap role can create the extension. For a managed or restricted database, have an administrator enable it in the target database before startup if the API role cannot create it. The API role still needs rights to initialize and update the application schema. Enable pgvector separately in each test database as shown below.

### Optional loopback port for host processes

Keep the default container command above when the database is only used by containers. If the API or Worker runs directly on the Docker host, use this variant **in place of** the `docker run` command above, after creating the network and setting `POSTGRES_PASSWORD`. The example uses host port 15432 and binds it to IPv4 loopback.

```bash
docker run -d --name deepfield-local-db --network deepfield-local \
  -p 127.0.0.1:15432:5432 \
  --env POSTGRES_PASSWORD --env POSTGRES_USER=deepfield --env POSTGRES_DB=deepfield_local \
  pgvector/pgvector:pg16
```

Use the same `pg_isready` check from the default setup. Containers on the `deepfield-local` network still connect to `deepfield-local-db:5432`. Processes on the Docker host connect to `127.0.0.1:15432`. Use an available loopback port and update the host URL if you choose a different port. Compose services continue to use `db:5432` for the Compose database.

## Run the application

### Compose

From the repository root, copy the environment template with `cp .env.example .env` when starting fresh. Set a stable `JWT_SECRET` for API restarts. For provider-backed runs, configure `ANTHROPIC_API_KEY` and `TAVILY_API_KEY`. `VOYAGE_API_KEY` is optional. Compose sets the API and Worker database URL to the same `db` service, overriding the file’s host URL.

The checked-in Compose configuration publishes PostgreSQL as `5432:5432`. Before starting it, use a local Compose configuration that removes the database port publication when only containers use it, or replaces it with `127.0.0.1:5432:5432` when host tools need it. App containers continue to use `db:5432`. The standalone database above already avoids host exposure.

```bash
docker compose up -d --build
curl --fail http://localhost:8000/health
# Run in a separate terminal after /health succeeds.
docker compose run --rm --no-deps backend python -m worker
```

Open the frontend at `http://localhost:5173`. The Compose startup command brings up the database, API and frontend. The additional command runs the Worker, which can be stopped independently.

### Separate host processes

For a host Python 3.12 environment, install the dependencies from `backend/` with `python -m pip install -r requirements.txt -r requirements-dev.txt`. Set `DATABASE_URL` in both process environments to the same reachable PostgreSQL database and schema. For the standalone container, use the [loopback variant](#optional-loopback-port-for-host-processes) and the following URL in both terminals, with the password generated during setup available as `POSTGRES_PASSWORD`.

```bash
export DATABASE_URL="postgresql://deepfield:${POSTGRES_PASSWORD}@127.0.0.1:15432/deepfield_local"
```

Set `JWT_SECRET` on the API, provider credentials in the process that uses them, and `ALLOWED_ORIGINS` on the API when the frontend is on a different origin. Set `VITE_API_URL` in the frontend environment.

```bash
# Terminal 1, from backend/
python -m uvicorn main:app --host 127.0.0.1 --port 8000

# Terminal 2, from backend/, after curl --fail http://127.0.0.1:8000/health succeeds
python -m worker
```

Server-credential `deep` queues Report and Task for the Worker. The API continues to execute `basic`, BYOK `deep`, and `chat` via FastAPI `BackgroundTasks`. The offline verification below runs with substitutes for provider services.

## Request and progress flow

```mermaid
flowchart LR
    UI["React saves #/report/ID"] -->|"POST /reports"| API["FastAPI"]
    API -->|"One transaction"| DB["PostgreSQL Report + Task"]
    DB -->|"Short claim transaction"| W["Independent Worker"]
    W -->|"execute_claim → run_pipeline → compiled graph.ainvoke"| G["LangGraph"]
    G -->|"Protected writes and AgentLog"| DB
    W -->|"Atomic terminal state"| DB
    UI -->|"Authenticated progress polling"| API
    API -->|"Read status and durable logs"| DB
    UI -->|"Authenticated final report"| API
```

The server sends the unchanged report ID and summary on HTTP 201. The browser restores that ID from the URL and reads its status, thread and log cursor from `GET /reports/{id}/progress`. Requests start immediately, continue every two seconds while active, and drain any remaining log pages on completion. Errors retry with bounded backoff. A forbidden or missing report stops polling. Unmounting cancels the pending timer and request. Once the report becomes terminal, the browser reads the normal report endpoint and renders its sections.

Queued logs come from PostgreSQL. Compatible basic, BYOK deep and chat runs also use the API's in-memory WebSocket feed. The browser offers `deepfield` and its signed JWT as subprotocol values. The API checks ownership and negotiates only `deepfield` before replaying events. Socket completion wakes HTTP polling, which remains authoritative.

Private report reads and writes, progress, and socket subscriptions check the report owner. A historical report with no owner uses the owning thread as a fallback. A report with neither owner is inaccessible through private endpoints. Links identify a report and grant no access. The existing shared graph explorer still represents aggregate research. The progress response contains no Task ID, lease ownership, lease token or provider credentials.

## Backend regression and frontend build

Use the private Docker network and database container from [setup](#prepare-docker-and-postgresql). Create a dedicated regression database. Tests create and drop per-case schemas and must be able to create schemas in this database.

```bash
docker exec deepfield-local-db createdb -U deepfield deepfield_regression_test
docker exec deepfield-local-db psql -v ON_ERROR_STOP=1 -U deepfield \
  -d deepfield_regression_test -c 'CREATE EXTENSION IF NOT EXISTS vector'
export DEEPFIELD_TEST_POSTGRES_URL="postgresql://deepfield:${POSTGRES_PASSWORD}@deepfield-local-db:5432/deepfield_regression_test"
docker run --rm --network deepfield-local --env DEEPFIELD_TEST_POSTGRES_URL \
  --env 'DATABASE_URL=sqlite+aiosqlite:///:memory:' \
  deepfield-backend-local python -m pytest -q -p no:cacheprovider
```

When `DEEPFIELD_TEST_POSTGRES_URL` is unset, tests using the PostgreSQL fixture are skipped. SQLite and other offline tests still run. Include PostgreSQL for full queue constraint, concurrency and process-level coverage.

```bash
cd frontend
npm ci
npm run build
```

## Offline browser acceptance

Run the database and container commands from the root of the checkout. Reuse the setup shell for `POSTGRES_PASSWORD`. The browser uses a separate disposable database with a name enforced by the harness. Create a fresh controls directory for each run. It must be bind-mountable by Docker and accessible to the host browser runner.

```bash
docker exec deepfield-local-db createdb -U deepfield deepfield_phase_e_browser_test
docker exec deepfield-local-db psql -v ON_ERROR_STOP=1 -U deepfield \
  -d deepfield_phase_e_browser_test -c 'CREATE EXTENSION IF NOT EXISTS vector'
controls="$(mktemp -d)"
printf 'Browser controls directory: %s\n' "$controls"

export DATABASE_URL="postgresql://deepfield:${POSTGRES_PASSWORD}@deepfield-local-db:5432/deepfield_phase_e_browser_test"
docker run -d --name deepfield-browser-test --network deepfield-local \
  -p 127.0.0.1:18880:8000 --env DATABASE_URL --env DEEPFIELD_BROWSER_CONTROLS=/controls \
  --mount "type=bind,source=${controls},target=/controls" \
  deepfield-backend-local python -m tests.stage_e_browser_harness
unset DATABASE_URL
curl --fail http://127.0.0.1:18880/health
```

The harness initializes the schema, starts the API and launches a separate Worker when Playwright signals it. It runs the compiled LangGraph with model, search and embedding substitutes. Wait for `/health` before running the browser test. If needed, inspect startup with `docker logs deepfield-browser-test`.

From `frontend/` in a separate terminal, run `npm ci` if dependencies are missing, then start Vite using the test API.

```bash
VITE_API_URL=http://127.0.0.1:18880 npm run dev -- --host 127.0.0.1 --port 18881 --strictPort
```

From `frontend/` in another terminal, install Playwright Chromium with `npx playwright install chromium`, or export `DEEPFIELD_BROWSER_EXECUTABLE` as the path to an installed Chromium-based browser such as Edge on the machine running Node. Set the controls path to the directory printed above.

```bash
export DEEPFIELD_BROWSER_APP_URL=http://127.0.0.1:18881
export DEEPFIELD_BROWSER_API_URL=http://127.0.0.1:18880
export DEEPFIELD_BROWSER_CONTROLS=/absolute/path/to/printed-controls-directory
npm run test:browser
```

After the run, stop Vite and remove the disposable harness and browser database. Keep the regression database separate. Use a new controls directory for the next run.

```bash
docker stop deepfield-browser-test
docker rm deepfield-browser-test
docker exec deepfield-local-db dropdb -U deepfield deepfield_phase_e_browser_test
```

See the [Phase F verification record](specs/durable-task-queue.md#116-phase-f-project-closeout) for the executed regression, build and Edge results.
