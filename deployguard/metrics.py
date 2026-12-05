"""Per-application HTTP metrics with bounded labels and no global registration."""

from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest
from starlette.types import Scope

from deployguard.logging import elapsed_seconds, normalized_method, normalized_route

DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)
_OPERATIONAL_ROUTES = frozenset({
    "/health", "/metrics", "/docs", "/docs/oauth2-redirect", "/openapi.json", "/redoc",
})


class HttpMetrics:
    """Own one registry for one app; completed observations are guarded by HTTP code."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.requests = Counter(
            "deployguard_http_requests_total",
            "Completed instrumented requests; successful probes and documentation excluded.",
            ("method", "route", "status_code"), registry=self.registry,
        )
        self.duration = Histogram(
            "deployguard_http_request_duration_seconds",
            "Completed instrumented request duration in seconds.",
            ("method", "route"), buckets=DURATION_BUCKETS, registry=self.registry,
        )

    def observe(self, scope: Scope, status_code: int) -> None:
        if type(status_code) is not int or not 100 <= status_code <= 599:
            raise ValueError("A valid HTTP response status is required")
        route = normalized_route(scope)
        if route in _OPERATIONAL_ROUTES and status_code < 400:
            return
        duration = elapsed_seconds(scope)
        if duration is None:
            raise ValueError("A monotonic request duration is required")
        method = normalized_method(scope.get("method"))
        self.requests.labels(
            method=method, route=route, status_code=str(status_code)
        ).inc()
        self.duration.labels(method=method, route=route).observe(duration)

    def render(self) -> bytes:
        """Generate the whole payload before returning it to the HTTP layer."""
        return generate_latest(self.registry)
