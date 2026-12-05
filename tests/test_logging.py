"""JSON logging privacy, response correlation, lifecycle, and isolation tests."""

import asyncio
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import io
import json
import logging
import math
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import pytest

from deployguard.api import get_repository
from deployguard.config import Settings
from deployguard.db import DatabaseBusy, PersistenceError
import deployguard.http as http
import deployguard.logging as app_logging
from deployguard.logging import (
    JsonFormatter, JsonStdoutHandler, complete_request, configure_logging, log_lifecycle,
)
from deployguard.main import create_app

ROOT = Path(__file__).resolve().parent.parent
SECRET = "synthetic-sensitive-value-never-log"
FIELDS = {
    "timestamp", "level", "service", "event", "request_id",
    "method", "route", "status_code", "duration_ms",
}


@pytest.fixture
def database_path() -> Iterator[Path]:
    base = (ROOT / ".tmp").resolve()
    base.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="logging-test-", dir=base) as directory:
        path = Path(directory).resolve()
        assert path.is_relative_to(base)
        yield path / "orders.db"


@pytest.fixture
def client(database_path: Path) -> Iterator[TestClient]:
    app = create_app(Settings(database_path=database_path, database_timeout_seconds=0.05))
    with TestClient(app, raise_server_exceptions=False) as connection:
        yield connection


def records(text: str) -> list[dict[str, Any]]:
    output = []
    for line in text.splitlines():
        record = json.loads(line)
        assert FIELDS <= set(record)
        assert set(record) <= FIELDS | {"error_code"}
        assert record["service"] == "deployguard"
        assert record["level"] in {"INFO", "WARNING", "ERROR"}
        assert record["timestamp"].endswith("Z")
        assert datetime.fromisoformat(record["timestamp"]).utcoffset().total_seconds() == 0
        assert SECRET not in line
        output.append(record)
    return output


def completions(text: str) -> list[dict[str, Any]]:
    return [record for record in records(text) if record["event"] == "request_completed"]


def create(client: TestClient) -> dict[str, Any]:
    response = client.post(
        "/orders", json={"product_code": "A", "quantity": 1, "unit_price_minor": 100}
    )
    assert response.status_code == 201
    return response.json()


@pytest.mark.parametrize(
    ("case", "status", "level", "code"),
    [
        ("list", 200, "INFO", None),
        ("create", 201, "INFO", None),
        ("redirect", 307, "INFO", None),
        ("missing", 404, "WARNING", "order_not_found"),
        ("method", 405, "WARNING", "method_not_allowed"),
        ("invalid", 422, "WARNING", "validation_error"),
        ("conflict", 409, "WARNING", "invalid_status_transition"),
        ("busy", 503, "ERROR", "database_busy"),
        ("persistence", 503, "ERROR", "database_unavailable"),
        ("unexpected", 500, "ERROR", "internal_error"),
    ],
)
def test_request_levels_correlation_and_one_completion(
    client: TestClient, capsys: pytest.CaptureFixture[str],
    case: str, status: int, level: str, code: str | None,
) -> None:
    identifier = create(client)["id"] if case == "conflict" else 999
    capsys.readouterr()
    if case in {"busy", "persistence", "unexpected"}:
        failure = {
            "busy": DatabaseBusy(SECRET), "persistence": PersistenceError(SECRET),
            "unexpected": RuntimeError(SECRET),
        }[case]

        def fail() -> Any:
            raise failure

        client.app.dependency_overrides[get_repository] = fail
        response = client.get("/orders")
    elif case == "list":
        response = client.get("/orders")
    elif case == "create":
        response = client.post("/orders", json={"product_code": "A", "quantity": 1, "unit_price_minor": 100})
    elif case == "redirect":
        response = client.get("/orders/", follow_redirects=False)
    elif case == "missing":
        response = client.get("/orders/999")
    elif case == "method":
        response = client.delete("/orders")
    elif case == "invalid":
        response = client.post("/orders", json={"quantity": SECRET})
    else:
        response = client.patch(f"/orders/{identifier}", json={"status": "completed"})
    captured = capsys.readouterr()
    entries = completions(captured.out)
    assert captured.err == ""
    assert response.status_code == status
    assert len(entries) == 1
    entry = entries[0]
    assert entry["level"] == level
    assert entry["status_code"] == response.status_code
    assert entry["request_id"] == response.headers["X-Request-ID"]
    assert str(UUID(entry["request_id"])) == entry["request_id"]
    assert math.isfinite(entry["duration_ms"]) and entry["duration_ms"] >= 0
    assert entry.get("error_code") == code
    if status >= 400:
        assert entry["request_id"] == response.json()["error"]["request_id"]


