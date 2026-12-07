# DeployGuard

DeployGuard is an order management application that demonstrates how to take an API from source code through testing, container packaging, release publication, deployment, and monitoring. The browser dashboard uses the same API that Prometheus monitors, so dashboard operations produce real metrics and application logs.

**Student:** DIYAR GBURI

**Course:** ESOF401 — Software Deployment and Maintenance

**Assignment:** From Code to Production

**Project type:** Individual project

## Architecture

```mermaid
flowchart LR
    Browser["Browser"] -->|"Dashboard and same-origin requests"| Nginx["Nginx · localhost:8080"]
    Nginx -->|"Docker network · api:8000"| API["FastAPI / Uvicorn"]
    API --> SQLite[("SQLite · named volume")]
    Prometheus -->|"Scrapes /metrics"| API
    Grafana -->|"Queries metrics"| Prometheus
    API --> Logs["Structured JSON logs · stdout"]
```

| Layer | Technology and purpose |
|---|---|
| Application | CPython 3.14.5, FastAPI, Uvicorn, and Pydantic for HTTP, validation, and OpenAPI |
| Persistence | Python's standard-library SQLite driver for transactional order storage |
| Frontend | HTML, CSS, JavaScript modules, and Nginx for the responsive dashboard and same-origin proxy |
| Dependencies and tests | `uv.lock`, Pytest, and HTTPX2 for reproducible dependencies and automated validation |
| Delivery | Docker, Buildx, Compose, GitHub Actions, and GHCR for Linux packaging, CI, and image distribution |
| Observability | Prometheus, Grafana, and structured JSON logs for metrics, alerts, and request correlation |

The frontend is a separate Compose project. It joins the existing `deployguard-observability_default` network and forwards API requests to `api:8000`, reusing the monitored API and its database.

## API and order lifecycle

| Method and path | Behavior |
|---|---|
| `GET /orders` | Lists orders with `limit` and `offset`. The default page size is 20 and the maximum is 100. |
| `POST /orders` | Creates a pending order. Returns `201 Created`, the order, and a relative `Location` header. |
| `GET /orders/{id}` | Returns the order or `404 Not Found`. |
| `PATCH /orders/{id}` | Changes the status. Returns `404` for a missing order or `409 Conflict` for a disallowed transition. |
| `GET /health` | Returns `200` when the API and database are ready or `503` when unavailable. |
| `GET /metrics` | Exposes Prometheus metrics. |
| `GET /docs` and `GET /openapi.json` | Provide Swagger UI and the OpenAPI schema. |

Example create request:

```json
{
  "product_code": "DEMO-ACCEPT-001",
  "quantity": 3,
  "unit_price_minor": 1250
}
```

Prices use integer USD cents. The server calculates the total, assigns the ID and UTC timestamps, and sets the initial status to `pending`. Create requests reject unexpected fields. PATCH accepts only `status`, for example `{"status":"confirmed"}`. Invalid input returns `422`.

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> confirmed
    pending --> cancelled
    confirmed --> completed
    confirmed --> cancelled
    completed --> [*]
    cancelled --> [*]
```

Completed and cancelled orders are terminal. Repeating the current status is allowed and leaves the update timestamp unchanged.

## Run locally with Docker

Install [Docker Desktop for Windows](https://docs.docker.com/desktop/setup/install/windows-install/), select the WSL 2 backend, and use Linux containers. The project was verified with `linux/amd64` images. Run these commands in PowerShell and keep the relevant localhost ports free.

```powershell
git clone https://github.com/dyarraed/DeployGuard.git
Set-Location DeployGuard
docker version
docker compose version
docker buildx version
```

### Full demonstration with the stable API image

The monitoring Compose file pins the API, Prometheus, and Grafana images by digest. Pull the images before startup because the services use `pull_policy: never`.

Set the Grafana administrator password in the current PowerShell session. The prompt hides keyboard input. Use a dedicated local password and keep it out of project files and shared output.

```powershell
$secret = Read-Host "Enter a local Grafana administrator password" -AsSecureString
$env:DEPLOYGUARD_GRAFANA_ADMIN_PASSWORD = [System.Net.NetworkCredential]::new("", $secret).Password
Remove-Variable secret

