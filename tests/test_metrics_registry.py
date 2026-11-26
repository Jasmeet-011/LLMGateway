"""Tests for the `Metrics` object itself: its registry, its eleven families and its buckets
(M19, D-127, D-129, D-130, PLAN.md "M19 Prometheus metrics").

Written from D-127 ("exactly the eleven metrics ... each in that object's own
`CollectorRegistry`. No
other collector is registered ... and the `_created` series are turned off ... when `metrics.py` is
imported"), D-129 (the bucket constant "and a test pins them") and FLOW.md section 14.

- the exposition holds the eleven families, with their types, and nothing else: no process, platform
  or GC collector, and no `_created` series, with or without traffic;
- every `Metrics()` has its own registry, so two objects never share a count, and the default
  registry of prometheus-client is not used;
- `BUCKETS` is D-129's tuple, and both histograms expose exactly those bounds and `+Inf`, 23 series
  per label combination;
- each HELP text is fixed and non-empty, the same on every object and after traffic.

Metrics are moved through the components that own them (a request through the app), never through
`Metrics`' update methods, whose names are the builder's choice.
"""

import math
import re
from typing import Any

import pytest
from metrics_support import (
    EXPECTED_BUCKETS,
    METRIC_FAMILIES,
    bucket_bounds,
    metrics_module,
    new_metrics,
    rig,
    samples,
    value,
)
from stream_support import chat_body, stream_body

EXPECTED_TYPES = {
    "gateway_requests_total": "counter",
    "gateway_request_duration_seconds": "histogram",
    "gateway_stream_first_byte_seconds": "histogram",
    "gateway_provider_attempts_total": "counter",
    "gateway_breaker_state": "gauge",
    "gateway_breaker_transitions_total": "counter",
    "gateway_fallbacks_total": "counter",
    "gateway_ratelimit_decisions_total": "counter",
    "gateway_tokens_total": "counter",
    "gateway_cost_nanodollars_total": "counter",
    "gateway_usage_queue_depth": "gauge",
}