def test_response_validation_logs_one_safe_500(
    client: TestClient, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client.app.state.repository, "get", lambda identifier: {"id": SECRET})
    capsys.readouterr()
    response = client.get("/orders/1")
    entries = completions(capsys.readouterr().out)
    assert response.status_code == 500
    assert len(entries) == 1
    assert entries[0]["error_code"] == "internal_error"
    assert entries[0]["request_id"] == response.headers["X-Request-ID"]
    assert entries[0]["request_id"] == response.json()["error"]["request_id"]


def test_original_unexpected_exception_still_propagates(
    database_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    app = create_app(Settings(database_path=database_path))

    def fail() -> Any:
        raise RuntimeError(SECRET)

    app.dependency_overrides[get_repository] = fail
    with TestClient(app, raise_server_exceptions=True) as connection:
        capsys.readouterr()
        with pytest.raises(RuntimeError, match=SECRET):
            connection.get("/orders")
        entries = completions(capsys.readouterr().out)
        assert len(entries) == 1 and entries[0]["status_code"] == 500


def test_route_templates_and_unmatched_paths_never_log_raw_values(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    first = client.get("/orders/12345")
    second = client.get("/orders/67890")
    unknown = client.get("/" + SECRET)
    invalid = client.get("/orders/" + SECRET)
    entries = completions(capsys.readouterr().out)
    assert len(entries) == 4
    assert [entry["route"] for entry in entries] == [
        "/orders/{id}", "/orders/{id}", "unmatched", "/orders/{id}",
    ]
    assert len({entry["request_id"] for entry in entries}) == 4
    assert [first.status_code, second.status_code, unknown.status_code, invalid.status_code] == [404, 404, 404, 422]


@pytest.mark.parametrize("location", ["body", "query", "headers", "exception"])
def test_synthetic_secrets_never_enter_application_logs(
    client: TestClient, capsys: pytest.CaptureFixture[str], location: str
) -> None:
    capsys.readouterr()
    if location == "body":
        response = client.post("/orders", json={"product_code": SECRET, "quantity": 1, "unit_price_minor": 100})
    elif location == "query":
        response = client.get("/orders?unknown=" + SECRET)
    elif location == "headers":
        response = client.get("/orders", headers={
            "Authorization": "Bearer " + SECRET, "Cookie": "session=" + SECRET,
            "X-Request-ID": SECRET,
        })
    else:
        def fail() -> Any:
            raise PersistenceError(f"{SECRET} SELECT * FROM orders {ROOT}")
        client.app.dependency_overrides[get_repository] = fail
        response = client.get("/orders")
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    assert str(ROOT) not in captured.out
    assert "SELECT " not in captured.out
    entries = completions(captured.out)
    assert len(entries) == 1
    assert entries[0]["request_id"] == response.headers["X-Request-ID"]


def test_unknown_http_method_is_controlled(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    response = client.request("PRIVATE", "/orders")
    entries = completions(capsys.readouterr().out)
    assert response.status_code == 405
    assert len(entries) == 1 and entries[0]["method"] == "OTHER"


def test_health_success_is_quiet_but_failure_is_preserved(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert client.get("/health").status_code == 200
    assert completions(capsys.readouterr().out) == []
    client.app.state.settings.database_path.unlink()
    response = client.get("/health")
    entries = completions(capsys.readouterr().out)
    assert response.status_code == 503
    assert len(entries) == 1
    assert entries[0]["route"] == "/health" and entries[0]["level"] == "ERROR"


def test_health_rejected_method_is_visible_and_successful_metrics_are_quiet(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert client.post("/health").status_code == 405
    assert client.get("/metrics").status_code == 200
    entries = completions(capsys.readouterr().out)
    assert len(entries) == 1
    assert entries[0]["level"] == "WARNING"
    assert entries[0]["method"] == "POST"


def test_request_duration_uses_monotonic_clock(
    client: TestClient, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(http, "perf_counter_ns", lambda: 1_000_000)
    monkeypatch.setattr(app_logging, "perf_counter_ns", lambda: 4_250_000)
    capsys.readouterr()
    assert client.get("/orders").status_code == 200
    entry = completions(capsys.readouterr().out)[0]
    assert entry["duration_ms"] == 3.25


def test_successful_lifecycle_and_silent_factory(
    database_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    app = create_app(Settings(database_path=database_path))
    assert capsys.readouterr().out == ""
    with TestClient(app):
        entries = records(capsys.readouterr().out)
        assert [entry["event"] for entry in entries] == ["application_started"]
        assert app.state.repository is not None
    entries += records(capsys.readouterr().out)
    assert [entry["event"] for entry in entries] == ["application_started", "application_stopped"]
    for entry in entries:
        assert entry["level"] == "INFO"
        for field in ("request_id", "method", "route", "status_code", "duration_ms"):
            assert entry[field] is None


@pytest.mark.parametrize(
    ("failure", "code"),
    [(PersistenceError(SECRET), "database_unavailable"),
     (DatabaseBusy(SECRET), "database_busy"),
     (RuntimeError(SECRET), "startup_failed")],
)
def test_failed_startup_logs_without_exposing_or_swallowing_failure(
    database_path: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, failure: Exception, code: str,
) -> None:
    def fail(repository: Any) -> None:
        raise failure

    monkeypatch.setattr("deployguard.main.OrderRepository.initialize", fail)
    app = create_app(Settings(database_path=database_path))
    capsys.readouterr()
    with pytest.raises(type(failure), match=SECRET):
        with TestClient(app):
            pytest.fail("Startup should fail")
    captured = capsys.readouterr()
    entries = records(captured.out)
    assert captured.err == ""
    assert len(entries) == 1
    assert entries[0]["event"] == "application_startup_failed"
    assert entries[0]["level"] == "ERROR" and entries[0]["error_code"] == code
    assert app.state.repository is None
    assert not database_path.exists()


def test_repeated_and_independent_apps_reuse_handler_without_disabling_each_other(
    database_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    apps = [
        create_app(Settings(database_path=database_path)),
        create_app(Settings(database_path=database_path.parent / "second.db")),
    ]
    assert apps[0].state.application_logger is apps[1].state.application_logger
    logger = apps[0].state.application_logger
    for _ in range(5):
        assert create_app(Settings(database_path=database_path)).state.application_logger is logger
    assert len([handler for handler in logger.handlers if getattr(handler, "_deployguard_owned", False)]) == 1
    capsys.readouterr()
    with TestClient(apps[0]) as first:
        assert first.get("/orders").status_code == 200
        with TestClient(apps[1]) as second:
            assert second.get("/orders").status_code == 200
        assert first.get("/orders").status_code == 200
    entries = records(capsys.readouterr().out)
    assert sum(entry["event"] == "application_started" for entry in entries) == 2
    assert sum(entry["event"] == "application_stopped" for entry in entries) == 2
    requests = [entry for entry in entries if entry["event"] == "request_completed"]
    assert len(requests) == 3
    assert len({entry["request_id"] for entry in requests}) == 3


def test_root_and_server_loggers_remain_unchanged() -> None:
    names = ["", "uvicorn", "uvicorn.error", "uvicorn.access"]
    before = {
        name: (logging.getLogger(name).level, list(logging.getLogger(name).handlers), logging.getLogger(name).propagate)
        for name in names
    }
    logger = configure_logging()
    after = {
        name: (logging.getLogger(name).level, list(logging.getLogger(name).handlers), logging.getLogger(name).propagate)
        for name in names
    }
    assert before == after
    assert logger.propagate is False and logger.level == logging.INFO


def test_concurrent_configuration_keeps_one_handler() -> None:
    with ThreadPoolExecutor(max_workers=4) as executor:
        loggers = list(executor.map(lambda _: configure_logging(), range(12)))
    assert all(logger is loggers[0] for logger in loggers)
    assert len([h for h in loggers[0].handlers if getattr(h, "_deployguard_owned", False)]) == 1


def test_duplicate_owned_handler_is_removed(capsys: pytest.CaptureFixture[str]) -> None:
    logger = configure_logging()
    duplicate = JsonStdoutHandler()
    duplicate.setFormatter(JsonFormatter())
    logger.addHandler(duplicate)
    configure_logging()
    capsys.readouterr()
    log_lifecycle(logger, "application_started")
    assert len(records(capsys.readouterr().out)) == 1
    assert duplicate not in logger.handlers


def test_current_stdout_is_resolved_after_previous_stream_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logger = configure_logging()
    first, second = io.StringIO(), io.StringIO()
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", first)
        log_lifecycle(logger, "application_started")
        assert len(records(first.getvalue())) == 1
        first.close()
        patch.setattr(sys, "stdout", second)
        log_lifecycle(logger, "application_stopped")
    assert [entry["event"] for entry in records(second.getvalue())] == ["application_stopped"]


def test_formatter_ignores_messages_exceptions_and_arbitrary_extras() -> None:
    failure = RuntimeError(SECRET)
    record = logging.LogRecord(
        "deployguard.application", logging.ERROR, __file__, 1,
        SECRET + "\n%s", (SECRET,), (RuntimeError, failure, None),
    )
    record.event_fields = {
        "event": "request_completed",
        "request_id": str(uuid4()), "method": "GET", "route": "/orders",
        "status_code": 500, "duration_ms": 1.5, "error_code": "internal_error",
        "authorization": SECRET, "sql": SECRET, "message": SECRET,
    }
    line = JsonFormatter().format(record)
    assert "\n" not in line
    assert len(records(line)) == 1
    assert SECRET not in line and "authorization" not in line


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("event", SECRET + "\n", "application_event"),
        ("request_id", SECRET, None),
        ("method", SECRET, "OTHER"),
        ("route", SECRET + "\n", "unmatched"),
        ("status_code", True, None),
        ("status_code", 999, None),
        ("duration_ms", float("nan"), None),
        ("duration_ms", float("inf"), None),
        ("duration_ms", -1, None),
        ("error_code", SECRET, None),
    ],
)
def test_formatter_defensively_normalizes_fields(field: str, value: Any, expected: Any) -> None:
    record = logging.LogRecord("deployguard.application", logging.INFO, __file__, 1, "", (), None)
    record.event_fields = {field: value}
    result = records(JsonFormatter().format(record))[0]
    assert result.get(field) == expected


def test_normal_middleware_logs_only_after_final_send(
    capsys: pytest.CaptureFixture[str],
) -> None:
    logger = configure_logging()
    scope: dict[str, Any] = {
        "type": "http", "method": "GET", "path": "/" + SECRET,
        "query_string": SECRET.encode(), "headers": [],
        "app": SimpleNamespace(state=SimpleNamespace(application_logger=logger)),
        "route": SimpleNamespace(path="/orders/{id}"),
    }
    sent: list[dict[str, Any]] = []

    async def application(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"first", "more_body": True})
        assert capsys.readouterr().out == ""
        await send({"type": "http.response.body", "body": b"last", "more_body": False})

    async def send(message: dict[str, Any]) -> None:
        assert capsys.readouterr().out == ""
        sent.append(message)

    async def receive() -> dict[str, str]:
        return {"type": "http.disconnect"}

    capsys.readouterr()
    asyncio.run(http.RequestIdMiddleware(application)(scope, receive, send))
    entries = completions(capsys.readouterr().out)
    assert len(entries) == 1
    assert len(sent) == 3
    assert scope["state"]["_completion_logged"] is True


def test_pre_response_failure_is_not_logged_prematurely(capsys: pytest.CaptureFixture[str]) -> None:
    scope: dict[str, Any] = {"type": "http", "method": "GET", "state": {}}

    async def application(scope: Any, receive: Any, send: Any) -> None:
        raise RuntimeError(SECRET)

    async def receive() -> dict[str, str]:
        return {"type": "http.disconnect"}

    async def send(message: Any) -> None:
        pytest.fail("No response should have started")

    capsys.readouterr()
    with pytest.raises(RuntimeError, match=SECRET):
        asyncio.run(http.RequestIdMiddleware(application)(scope, receive, send))
    assert capsys.readouterr().out == ""
    assert scope["state"]["_completion_logged"] is False


def test_completion_guard_does_not_retry_or_duplicate(capsys: pytest.CaptureFixture[str]) -> None:
    logger = configure_logging()
    scope: dict[str, Any] = {
        "type": "http", "method": "GET",
        "route": SimpleNamespace(path="/orders"),
        "state": {"request_id": str(uuid4()), "_request_started_ns": 0},
    }
    capsys.readouterr()
    complete_request(logger, scope, 200)
    complete_request(logger, scope, 500)
    entries = completions(capsys.readouterr().out)
    assert len(entries) == 1 and entries[0]["status_code"] == 200


def test_successful_metrics_log_exclusion_policy(capsys: pytest.CaptureFixture[str]) -> None:
    scope: dict[str, Any] = {
        "type": "http", "method": "GET",
        "route": SimpleNamespace(path="/metrics"), "state": {},
    }
    capsys.readouterr()
    complete_request(configure_logging(), scope, 200)
    assert capsys.readouterr().out == ""
    assert scope["state"]["_completion_logged"] is True


class BrokenStream:
    def write(self, value: str) -> None:
        raise OSError(SECRET)

    def flush(self) -> None:
        raise OSError(SECRET)


@pytest.mark.parametrize("unexpected", [False, True])
def test_stdout_failure_does_not_change_response_or_leak_original_error(
    client: TestClient, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, unexpected: bool,
) -> None:
    if unexpected:
        def fail() -> Any:
            raise RuntimeError(SECRET)
        client.app.dependency_overrides[get_repository] = fail
    capsys.readouterr()
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", BrokenStream())
        response = client.get("/orders")
    captured = capsys.readouterr()
    assert response.status_code == (500 if unexpected else 200)
    assert captured.out == ""
    diagnostics = records(captured.err)
    assert len(diagnostics) == 1
    assert diagnostics[0]["event"] == "logging_output_failed"
    if unexpected:
        assert response.json()["error"]["code"] == "internal_error"


def test_both_output_stream_failures_do_not_escape(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", BrokenStream())
        patch.setattr(sys, "stderr", BrokenStream())
        response = client.get("/orders")
    assert response.status_code == 200


def test_formatter_failure_is_safely_reported_without_verbose_logging_debug(
    client: TestClient, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    logger = client.app.state.application_logger
    handler = next(h for h in logger.handlers if getattr(h, "_deployguard_owned", False))

    def fail(record: logging.LogRecord) -> str:
        raise RuntimeError(SECRET)

    capsys.readouterr()
    with monkeypatch.context() as patch:
        patch.setattr(handler, "format", fail)
        response = client.get("/orders")
    captured = capsys.readouterr()
    assert response.status_code == 200
    assert captured.out == ""
    assert "Logging error" not in captured.err
    assert records(captured.err)[0]["event"] == "logging_output_failed"


@pytest.mark.parametrize("break_stderr", [False, True])
def test_output_failure_does_not_mask_original_propagated_exception(
    database_path: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, break_stderr: bool,
) -> None:
    failure = RuntimeError(SECRET)
    app = create_app(Settings(database_path=database_path))

    def fail() -> Any:
        raise failure

    app.dependency_overrides[get_repository] = fail
    with TestClient(app, raise_server_exceptions=True) as connection:
        capsys.readouterr()
        with monkeypatch.context() as patch:
            patch.setattr(sys, "stdout", BrokenStream())
            if break_stderr:
                patch.setattr(sys, "stderr", BrokenStream())
            with pytest.raises(RuntimeError) as caught:
                connection.get("/orders")
        assert caught.value is failure
        captured = capsys.readouterr()
        assert SECRET not in captured.out + captured.err
        if break_stderr:
            assert captured.err == ""
        else:
            assert len(records(captured.err)) == 1


def test_broken_streams_do_not_prevent_lifespan_or_successful_requests(
    database_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(Settings(database_path=database_path))
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", BrokenStream())
        patch.setattr(sys, "stderr", BrokenStream())
        with TestClient(app) as connection:
            response = connection.get("/orders")
            ready = app.state.repository is not None
    assert ready
    assert response.status_code == 200
    assert app.state.repository is None
