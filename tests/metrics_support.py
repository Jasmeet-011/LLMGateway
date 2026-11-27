"""Helpers for the M19 metrics tests (D-124 to D-132). Not a test module.

`llmgateway.metrics` does not exist before M19, so it is imported inside functions, as
`stream_support` and `usage_support` do for the code of their milestones: a module-level import
would turn every test file that needs a helper into a collection error, and the red run would say
nothing about each test. The names under `TYPE_CHECKING` give mypy the real types.

What the tests read, and why only this:

- `Metrics.registry` and prometheus-client's own `get_sample_value` / `collect`, never the
  `Metrics` update methods (their names are the builder's choice). Every metric is moved by the
  component that owns its path (D-127), so a test drives the component and reads the registry.
- `value()` is 0.0 for a series that does not exist: in Prometheus an absent series and a 0 are
  both "has not moved". A test that needs to tell them apart uses `present()` or `labels_of()`.
- `rig()` is `create_app` over a scripted router on an alias `fast`, with one `Metrics` shared by
  the router, the recorder and the app, as `main` wires them (D-127).

`Gateway` builds its router without metrics (it predates M19), so `attach_metrics` replaces
`gateway.router` with a router over the same routes, policy, breaker policy and fake clocks, and
the new `metrics=` argument. Everything else about the gateway is unchanged.
"""

import asyncio
import importlib
import socket
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx
from auth_support import TEST_KEY, FakeKeyStore, make_authenticator
from fastapi import FastAPI
from stream_support import (
    ALIAS,
    Entry,
    Gateway,
    SequenceRandom,
    app_client,
)
from usage_support import FakeUsageStore, UsageAdapter, make_recorder

from llmgateway.app import create_app
from llmgateway.router import Router

if TYPE_CHECKING:
    from llmgateway.metrics import Metrics

# The eleven metrics, D-127 as amended (counters by the name their series carry).
METRIC_FAMILIES = (
    "gateway_requests_total",
    "gateway_request_duration_seconds",
    "gateway_stream_first_byte_seconds",
    "gateway_provider_attempts_total",
    "gateway_breaker_state",
    "gateway_breaker_transitions_total",
    "gateway_fallbacks_total",
    "gateway_ratelimit_decisions_total",
    "gateway_tokens_total",
    "gateway_cost_nanodollars_total",
    "gateway_usage_queue_depth",
)

