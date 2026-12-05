"""Application-owned JSON events; no root/server logger reconfiguration."""

from datetime import UTC, datetime
import json
import logging
import math
import sys
from threading import Lock
from time import perf_counter_ns
from typing import Any
from uuid import UUID

from starlette.types import Scope

_LOGGER_NAME = "deployguard.application"
_CONFIGURATION_LOCK = Lock()
_METHODS = frozenset({"GET", "POST", "PATCH", "PUT", "DELETE", "HEAD", "OPTIONS", "TRACE", "CONNECT"})
_ROUTES = frozenset({
    "/orders", "/orders/{id}", "/health", "/metrics",
    "/docs", "/docs/oauth2-redirect", "/openapi.json", "/redoc",
})
_EVENTS = frozenset({
    "request_completed", "application_started", "application_startup_failed",
    "application_stopped", "logging_output_failed", "metrics_observation_failed",
})
_ERROR_CODES = frozenset({
    "order_not_found", "not_found", "method_not_allowed", "invalid_status_transition",
    "validation_error", "database_busy", "database_unavailable", "service_unavailable",
    "internal_error", "http_error", "startup_failed", "logging_output_failed",
    "metrics_observation_failed",
})


def _json_event(level: int, event: Any, fields: dict[str, Any]) -> str:
    """Build only allowlisted primitive fields, never messages or exception details."""
    request_id = fields.get("request_id")
    if type(request_id) is str:
        try:
            request_id = str(UUID(request_id))
        except ValueError:
            request_id = None
    else:
        request_id = None
    method = fields.get("method")
    method = method if type(method) is str and method in _METHODS else (
        None if method is None else "OTHER"
    )
    route = fields.get("route")
    route = route if type(route) is str and route in _ROUTES else (
        None if route is None else "unmatched"
    )
    status = fields.get("status_code")
    if type(status) is not int or not 100 <= status <= 599:
        status = None
    duration = fields.get("duration_ms")
    if (
        type(duration) not in (int, float)
        or not math.isfinite(duration)
        or duration < 0
    ):
        duration = None
    payload: dict[str, Any] = {
        "timestamp": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "level": "ERROR" if level >= logging.ERROR else (
            "WARNING" if level >= logging.WARNING else "INFO"
        ),
        "service": "deployguard",
        "event": event if type(event) is str and event in _EVENTS else "application_event",
        "request_id": request_id,
        "method": method,
        "route": route,
        "status_code": status,
        "duration_ms": duration,
    }
    error_code = fields.get("error_code")
    if type(error_code) is str and error_code in _ERROR_CODES:
        payload["error_code"] = error_code
    return json.dumps(payload, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


class JsonFormatter(logging.Formatter):
    """Ignore arbitrary LogRecord messages, arguments, extras, and exception text."""

    def format(self, record: logging.LogRecord) -> str:
        fields = getattr(record, "event_fields", {})
        if type(fields) is not dict:
            fields = {}
        return _json_event(record.levelno, fields.get("event"), fields)


class JsonStdoutHandler(logging.Handler):
    """Resolve stdout at emit time so repeated test captures never retain old streams."""

    _deployguard_owned = True

    def emit(self, record: logging.LogRecord) -> None:
        try:
            sys.stdout.write(self.format(record) + "\n")
            sys.stdout.flush()
        except Exception:
            # Do not call handleError: its debug output can reveal the original record.
            try:
                diagnostic = _json_event(
                    logging.ERROR, "logging_output_failed",
                    {"error_code": "logging_output_failed"},
                )
                sys.stderr.write(diagnostic + "\n")
                sys.stderr.flush()
            except Exception:
                # Neither output failure may change the HTTP result or original error.
                pass


def configure_logging() -> logging.Logger:
    """Reuse one application handler; never change root or Uvicorn loggers."""
    with _CONFIGURATION_LOCK:
        logger = logging.getLogger(_LOGGER_NAME)
        owned = [
            handler for handler in logger.handlers
            if getattr(handler, "_deployguard_owned", False)
        ]
        if not owned:
            handler = JsonStdoutHandler()
            handler.setFormatter(JsonFormatter())
            logger.addHandler(handler)
        else:
            # Keep configuration idempotent if an owned handler was added twice.
            for duplicate in owned[1:]:
                logger.removeHandler(duplicate)
                duplicate.close()
        logger.setLevel(logging.INFO)
        logger.disabled = False
        logger.propagate = False
        return logger


def log_lifecycle(
    logger: logging.Logger, event: str, *, error_code: str | None = None
) -> None:
    level = logging.ERROR if event == "application_startup_failed" else logging.INFO
    logger.log(level, "", extra={"event_fields": {
        "event": event, "error_code": error_code,
    }})



def normalized_method(value: Any) -> str:
    return value if type(value) is str and value in _METHODS else "OTHER"


def normalized_route(scope: Scope) -> str:
    value = getattr(scope.get("route"), "path", None)
    if type(value) is str and value in _ROUTES:
        return value
    # Starlette's documentation Route omits route metadata on method rejection.
    # Emit only a fixed allowlisted name, never an arbitrary request path.
    path = scope.get("path")
    for known in ("/docs", "/docs/oauth2-redirect", "/openapi.json", "/redoc"):
        if path == known:
            return known
    return "unmatched"


def elapsed_seconds(scope: Scope) -> float | None:
    state = scope.setdefault("state", {})
    if type(state.get("_request_finished_ns")) is not int:
        state["_request_finished_ns"] = perf_counter_ns()
    started = state.get("_request_started_ns")
    if type(started) is not int:
        return None
    return max(0, state["_request_finished_ns"] - started) / 1_000_000_000


def log_metrics_failure(logger: logging.Logger, scope: Scope, status_code: int) -> None:
    logger.error("", extra={"event_fields": {
        "event": "metrics_observation_failed",
        "request_id": scope.get("state", {}).get("request_id"),
        "method": normalized_method(scope.get("method")),
        "route": normalized_route(scope),
        "status_code": status_code,
        "error_code": "metrics_observation_failed",
    }})


def complete_request(logger: logging.Logger, scope: Scope, status_code: int) -> None:
    """Make at most one completion emission attempt after the ASGI body is sent."""
    state = scope.setdefault("state", {})
    if state.get("_completion_logged", False):
        return
    state["_completion_logged"] = True
    duration_seconds = elapsed_seconds(scope)
    route = normalized_route(scope)
    method = normalized_method(scope.get("method"))
    if method == "GET" and route in {"/health", "/metrics"} and 200 <= status_code < 300:
        return
    duration = (
        round(duration_seconds * 1000, 3)
        if duration_seconds is not None else None
    )
    level = logging.ERROR if status_code >= 500 else (
        logging.WARNING if status_code >= 400 else logging.INFO
    )
    logger.log(level, "", extra={"event_fields": {
        "event": "request_completed",
        "request_id": state.get("request_id"),
        "method": method,
        "route": route,
        "status_code": status_code,
        "duration_ms": duration,
        "error_code": state.get("_log_error_code"),
    }})
