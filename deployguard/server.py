"""Local-first Uvicorn launcher with bounded, sanitized server-owned events."""

import argparse
from datetime import UTC, datetime
from ipaddress import ip_address
import json
import logging
import sys
from types import TracebackType

import uvicorn

from deployguard.logging import JsonStdoutHandler

_EVENTS = {
    "Started server process [%d]": "server_process_started",
    "Waiting for application startup.": "server_starting",
    "Application startup complete.": "server_started",
    "Application startup failed. Exiting.": "server_startup_failed",
    "Shutting down": "server_stopping",
    "Waiting for application shutdown.": "server_shutdown_waiting",
    "Application shutdown complete.": "server_stopped",
    "Application shutdown failed. Exiting.": "server_shutdown_failed",
    "Finished server process [%d]": "server_process_stopped",
    "Exception in ASGI application\n": "server_request_failed",
    "Exception in 'lifespan' protocol\n": "server_lifespan_failed",
    "Unhandled server exception.": "server_unhandled_exception",
}
_handler: JsonStdoutHandler | None = None


class ServerJsonFormatter(logging.Formatter):
    """Never interpolate messages or render exception, stack, or arbitrary extra data."""

    def format(self, record: logging.LogRecord) -> str:
        level = (
            "CRITICAL" if record.levelno >= logging.CRITICAL else
            "ERROR" if record.levelno >= logging.ERROR else
            "WARNING" if record.levelno >= logging.WARNING else
            "INFO" if record.levelno >= logging.INFO else "DEBUG"
        )
        fallback = (
            "server_error" if record.levelno >= logging.ERROR else
            "server_warning" if record.levelno >= logging.WARNING else "server_info"
        )
        event = _EVENTS.get(record.msg, fallback) if type(record.msg) is str else fallback
        return json.dumps({
            "timestamp": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": level,
            "service": "deployguard-server",
            "event": event,
        }, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def configure_server_logging() -> None:
    """Configure only managed server loggers; root and application loggers are untouched."""
    global _handler
    if _handler is None:
        _handler = JsonStdoutHandler()
        _handler.setFormatter(ServerJsonFormatter())
    for name in ("uvicorn", "uvicorn.error", "uvicorn.asgi", "asyncio"):
        logger = logging.getLogger(name)
        logger.handlers = [_handler]
        logger.setLevel(logging.INFO)
        logger.propagate = False
        logger.disabled = False
    access = logging.getLogger("uvicorn.access")
    access.handlers = []
    access.propagate = False
    access.disabled = False


def report_unhandled_exception(
    exception_type: type[BaseException],
    exception: BaseException,
    traceback: TracebackType | None,
) -> None:
    """Change uncaught main-thread reporting only; Python retains its nonzero exit."""
    logging.getLogger("uvicorn.error").error("Unhandled server exception.")


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse's normal diagnostic echoes potentially sensitive submitted values.
        raise ValueError("Invalid server options")


def main(argv: list[str] | None = None) -> None:
    configure_server_logging()
    # Installed only on explicit launcher execution, never on module import.
    sys.excepthook = report_unhandled_exception
    parser = _ArgumentParser(description="Start DeployGuard with sanitized server logging.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind IP address; default: 127.0.0.1")
    parser.add_argument("--port", default=8000, type=int, help="TCP port; default: 8000")
    options = parser.parse_args(argv)
    ip_address(options.host)
    if not 1 <= options.port <= 65535:
        raise ValueError("Invalid server port")
    uvicorn.run(
        "deployguard.main:create_app",
        factory=True,
        host=options.host,
        port=options.port,
        workers=1,
        reload=False,
        lifespan="on",
        loop="asyncio",
        http="h11",
        access_log=False,
        log_config=None,
        log_level="info",
        proxy_headers=False,
        timeout_graceful_shutdown=10,
        use_colors=False,
    )


if __name__ == "__main__":
    main()
