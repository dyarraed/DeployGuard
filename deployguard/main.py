"""Side-effect-free application factory; persistence starts only during lifespan."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from starlette.concurrency import run_in_threadpool

from deployguard.api import router
from deployguard.config import Settings
from deployguard.db import DatabaseBusy, OrderRepository, PersistenceError
from deployguard.logging import configure_logging, log_lifecycle
from deployguard.http import RequestIdMiddleware, install_error_handlers
from deployguard.metrics import HttpMetrics


def create_app(settings: Settings | None = None) -> FastAPI:
    """Construct an independently configured app without opening its database."""
    selected = settings if settings is not None else Settings.from_env()
    logger = configure_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            repository = OrderRepository(
                selected.database_path,
                timeout_seconds=selected.database_timeout_seconds,
            )
            await run_in_threadpool(repository.initialize)
        except Exception as error:
            code = "database_busy" if isinstance(error, DatabaseBusy) else (
                "database_unavailable" if isinstance(error, PersistenceError) else "startup_failed"
            )
            log_lifecycle(logger, "application_startup_failed", error_code=code)
            raise
        app.state.repository = repository
        log_lifecycle(logger, "application_started")
        try:
            yield
        finally:
            # Repository methods own all connections; shutdown never deletes data.
            app.state.repository = None
            log_lifecycle(logger, "application_stopped")

    app = FastAPI(
        title="DeployGuard Order Management API",
        version="0.1.0",
        description=(
            "A small single-item Order Management API for ESOF401. "
            "Prices are integer USD cents. JSON logs and Prometheus HTTP metrics are available."
        ),
        debug=False,
        lifespan=lifespan,
        openapi_tags=[
            {"name": "Orders", "description": "Create, inspect, and transition orders."},
            {"name": "Health", "description": "Basic application/database readiness."},
            {"name": "Monitoring", "description": "Per-process HTTP metrics, separate from database health."},
        ],
    )
    app.state.http_metrics = HttpMetrics()
    app.state.application_logger = logger
    app.state.settings = selected
    app.state.repository = None
    app.add_middleware(RequestIdMiddleware)
    install_error_handlers(app)
    app.include_router(router)
    return app
