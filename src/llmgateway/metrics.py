"""Prometheus metrics: what the gateway is doing, readable while it runs (M19).

Why it exists: the breaker's state, the fallback rate, latency by alias and spend were
visible only in log lines and load-test reports. A scrape endpoint shows them live, to an
operator's Prometheus, without reading logs (D-124).

Key design choices:

- Eleven metrics: the ten PLAN.md lists, and the breaker transitions counter the owner
  added because a scrape samples the state gauge and misses a half-open state that lasts
  one probe. Each moves where the matching log line or usage record is made, so a metric
  cannot disagree with the log (D-127). They live in this object's own
  `CollectorRegistry`, with no process or platform collector, and `_created` series are
  turned off on import, so a scrape shows these eleven families and nothing else.
- A config instance is the label `provider_instance`, the response field's name, never
  `instance`: Prometheus attaches its own `instance` and `job` to every scraped series and
  renames a scraped label of the same name `exported_<name>` (D-127, amended).
- Every label value comes from a bounded set: config instance names, configured aliases
  (or `-` for a request that never named one the router accepted), HTTP statuses and
  fixed enums. No tenant, key id, request id, prompt, output or error text is ever a
  label: a scrape must not tell one tenant's operator about another, and a client must
  not be able to grow Prometheus's memory by sending made-up values (D-128).
- Both histograms use one explicit ladder from 1 ms to 120 s, finer where the gateway's
  own cost and a fast provider live, with edges at the router's 30, 60 and 90 s (D-129).
- Updating a metric never fails a request and never waits: each update is a label lookup
  and a float addition under one value's lock, with no I/O. Any exception is caught and
  logged once per metric by class name, so a broken metric costs that metric only
  (D-130).
- The values are per process, like the breakers. With several workers each would need
  prometheus-client's multiprocess mode, which is not built (D-130).
- `start_server` serves the registry with prometheus-client's own threaded HTTP server on
  a separate port, so a scrape runs on that thread, never on the event loop, and never on
  the public port. A port that cannot be bound is logged and the gateway serves without
  it: metrics observe the gateway, they are not what it serves (D-126).
"""

import asyncio
import logging
from collections.abc import Callable
from typing import Final
from wsgiref.simple_server import WSGIServer

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    disable_created_metrics,
    generate_latest,
    start_http_server,
)

from llmgateway.providers.base import (
    ProviderAuthError,
    ProviderBadRequest,
    ProviderError,
    ProviderRateLimited,
    ProviderTimeout,
    ProviderUnavailable,
)

# Process-wide in prometheus-client: no `_created` series on any counter or histogram.
# The library declares it without annotations (0.26.0); it takes nothing and returns None.
disable_created_metrics()  # type: ignore[no-untyped-call]

logger = logging.getLogger("llmgateway.metrics")

# Upper bounds in seconds, then +Inf (D-129).
BUCKETS: Final = (
    0.001,
    0.002,
    0.003,
    0.005,
    0.01,
    0.02,
    0.03,
    0.05,
    0.1,
    0.2,
    0.5,
    1.0,
    2.0,
    5.0,
    10.0,
    20.0,
    30.0,
    60.0,
    90.0,
    120.0,
)
# The alias label of a request the router never accepted an alias for; no alias can be
# this, since an alias starts with a letter or digit (D-044, D-127).
NO_ALIAS: Final = "-"
_BREAKER_VALUES: Final = {"closed": 0, "half_open": 1, "open": 2}


def outcome_of(error: ProviderError) -> str:
    """The `outcome` label of a failed attempt: its error's kind (D-127)."""
    match error:
        case ProviderTimeout():
            return "timeout"
        case ProviderUnavailable():
            return "unavailable"
        case ProviderRateLimited():
            return "rate_limited"
        case ProviderBadRequest():
            return "bad_request"
        case ProviderAuthError():
            return "auth"
        case _:
            return "other"


