"""Integration tests: the metrics of the Compose stack (M19, D-126, D-131, D-081).

Marked `integration`: they need `docker compose up --build --wait` to be running, as the other
integration files do, and `LLMGATEWAY_BASE_URL` for the guard of D-081 (`compose_support`). Every
test calls the guard first (`base_url()` or `prometheus_url()`), so that with the variable unset
or not local it fails before any docker command or request. Prometheus's address is fixed here and
is a loopback address, as D-131 says: `http://127.0.0.1:9090`.

D-131 names four things, and one more tests the claim behind them:

- Prometheus's target for job `llmgateway` reports health `up` within 30 s, read from its API;
- inside the api container, `GET http://127.0.0.1:9100/metrics` with no key is 200 with
  `gateway_requests_total` in its body (through `docker compose exec`);
- from the host, `docker compose port api 9100` publishes nothing, and a TCP connection to
  `127.0.0.1:9100` fails; the second is only said once the stack is shown to be up, since a stack
  that is down refuses too;
- `GET /metrics` on the public port is 401 `invalid_api_key` without a key and 404 `not_found`
  with one, and neither body holds a metric name;
- Prometheus's UI is published on `127.0.0.1:9090` only, and what it scraped holds no tenant name
  (D-128): the series of `gateway_requests_total` after a request from a named tenant carry the
  labels of D-127 and nothing else;
- the labels a config instance carries are `provider_instance`, not `instance`: Prometheus gives
  every scraped series its own target label `instance` (`api:9100`) and renames a scraped label of
  that name `exported_instance`, which the in-process tests cannot see (D-127, amended 2026-12-06).
  After a request through the stack, Prometheus's query API finds
  `gateway_provider_attempts_total{provider_instance="mock",outcome="success"}`, and every series
  present of the five metrics that name an instance has `provider_instance` and no
  `exported_instance`. The mock-only stack never changes a breaker's state, so
  `gateway_breaker_transitions_total` has no series here; the unit test in
  `test_metrics_registry.py` covers it.

Not asserted, because it was not verified: what `docker compose port` prints for a port that is not
published (an empty line, `:0` or an error differ between versions). The test accepts any of them
and fails on a published host port.
"""

import json
import re
import socket
import time
from typing import Any

import httpx
import pytest
from compose_support import (
    BODY,
    METRICS_PORT,
    base_url,
    compose,
    create_key,
    gateway,
    prometheus_url,
    shared_key,
)
from prometheus_client.parser import text_string_to_metric_families

pytestmark = pytest.mark.integration

WAIT = 30.0
TENANT = "integration-metrics-tenant-x7"
NAMES_OF_LABELS = {"__name__", "job", "instance", "alias", "status", "cache"}
# The five metrics that name a config instance. The Compose stack runs the built-in mock-only
# config (D-044), whose one instance is called `mock`.
INSTANCE_METRICS = (
    "gateway_provider_attempts_total",
    "gateway_breaker_state",
    "gateway_breaker_transitions_total",
    "gateway_tokens_total",
    "gateway_cost_nanodollars_total",
)
MOCK_QUERIES = (
    'gateway_provider_attempts_total{provider_instance="mock",outcome="success"}',
    'gateway_breaker_state{provider_instance="mock"}',
    'gateway_tokens_total{provider_instance="mock",direction="input"}',
    'gateway_tokens_total{provider_instance="mock",direction="output"}',
    'gateway_cost_nanodollars_total{provider_instance="mock"}',
)

# Run inside the api container: a request with no key to the metrics port, as a script, because
# the image has Python and no curl.
SCRAPE_SCRIPT = (
    "import urllib.request\n"
    f"r = urllib.request.urlopen('http://127.0.0.1:{METRICS_PORT}/metrics', timeout=5)\n"
    "body = r.read().decode()\n"
    "print(r.status)\n"
    "print(body)\n"
)


def prometheus_get(path: str, **params: str) -> dict[str, Any]:
    with httpx.Client(base_url=prometheus_url(), timeout=10.0, trust_env=False) as client:
        response = client.get(path, params=params)
    assert response.status_code == 200, response.text
    data: dict[str, Any] = response.json()
    assert data["status"] == "success", data
    return data


def gateway_target() -> dict[str, Any] | None:
    targets = prometheus_get("/api/v1/targets")["data"]["activeTargets"]
    mine = [t for t in targets if t["labels"].get("job") == "llmgateway"]
    assert len(mine) <= 1, mine
    return mine[0] if mine else None


def test_prometheus_reports_the_gateway_target_up_within_30_seconds() -> None:
    prometheus_url()
    deadline = time.monotonic() + WAIT
    target = None
    while time.monotonic() < deadline:
        target = gateway_target()
        if target is not None and target["health"] == "up":
            break
        time.sleep(1.0)
    assert target is not None, "Prometheus has no target for job llmgateway"
    assert target["health"] == "up", target
    assert target["scrapeUrl"] == f"http://api:{METRICS_PORT}/metrics"
    assert target["lastError"] == ""