docker compose -f docker-compose.monitoring.yml pull --policy always
docker compose -f docker-compose.monitoring.yml up -d --no-build --pull never
docker compose -f docker-compose.monitoring.yml ps

docker compose -f docker-compose.frontend.yml build frontend
docker compose -f docker-compose.frontend.yml up -d --no-deps --no-build --pull never frontend
```

Run each step after the previous command succeeds. The frontend build fetches its pinned Nginx base image when needed. Keep the password variable available for commands that load the monitoring Compose file. An existing Grafana volume retains its account configuration.

| Component | Local URL |
|---|---|
| Order dashboard | [http://127.0.0.1:8080](http://127.0.0.1:8080) |
| Swagger UI through Nginx | [http://127.0.0.1:8080/docs](http://127.0.0.1:8080/docs) |
| Monitored API health | [http://127.0.0.1:8002/health](http://127.0.0.1:8002/health) |
| API metrics | [http://127.0.0.1:8002/metrics](http://127.0.0.1:8002/metrics) |
| Prometheus targets | [http://127.0.0.1:9090/targets](http://127.0.0.1:9090/targets) |
| Prometheus alerts | [http://127.0.0.1:9090/alerts](http://127.0.0.1:9090/alerts) |
| Grafana dashboard | [http://127.0.0.1:3000/d/deployguard-overview](http://127.0.0.1:3000/d/deployguard-overview) |

Sign in to Grafana with the local `admin` account. Grafana provisions the Prometheus data source and the **DeployGuard API Overview** dashboard from the repository configuration.

### Standalone API built from source

For a demonstration without monitoring, build the local runtime image and start the standalone Compose project. It uses a separate database volume.

```powershell
docker buildx build --platform linux/amd64 --target runtime --load --tag deployguard:0.1.0 .
docker compose -f docker-compose.yml up -d --no-build --pull never --wait
```

Open the [standalone Swagger UI](http://127.0.0.1:8000/docs) or check [standalone API health](http://127.0.0.1:8000/health). The `deployguard:0.1.0` name is the local build tag expected by this Compose file.

## Dashboard usage and verified behavior

Use **Create order** to submit a product code, quantity, and USD unit price. Select **View** for order details and available status changes. Search by order ID or product code, filter by status, or select **Refresh** to reload orders. The overview value includes completed orders only. Search, filters, and statistics use the loaded set, capped at 1,000 orders. The dashboard indicates when more orders may exist.

Manual browser acceptance covered creation, confirmation, completion, cancellation, search, filtering, invalid input, page refresh, and the visible mobile overview. The final demonstration had two real orders: one completed at **$37.50** and one cancelled at **$50.00**. Executing the deployed dashboard code against the live API verified **2 total orders**, **$37.50 completed order value**, **0 pending**, **0 confirmed**, **1 completed**, and **1 cancelled**. These figures describe the demonstration database. A fresh volume starts empty.

## Testing, CI/CD, and the stable release

The [verified CI run](https://github.com/dyarraed/DeployGuard/actions/runs/47714928258) completed all three jobs successfully:

1. **Build** validated Compose and built the locked Linux dependency stage.
2. **Test** ran the Linux suite. **523 tests passed in 9.47 seconds.**
3. **Package** built the runtime image and passed the temporary container API smoke test. A failed Test job prevents Package from running.

Run the Linux test target locally with a fresh test-stage execution:

```powershell
docker buildx build --platform linux/amd64 --target test --no-cache-filter test --progress plain --load --tag deployguard-test:0.1.0 .
```

The release workflow verifies published stable releases, packages and smoke-tests the runtime image, and transfers it as a checksummed artifact to the publish job. Only the publish job receives package write permission. It uses `GITHUB_TOKEN`, checks for existing tags before publication, and verifies that both published tags resolve to the same digest.

The [v0.1.1 stable release](https://github.com/dyarraed/DeployGuard/releases/tag/v0.1.1) publishes the API to `ghcr.io/dyarraed/deployguard`. The version tag `v0.1.1` and commit tag `21028117ec4b1b2f072ffd4c00f0bb0fff0f3a75` resolve to:

```text
sha256:36f2ffa64a1e8aa78196e5bbaeca70f99f4d896a049582eff5c7b2cb57b70f55
```

The published image was pulled by digest and passed local container acceptance. The dashboard is built separately from the repository. The CI smoke test uses a temporary deployment on a GitHub runner, and the full demonstration runs locally in Docker.

## Monitoring, alerts, and logs

Prometheus scrapes `api:8000/metrics` every 10 seconds, with a 5-second scrape timeout and a 10-second rule evaluation interval. Metrics are retained for seven days. The API exposes `deployguard_http_requests_total` and the `deployguard_http_request_duration_seconds` histogram with bounded labels such as HTTP method, normalized route, and status code. Prometheus uses `up` to track scrape availability.

Grafana provisions six panels: **HTTP Request Rate**, **HTTP Request Count**, **P95 Response Latency**, **Client Errors (4xx)**, **Server Errors (5xx)**, and **API Scrape Availability**. During frontend acceptance, Nginx and API logs recorded two successful creates and three successful status updates. Prometheus showed matching counters for `POST /orders` with `201` and `PATCH /orders/{id}` with `200`.

The minimum traffic thresholds use Prometheus `increase()` over a two-minute window. These are estimated request counts because Prometheus extrapolates from samples.

| Alert | Condition | Verification |
|---|---|---|
| `DeployGuardScrapeUnavailable` | Scrape target stays down for 30 seconds. | Live tested. Prometheus showed `DOWN`, then `PENDING` and `FIRING`. After restarting the isolated API, health returned `200`, the target returned `UP` with `up = 1`, and the alert cleared. |
| `DeployGuardHighServerErrorRatio` | More than 10% server errors over two minutes, with an estimated count of at least 10 order requests. The condition must persist for one minute. | Loaded and verified inactive after recovery. |
| `DeployGuardHighP95Latency` | Estimated p95 above 250 ms over two minutes, with an estimated count of at least 10 order requests. The condition must persist for one minute. | Loaded and verified inactive after recovery. |

View application logs with:

```powershell
docker compose -f docker-compose.monitoring.yml logs --tail 100 api
```

Application-owned JSON logs use INFO for successful requests and lifecycle events, WARNING for expected client failures, and ERROR for server failures. Request completion events include a normalized route, HTTP status, duration, and server-generated request ID. Match the response's `X-Request-ID` to `request_id` in the API log. API error bodies also include the ID. The frontend proxy was verified to preserve it, including on a `422` response.

## Security and operational limits

- Host ports are bound to `127.0.0.1`. The API runs as UID/GID `10001:10001`. Monitoring services drop Linux capabilities and disallow privilege escalation. Configuration mounts are read-only.
- Grafana disables anonymous access and self-signup. The administrator password is supplied at startup. Docker administrators can inspect container environment variables, so use a dedicated local password.
- The API returns safe error messages and excludes request bodies, credentials, and raw exception details from application-owned JSON logs. Nginx access logs are separate. Use demonstration data when collecting evidence.
- SQLite serves this single-instance demonstration. Public deployment would require authentication, TLS, backups, and a plan for availability and recovery.
- Only the scrape availability alert was exercised through firing and recovery. Centralized log collection and external alert delivery are outside the implemented scope.

## Safe shutdown

Stop the frontend first, then the monitoring project. These commands retain containers and named volumes for the next demonstration.

```powershell
docker compose -f docker-compose.frontend.yml stop frontend
docker compose -f docker-compose.monitoring.yml stop
Remove-Item Env:DEPLOYGUARD_GRAFANA_ADMIN_PASSWORD -ErrorAction SilentlyContinue
```

If you started the standalone API, stop it separately:

```powershell
docker compose -f docker-compose.yml stop api
```

Keep the named volumes to preserve SQLite orders, Prometheus history, and Grafana state. Avoid `down --volumes` and volume pruning when preserving evidence. Container recreation with the same named API volume was verified to preserve order data and timestamps.

## Individual contribution and AI assistance

This project was completed as an individual academic project by Diyar Gburi. The student actively participated in technical decisions, implementation, configuration, deployment, testing, and system verification. The student also performed live acceptance tests and collected project evidence.

AI tools assisted with code and configuration drafting, troubleshooting, automated testing, technical verification, and documentation.
