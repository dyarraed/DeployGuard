# DeployGuard

DeployGuard is an order management API for the ESOF401 Software Deployment and Maintenance assignment, *From Code to Production*. It uses FastAPI, CPython 3.14.5, SQLite, and Docker Compose.

## API

| Method and path | Purpose |
|---|---|
| GET /orders | List orders with pagination |
| POST /orders | Create a pending order |
| GET /orders/{id} | Retrieve an order |
| PATCH /orders/{id} | Apply an allowed status transition |
| GET /health | Check application and database readiness |
| GET /metrics | Export Prometheus metrics |

Prices are stored as integer USD cents. The API returns a request ID for correlation with structured application logs.

## Build and run locally

From the project root, use Docker with Linux containers and Docker Compose:

```sh
docker buildx build --platform linux/amd64 --target runtime --load --tag deployguard:0.1.0 .
docker compose -f docker-compose.yml up -d --no-build --pull never --wait
```

Open [Swagger UI](http://127.0.0.1:8000/docs) or check [health](http://127.0.0.1:8000/health). Compose publishes the service on loopback. SQLite writes to /data/deployguard.db on a named volume. The launcher runs as a non-root user.

Use the following commands to inspect logs and stop the service while retaining its data:

```sh
docker compose -f docker-compose.yml logs api
docker compose -f docker-compose.yml stop api
```

## Run the Linux test suite

```sh
docker buildx build --platform linux/amd64 --target test --no-cache-filter test --progress plain --load --tag deployguard-test:0.1.0 .
```

The test target uses the pinned Python and uv images and installs the locked development dependencies. The runtime image copies its environment from the runtime dependency stage.

## Validation and observability

The recorded Windows suite passed 523 tests in 12.87 seconds. The fresh Linux test build passed 523 tests in 9.22 seconds. Both runs exited successfully with no reported warnings. Local Docker acceptance covered health, Swagger success and error responses, correlation with JSON logs and metrics, order persistence across container recreation, and graceful shutdown.

Metrics include an HTTP request counter and latency histogram with bounded labels. GitHub Actions, automated deployment, Prometheus scraping, and Grafana dashboards are planned. GHCR publication and monitoring alerts are planned improvements. Loki and Alloy are optional.

## Academic attribution

AI assisted with design, implementation, configuration guidance, verification, and documentation. The student reviewed the design, manually entered the Docker and Compose configurations with guidance, and personally performed Swagger acceptance requests. AI ran the Linux build and verified the container logs, metrics, persistence, and shutdown.
