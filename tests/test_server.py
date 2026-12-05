"""Focused operational logging checks; no successful server listener is started."""

from collections.abc import Iterator
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any

import pytest

from deployguard.logging import configure_logging
import deployguard.server as server

ROOT = Path(__file__).resolve().parent.parent
SECRET = "synthetic-secret-server-must-not-print"
LOGGER_NAMES = ("uvicorn", "uvicorn.error", "uvicorn.asgi", "asyncio", "uvicorn.access")


@pytest.fixture(autouse=True)
def restore_server_configuration(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    states = {
        name: (list(logger.handlers), logger.level, logger.propagate, logger.disabled)
        for name in LOGGER_NAMES if (logger := logging.getLogger(name)) is not None
    }
    monkeypatch.setattr(server, "_handler", None)
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    yield
    for name, (handlers, level, propagate, disabled) in states.items():
        logger = logging.getLogger(name)
        logger.handlers = handlers
        logger.setLevel(level)
        logger.propagate = propagate
        logger.disabled = disabled
    if server._handler is not None:
        server._handler.close()


@pytest.mark.parametrize(("level", "expected"), [
    (logging.INFO, "INFO"), (logging.WARNING, "WARNING"),
    (logging.ERROR, "ERROR"), (logging.CRITICAL, "CRITICAL"),
])
def test_sanitized_formatter_retains_severity(level: int, expected: str) -> None:
    error = RuntimeError(SECRET)
    record = logging.LogRecord(
        "uvicorn.error", level, SECRET, 1, SECRET + " %s", (SECRET,),
        (RuntimeError, error, None), func=SECRET, sinfo=SECRET,
    )
    record.exc_text = SECRET
    record.private_value = SECRET
    payload = server.ServerJsonFormatter().format(record)
    event = json.loads(payload)
    assert set(event) == {"timestamp", "level", "service", "event"}
    assert event["level"] == expected
    assert event["service"] == "deployguard-server"
    assert event["timestamp"].endswith("Z")
    assert datetime.fromisoformat(event["timestamp"]).utcoffset().total_seconds() == 0
    assert SECRET not in payload
    assert "Traceback" not in payload


@pytest.mark.parametrize(("message", "event"), [
    ("Application startup complete.", "server_started"),
    ("Application startup failed. Exiting.", "server_startup_failed"),
    ("Application shutdown complete.", "server_stopped"),
    ("Exception in ASGI application\n", "server_request_failed"),
    ("Exception in 'lifespan' protocol\n", "server_lifespan_failed"),
])
def test_known_events_do_not_interpolate_arguments(message: str, event: str) -> None:
    record = logging.LogRecord("uvicorn.error", logging.ERROR, "", 0,
                               message, (SECRET,), None)
    payload = server.ServerJsonFormatter().format(record)
    assert json.loads(payload)["event"] == event
    assert SECRET not in payload


def test_message_objects_are_never_stringified() -> None:
    class Unsafe:
        def __str__(self) -> str:
            raise AssertionError(SECRET)
    record = logging.LogRecord("uvicorn.error", logging.ERROR, "", 0, Unsafe(), (), None)
    assert json.loads(server.ServerJsonFormatter().format(record))["event"] == "server_error"


def test_logger_ownership_idempotence_and_application_preservation(
    capsys: pytest.CaptureFixture[str],
) -> None:
    app_logger = configure_logging()
    root = logging.getLogger()
    app_before = (list(app_logger.handlers), app_logger.level, app_logger.propagate)
    root_before = (list(root.handlers), root.level)
    server.configure_server_logging()
    handler = server._handler
    server.configure_server_logging()
    assert server._handler is handler
    for name in LOGGER_NAMES[:-1]:
        logger = logging.getLogger(name)
        assert logger.handlers == [handler]
        assert logger.propagate is False
        assert logger.level == logging.INFO
        assert not logger.disabled
        logger.warning(SECRET)
    assert logging.getLogger("uvicorn.access").handlers == []
    assert logging.getLogger("uvicorn.access").propagate is False
    assert (list(app_logger.handlers), app_logger.level, app_logger.propagate) == app_before
    assert (list(root.handlers), root.level) == root_before
    output = capsys.readouterr().out
    assert len(output.splitlines()) == 4
    assert SECRET not in output
    app_logger.info("", extra={"event_fields": {"event": "application_started"}})
    assert json.loads(capsys.readouterr().out)["service"] == "deployguard"


def test_main_pins_reviewed_defaults_without_starting_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    monkeypatch.setattr(server.uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))
    server.main([])
    assert sys.excepthook is server.report_unhandled_exception
    assert calls == [("deployguard.main:create_app", {
        "factory": True, "host": "127.0.0.1", "port": 8000,
        "workers": 1, "reload": False, "lifespan": "on",
        "loop": "asyncio", "http": "h11", "access_log": False,
        "log_config": None, "log_level": "info", "proxy_headers": False,
        "timeout_graceful_shutdown": 10, "use_colors": False,
    })]


