"""Isolated file-backed persistence, rollback, cleanup, and concurrency tests."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from queue import Queue
import sqlite3
import tempfile
from threading import Event, Thread
from typing import Any

import pytest
from pydantic import ValidationError

import deployguard.db as db
from deployguard.db import DatabaseBusy, OrderNotFound, OrderRepository, PersistenceError
from deployguard.models import SQLITE_MAX_ID, Order, OrderCreate, OrderStatus
from deployguard.orders import InvalidStatusTransition

NOW = datetime(2026, 12, 4, 12, tzinfo=UTC)
LATER = NOW + timedelta(minutes=1)
ROOT = Path(__file__).resolve().parent.parent
REAL_CONNECT = sqlite3.connect


@pytest.fixture
def database_path() -> Iterator[Path]:
    base = (ROOT / ".tmp").resolve()
    base.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="sqlite-test-", dir=base) as directory:
        path = Path(directory).resolve()
        assert path.is_relative_to(base)
        yield path / "orders.db"


@pytest.fixture
def repository(database_path: Path) -> OrderRepository:
    repo = OrderRepository(database_path)
    repo.initialize()
    return repo


def data() -> OrderCreate:
    return OrderCreate(product_code=" BOOK-001 ", quantity=2, unit_price_minor=1250)


def raw_connect(path: Path) -> sqlite3.Connection:
    return REAL_CONNECT(path, autocommit=True, timeout=1.0)


def assert_closed(connection: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.ProgrammingError):
        connection.execute("SELECT 1")


def track_connections(
    monkeypatch: pytest.MonkeyPatch,
    connection_class: type[sqlite3.Connection] = sqlite3.Connection,
) -> list[sqlite3.Connection]:
    connections: list[sqlite3.Connection] = []

    def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = REAL_CONNECT(*args, **kwargs, factory=connection_class)
        connections.append(connection)
        return connection

    monkeypatch.setattr(db.sqlite3, "connect", connect)
    return connections


def test_initialization_and_connection_settings(repository: OrderRepository) -> None:
    with repository._connection() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        table = connection.execute("PRAGMA table_list('orders')").fetchone()
        assert table["strict"] == 1
        columns = [row["name"] for row in connection.execute("PRAGMA table_info(orders)")]
        assert columns == db._COLUMNS.split(", ")
        assert "total_minor" not in columns
    assert_closed(connection)


def test_constructor_does_not_create_file_or_directory(database_path: Path) -> None:
    path = database_path.parent / "absent" / "orders.db"
    OrderRepository(path)
    assert not path.parent.exists()


def test_relative_paths_resolve_against_project_not_cwd(
    monkeypatch: pytest.MonkeyPatch, database_path: Path
) -> None:
    with monkeypatch.context() as patch:
        patch.chdir(database_path.parent)
        assert OrderRepository(Path("data/orders.db")).path == ROOT / "data/orders.db"
        assert not (ROOT / "data").exists()


@pytest.mark.parametrize("timeout", [0, -1, True, float("inf"), float("nan"), "5"])
def test_invalid_timeout(database_path: Path, timeout: object) -> None:
    with pytest.raises(ValueError):
        OrderRepository(database_path, timeout_seconds=timeout)


def test_memory_path_rejected() -> None:
    with pytest.raises(ValueError):
        OrderRepository(Path(":memory:"))


def test_creation_and_roundtrip(repository: OrderRepository) -> None:
    first = repository.create(data(), now=NOW)
    second = repository.create(data(), now=NOW)
    assert first.id > 0 and second.id != first.id
    assert first.product_code == "BOOK-001"
    assert first.status is OrderStatus.PENDING
    assert first.created_at == first.updated_at == NOW
    assert first.total_minor == 2500
    assert first.currency == "USD"
    assert repository.get(first.id) == first
    with repository._connection() as connection:
        row = connection.execute("SELECT created_at, updated_at FROM orders WHERE id = ?", (first.id,)).fetchone()
        assert tuple(row) == ("2026-12-04T12:00:00.000000Z",) * 2


def test_offset_time_is_stored_and_loaded_as_utc(repository: OrderRepository) -> None:
    local = NOW.astimezone(timezone(timedelta(hours=3)))
    created = repository.create(data(), now=local)
    loaded = repository.get(created.id)
    assert loaded.created_at == NOW and loaded.created_at.tzinfo is UTC


def test_reinitialization_and_recreation_preserve_data(repository: OrderRepository) -> None:
    order = repository.create(data(), now=NOW)
    repository.initialize()
    recreated = OrderRepository(repository.path)
    recreated.initialize()
    assert recreated.get(order.id) == order


def test_uri_escaping_for_database_filename(database_path: Path) -> None:
    repo = OrderRepository(database_path.parent / "orders #100%.db")
    repo.initialize()
    created = repo.create(data(), now=NOW)
    assert repo.get(created.id) == created


@pytest.mark.parametrize("operation", ["get", "update"])
def test_missing_orders(repository: OrderRepository, operation: str) -> None:
    with pytest.raises(OrderNotFound, match="Order not found"):
        if operation == "get":
            repository.get(999)
        else:
            repository.update_status(999, OrderStatus.CONFIRMED, now=LATER)


@pytest.mark.parametrize("order_id", [0, -1, SQLITE_MAX_ID + 1, True, 1.0, "1"])
@pytest.mark.parametrize("operation", ["get", "update"])
def test_invalid_id(repository: OrderRepository, order_id: object, operation: str) -> None:
    with pytest.raises(ValidationError):
        if operation == "get":
            repository.get(order_id)
        else:
            repository.update_status(order_id, OrderStatus.CONFIRMED, now=LATER)


def test_pagination_and_empty_list(repository: OrderRepository) -> None:
    assert repository.list_orders() == []
    orders = [repository.create(data(), now=NOW) for _ in range(5)]
    assert repository.list_orders(limit=2, offset=1) == orders[1:3]
    assert repository.list_orders(limit=100) == orders
    assert repository.list_orders(offset=5) == []
    assert repository.list_orders(offset=SQLITE_MAX_ID) == []


@pytest.mark.parametrize(
    ("argument", "value"),
    [("limit", 0), ("limit", 101), ("limit", True), ("limit", 1.0),
     ("limit", "1"), ("offset", -1), ("offset", SQLITE_MAX_ID + 1),
     ("offset", True), ("offset", 1.0), ("offset", "0")],
)
def test_invalid_pagination(repository: OrderRepository, argument: str, value: object) -> None:
    with pytest.raises(ValueError):
        repository.list_orders(**{argument: value})


@pytest.mark.parametrize("target", [OrderStatus.CONFIRMED, OrderStatus.CANCELLED])
def test_update_preserves_contents(repository: OrderRepository, target: OrderStatus) -> None:
    original = repository.create(data(), now=NOW)
    updated = repository.update_status(original.id, target, now=LATER)
    assert updated.status is target
    assert updated.updated_at == LATER
    for field in ("id", "product_code", "quantity", "unit_price_minor", "currency", "total_minor", "created_at"):
        assert getattr(updated, field) == getattr(original, field)
    assert repository.get(original.id) == updated


@pytest.mark.parametrize("target", [OrderStatus.COMPLETED, OrderStatus.CANCELLED])
def test_confirmed_transition(repository: OrderRepository, target: OrderStatus) -> None:
    order = repository.create(data(), now=NOW)
    repository.update_status(order.id, OrderStatus.CONFIRMED, now=LATER)
    updated = repository.update_status(order.id, target, now=LATER + timedelta(seconds=1))
    assert repository.get(order.id) == updated
    assert updated.status is target


@pytest.mark.parametrize("terminal", [OrderStatus.COMPLETED, OrderStatus.CANCELLED])
def test_terminal_transition_is_rejected(repository: OrderRepository, terminal: OrderStatus) -> None:
    order = repository.create(data(), now=NOW)
    if terminal is OrderStatus.COMPLETED:
        repository.update_status(order.id, OrderStatus.CONFIRMED, now=NOW)
    original = repository.update_status(order.id, terminal, now=LATER)
    with pytest.raises(InvalidStatusTransition):
        repository.update_status(order.id, OrderStatus.PENDING, now=LATER)
    assert repository.get(order.id) == original


def test_noop_does_not_issue_update(repository: OrderRepository) -> None:
    original = repository.create(data(), now=NOW)
    connection = raw_connect(repository.path)
    try:
        connection.execute(
            "CREATE TRIGGER forbid_update BEFORE UPDATE ON orders "
            "BEGIN SELECT RAISE(ABORT, 'Updates forbidden by test'); END"
        )
    finally:
        connection.close()
    result = repository.update_status(original.id, OrderStatus.PENDING, now=LATER)
    assert result == original
    assert repository.get(original.id).updated_at == NOW


def test_backward_update_rolls_back(repository: OrderRepository) -> None:
    order = repository.create(data(), now=NOW)
    confirmed = repository.update_status(order.id, OrderStatus.CONFIRMED, now=LATER)
    with pytest.raises(ValueError, match="backward"):
        repository.update_status(order.id, OrderStatus.COMPLETED, now=NOW + timedelta(seconds=1))
    assert repository.get(order.id) == confirmed


def test_naive_times_and_invalid_typed_status_leave_data_unchanged(repository: OrderRepository) -> None:
    with pytest.raises(ValueError):
        repository.create(data(), now=NOW.replace(tzinfo=None))
    assert repository.list_orders() == []
    order = repository.create(data(), now=NOW)
    with pytest.raises(ValidationError):
        repository.update_status(order.id, OrderStatus.CONFIRMED, now=LATER.replace(tzinfo=None))
    with pytest.raises(ValueError, match="OrderStatus"):
        repository.update_status(order.id, "confirmed", now=LATER)
    assert repository.get(order.id) == order


@pytest.mark.parametrize(
    ("field", "value"),
    [("product_code", "lower"), ("product_code", ""), ("product_code", "A" * 41),
     ("product_code", "A B"), ("product_code", "A\x00B"),
     ("product_code", "A'; DROP TABLE orders;--"),
     ("quantity", 0), ("quantity", 101), ("quantity", 1.5), ("quantity", "bad"),
     ("unit_price_minor", 0), ("unit_price_minor", 1_000_001),
     ("currency", "EUR"), ("status", "shipped"),
     ("created_at", "bad"), ("updated_at", "bad"),
     ("updated_at", "2025-12-04T12:00:00.000000Z"),
     ("product_code", None), ("quantity", None), ("unit_price_minor", None),
     ("currency", None), ("status", None), ("created_at", None), ("updated_at", None),
     ("id", 0), ("id", -1)],
)
def test_database_constraints(repository: OrderRepository, field: str, value: object) -> None:
    values: dict[str, object] = {
        "id": 1, "product_code": "A", "quantity": 1, "unit_price_minor": 1,
        "currency": "USD", "status": "pending",
        "created_at": "2026-12-04T12:00:00.000000Z",
        "updated_at": "2026-12-04T12:00:00.000000Z",
    }
    values[field] = value
    connection = raw_connect(repository.path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, ?)", tuple(values.values())
            )
        assert connection.execute("SELECT count(*) FROM orders").fetchone()[0] == 0
    finally:
        connection.close()


def test_duplicate_id_constraint(repository: OrderRepository) -> None:
    order = repository.create(data(), now=NOW)
    connection = raw_connect(repository.path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO orders SELECT * FROM orders WHERE id = ?", (order.id,))
    finally:
        connection.close()
    assert repository.get(order.id) == order


@pytest.mark.parametrize("operation", ["get", "list"])
def test_invalid_stored_calendar_data_is_safe_error(repository: OrderRepository, operation: str) -> None:
    order = repository.create(data(), now=NOW)
    connection = raw_connect(repository.path)
    try:
        connection.execute(
            "UPDATE orders SET created_at = ?, updated_at = ? WHERE id = ?",
            ("2026-99-04T12:00:00.000000Z",) * 2 + (order.id,),
        )
    finally:
        connection.close()
    with pytest.raises(PersistenceError, match="Stored order data is invalid"):
        repository.get(order.id) if operation == "get" else repository.list_orders()


@pytest.mark.parametrize("version", [2, 99])
def test_unknown_version_preserves_existing_data(repository: OrderRepository, version: int) -> None:
    order = repository.create(data(), now=NOW)
    connection = raw_connect(repository.path)
    try:
        # Only fixed test integers are used in this PRAGMA; no request value is interpolated.
        connection.execute("PRAGMA user_version = 2" if version == 2 else "PRAGMA user_version = 99")
    finally:
        connection.close()
    original_bytes = repository.path.read_bytes()
    with pytest.raises(PersistenceError, match="schema version"):
        repository.initialize()
    assert repository.path.read_bytes() == original_bytes
    assert repository.get(order.id) == order


def test_unversioned_existing_database_is_preserved(database_path: Path) -> None:
    connection = raw_connect(database_path)
    try:
        connection.execute("CREATE TABLE legacy (value TEXT)")
        connection.execute("INSERT INTO legacy VALUES (?)", ("keep",))
    finally:
        connection.close()
    original_bytes = database_path.read_bytes()
    with pytest.raises(PersistenceError):
        OrderRepository(database_path).initialize()
    assert database_path.read_bytes() == original_bytes
    connection = raw_connect(database_path)
    try:
        assert connection.execute("SELECT value FROM legacy").fetchone()[0] == "keep"
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 0
    finally:
        connection.close()


def test_schema_with_missing_constraints_is_rejected(database_path: Path) -> None:
    connection = raw_connect(database_path)
    try:
        # Same columns/types but missing the versioned constraints is incompatible.
        connection.execute(
            "CREATE TABLE orders (id INTEGER PRIMARY KEY, product_code TEXT, "
            "quantity INTEGER, unit_price_minor INTEGER, currency TEXT, status TEXT, "
            "created_at TEXT, updated_at TEXT) STRICT"
        )
        connection.execute("PRAGMA user_version = 1")
    finally:
        connection.close()
    original_bytes = database_path.read_bytes()
    with pytest.raises(PersistenceError, match="incompatible"):
        OrderRepository(database_path).initialize()
    assert database_path.read_bytes() == original_bytes


def test_version_one_without_table_is_rejected(database_path: Path) -> None:
    connection = raw_connect(database_path)
    try:
        connection.execute("PRAGMA user_version = 1")
    finally:
        connection.close()
    with pytest.raises(PersistenceError, match="incompatible"):
        OrderRepository(database_path).initialize()


def test_unsupported_nonwal_journal_mode_is_preserved(repository: OrderRepository) -> None:
    order = repository.create(data(), now=NOW)
    connection = raw_connect(repository.path)
    try:
        assert connection.execute("PRAGMA journal_mode = PERSIST").fetchone()[0] == "persist"
        # Journal mode is a connection setting except for WAL; hold this connection
        # for the injected repository connection below.
        with pytest.raises(PersistenceError, match="journal mode"):
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(db.sqlite3, "connect", lambda *a, **kw: connection)
                repository.initialize()
        assert_closed(connection)
    finally:
        connection.close()
    # A normal fresh connection can still load the unchanged order.
    assert repository.get(order.id) == order


def test_failed_directory_creation_is_safe(database_path: Path) -> None:
    blocker = database_path.parent / "file"
    blocker.write_text("keep", encoding="utf-8")
    with pytest.raises(PersistenceError, match="directory"):
        OrderRepository(blocker / "orders.db").initialize()
    assert blocker.read_text() == "keep"


def test_creation_failure_after_insert_rolls_back(
    repository: OrderRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: Any, **kwargs: Any) -> Order:
        raise ValueError("Injected construction failure")

    with monkeypatch.context() as patch:
        connections = track_connections(patch)
        patch.setattr(db, "create_order", fail)
        with pytest.raises(ValueError, match="construction failure"):
            repository.create(data(), now=NOW)
        assert len(connections) == 1
        assert_closed(connections[0])
    assert repository.list_orders() == []
    assert repository.create(data(), now=NOW).id > 0


def test_update_failure_after_sql_rolls_back(
    repository: OrderRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = repository.create(data(), now=NOW)

    class FailedUpdate(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
            cursor = super().execute(sql, parameters)
            if sql.startswith("UPDATE orders"):
                raise sqlite3.OperationalError("private injected update failure")
            return cursor

    with monkeypatch.context() as patch:
        connections = track_connections(patch, FailedUpdate)
        with pytest.raises(PersistenceError) as caught:
            repository.update_status(original.id, OrderStatus.CONFIRMED, now=LATER)
        assert "private" not in str(caught.value)
        assert_closed(connections[0])
    assert repository.get(original.id) == original


def test_initialization_failure_rolls_back_schema(
    database_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FailedVersion(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
            if sql == "PRAGMA user_version = 1":
                raise sqlite3.OperationalError("private version failure")
            return super().execute(sql, parameters)

    with monkeypatch.context() as patch:
        connections = track_connections(patch, FailedVersion)
        with pytest.raises(PersistenceError):
            OrderRepository(database_path).initialize()
        assert_closed(connections[0])
    connection = raw_connect(database_path)
    try:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 0
        assert connection.execute("SELECT name FROM sqlite_schema WHERE name = 'orders'").fetchone() is None
    finally:
        connection.close()
    OrderRepository(database_path).initialize()


def test_real_commit_lock_failure_rolls_back_and_releases_connection(
    repository: OrderRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    reader = raw_connect(repository.path)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM orders").fetchone()
    try:
        with monkeypatch.context() as patch:
            connections = track_connections(patch)
            waiting = OrderRepository(repository.path, timeout_seconds=0.05)
            with pytest.raises(DatabaseBusy):
                waiting.create(data(), now=NOW)
            assert_closed(connections[0])
    finally:
        reader.execute("ROLLBACK")
        reader.close()
    assert repository.list_orders() == []
    assert repository.create(data(), now=NOW).id > 0


def test_injected_commit_failure_attempts_rollback_and_closes(
    repository: OrderRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    statements: list[str] = []

    class FailedCommit(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
            statements.append(sql)
            if sql == "COMMIT":
                raise sqlite3.OperationalError("private commit failure")
            return super().execute(sql, parameters)

    with monkeypatch.context() as patch:
        connections = track_connections(patch, FailedCommit)
        with pytest.raises(PersistenceError):
            repository.create(data(), now=NOW)
        assert "ROLLBACK" in statements
        assert_closed(connections[0])
    assert repository.list_orders() == []


def test_rollback_failure_still_closes_and_discards_write(
    repository: OrderRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FailedRollback(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
            if sql in {"COMMIT", "ROLLBACK"}:
                raise sqlite3.OperationalError("private rollback failure")
            return super().execute(sql, parameters)

    with monkeypatch.context() as patch:
        connections = track_connections(patch, FailedRollback)
        with pytest.raises(PersistenceError, match="rolled back"):
            repository.create(data(), now=NOW)
        assert_closed(connections[0])
    assert repository.list_orders() == []


def test_connection_setup_failure_closes_connection(
    repository: OrderRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FailedSetup(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
            if sql == "PRAGMA synchronous = FULL":
                raise sqlite3.OperationalError("private setup failure")
            return super().execute(sql, parameters)

    with monkeypatch.context() as patch:
        connections = track_connections(patch, FailedSetup)
        with pytest.raises(PersistenceError):
            repository.check_health()
        assert_closed(connections[0])


def test_connections_close_on_success_and_domain_failure(
    repository: OrderRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        connections = track_connections(patch)
        order = repository.create(data(), now=NOW)
        repository.get(order.id)
        repository.list_orders()
        repository.check_health()
        with pytest.raises(InvalidStatusTransition):
            repository.update_status(order.id, OrderStatus.COMPLETED, now=LATER)
        with pytest.raises(OrderNotFound):
            repository.get(999)
        assert len(connections) == 6
        for connection in connections:
            assert_closed(connection)


def test_write_lock_timeout_is_controlled_and_recoverable(repository: OrderRepository) -> None:
    order = repository.create(data(), now=NOW)
    holder = raw_connect(repository.path)
    holder.execute("BEGIN IMMEDIATE")
    try:
        waiting = OrderRepository(repository.path, timeout_seconds=0.05)
        with pytest.raises(DatabaseBusy, match="busy"):
            waiting.update_status(order.id, OrderStatus.CONFIRMED, now=LATER)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert repository.get(order.id) == order
    assert repository.update_status(order.id, OrderStatus.CONFIRMED, now=LATER).status is OrderStatus.CONFIRMED


def test_conflicting_writer_reads_latest_state_after_wait(
    repository: OrderRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = repository.create(data(), now=NOW)
    holder = raw_connect(repository.path)
    holder.execute("BEGIN IMMEDIATE")
    attempted_write = Event()
    outcome: Queue[Order | BaseException] = Queue()

    def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = REAL_CONNECT(*args, **kwargs)
        connection.set_trace_callback(
            lambda statement: attempted_write.set() if statement == "BEGIN IMMEDIATE" else None
        )
        return connection

    def competing_update() -> None:
        try:
            outcome.put(repository.update_status(order.id, OrderStatus.CONFIRMED, now=LATER))
        except BaseException as error:
            outcome.put(error)

    with monkeypatch.context() as patch:
        patch.setattr(db.sqlite3, "connect", connect)
        worker = Thread(target=competing_update, daemon=True)
        worker.start()
        try:
            assert attempted_write.wait(timeout=3), "Writer did not reach transaction acquisition"
            holder.execute(
                "UPDATE orders SET status = ?, updated_at = ? WHERE id = ?",
                ("cancelled", "2026-12-04T12:01:00.000000Z", order.id),
            )
            holder.execute("COMMIT")
        finally:
            if holder.in_transaction:
                holder.execute("ROLLBACK")
            holder.close()
            worker.join(timeout=6)
        assert not worker.is_alive(), "Competing writer failed to finish within its bound"
    result = outcome.get(timeout=1)
    assert isinstance(result, InvalidStatusTransition)
    assert repository.get(order.id).status is OrderStatus.CANCELLED


@pytest.mark.parametrize("operation", ["get", "list", "create", "update", "health"])
def test_normal_operations_do_not_create_missing_database(database_path: Path, operation: str) -> None:
    repo = OrderRepository(database_path.parent / "missing-directory" / "missing.db")
    with pytest.raises(PersistenceError):
        if operation == "get":
            repo.get(1)
        elif operation == "list":
            repo.list_orders()
        elif operation == "create":
            repo.create(data(), now=NOW)
        elif operation == "update":
            repo.update_status(1, OrderStatus.CONFIRMED, now=LATER)
        else:
            repo.check_health()
    assert not repo.path.exists()
    assert not repo.path.parent.exists()


def test_health_empty_populated_and_no_persistent_change(repository: OrderRepository) -> None:
    repository.check_health()
    order = repository.create(data(), now=NOW)
    before = repository.path.read_bytes()
    repository.check_health()
    assert repository.path.read_bytes() == before
    assert repository.get(order.id) == order


def test_health_does_not_initialize_existing_empty_file(database_path: Path) -> None:
    database_path.touch()
    with pytest.raises(PersistenceError):
        OrderRepository(database_path).check_health()
    assert database_path.read_bytes() == b""


def test_corrupt_file_is_not_replaced(database_path: Path) -> None:
    content = b"not a database; preserve this content"
    database_path.write_bytes(content)
    repo = OrderRepository(database_path)
    for operation in (repo.initialize, repo.check_health):
        with pytest.raises(PersistenceError) as caught:
            operation()
        assert str(database_path) not in str(caught.value)
        assert "not a database" not in str(caught.value)
        assert database_path.read_bytes() == content


def test_temporary_database_files_can_be_removed_after_operations(repository: OrderRepository) -> None:
    order = repository.create(data(), now=NOW)
    repository.get(order.id)
    repository.update_status(order.id, OrderStatus.CONFIRMED, now=LATER)
    repository.check_health()
    repository.path.unlink()
    assert not repository.path.exists()