def test_prometheus_scrapes_only_the_one_job() -> None:
    prometheus_url()
    targets = prometheus_get("/api/v1/targets")["data"]["activeTargets"]
    assert {t["labels"]["job"] for t in targets} == {"llmgateway"}


def test_inside_the_api_container_the_metrics_port_answers_with_no_key() -> None:
    base_url()
    with gateway(shared_key()) as client:
        assert client.post("/v1/chat", json=BODY).status_code == 200
    result = compose("exec", "-T", "api", "python", "-c", SCRAPE_SCRIPT)
    assert result.returncode == 0, result.stderr
    status, _, body = result.stdout.partition("\n")
    assert status == "200"
    assert "gateway_requests_total" in body
    # prometheus-client writes label names sorted, so the labels are compared as a set.
    series = {
        frozenset(sample.labels.items())
        for family in text_string_to_metric_families(body)
        for sample in family.samples
        if sample.name == "gateway_requests_total"
    }
    assert frozenset({("alias", "mock"), ("status", "200"), ("cache", "bypass")}) in series


def test_the_metrics_port_is_not_published_on_the_host() -> None:
    base_url()
    result = compose("port", "api", str(METRICS_PORT))
    output = result.stdout + result.stderr
    # A published port prints `<address>:<host port>`; none, or port 0, is not published.
    ports = re.findall(r"(?:\d{1,3}(?:\.\d{1,3}){3}|\[[0-9a-f:]*\]|::):(\d+)", output)
    assert [p for p in ports if p != "0"] == [], output


def test_a_tcp_connection_to_9100_on_the_host_fails_while_the_stack_is_up() -> None:
    base_url()
    with gateway() as client:
        # The stack is up: otherwise a refusal would say nothing.
        assert client.get("/healthz").status_code == 200
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", METRICS_PORT), timeout=3.0).close()


def test_metrics_on_the_public_port_is_401_without_a_key_and_404_with_one() -> None:
    base_url()
    key = shared_key()
    with gateway(key) as client:
        assert client.post("/v1/chat", json=BODY).status_code == 200
        with_key = client.get("/metrics")
    with gateway() as client:
        without = client.get("/metrics")
    assert without.status_code == 401
    assert without.json()["error"]["code"] == "invalid_api_key"
    assert with_key.status_code == 404
    assert with_key.json()["error"]["code"] == "not_found"
    for response in (without, with_key):
        assert "gateway_" not in response.text
        assert "# TYPE" not in response.text


def test_prometheus_publishes_its_ui_on_the_loopback_address_only() -> None:
    base_url()
    result = compose("port", "prometheus", "9090")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "127.0.0.1:9090"


def test_what_prometheus_scraped_carries_no_tenant_key_or_request_id() -> None:
    prometheus_url()
    key = create_key(TENANT)
    key_id = key.split("_")[1]
    with gateway(key) as client:
        for _ in range(3):
            response = client.post("/v1/chat", json=BODY)
            assert response.status_code == 200
        request_id = response.headers["x-request-id"]
    deadline = time.monotonic() + WAIT
    series: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        series = prometheus_get("/api/v1/query", query="gateway_requests_total")["data"]["result"]
        if any(
            s["metric"].get("alias") == "mock" and s["metric"].get("status") == "200"
            for s in series
        ):
            break
        time.sleep(1.0)
    assert series, "Prometheus has no gateway_requests_total after 30 s"
    for sample in series:
        assert set(sample["metric"]) <= NAMES_OF_LABELS, sample["metric"]
    everything = json.dumps(
        prometheus_get("/api/v1/series", **{"match[]": '{__name__=~"gateway_.*"}'})["data"]
    )
    for secret in (TENANT, key_id, request_id, key):
        assert secret not in everything


def test_prometheus_names_the_config_instance_provider_instance_not_exported_instance() -> None:
    prometheus_url()
    with gateway(shared_key()) as client:
        for _ in range(3):
            assert client.post("/v1/chat", json=BODY).status_code == 200
    deadline = time.monotonic() + WAIT
    found: dict[str, list[dict[str, Any]]] = {}
    while time.monotonic() < deadline:
        found = {
            query: prometheus_get("/api/v1/query", query=query)["data"]["result"]
            for query in MOCK_QUERIES
        }
        if all(found.values()):
            break
        time.sleep(1.0)
    for query, result in found.items():
        assert result, f"Prometheus has no series for {query} after 30 s"
    # Every series of the five metrics, whatever its labels, in Prometheus.
    for name in INSTANCE_METRICS:
        series = prometheus_get("/api/v1/query", query=name)["data"]["result"]
        for sample in series:
            assert "exported_instance" not in sample["metric"], sample["metric"]
            assert "provider_instance" in sample["metric"], sample["metric"]
    # The instance label Prometheus attaches is the scrape target, not a provider.
    attempts = prometheus_get("/api/v1/query", query=INSTANCE_METRICS[0])["data"]["result"]
    assert attempts
    assert {s["metric"]["provider_instance"] for s in attempts} == {"mock"}
    assert {s["metric"]["instance"] for s in attempts} == {f"api:{METRICS_PORT}"}
