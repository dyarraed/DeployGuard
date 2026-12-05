"""In-process HTTP metrics: contracts, bounded labels, failures, and isolation."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY
from prometheus_client.parser import text_string_to_metric_families
import pytest

from deployguard.api import get_repository
from deployguard.config import Settings
from deployguard.db import DatabaseBusy, PersistenceError
import deployguard.http as http
import deployguard.logging as app_logging
from deployguard.main import create_app
from deployguard.metrics import DURATION_BUCKETS, HttpMetrics

ROOT = Path(__file__).resolve().parent.parent
SECRET = "synthetic-secret-metrics-must-not-export"
COUNTER = "deployguard_http_requests_total"
DURATION = "deployguard_http_request_duration_seconds"
PAYLOAD = {"product_code": "BOOK", "quantity": 2, "unit_price_minor": 100}


@pytest.fixture
def database_path() -> Iterator[Path]:
    base = (ROOT / ".tmp").resolve()
    base.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="metrics-test-", dir=base) as directory:
        path = Path(directory).resolve()
        assert path.is_relative_to(base)
        yield path / "orders.db"


@pytest.fixture
def client(database_path: Path) -> Iterator[TestClient]:
    app = create_app(Settings(database_path=database_path, database_timeout_seconds=0.05))
    with TestClient(app, raise_server_exceptions=False) as connection:
        yield connection


def scope_for(metrics: HttpMetrics, *, method: str = "GET", route: str = "/orders",
              **state: Any) -> dict[str, Any]:
    return {
        "type": "http", "method": method, "path": "/orders/918273",
        "query_string": SECRET.encode(),
        "route": SimpleNamespace(path=route),
        "app": SimpleNamespace(state=SimpleNamespace(
            application_logger=app_logging.configure_logging(), http_metrics=metrics,
        )),
        "state": {"_request_started_ns": 1_000_000,
                  "_request_finished_ns": 4_250_000, **state},
    }


def count(metrics: HttpMetrics, method: str, route: str, status: int) -> float | None:
    return metrics.registry.get_sample_value(
        COUNTER, {"method": method, "route": route, "status_code": str(status)}
    )


def histogram(metrics: HttpMetrics, suffix: str, method: str = "GET",
              route: str = "/orders") -> float | None:
    return metrics.registry.get_sample_value(
        DURATION + suffix, {"method": method, "route": route}
    )


def completion_records(text: str) -> list[dict[str, Any]]:
    return [event for line in text.splitlines()
            if (event := json.loads(line))["event"] == "request_completed"]


def test_exposition_content_type_and_missing_series(client: TestClient) -> None:
    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"] == CONTENT_TYPE_LATEST
    assert response.headers["X-Request-ID"]
    families = list(text_string_to_metric_families(response.text))
    assert {family.type for family in families} == {"counter", "histogram"}
    assert not [sample for family in families for sample in family.samples]
    assert count(client.app.state.http_metrics, "GET", "/orders", 200) is None
    assert "process_" not in response.text
    assert "python_" not in response.text
    assert "deployguard_up" not in response.text


def test_successful_scrapes_do_not_count_themselves(client: TestClient) -> None:
    assert client.get("/orders").status_code == 200
    before = client.get("/metrics").content
    for _ in range(4):
        assert client.get("/metrics").content == before
    metrics = client.app.state.http_metrics
    assert count(metrics, "GET", "/orders", 200) == 1
    assert count(metrics, "GET", "/metrics", 200) is None
    assert histogram(metrics, "_count") == 1


@pytest.mark.parametrize("path", [
    "/health", "/metrics", "/docs", "/docs/oauth2-redirect", "/openapi.json", "/redoc",
])
def test_successful_operational_requests_excluded(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 200
    metrics = client.app.state.http_metrics
    assert count(metrics, "GET", path, 200) is None
    assert histogram(metrics, "_count", route=path) is None


@pytest.mark.parametrize("path", ["/health", "/metrics", "/docs", "/openapi.json", "/redoc"])
def test_failed_operational_methods_retained(client: TestClient, path: str) -> None:
    response = client.post(path)
    assert response.status_code == 405
    assert "GET" in response.headers["Allow"]
    metrics = client.app.state.http_metrics
    assert count(metrics, "POST", path, 405) == 1
    assert histogram(metrics, "_count", "POST", path) == 1


@pytest.mark.parametrize(("case", "status", "method", "route"), [
    ("list", 200, "GET", "/orders"),
    ("create", 201, "POST", "/orders"),
    ("get", 200, "GET", "/orders/{id}"),
    ("patch", 200, "PATCH", "/orders/{id}"),
    ("missing", 404, "GET", "/orders/{id}"),
    ("unmatched", 404, "GET", "unmatched"),
    ("method", 405, "DELETE", "/orders"),
    ("invalid", 422, "POST", "/orders"),
    ("conflict", 409, "PATCH", "/orders/{id}"),
    ("busy", 503, "GET", "/orders"),
    ("persistence", 503, "GET", "/orders"),
    ("unexpected", 500, "GET", "/orders"),
    ("response_validation", 500, "GET", "/orders"),
])
def test_http_completion_counts_once(
    client: TestClient, capsys: pytest.CaptureFixture[str],
    case: str, status: int, method: str, route: str,
) -> None:
    identifier = 999
    if case in {"get", "patch", "conflict"}:
        identifier = client.post("/orders", json=PAYLOAD).json()["id"]
    if case in {"busy", "persistence", "unexpected"}:
        error = {"busy": DatabaseBusy, "persistence": PersistenceError,
                 "unexpected": RuntimeError}[case](SECRET)

        def fail() -> Any:
            raise error

        client.app.dependency_overrides[get_repository] = fail
    elif case == "response_validation":
        client.app.dependency_overrides[get_repository] = lambda: SimpleNamespace(
            list_orders=lambda **kwargs: [SECRET]
        )
    capsys.readouterr()
    response = {
        "list": lambda: client.get("/orders"),
        "create": lambda: client.post("/orders", json=PAYLOAD),
        "get": lambda: client.get(f"/orders/{identifier}"),
        "patch": lambda: client.patch(f"/orders/{identifier}", json={"status": "confirmed"}),
        "missing": lambda: client.get("/orders/999"),
        "unmatched": lambda: client.get("/unknown/" + SECRET),
        "method": lambda: client.delete("/orders"),
        "invalid": lambda: client.post("/orders", json={"quantity": SECRET}),
        "conflict": lambda: client.patch(f"/orders/{identifier}", json={"status": "completed"}),
        "busy": lambda: client.get("/orders"),
        "persistence": lambda: client.get("/orders"),
        "unexpected": lambda: client.get("/orders"),
        "response_validation": lambda: client.get("/orders"),
    }[case]()
    assert response.status_code == status
    metrics = client.app.state.http_metrics
    assert count(metrics, method, route, status) == 1
    assert histogram(metrics, "_count", method, route) == 1
    assert histogram(metrics, "_sum", method, route) >= 0
    events = completion_records(capsys.readouterr().out)
    assert len(events) == 1
    assert events[0]["request_id"] == response.headers["X-Request-ID"]
    if status >= 400:
        assert response.json()["error"]["request_id"] == response.headers["X-Request-ID"]
    assert SECRET not in metrics.render().decode()


def test_shared_monotonic_finish_and_seconds(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(http, "perf_counter_ns", lambda: 1_000_000)
    monkeypatch.setattr(app_logging, "perf_counter_ns", lambda: 4_250_000)
    capsys.readouterr()
    assert client.get("/orders").status_code == 200
    assert histogram(client.app.state.http_metrics, "_sum") == pytest.approx(0.00325)
    assert completion_records(capsys.readouterr().out)[0]["duration_ms"] == 3.25


def test_metrics_independent_of_missing_database(client: TestClient, database_path: Path) -> None:
    database_path.unlink()
    assert client.get("/health").status_code == 503
    response = client.get("/metrics")
    assert response.status_code == 200
    assert not database_path.exists()
    metrics = client.app.state.http_metrics
    assert count(metrics, "GET", "/health", 503) == 1
    assert histogram(metrics, "_count", route="/health") == 1
    assert 'route="/health"' in response.text


@pytest.mark.parametrize("failure", ["render", "collector"])
def test_export_failure_safe_and_observed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, failure: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    metrics = client.app.state.http_metrics

    def fail() -> bytes:
        raise RuntimeError(SECRET)

    if failure == "render":
        monkeypatch.setattr(metrics, "render", fail)
    else:
        class BrokenCollector:
            def collect(self) -> Any:
                raise RuntimeError(SECRET)
        metrics.registry.register(BrokenCollector())
    capsys.readouterr()
    response = client.get("/metrics")
    assert response.status_code == 503
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error"]["code"] == "service_unavailable"
    assert response.json()["error"]["request_id"] == response.headers["X-Request-ID"]
    assert SECRET not in response.text
    assert count(metrics, "GET", "/metrics", 503) == 1
    assert histogram(metrics, "_count", route="/metrics") == 1
    output = capsys.readouterr().out
    assert SECRET not in output
    assert len(completion_records(output)) == 1


@pytest.mark.parametrize("original_failure", [False, True])
@pytest.mark.parametrize("diagnostic_failure", [False, True])
def test_observation_failures_preserve_response_and_original_exception(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], original_failure: bool, diagnostic_failure: bool,
) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError(SECRET)

    monkeypatch.setattr(client.app.state.http_metrics, "observe", fail)
    if diagnostic_failure:
        monkeypatch.setattr(http, "log_metrics_failure", fail)
    original = RuntimeError("original-" + SECRET)
    if original_failure:
        def repository_failure() -> Any:
            raise original
        client.app.dependency_overrides[get_repository] = repository_failure
    capsys.readouterr()
    response = client.get("/orders")
    assert response.status_code == (500 if original_failure else 200)
    output = capsys.readouterr().out
    events = [json.loads(line) for line in output.splitlines()]
    assert len(completion_records(output)) == 1
    diagnostics = [event for event in events if event["event"] == "metrics_observation_failed"]
    assert len(diagnostics) == (0 if diagnostic_failure else 1)
    if diagnostics:
        assert diagnostics[0]["level"] == "ERROR"
        assert diagnostics[0]["error_code"] == "metrics_observation_failed"
        assert diagnostics[0]["request_id"] == response.headers["X-Request-ID"]
    assert SECRET not in output + response.text
    if original_failure:
        with TestClient(client.app) as raising:
            with pytest.raises(RuntimeError) as caught:
                raising.get("/orders")
            assert caught.value is original


def test_logging_output_failure_does_not_stop_metrics(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class BrokenStream:
        def write(self, text: str) -> None:
            raise OSError(SECRET)
        def flush(self) -> None:
            raise OSError(SECRET)
    with monkeypatch.context() as patch:
        patch.setattr(app_logging.sys, "stdout", BrokenStream())
        patch.setattr(app_logging.sys, "stderr", BrokenStream())
        assert client.get("/orders").status_code == 200
    assert count(client.app.state.http_metrics, "GET", "/orders", 200) == 1


@pytest.mark.parametrize(("logged", "observed", "expected_count", "expected_logs"), [
    (False, False, 1, 1), (True, False, 1, 0), (False, True, None, 1),
])
def test_independent_guards_and_duplicate_prevention(
    logged: bool, observed: bool, expected_count: int | None, expected_logs: int,
    capsys: pytest.CaptureFixture[str],
) -> None:
    metrics = HttpMetrics()
    scope = scope_for(metrics, _completion_logged=logged, _metrics_observed=observed)
    capsys.readouterr()
    http.complete_response(scope, 200)
    http.complete_response(scope, 200)
    assert count(metrics, "GET", "/orders", 200) == expected_count
    assert histogram(metrics, "_count") == expected_count
    assert len(completion_records(capsys.readouterr().out)) == expected_logs


def test_partial_observation_failure_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    metrics = HttpMetrics()
    scope = scope_for(metrics)

    def fail(**kwargs: Any) -> Any:
        raise RuntimeError(SECRET)

    monkeypatch.setattr(metrics.duration, "labels", fail)
    http.complete_response(scope, 200)
    http.complete_response(scope, 200)
    assert count(metrics, "GET", "/orders", 200) == 1
    assert histogram(metrics, "_count") is None
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert sum(event["event"] == "metrics_observation_failed" for event in events) == 1
    assert SECRET not in json.dumps(events)


def test_sensitive_metadata_and_order_ids_never_label_metrics(client: TestClient) -> None:
    ids = []
    for _ in range(3):
        response = client.post("/orders", json=PAYLOAD)
        ids.append(response.json()["id"])
    request_ids = []
    for identifier in ids:
        response = client.get(
            f"/orders/{identifier}?token={SECRET}",
            headers={"Authorization": "Bearer " + SECRET, "Cookie": "secret=" + SECRET},
        )
        assert response.status_code == 200
        request_ids.append(response.headers["X-Request-ID"])
    assert client.post("/orders", json={"password": SECRET}).status_code == 422
    assert client.get("/" + SECRET).status_code == 404
    metrics = client.app.state.http_metrics
    families = list(text_string_to_metric_families(metrics.render().decode()))
    for family in families:
        for sample in family.samples:
            assert set(sample.labels) in (
                {"method", "route", "status_code"},
                {"method", "route"},
                {"method", "route", "le"},
            )
            assert SECRET not in str(sample.labels)
            assert not any(value in str(sample.labels) for value in request_ids)
            assert sample.labels["route"] in {"/orders", "/orders/{id}", "unmatched"}
            assert not any(f"/orders/{identifier}" in str(sample.labels) for identifier in ids)
    assert count(metrics, "GET", "/orders/{id}", 200) == 3


@pytest.mark.parametrize("method", ["GET", "POST", "PATCH", "PUT", "DELETE", "HEAD",
                                     "OPTIONS", "TRACE", "CONNECT", SECRET, "get", ""])
def test_bounded_method_labels(method: str) -> None:
    metrics = HttpMetrics()
    metrics.observe(scope_for(metrics, method=method), 404)
    expected = method if method in {
        "GET", "POST", "PATCH", "PUT", "DELETE", "HEAD", "OPTIONS", "TRACE", "CONNECT",
    } else "OTHER"
    assert count(metrics, expected, "/orders", 404) == 1
    assert SECRET not in metrics.render().decode()


@pytest.mark.parametrize("route", ["/orders/918273", "/" + SECRET, "", "/future"])
def test_unknown_route_templates_collapse_to_unmatched(route: str) -> None:
    metrics = HttpMetrics()
    metrics.observe(scope_for(metrics, route=route), 404)
    assert count(metrics, "GET", "unmatched", 404) == 1
    assert SECRET not in metrics.render().decode()


@pytest.mark.parametrize("status", [True, False, "200", 200.0, None, 99, 600])
def test_invalid_status_never_creates_series(status: Any) -> None:
    metrics = HttpMetrics()
    with pytest.raises(ValueError):
        metrics.observe(scope_for(metrics), status)
    assert count(metrics, "GET", "/orders", 200) is None
    assert histogram(metrics, "_count") is None


def test_missing_monotonic_start_never_creates_series() -> None:
    metrics = HttpMetrics()
    scope = scope_for(metrics)
    del scope["state"]["_request_started_ns"]
    with pytest.raises(ValueError):
        metrics.observe(scope, 200)
    assert count(metrics, "GET", "/orders", 200) is None


def test_histogram_buckets_counts_and_sum() -> None:
    metrics = HttpMetrics()
    for end in (4_250_000, 21_000_000, 15_001_000_000):
        metrics.observe(scope_for(metrics, _request_finished_ns=end), 200)
    labels = {"method": "GET", "route": "/orders"}
    assert histogram(metrics, "_count") == count(metrics, "GET", "/orders", 200) == 3
    assert histogram(metrics, "_sum") == pytest.approx(15.02325)
    buckets = [sample for family in metrics.registry.collect() for sample in family.samples
               if sample.name == DURATION + "_bucket"]
    assert len(buckets) == len(DURATION_BUCKETS) + 1
    assert {float(sample.labels["le"]) for sample in buckets} == set(DURATION_BUCKETS) | {float("inf")}
    assert metrics.registry.get_sample_value(
        DURATION + "_bucket", {**labels, "le": "+Inf"}
    ) == 3
    assert metrics.registry.get_sample_value(
        DURATION + "_bucket", {**labels, "le": "0.005"}
    ) == 1


def test_concurrent_metric_updates_are_not_lost() -> None:
    metrics = HttpMetrics()
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(metrics.observe, scope_for(metrics), 200) for _ in range(80)]
        for future in futures:
            future.result(timeout=5)
    assert count(metrics, "GET", "/orders", 200) == 80
    assert histogram(metrics, "_count") == 80
    assert histogram(metrics, "_sum") == pytest.approx(80 * 0.00325)


def test_factory_registries_are_independent_and_do_not_modify_global_registry(
    database_path: Path,
) -> None:
    before = set(REGISTRY._names_to_collectors)
    first = create_app(Settings(database_path=database_path))
    second_path = database_path.parent / "second.db"
    second = create_app(Settings(database_path=second_path))
    assert not database_path.exists() and not second_path.exists()
    assert first.state.http_metrics.registry is not second.state.http_metrics.registry
    assert first.state.application_logger is second.state.application_logger
    with TestClient(first) as left, TestClient(second) as right:
        assert left.get("/orders").status_code == 200
        assert count(first.state.http_metrics, "GET", "/orders", 200) == 1
        assert count(second.state.http_metrics, "GET", "/orders", 200) is None
        assert right.get("/orders").status_code == 200
        assert count(second.state.http_metrics, "GET", "/orders", 200) == 1
    restarted = create_app(Settings(database_path=database_path))
    assert count(restarted.state.http_metrics, "GET", "/orders", 200) is None
    assert set(REGISTRY._names_to_collectors) == before
    assert not (ROOT / "data").exists()


def test_metrics_available_without_lifespan_and_without_database(database_path: Path) -> None:
    app = create_app(Settings(database_path=database_path))
    with TestClient(app, raise_server_exceptions=False) as unused:
        pass
    database_path.unlink()
    connection = TestClient(app, raise_server_exceptions=False)
    try:
        assert connection.get("/metrics").status_code == 200
        assert connection.get("/health").status_code == 503
        assert not database_path.exists()
    finally:
        connection.close()
