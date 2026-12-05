"""Safe HTTP errors, correlation, and application-owned request completion logs."""

from collections.abc import Mapping
from time import perf_counter_ns
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from deployguard.db import DatabaseBusy, OrderNotFound, PersistenceError
from deployguard.orders import InvalidStatusTransition
from deployguard.logging import complete_request, log_metrics_failure


class ErrorInfo(BaseModel):
    code: str
    message: str
    request_id: str
    details: list[Any] = Field(default_factory=list)


class ErrorResponse(BaseModel):
    error: ErrorInfo



def complete_response(scope: Scope, status_code: int) -> None:
    """Keep logging and metric attempts independent, including outer 500 handling."""
    logger = scope["app"].state.application_logger
    complete_request(logger, scope, status_code)
    state = scope.setdefault("state", {})
    if state.get("_metrics_observed", False):
        return
    state["_metrics_observed"] = True
    metrics = getattr(scope["app"].state, "http_metrics", None)
    if metrics is None:
        return
    try:
        metrics.observe(scope, status_code)
    except Exception:
        # Neither observation nor its diagnostic may alter the HTTP result.
        try:
            log_metrics_failure(logger, scope, status_code)
        except Exception:
            pass


class RequestIdMiddleware:
    """Correlate requests and log once after a normal response body is sent."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = str(uuid4())
        state = scope.setdefault("state", {})
        state["request_id"] = request_id
        state["_request_started_ns"] = perf_counter_ns()
        state["_completion_logged"] = False
        state["_metrics_observed"] = False
        status_code: int | None = None

        async def send_with_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            await send(message)
            if (
                message["type"] == "http.response.body"
                and not message.get("more_body", False)
                and status_code is not None
            ):
                complete_response(scope, status_code)

        await self.app(scope, receive, send_with_id)


def _error_response(
    request: Request,
    status: int,
    code: str,
    message: str,
    *,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    request_id = getattr(request.state, "request_id", None)
    if request_id is None:
        request_id = str(uuid4())
        request.state.request_id = request_id
    request.state._log_error_code = code
    response_headers = dict(headers or {})
    # Headers are case-insensitive; remove any supplied spelling before setting ours.
    response_headers = {
        name: value for name, value in response_headers.items()
        if name.lower() != "x-request-id"
    }
    response_headers["X-Request-ID"] = request_id
    body = ErrorResponse(error=ErrorInfo(
        code=code, message=message, request_id=request_id
    ))
    return JSONResponse(
        status_code=status, content=body.model_dump(), headers=response_headers
    )


_DOMAIN_ERRORS: dict[type[Exception], tuple[int, str, str]] = {
    OrderNotFound: (404, "order_not_found", "Order not found."),
    InvalidStatusTransition: (
        409, "invalid_status_transition", "The requested status transition is not allowed."
    ),
    DatabaseBusy: (503, "database_busy", "The database is busy; try again later."),
    PersistenceError: (503, "database_unavailable", "The database is unavailable."),
}
_HTTP_ERRORS: dict[int, tuple[str, str]] = {
    404: ("not_found", "The requested resource was not found."),
    405: ("method_not_allowed", "The HTTP method is not allowed."),
    422: ("validation_error", "Request validation failed."),
    500: ("internal_error", "An internal server error occurred."),
    503: ("service_unavailable", "The service is unavailable."),
}


async def _domain_error(request: Request, error: Exception) -> JSONResponse:
    for error_type, (status, code, message) in _DOMAIN_ERRORS.items():
        if isinstance(error, error_type):
            return _error_response(request, status, code, message)
    return await _server_error(request, error)


async def _http_error(request: Request, error: HTTPException) -> JSONResponse:
    code, message = _HTTP_ERRORS.get(
        error.status_code, ("http_error", "The request could not be completed.")
    )
    return _error_response(
        request, error.status_code, code, message, headers=error.headers
    )


async def _validation_error(
    request: Request, error: RequestValidationError
) -> JSONResponse:
    # Never return error.errors(): it can contain input, arbitrary keys, and context.
    return _error_response(
        request, 422, "validation_error", "Request validation failed."
    )


async def _server_error(request: Request, error: Exception) -> JSONResponse:
    # ServerErrorMiddleware is outside our request middleware, so set the ID here too.
    response = _error_response(
        request, 500, "internal_error", "An internal server error occurred."
    )
    response.background = BackgroundTask(
        complete_response, request.scope, 500
    )
    return response


def install_error_handlers(app: FastAPI) -> None:
    for error_type in _DOMAIN_ERRORS:
        app.add_exception_handler(error_type, _domain_error)
    app.add_exception_handler(HTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(Exception, _server_error)


def endpoint_responses(
    success: int, errors: tuple[int, ...], *, location: bool = False
) -> dict[int, dict[str, Any]]:
    """Declare the same safe schemas and correlation headers used at runtime."""
    request_id = {
        "description": "Server-generated request correlation ID.",
        "schema": {"type": "string", "format": "uuid"},
    }
    responses: dict[int, dict[str, Any]] = {
        status: {
            "model": ErrorResponse,
            "headers": {"X-Request-ID": request_id},
        }
        for status in {405, 500, *errors}
    }
    responses[success] = {"headers": {"X-Request-ID": request_id}}
    if 405 in responses:
        responses[405]["headers"]["Allow"] = {
            "description": "Methods permitted for this resource.",
            "schema": {"type": "string"},
        }
    if location:
        responses[success]["headers"]["Location"] = {
            "description": "Relative URL of the created order.",
            "schema": {"type": "string"},
        }
    return responses
