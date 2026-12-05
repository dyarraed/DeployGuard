"""HTTP contracts against independent temporary SQLite databases."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
import hashlib
from pathlib import Path
import sqlite3
import tempfile
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from fastapi.exceptions import ResponseValidationError
from fastapi.testclient import TestClient
from httpx2 import Response
import pytest

from deployguard.api import get_now, get_repository
from deployguard.config import Settings
from deployguard.db import DatabaseBusy, PersistenceError
from deployguard.main import create_app

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 4, 12, tzinfo=UTC)
LATER = NOW + timedelta(minutes=1)
PAYLOAD = {"product_code": " BOOK-001 ", "quantity": 2, "unit_price_minor": 1250}
SECRET = "synthetic-secret-never-return"


@pytest.fixture
def database_path() -> Iterator[Path]:
    base = (ROOT / ".tmp").resolve()
    base.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="api-test-", dir=base) as directory:
        path = Path(directory).resolve()
        assert path.is_relative_to(base)
        yield path / "orders.db"


@pytest.fixture
def client(database_path: Path) -> Iterator[TestClient]:
    app = create_app(Settings(database_path=database_path, database_timeout_seconds=0.05))
    app.dependency_overrides[get_now] = lambda: NOW
    with TestClient(app, raise_server_exceptions=False) as connection:
        yield connection


def assert_request_id(response: Response) -> str:
    value = response.headers["X-Request-ID"]
    assert str(UUID(value)) == value
    assert UUID(value).version == 4
    return value


def assert_error(response: Response, status: int, code: str) -> None:
    assert response.status_code == status
    assert response.headers["content-type"].startswith("application/json")
    request_id = assert_request_id(response)
    body = response.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message", "request_id", "details"}
    assert body["error"]["code"] == code
    assert body["error"]["request_id"] == request_id
    assert body["error"]["details"] == []
    for forbidden in (SECRET, "Traceback", "SELECT ", "INSERT ", str(ROOT)):
        assert forbidden not in response.text


def create(client: TestClient) -> dict[str, Any]:
    response = client.post("/orders", json=PAYLOAD)
    assert response.status_code == 201, response.text
    return response.json()


def test_factory_has_no_database_side_effect(database_path: Path) -> None:
    target = database_path.parent / "absent" / "orders.db"
    app = create_app(Settings(database_path=target))
    assert app.state.repository is None
    assert not target.parent.exists()
    assert app.debug is False


def test_not_started_app_returns_safe_unavailable_without_creating_file(database_path: Path) -> None:
    app = create_app(Settings(database_path=database_path))
    connection = TestClient(app, raise_server_exceptions=False)
    try:
        assert_error(connection.get("/health"), 503, "service_unavailable")
        assert not database_path.exists()
    finally:
        connection.close()


def test_lifespan_initializes_and_clears_state_without_deleting_data(database_path: Path) -> None:
    app = create_app(Settings(database_path=database_path))
    with TestClient(app) as connection:
        assert database_path.exists()
        assert app.state.repository is not None
        assert connection.get("/health").json() == {"status": "ok"}
    assert app.state.repository is None
    assert database_path.exists()
    database_path.unlink()


def test_independent_apps_and_restart_persistence(database_path: Path) -> None:
    first = create_app(Settings(database_path=database_path))
    second = create_app(Settings(database_path=database_path.parent / "second.db"))
    with TestClient(first) as left, TestClient(second) as right:
        order = create(left)
        assert right.get("/orders").json()["items"] == []
        assert first.state.repository is not second.state.repository
    with TestClient(create_app(Settings(database_path=database_path))) as restarted:
        assert restarted.get(f"/orders/{order['id']}").json() == order


@pytest.mark.parametrize("failure", ["version", "corrupt", "blocked_directory"])
def test_startup_failure_prevents_readiness(database_path: Path, failure: str) -> None:
    target = database_path
    if failure == "version":
        connection = sqlite3.connect(database_path, autocommit=True)
        try:
            connection.execute("PRAGMA user_version = 99")
        finally:
            connection.close()
    elif failure == "corrupt":
        database_path.write_bytes(b"preserve corrupt test content")
    else:
        database_path.write_text("block directory", encoding="utf-8")
        target = database_path / "nested.db"
    original = database_path.read_bytes()
    app = create_app(Settings(database_path=target))
    with pytest.raises(PersistenceError):
        with TestClient(app):
            pytest.fail("Application accepted requests after failed startup")
    assert app.state.repository is None
    assert database_path.read_bytes() == original


def test_post_and_get_contracts(client: TestClient) -> None:
    response = client.post("/orders", json=PAYLOAD, headers={"Host": "untrusted.example"})
    assert response.status_code == 201
    order = response.json()
    assert order["id"] > 0
    assert order["product_code"] == "BOOK-001"
    assert order["quantity"] == 2 and order["unit_price_minor"] == 1250
    assert order["total_minor"] == 2500 and order["currency"] == "USD"
    assert order["status"] == "pending"
    assert order["created_at"] == order["updated_at"]
    assert order["created_at"].endswith("Z")
    assert response.headers["Location"] == f"/orders/{order['id']}"
    assert_request_id(response)
    retrieved = client.get(response.headers["Location"])
    assert retrieved.status_code == 200 and retrieved.json() == order
    assert_request_id(retrieved)


def test_list_defaults_ordering_and_pagination(client: TestClient) -> None:
    assert client.get("/orders").json() == {"items": [], "limit": 20, "offset": 0}
    orders = [create(client) for _ in range(4)]
    response = client.get("/orders", params={"limit": 2, "offset": 1})
    assert response.status_code == 200
    assert response.json() == {"items": orders[1:3], "limit": 2, "offset": 1}
    assert client.get("/orders", params={"offset": 4}).json()["items"] == []


@pytest.mark.parametrize(
    "params",
    [{"limit": 0}, {"limit": 101}, {"limit": "bad"}, {"limit": "true"},
     {"limit": 1.5}, {"offset": -1}, {"offset": "bad"}, {"offset": 1.5},
     {"offset": 2**63}],
)
def test_invalid_pagination(client: TestClient, params: dict[str, Any]) -> None:
    assert_error(client.get("/orders", params=params), 422, "validation_error")


@pytest.mark.parametrize("identifier", ["0", "-1", "abc", "1.5", str(2**63)])
@pytest.mark.parametrize("method", ["GET", "PATCH"])
def test_invalid_order_ids(client: TestClient, identifier: str, method: str) -> None:
    response = client.request(
        method, f"/orders/{identifier}",
        **({"json": {"status": "confirmed"}} if method == "PATCH" else {}),
    )
    assert_error(response, 422, "validation_error")


@pytest.mark.parametrize("method", ["GET", "PATCH"])
def test_missing_order(client: TestClient, method: str) -> None:
    response = client.request(
        method, "/orders/999",
        **({"json": {"status": "confirmed"}} if method == "PATCH" else {}),
    )
    assert_error(response, 404, "order_not_found")


@pytest.mark.parametrize(
    ("field", "value"),
    [("quantity", True), ("quantity", False), ("quantity", 1.0), ("quantity", "1"),
     ("quantity", 0), ("quantity", 101), ("unit_price_minor", True),
     ("unit_price_minor", 1.0), ("unit_price_minor", "1"), ("unit_price_minor", 0),
     ("unit_price_minor", 1_000_001), ("product_code", "lower"),
     ("product_code", ""), ("product_code", "A" * 41),
     ("product_code", "A B"), ("product_code", None), ("product_code", SECRET)],
)
def test_invalid_create_body(client: TestClient, field: str, value: Any) -> None:
    response = client.post("/orders", json={**PAYLOAD, field: value})
    assert_error(response, 422, "validation_error")
    assert client.get("/orders").json()["items"] == []


@pytest.mark.parametrize(
    "field", ["id", "total_minor", "currency", "status", "created_at", "updated_at", SECRET]
)
def test_create_rejects_protected_and_unknown_fields(client: TestClient, field: str) -> None:
    assert_error(client.post("/orders", json={**PAYLOAD, field: SECRET}), 422, "validation_error")


@pytest.mark.parametrize("body", [{}, {"product_code": "A"}, None, [], SECRET])
def test_invalid_body_shapes(client: TestClient, body: Any) -> None:
    assert_error(client.post("/orders", json=body), 422, "validation_error")


def test_malformed_json_is_safe(client: TestClient) -> None:
    response = client.post(
        "/orders", content='{"quantity": "' + SECRET,
        headers={"Content-Type": "application/json"},
    )
    assert_error(response, 422, "validation_error")


def test_patch_transitions_and_noop_preserve_order(client: TestClient) -> None:
    original = create(client)
    url = f"/orders/{original['id']}"
    client.app.dependency_overrides[get_now] = lambda: LATER
    response = client.patch(url, json={"status": "confirmed"})
    assert response.status_code == 200
    updated = response.json()
    assert updated["status"] == "confirmed"
    assert updated["updated_at"] != original["updated_at"]
    for field in ("id", "product_code", "quantity", "unit_price_minor", "currency", "total_minor", "created_at"):
        assert updated[field] == original[field]
    client.app.dependency_overrides[get_now] = lambda: LATER + timedelta(minutes=1)
    assert client.patch(url, json={"status": "confirmed"}).json() == updated
    assert client.patch(url, json={"status": "completed"}).status_code == 200
    assert_error(client.patch(url, json={"status": "pending"}), 409, "invalid_status_transition")


def test_pending_cancellation_is_terminal(client: TestClient) -> None:
    order = create(client)
    url = f"/orders/{order['id']}"
    assert client.patch(url, json={"status": "cancelled"}).status_code == 200
    assert_error(client.patch(url, json={"status": "confirmed"}), 409, "invalid_status_transition")


@pytest.mark.parametrize("body", [{}, {"status": None}, {"status": "shipped"}, {"status": SECRET}])
def test_invalid_patch_body(client: TestClient, body: dict[str, Any]) -> None:
    order = create(client)
    assert_error(client.patch(f"/orders/{order['id']}", json=body), 422, "validation_error")


@pytest.mark.parametrize(
    "field", ["id", "product_code", "quantity", "unit_price_minor", "total_minor", "currency", "created_at", "updated_at", SECRET]
)
def test_patch_rejects_extra_fields(client: TestClient, field: str) -> None:
    order = create(client)
    response = client.patch(
        f"/orders/{order['id']}", json={"status": "confirmed", field: SECRET}
    )
    assert_error(response, 422, "validation_error")


def test_unknown_route_and_method_preserve_safe_headers(client: TestClient) -> None:
    assert_error(client.get("/" + SECRET), 404, "not_found")
    response = client.delete("/orders")
    assert_error(response, 405, "method_not_allowed")
    allowed = {method.strip() for method in response.headers["Allow"].split(",")}
    assert allowed and allowed <= {"GET", "POST"}


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [(DatabaseBusy(SECRET), 503, "database_busy"),
     (PersistenceError(SECRET), 503, "database_unavailable"),
     (RuntimeError(SECRET + " SELECT * FROM orders"), 500, "internal_error"),
     (ValueError(SECRET), 500, "internal_error")],
)
def test_dependency_failures_are_safe(
    client: TestClient, error: Exception, status: int, code: str
) -> None:
    def failing_repository() -> Any:
        raise error

    client.app.dependency_overrides[get_repository] = failing_repository
    assert_error(client.get("/orders"), status, code)


def test_exception_headers_are_preserved_without_trusting_request_id(client: TestClient) -> None:
    def failing_repository() -> Any:
        raise HTTPException(
            status_code=503, detail=SECRET,
            headers={"Retry-After": "5", "x-request-id": SECRET},
        )

    client.app.dependency_overrides[get_repository] = failing_repository
    response = client.get("/orders")
    assert_error(response, 503, "service_unavailable")
    assert response.headers["Retry-After"] == "5"


def test_response_validation_failure_is_server_error(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        client.app.state.repository, "get", lambda identifier: {"id": SECRET}
    )
    response = client.get("/orders/1")
    assert_error(response, 500, "internal_error")
    # Prove this is specifically response validation, not request validation.
    with TestClient(client.app, raise_server_exceptions=True) as raising_client:
        monkeypatch.setattr(
            raising_client.app.state.repository, "get", lambda identifier: {"id": SECRET}
        )
        with pytest.raises(ResponseValidationError):
            raising_client.get("/orders/1")


def test_backward_server_clock_is_safe_500_and_does_not_mutate_order(client: TestClient) -> None:
    order = create(client)
    url = f"/orders/{order['id']}"
    client.app.dependency_overrides[get_now] = lambda: LATER
    confirmed = client.patch(url, json={"status": "confirmed"}).json()
    client.app.dependency_overrides[get_now] = lambda: NOW
    assert_error(client.patch(url, json={"status": "completed"}), 500, "internal_error")
    assert client.get(url).json() == confirmed


def test_request_ids_are_generated_unique_and_ignore_incoming_header(client: TestClient) -> None:
    responses = [
        client.get("/health", headers={"X-Request-ID": SECRET}),
        client.get("/orders", headers={"X-Request-ID": SECRET}),
        client.get("/not-found", headers={"X-Request-ID": SECRET}),
        client.post("/orders", json={"secret": SECRET}),
    ]
    values = [assert_request_id(response) for response in responses]
    assert len(values) == len(set(values))
    assert SECRET not in values
    for response in responses:
        if response.status_code >= 400:
            assert response.json()["error"]["request_id"] == response.headers["X-Request-ID"]


def test_health_and_missing_database_are_noncreating(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200 and response.json() == {"status": "ok"}
    path = client.app.state.settings.database_path
    path.unlink()
    assert_error(client.get("/health"), 503, "database_unavailable")
    assert_error(client.get("/orders"), 503, "database_unavailable")
    assert not path.exists()


def test_health_does_not_modify_existing_data(client: TestClient) -> None:
    create(client)
    path = client.app.state.settings.database_path
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    assert client.get("/health").status_code == 200
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_real_database_lock_returns_safe_503_and_recovers(client: TestClient) -> None:
    order = create(client)
    path = client.app.state.settings.database_path
    holder = sqlite3.connect(path, autocommit=True)
    holder.execute("BEGIN IMMEDIATE")
    try:
        response = client.patch(f"/orders/{order['id']}", json={"status": "confirmed"})
        assert_error(response, 503, "database_busy")
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert client.get(f"/orders/{order['id']}").json() == order


def test_documentation_and_response_schemas(client: TestClient) -> None:
    response = client.get("/openapi.json")
    assert response.status_code == 200
    schema = response.json()
    assert schema["info"]["title"] == "DeployGuard Order Management API"
    assert schema["info"]["version"] == "0.1.0"
    assert set(schema["paths"]) == {"/orders", "/orders/{id}", "/health", "/metrics"}
    expected = {"/orders": {"get", "post"}, "/orders/{id}": {"get", "patch"}, "/health": {"get"}, "/metrics": {"get"}}
    for path, methods in expected.items():
        assert set(schema["paths"][path]) == methods
        for method in methods:
            responses = schema["paths"][path][method]["responses"]
            for status, declaration in responses.items():
                assert "X-Request-ID" in declaration["headers"]
                if int(status) >= 400:
                    ref = declaration["content"]["application/json"]["schema"]["$ref"]
                    assert ref.endswith("/ErrorResponse")
    assert "Location" in schema["paths"]["/orders"]["post"]["responses"]["201"]["headers"]
    assert "total_minor" in schema["components"]["schemas"]["Order"]["properties"]
    docs = client.get("/docs")
    assert docs.status_code == 200 and "swagger-ui" in docs.text
    assert_request_id(docs)
    metrics_response = client.get("/metrics")
    assert metrics_response.status_code == 200
    assert metrics_response.headers["content-type"].startswith("text/plain;")
    assert_request_id(metrics_response)
    assert "text/plain" in schema["paths"]["/metrics"]["get"]["responses"]["200"]["content"]