# D-129, written out here: the finite upper bounds, in seconds.
EXPECTED_BUCKETS = (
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


def metrics_module() -> Any:
    return importlib.import_module("llmgateway.metrics")


def new_metrics() -> "Metrics":
    metrics: Metrics = metrics_module().Metrics()
    return metrics


# Reading a registry


@dataclass(frozen=True)
class Sample:
    name: str
    labels: Mapping[str, str]
    value: float


def samples(metrics: Any) -> list[Sample]:
    """Every sample of every family in the metrics' own registry, as the scrape would show."""
    found: list[Sample] = []
    for family in metrics.registry.collect():
        for sample in family.samples:
            found.append(Sample(sample.name, dict(sample.labels), float(sample.value)))
    return found


def value(metrics: Any, name: str, **labels: str) -> float:
    """The sample's value, or 0.0 when no such series exists."""
    found = metrics.registry.get_sample_value(name, labels)
    return 0.0 if found is None else float(found)


def present(metrics: Any, name: str, **labels: str) -> bool:
    return bool(metrics.registry.get_sample_value(name, labels) is not None)


def total(metrics: Any, name: str) -> float:
    """The sum of every series called `name` (for a histogram, name its `_count`)."""
    return sum(s.value for s in samples(metrics) if s.name == name)


def labels_of(metrics: Any, name: str, label: str) -> set[str]:
    """Every value the label has on the series called `name`."""
    return {s.labels[label] for s in samples(metrics) if s.name == name and label in s.labels}


def series_of(metrics: Any, name: str) -> dict[tuple[tuple[str, str], ...], float]:
    return {tuple(sorted(s.labels.items())): s.value for s in samples(metrics) if s.name == name}


def bucket_bounds(metrics: Any, name: str, **labels: str) -> list[float]:
    """The `le` of every `<name>_bucket` series with these labels, in exposition order."""
    bounds: list[float] = []
    for sample in samples(metrics):
        if sample.name != f"{name}_bucket":
            continue
        rest = {k: v for k, v in sample.labels.items() if k != "le"}
        if rest == labels:
            bounds.append(float(sample.labels["le"]))
    return bounds


def bucket_count(metrics: Any, name: str, le: str, **labels: str) -> float:
    """The cumulative count of the bucket whose `le` is that number, 0.0 if absent."""
    for sample in samples(metrics):
        if sample.name != f"{name}_bucket":
            continue
        rest = {k: v for k, v in sample.labels.items() if k != "le"}
        if rest == labels and float(sample.labels["le"]) == float(le):
            return sample.value
    return 0.0


# The app


def attach_metrics(gateway: Gateway, metrics: Any) -> Gateway:
    """Replaces the gateway's router by one over the same routes with `metrics` (see above)."""
    gateway.router = Router(
        {ALIAS: gateway.routes},
        policy=gateway.policy,
        breaker_policy=gateway.breaker_policy,
        sleep=gateway.sleep,
        clock=gateway.clock,
        random=SequenceRandom(0.5),
        wall_clock=gateway.wall,
        metrics=metrics,
    )
    return gateway


@dataclass
class Rig:
    app: FastAPI
    gateway: Gateway
    metrics: Any
    adapters: tuple[Any, ...]
    keys: FakeKeyStore
    recorder: Any = None
    usage_store: FakeUsageStore | None = None

    def client(self) -> httpx.AsyncClient:
        return app_client(self.app)


def rig(
    *adapters: Any,
    metrics: Any = None,
    limiter: Any = None,
    cache: Any = None,
    record: bool = False,
    keys: FakeKeyStore | None = None,
    id_factory: Callable[[], str] | None = None,
    entries: Sequence[Entry] | None = None,
    max_body_bytes: int | None = None,
    **gateway_settings: Any,
) -> Rig:
    """`create_app` over a scripted router (alias `fast`), a key store holding `TEST_KEY`, and one
    `Metrics` given to the router, the recorder (when `record`) and the app."""
    used = adapters or (UsageAdapter(),)
    held_metrics = metrics if metrics is not None else new_metrics()
    gateway = (
        Gateway(*used, entries=entries, **gateway_settings)
        if entries is not None
        else Gateway(*used, **gateway_settings)
    )
    attach_metrics(gateway, held_metrics)
    held = keys if keys is not None else FakeKeyStore(TEST_KEY)
    recorder, store = make_recorder(metrics=held_metrics) if record else (None, None)
    extra: dict[str, Any] = {}
    if max_body_bytes is not None:
        extra["max_body_bytes"] = max_body_bytes
    if id_factory is not None:
        extra["id_factory"] = id_factory
    app = create_app(
        router=gateway.router,
        authenticator=make_authenticator(held),
        recorder=recorder,
        limiter=limiter,
        cache=cache,
        metrics=held_metrics,
        **extra,
    )
    return Rig(app, gateway, held_metrics, tuple(used), held, recorder, store)


# Reading a scraped body


def scraped(text: str) -> dict[tuple[str, frozenset[tuple[str, str]]], float]:
    """Every sample of an exposition as (sample name, labels) -> value, by prometheus-client's own
    parser. prometheus-client writes label names sorted, not in declaration order, so a test that
    wants an exact series compares the parsed labels and never a full text line."""
    from prometheus_client.parser import text_string_to_metric_families

    found: dict[tuple[str, frozenset[tuple[str, str]]], float] = {}
    for family in text_string_to_metric_families(text):
        for sample in family.samples:
            found[(sample.name, frozenset(sample.labels.items()))] = float(sample.value)
    return found


def scraped_value(text: str, name: str, **labels: str) -> float | None:
    """The value of the one series `name` with exactly these labels in a scraped body, or None."""
    return scraped(text).get((name, frozenset(labels.items())))


# Real sockets


def free_port() -> int:
    """A port nothing listens on, as the OS hands it out. Closed again before it is returned."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
    return port


@contextmanager
def occupied_port() -> Iterator[int]:
    """A port some other socket is listening on, so that nobody else can bind it."""
    listener = socket.socket()
    exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
    if exclusive is not None:
        # Windows lets a second socket with SO_REUSEADDR (which the metrics server sets) bind a
        # port that is in use; an exclusive listener is what makes the bind fail there as on Linux.
        listener.setsockopt(socket.SOL_SOCKET, exclusive, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    try:
        yield int(listener.getsockname()[1])
    finally:
        listener.close()


def scrape_client() -> httpx.AsyncClient:
    """A client for the metrics port: no environment proxies, no key, short timeouts."""
    return httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(5.0))


async def quiet(turns: int = 200) -> None:
    for _ in range(turns):
        await asyncio.sleep(0)