def test_bind_configuration_is_explicit_and_does_not_start_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(server.uvicorn, "run", lambda app, **kwargs: calls.append(kwargs))
    server.main(["--host", "0.0.0.0", "--port", "8080"])
    assert calls[0]["host"] == "0.0.0.0"
    assert calls[0]["port"] == 8080
    # This exercises configuration only; uvicorn.run is replaced above.


@pytest.mark.parametrize("arguments", [
    ["--host", SECRET], ["--port", SECRET], ["--port", "0"],
    ["--port", "65536"], ["--unknown", SECRET],
])
def test_invalid_options_fail_before_uvicorn(
    arguments: list[str], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Invalid options must not reach Uvicorn")
    monkeypatch.setattr(server.uvicorn, "run", unexpected)
    with pytest.raises(ValueError):
        server.main(arguments)
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


@pytest.mark.parametrize("failure", [RuntimeError(SECRET), SystemExit(3)])
def test_original_run_failure_propagates(
    failure: BaseException, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise failure
    monkeypatch.setattr(server.uvicorn, "run", fail)
    with pytest.raises(type(failure)) as caught:
        server.main([])
    assert caught.value is failure


def test_unhandled_report_has_safe_error_event(capsys: pytest.CaptureFixture[str]) -> None:
    server.configure_server_logging()
    server.report_unhandled_exception(RuntimeError, RuntimeError(SECRET), None)
    output = capsys.readouterr().out
    event = json.loads(output)
    assert event["level"] == "ERROR"
    assert event["event"] == "server_unhandled_exception"
    assert SECRET not in output


def test_broken_output_does_not_mask_original_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    class BrokenStream:
        def write(self, value: str) -> None:
            raise OSError(SECRET)
        def flush(self) -> None:
            raise OSError(SECRET)
    failure = RuntimeError(SECRET)
    def fail(*args: Any, **kwargs: Any) -> None:
        raise failure
    monkeypatch.setattr(server.uvicorn, "run", fail)
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", BrokenStream())
        patch.setattr(sys, "stderr", BrokenStream())
        server.configure_server_logging()
        server.report_unhandled_exception(RuntimeError, failure, None)
        with pytest.raises(RuntimeError) as caught:
            server.main([])
        assert caught.value is failure


@pytest.mark.parametrize("case", ["factory", "lifespan", "options"])
def test_real_failed_launcher_process_has_nonzero_exit_without_sensitive_output(case: str) -> None:
    base = ROOT / ".tmp"
    base.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="server-test-", dir=base) as directory:
        database = Path(directory) / "never-created.db"
        environment = dict(os.environ)
        environment["DEPLOYGUARD_DB_PATH"] = str(database)
        command = [sys.executable, "-B", "-W", "always", "-m", "deployguard.server"]
        if case == "factory":
            # Pydantic rejects this before SQLite initialization or a listening socket.
            environment["DEPLOYGUARD_DB_TIMEOUT_SECONDS"] = SECRET
        elif case == "lifespan":
            # A directory cannot be opened as a SQLite file; lifespan fails before bind.
            database.mkdir()
            environment["DEPLOYGUARD_DB_TIMEOUT_SECONDS"] = "0.05"
        else:
            command += ["--port", SECRET]
        result = subprocess.run(
            command, cwd=ROOT, env=environment, capture_output=True, text=True, timeout=20,
        )
        assert result.returncode != 0
        assert result.stderr == ""
        assert SECRET not in result.stdout
        assert str(database) not in result.stdout
        assert "Traceback" not in result.stdout
        events = [json.loads(line) for line in result.stdout.splitlines()]
        assert any(event["level"] == "ERROR" for event in events)
        if case == "lifespan":
            from uvicorn.server import STARTUP_FAILURE
            assert result.returncode == STARTUP_FAILURE
            assert any(event["event"] == "application_startup_failed" for event in events)
            assert events[-1]["event"] == "server_startup_failed"
            assert database.is_dir() and not list(database.iterdir())
        else:
            assert events[-1]["event"] == "server_unhandled_exception"
            assert not database.exists()
