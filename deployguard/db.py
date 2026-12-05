"""Small SQLite repository with explicit transactions and no shared connections."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
import math
from pathlib import Path
import sqlite3

from pydantic import TypeAdapter, ValidationError

from deployguard.models import SQLITE_MAX_ID, Order, OrderCreate, OrderId, OrderStatus
from deployguard.orders import create_order, transition_order

SCHEMA_VERSION = 1
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_ID_ADAPTER = TypeAdapter(OrderId)
_COLUMNS = "id, product_code, quantity, unit_price_minor, currency, status, created_at, updated_at"
_SCHEMA = """
CREATE TABLE orders (
    id INTEGER PRIMARY KEY CHECK (id > 0),
    product_code TEXT NOT NULL CHECK (
        length(product_code) BETWEEN 1 AND 40
        AND product_code NOT GLOB '*[^A-Z0-9_-]*'
        AND instr(product_code, char(0)) = 0
    ),
    quantity INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 100),
    unit_price_minor INTEGER NOT NULL CHECK (unit_price_minor BETWEEN 1 AND 1000000),
    currency TEXT NOT NULL DEFAULT 'USD' CHECK (currency = 'USD'),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'confirmed', 'completed', 'cancelled')),
    created_at TEXT NOT NULL CHECK (
        length(created_at) = 27 AND substr(created_at, 27, 1) = 'Z'
    ),
    updated_at TEXT NOT NULL CHECK (
        length(updated_at) = 27 AND substr(updated_at, 27, 1) = 'Z'
        AND updated_at >= created_at
    )
) STRICT
"""


class OrderNotFound(LookupError):
    """No order exists for the validated ID."""


class DatabaseBusy(RuntimeError):
    """The database could not acquire its lock within the configured wait."""


class PersistenceError(RuntimeError):
    """A safe database failure without SQL, paths, or internal error messages."""


def _database_error(error: sqlite3.Error) -> DatabaseBusy | PersistenceError:
    code = getattr(error, "sqlite_errorcode", 0)
    if code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return DatabaseBusy("The database is busy; try again later")
    return PersistenceError("The database operation could not be completed")


def _utc_text(value: datetime) -> str:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("An aware datetime is required")
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _read_order(connection: sqlite3.Connection, order_id: int) -> Order:
    row = connection.execute(
        f"SELECT {_COLUMNS} FROM orders WHERE id = ?", (order_id,)
    ).fetchone()
    if row is None:
        raise OrderNotFound("Order not found")
    return _to_order(row)


def _to_order(row: sqlite3.Row) -> Order:
    try:
        return Order.model_validate(dict(row))
    except ValidationError as error:
        raise PersistenceError("Stored order data is invalid") from error


@contextmanager
def _transaction(
    connection: sqlite3.Connection, *, write: bool = False
) -> Iterator[None]:
    connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    try:
        yield
        connection.execute("COMMIT")
    except BaseException:
        # A failed COMMIT can leave the transaction open and holding locks.
        if connection.in_transaction:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error as error:
                # The enclosing connection helper still closes the connection.
                raise PersistenceError("The database transaction could not be rolled back") from error
        raise


class OrderRepository:
    """One file-backed repository; each method owns and closes its connection."""

    def __init__(self, path: Path, *, timeout_seconds: float = 5.0) -> None:
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be a finite positive number")
        path = Path(path)
        if str(path) == ":memory:":
            raise ValueError("The repository requires an on-disk database path")
        self.path = (path if path.is_absolute() else _PROJECT_ROOT / path).resolve()
        self.timeout_seconds = float(timeout_seconds)

    @contextmanager
    def _connection(self, *, create: bool = False) -> Iterator[sqlite3.Connection]:
        connection: sqlite3.Connection | None = None
        try:
            mode = "rwc" if create else "rw"
            connection = sqlite3.connect(
                self.path.as_uri() + f"?mode={mode}",
                uri=True,
                timeout=self.timeout_seconds,
                autocommit=True,
                check_same_thread=True,
            )
            connection.row_factory = sqlite3.Row
            journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
            if journal_mode.lower() != "delete":
                raise PersistenceError("Unsupported database journal mode")
            connection.execute("PRAGMA synchronous = FULL")
            yield connection
        except sqlite3.Error as error:
            raise _database_error(error) from error
        finally:
            if connection is not None:
                connection.close()

    def initialize(self) -> None:
        """Create only a fresh schema, or verify the existing version without resets."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise PersistenceError("The database directory could not be prepared") from error
        with self._connection(create=True) as connection:
            with _transaction(connection, write=True):
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                objects = connection.execute(
                    "SELECT type, name FROM sqlite_schema "
                    "WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' "
                    "ORDER BY type, name"
                ).fetchall()
                if version == 0 and not objects:
                    connection.execute(_SCHEMA)
                    connection.execute("PRAGMA user_version = 1")
                elif version != SCHEMA_VERSION:
                    raise PersistenceError("Unsupported database schema version")
                self._verify_schema(connection)

    @staticmethod
    def _verify_schema(connection: sqlite3.Connection) -> None:
        objects = connection.execute(
            "SELECT type, name FROM sqlite_schema "
            "WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' "
            "ORDER BY type, name"
        ).fetchall()
        if [tuple(row) for row in objects] != [("table", "orders")]:
            raise PersistenceError("The database schema is incompatible")
        row = connection.execute(
            "SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = 'orders'"
        ).fetchone()
        # Version 1 has a single known definition, including its CHECK constraints.
        if row is None or " ".join(row[0].split()) != " ".join(_SCHEMA.split()):
            raise PersistenceError("The database schema is incompatible")

    def create(self, data: OrderCreate, *, now: datetime) -> Order:
        data = OrderCreate.model_validate(data)
        timestamp = _utc_text(now)
        with self._connection() as connection:
            with _transaction(connection, write=True):
                cursor = connection.execute(
                    "INSERT INTO orders "
                    "(product_code, quantity, unit_price_minor, currency, status, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (data.product_code, data.quantity, data.unit_price_minor,
                     "USD", "pending", timestamp, timestamp),
                )
                if cursor.lastrowid is None:
                    raise PersistenceError("An order ID could not be allocated")
                order = create_order(data, order_id=cursor.lastrowid, now=now)
        return order

    def list_orders(self, *, limit: int = 20, offset: int = 0) -> list[Order]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be an integer between 1 and 100")
        if type(offset) is not int or not 0 <= offset <= SQLITE_MAX_ID:
            raise ValueError("offset must be a nonnegative SQLite-compatible integer")
        with self._connection() as connection:
            with _transaction(connection):
                rows = connection.execute(
                    f"SELECT {_COLUMNS} FROM orders ORDER BY id ASC LIMIT ? OFFSET ?",
                    (limit, offset),
                ).fetchall()
                orders = [_to_order(row) for row in rows]
        return orders

    def get(self, order_id: int) -> Order:
        order_id = _ID_ADAPTER.validate_python(order_id)
        with self._connection() as connection:
            with _transaction(connection):
                order = _read_order(connection, order_id)
        return order

    def update_status(
        self, order_id: int, target_status: OrderStatus, *, now: datetime
    ) -> Order:
        order_id = _ID_ADAPTER.validate_python(order_id)
        with self._connection() as connection:
            with _transaction(connection, write=True):
                current = _read_order(connection, order_id)
                updated = transition_order(current, target_status, now=now)
                if updated is not current:
                    connection.execute(
                        "UPDATE orders SET status = ?, updated_at = ? WHERE id = ?",
                        (updated.status.value, _utc_text(updated.updated_at), order_id),
                    )
        return updated

    def check_health(self) -> None:
        """Check basic read/schema access without creating a database or writing rows."""
        with self._connection() as connection:
            with _transaction(connection):
                connection.execute(f"SELECT {_COLUMNS} FROM orders LIMIT 1").fetchone()