class Metrics:
    """The gateway's eleven metrics, in a registry of their own; updates never raise."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        r = self.registry
        self._requests = Counter(
            "gateway_requests",
            "Requests answered, by alias, HTTP status and what the cache did.",
            ["alias", "status", "cache"],
            registry=r,
        )
        self._duration = Histogram(
            "gateway_request_duration_seconds",
            "Time from the request reaching the gateway to its response's end.",
            ["alias", "stream"],
            buckets=BUCKETS,
            registry=r,
        )
        self._first_byte = Histogram(
            "gateway_stream_first_byte_seconds",
            "Time from a stream's request reaching the gateway to its first event.",
            ["alias"],
            buckets=BUCKETS,
            registry=r,
        )
        self._attempts = Counter(
            "gateway_provider_attempts",
            "Provider calls, by config instance and how the provider ended them.",
            ["provider_instance", "outcome"],
            registry=r,
        )
        self._breaker = Gauge(
            "gateway_breaker_state",
            "Circuit breaker of each config instance: 0 closed, 1 half_open, 2 open.",
            ["provider_instance"],
            registry=r,
        )
        self._transitions = Counter(
            "gateway_breaker_transitions",
            "Circuit breaker state changes of each config instance, by from and to state.",
            ["provider_instance", "from_state", "to_state"],
            registry=r,
        )
        self._fallbacks = Counter(
            "gateway_fallbacks",
            "Moves from one alias entry to the next.",
            ["alias", "from_instance", "to_instance"],
            registry=r,
        )
        self._ratelimit = Counter(
            "gateway_ratelimit_decisions",
            "Rate limiter results: allowed, refused (429), unavailable (no decision).",
            ["result"],
            registry=r,
        )
        self._tokens = Counter(
            "gateway_tokens",
            "Tokens the providers reported, by config instance and direction.",
            ["provider_instance", "direction"],
            registry=r,
        )
        self._cost = Counter(
            "gateway_cost_nanodollars",
            "Cost of provider calls in nano-dollars, by config instance.",
            ["provider_instance"],
            registry=r,
        )
        self._queue_depth = Gauge(
            "gateway_usage_queue_depth",
            "Usage records queued and not yet taken by the writer.",
            registry=r,
        )
        # Metric names whose update has failed once; only the event loop adds to it.
        self._failed: set[str] = set()

    def render(self) -> bytes:
        """This registry in Prometheus's text format, as a scrape would get it."""
        return generate_latest(self.registry)

    def _failure(self, metric: str, exc: Exception) -> None:
        # Once per metric: a broken metric must not write a line per request (D-130).
        if metric in self._failed:
            return
        self._failed.add(metric)
        logger.error("metrics_update_failed metric=%s error=%s", metric, type(exc).__name__)

    def request(
        self, alias: str | None, status: int, cache: str, stream: bool, seconds: float
    ) -> None:
        label = alias if alias is not None else NO_ALIAS
        try:
            self._requests.labels(label, str(status), cache).inc()
        except Exception as exc:
            self._failure("gateway_requests_total", exc)
        try:
            self._duration.labels(label, "true" if stream else "false").observe(seconds)
        except Exception as exc:
            self._failure("gateway_request_duration_seconds", exc)

    def first_byte(self, alias: str, seconds: float) -> None:
        try:
            self._first_byte.labels(alias).observe(seconds)
        except Exception as exc:
            self._failure("gateway_stream_first_byte_seconds", exc)

    def attempt(self, instance: str, outcome: str) -> None:
        try:
            self._attempts.labels(instance, outcome).inc()
        except Exception as exc:
            self._failure("gateway_provider_attempts_total", exc)

    def breaker_built(self, instance: str) -> None:
        """A new breaker starts closed (D-127)."""
        try:
            self._breaker.labels(instance).set(_BREAKER_VALUES["closed"])
        except Exception as exc:
            self._failure("gateway_breaker_state", exc)

    def breaker_moved(self, instance: str, from_state: str, to_state: str) -> None:
        """One state change: the gauge, and the counter a scrape cannot miss (D-127)."""
        try:
            self._breaker.labels(instance).set(_BREAKER_VALUES[to_state])
        except Exception as exc:
            self._failure("gateway_breaker_state", exc)
        try:
            self._transitions.labels(instance, from_state, to_state).inc()
        except Exception as exc:
            self._failure("gateway_breaker_transitions_total", exc)

    def fallback(self, alias: str, from_instance: str, to_instance: str) -> None:
        try:
            self._fallbacks.labels(alias, from_instance, to_instance).inc()
        except Exception as exc:
            self._failure("gateway_fallbacks_total", exc)

    def ratelimit(self, result: str) -> None:
        try:
            self._ratelimit.labels(result).inc()
        except Exception as exc:
            self._failure("gateway_ratelimit_decisions_total", exc)

    def usage(self, instance: str, input_tokens: int, output_tokens: int, cost: int) -> None:
        try:
            self._tokens.labels(instance, "input").inc(input_tokens)
            self._tokens.labels(instance, "output").inc(output_tokens)
        except Exception as exc:
            self._failure("gateway_tokens_total", exc)
        try:
            self._cost.labels(instance).inc(cost)
        except Exception as exc:
            self._failure("gateway_cost_nanodollars_total", exc)

    def watch_queue(self, depth: Callable[[], int]) -> None:
        """The queue-depth gauge reads `depth` when scraped, on the server's thread."""
        try:
            self._queue_depth.set_function(depth)
        except Exception as exc:
            self._failure("gateway_usage_queue_depth", exc)


def start_server(metrics: Metrics, addr: str, port: int) -> WSGIServer | None:
    """Serves the registry on its own port, in a daemon thread; None if it cannot bind."""
    try:
        server, _thread = start_http_server(port, addr, metrics.registry)
    except OSError as exc:
        # The gateway serves without it; Prometheus will show the target down (D-126).
        logger.warning("metrics_unavailable reason=bind error=%s", type(exc).__name__)
        return None
    return server


async def stop_server(server: WSGIServer) -> None:
    """Stops the server; its poll loop can take half a second, so off the event loop."""
    await asyncio.to_thread(server.shutdown)
    server.server_close()