def type_lines(text: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for line in text.splitlines():
        match = re.fullmatch(r"# TYPE (\S+) (\S+)", line)
        if match:
            found[match.group(1)] = match.group(2)
    return found


def help_lines(text: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for line in text.splitlines():
        match = re.fullmatch(r"# HELP (\S+) (.*)", line)
        if match:
            found[match.group(1)] = match.group(2)
    return found


async def some_traffic(rig_: Any) -> None:
    async with rig_.client() as client:
        assert (await client.post("/v1/chat", json=chat_body())).status_code == 200
        assert (await client.post("/v1/chat", json=stream_body())).status_code == 200
        assert (await client.post("/v1/chat", json=chat_body(model="nope"))).status_code == 400


def test_buckets_are_d_129s_twenty_finite_bounds_as_floats() -> None:
    buckets = metrics_module().BUCKETS
    assert tuple(buckets) == EXPECTED_BUCKETS
    assert len(buckets) == 20
    assert all(isinstance(bound, float) for bound in buckets)
    assert list(buckets) == sorted(set(buckets))
    assert math.inf not in buckets


def test_a_new_metrics_renders_bytes_with_exactly_the_ten_families_and_their_types() -> None:
    body = new_metrics().render()
    assert isinstance(body, bytes)
    assert type_lines(body.decode("utf-8")) == EXPECTED_TYPES
    assert set(EXPECTED_TYPES) == set(METRIC_FAMILIES)


@pytest.mark.asyncio
async def test_after_traffic_the_exposition_has_only_the_families_and_no_created_series() -> None:
    rig_ = rig()
    await some_traffic(rig_)
    text = rig_.metrics.render().decode("utf-8")
    assert type_lines(text) == EXPECTED_TYPES
    assert "_created" not in text
    for name in ("process_", "python_", "gc_", "platform"):
        assert name not in text, name
    # Every sample belongs to one of the eleven families (histograms add _bucket, _count, _sum).
    for sample in samples(rig_.metrics):
        base = re.sub(r"_(bucket|count|sum)$", "", sample.name)
        assert sample.name in METRIC_FAMILIES or base in METRIC_FAMILIES, sample.name


def test_the_registry_holds_no_collector_but_the_ten_metrics() -> None:
    metrics = new_metrics()
    names = {family.name for family in metrics.registry.collect()}
    # A counter's family name drops `_total`; everything else is as listed.
    expected = {re.sub(r"_total$", "", name) for name in METRIC_FAMILIES}
    assert names == expected


def test_each_metrics_has_its_own_registry_and_it_is_not_the_default_one() -> None:
    import prometheus_client

    first, second = new_metrics(), new_metrics()
    assert first.registry is not second.registry
    assert first.registry is not prometheus_client.REGISTRY
    assert second.registry is not prometheus_client.REGISTRY


@pytest.mark.asyncio
async def test_two_metrics_objects_do_not_share_a_count() -> None:
    mine, other = rig(), rig()
    async with mine.client() as client:
        await client.post("/v1/chat", json=chat_body())
    assert (
        value(mine.metrics, "gateway_requests_total", alias="fast", status="200", cache="bypass")
        == 1
    )
    assert (
        value(other.metrics, "gateway_requests_total", alias="fast", status="200", cache="bypass")
        == 0
    )
    assert not any(s.name == "gateway_requests_total" for s in samples(other.metrics))


def test_every_family_has_a_non_empty_fixed_help_text_the_same_on_every_object() -> None:
    first, second = (
        help_lines(new_metrics().render().decode()),
        help_lines(new_metrics().render().decode()),
    )
    assert set(first) == set(METRIC_FAMILIES)
    assert first == second
    for name, text in first.items():
        assert text.strip(), name


@pytest.mark.asyncio
async def test_help_texts_do_not_change_with_traffic() -> None:
    rig_ = rig()
    before = help_lines(rig_.metrics.render().decode())
    await some_traffic(rig_)
    assert help_lines(rig_.metrics.render().decode()) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "labels", "body"),
    [
        pytest.param(
            "gateway_request_duration_seconds",
            {"alias": "fast", "stream": "false"},
            chat_body(),
            id="request_duration",
        ),
        pytest.param(
            "gateway_stream_first_byte_seconds",
            {"alias": "fast"},
            stream_body(),
            id="stream_first_byte",
        ),
    ],
)
async def test_both_histograms_expose_exactly_the_buckets_of_d_129_and_inf(
    name: str, labels: dict[str, str], body: dict[str, Any]
) -> None:
    rig_ = rig()
    async with rig_.client() as client:
        assert (await client.post("/v1/chat", json=body)).status_code == 200
    bounds = bucket_bounds(rig_.metrics, name, **labels)
    assert bounds == [*EXPECTED_BUCKETS, math.inf]
    # 20 bounds, +Inf, _sum and _count: 23 series for the label combination (D-129).
    mine = [
        s
        for s in samples(rig_.metrics)
        if s.name.startswith(name) and {k: v for k, v in s.labels.items() if k != "le"} == labels
    ]
    assert len(mine) == 23


@pytest.mark.asyncio
async def test_bucket_counts_are_cumulative_and_the_last_one_equals_the_count() -> None:
    rig_ = rig()
    async with rig_.client() as client:
        for _ in range(3):
            await client.post("/v1/chat", json=chat_body())
    counts = [
        s.value
        for s in samples(rig_.metrics)
        if s.name == "gateway_request_duration_seconds_bucket" and s.labels.get("stream") == "false"
    ]
    assert counts == sorted(counts)
    assert counts[-1] == 3
    assert (
        value(rig_.metrics, "gateway_request_duration_seconds_count", alias="fast", stream="false")
        == 3
    )
