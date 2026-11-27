"""Tests that updating a metric never fails a request (M19, D-130, FLOW.md section 14).

"Every `Metrics` method that updates a metric catches any `Exception` from prometheus-client,
returns normally, and writes `metrics_update_failed metric=<metric name> error=<class name>` at
ERROR on `llmgateway.metrics`, once per metric per process ... Nothing else in the line: no label
value."

The failure is made at the bottom, in prometheus-client's own value class: `MutexValue.inc` (every
counter and every histogram bucket and sum) or `MutexValue.set` (every gauge) raises a
`RuntimeError` that carries a planted message. Then:

- the request still gets its normal answer, plain and streamed, with its request id and its usage
  row, whichever metric broke;
- exactly one ERROR line per broken metric name, in the fixed format, with the exception's class
  and never its message or a label value; a second and a third request add none;
- the router can be built, and a breaker can change state, with a gauge that cannot be set;
- a control run, with nothing broken, writes no such line (so the check can see one).

The capture sees the ERROR lines: `all_logs` sets DEBUG on the root and on `llmgateway` (Lesson 9),
and every assertion filters on the logger name.
"""

import re
from typing import Any

import pytest
from cache_support import FakeCache
from metrics_support import rig
from prometheus_client import values
from ratelimit_support import FakeLimiter
from stream_support import (
    CLAUDE_ENTRY,
    Done,
    Fail,
    Text,
    chat_body,
    stream_body,
    unavailable,
    until,
)
from usage_support import Answer, UsageAdapter

MARKER = "planted-metric-failure-marker"
LINE = re.compile(r"metrics_update_failed metric=(gateway_[a-z_]+) error=([A-Za-z]+)")


def broken_inc(self: Any, amount: float) -> None:
    raise RuntimeError(MARKER)


def broken_set(self: Any, value: float, timestamp: Any = None) -> None:
    raise RuntimeError(MARKER)


def failure_records(caplog: pytest.LogCaptureFixture) -> list[Any]:
    return [r for r in caplog.records if r.name == "llmgateway.metrics"]


def failed_metrics(caplog: pytest.LogCaptureFixture) -> list[str]:
    names = []
    for record in failure_records(caplog):
        assert record.levelname == "ERROR"
        match = LINE.fullmatch(record.getMessage())
        assert match is not None, record.getMessage()
        assert match.group(2) == "RuntimeError"
        names.append(match.group(1))
    return names


def assert_normal_answer(response: Any) -> None:
    assert response.status_code == 200
    body = response.json()
    assert body["content"] == "answer"
    assert body["id"] == response.headers["x-request-id"]
    assert MARKER not in response.text


@pytest.mark.asyncio
async def test_a_control_run_with_nothing_broken_writes_no_update_failure(all_logs: Any) -> None:
    rig_ = rig(limiter=FakeLimiter())
    async with rig_.client() as client:
        assert_normal_answer(await client.post("/v1/chat", json=chat_body()))
    assert failure_records(all_logs) == []


@pytest.mark.asyncio
async def test_a_request_whose_counters_and_histograms_cannot_be_updated_is_still_answered(
    monkeypatch: pytest.MonkeyPatch, all_logs: Any
) -> None:
    rig_ = rig(limiter=FakeLimiter())
    monkeypatch.setattr(values.MutexValue, "inc", broken_inc)
    async with rig_.client() as client:
        assert_normal_answer(await client.post("/v1/chat", json=chat_body()))
    names = failed_metrics(all_logs)
    assert sorted(names) == sorted(set(names)), names
    assert {
        "gateway_requests_total",
        "gateway_request_duration_seconds",
        "gateway_provider_attempts_total",
        "gateway_ratelimit_decisions_total",
    } <= set(names)
    assert not any(MARKER in r.getMessage() for r in failure_records(all_logs))


@pytest.mark.asyncio
async def test_a_broken_metric_is_reported_once_and_later_requests_add_no_line(
    monkeypatch: pytest.MonkeyPatch, all_logs: Any
) -> None:
    rig_ = rig(limiter=FakeLimiter())
    monkeypatch.setattr(values.MutexValue, "inc", broken_inc)
    async with rig_.client() as client:
        assert_normal_answer(await client.post("/v1/chat", json=chat_body()))
        first = failed_metrics(all_logs)
        assert first
        for _ in range(3):
            assert_normal_answer(await client.post("/v1/chat", json=chat_body()))
    assert failed_metrics(all_logs) == first


@pytest.mark.asyncio
async def test_a_failed_request_and_a_stream_are_answered_as_usual_with_metrics_broken(
    monkeypatch: pytest.MonkeyPatch, all_logs: Any
) -> None:
    # One rig, so one `Metrics`: the stream plays the script, the plain request the failing result.
    rig_ = rig(UsageAdapter([Text("a"), Text("b"), Done()], results=[Fail(unavailable())]))
    monkeypatch.setattr(values.MutexValue, "inc", broken_inc)
    async with rig_.client() as client:
        streamed = await client.post("/v1/chat", json=stream_body())
        assert streamed.status_code == 200
        assert streamed.text.count("event: ") >= 2
        assert "event: error" not in streamed.text
        failed = await client.post("/v1/chat", json=chat_body())
    # The provider's failure is still the client's 502, not a 500 from the metrics.
    assert failed.status_code == 502
    assert failed.json()["error"]["code"] == "provider_unavailable"
    names = failed_metrics(all_logs)
    assert "gateway_stream_first_byte_seconds" in names
    assert len(names) == len(set(names))


@pytest.mark.asyncio
async def test_errors_of_the_gateway_itself_keep_their_status_with_metrics_broken(
    monkeypatch: pytest.MonkeyPatch, all_logs: Any
) -> None:
    rig_ = rig()
    monkeypatch.setattr(values.MutexValue, "inc", broken_inc)
    async with rig_.client() as client:
        unauthorized = await client.post(
            "/v1/chat", json=chat_body(), headers={"authorization": "Bearer lgw_bad"}
        )
        invalid = await client.post("/v1/chat", json={"model": "fast"})
        unknown = await client.post("/v1/chat", json=chat_body(model="nope"))
        health = await client.get("/healthz")
    assert unauthorized.status_code == 401
    assert invalid.status_code == 422
    assert unknown.status_code == 400
    assert health.status_code == 200
    assert len(failed_metrics(all_logs)) == len(set(failed_metrics(all_logs)))


@pytest.mark.asyncio
async def test_the_cache_label_path_survives_broken_metrics(
    monkeypatch: pytest.MonkeyPatch, all_logs: Any
) -> None:
    rig_ = rig(cache=FakeCache(memory=True))
    monkeypatch.setattr(values.MutexValue, "inc", broken_inc)
    async with rig_.client() as client:
        first = await client.post("/v1/chat", json=chat_body(), headers={"x-gateway-cache": "use"})
        second = await client.post("/v1/chat", json=chat_body(), headers={"x-gateway-cache": "use"})
    assert (first.headers["x-gateway-cache"], second.headers["x-gateway-cache"]) == ("miss", "hit")
    assert_normal_answer(first)
    assert_normal_answer(second)


@pytest.mark.asyncio
async def test_a_broken_token_and_cost_counter_keeps_the_usage_row_and_the_answer(
    monkeypatch: pytest.MonkeyPatch, all_logs: Any
) -> None:
    adapter = UsageAdapter(
        provider_type="claude", results=[Answer(input_tokens=12, output_tokens=3)]
    )
    rig_ = rig(adapter, entries=(CLAUDE_ENTRY,), record=True)
    monkeypatch.setattr(values.MutexValue, "inc", broken_inc)
    async with rig_.client() as client:
        assert_normal_answer(await client.post("/v1/chat", json=chat_body()))
    assert rig_.usage_store is not None
    store = rig_.usage_store
    await until(lambda: len(store.records) == 1, "the usage row to be written")
    assert (store.records[0].input_tokens, store.records[0].cost_nanousd) == (12, 2700)
    names = failed_metrics(all_logs)
    assert "gateway_tokens_total" in names
    assert "gateway_cost_nanodollars_total" in names
    assert len(names) == len(set(names))
    await rig_.recorder.aclose()


@pytest.mark.asyncio
async def test_a_gauge_that_cannot_be_set_does_not_stop_the_router_or_a_state_change(
    monkeypatch: pytest.MonkeyPatch, all_logs: Any
) -> None:
    from stream_support import FIRST, SECOND, THIRD

    monkeypatch.setattr(values.MutexValue, "set", broken_set)
    # Built with the gauge broken: three instances, each initialised to 0.
    rig_ = rig(UsageAdapter(), UsageAdapter(), UsageAdapter())
    assert failed_metrics(all_logs) == ["gateway_breaker_state"]
    gateway = rig_.gateway
    gateway.half_open(FIRST)
    probe = gateway.breaker(FIRST).acquire()
    assert probe is not None
    gateway.breaker(FIRST).record_success(probe)
    assert gateway.breaker(FIRST).state == "closed"
    assert gateway.breaker(SECOND).state == "closed"
    assert gateway.breaker(THIRD).state == "closed"
    async with rig_.client() as client:
        assert_normal_answer(await client.post("/v1/chat", json=chat_body()))
    # Once for the metric, however many instances and changes.
    assert failed_metrics(all_logs) == ["gateway_breaker_state"]


@pytest.mark.asyncio
async def test_a_broken_transitions_counter_is_reported_once_and_the_breaker_still_moves(
    monkeypatch: pytest.MonkeyPatch, all_logs: Any
) -> None:
    from stream_support import FIRST

    rig_ = rig(UsageAdapter())
    monkeypatch.setattr(values.MutexValue, "inc", broken_inc)
    gateway = rig_.gateway
    gateway.half_open(FIRST)
    probe = gateway.breaker(FIRST).acquire()
    assert probe is not None
    gateway.breaker(FIRST).record_success(probe)
    assert gateway.breaker(FIRST).state == "closed"
    names = failed_metrics(all_logs)
    assert names.count("gateway_breaker_transitions_total") == 1


@pytest.mark.asyncio
async def test_each_broken_metric_has_its_own_one_line_not_one_line_for_all(
    monkeypatch: pytest.MonkeyPatch, all_logs: Any
) -> None:
    rig_ = rig(limiter=FakeLimiter())
    monkeypatch.setattr(values.MutexValue, "inc", broken_inc)
    async with rig_.client() as client:
        await client.post("/v1/chat", json=chat_body())
    assert len(failed_metrics(all_logs)) >= 4


# Found by mutation checks (M19, Mode 2): the fallbacks counter and the queue-depth gauge each have
# an except branch no earlier test reached.


@pytest.mark.asyncio
async def test_a_broken_fallbacks_counter_is_reported_once_and_the_fallback_still_serves(
    monkeypatch: pytest.MonkeyPatch, all_logs: Any
) -> None:
    rig_ = rig(UsageAdapter(results=[Fail(unavailable())]), UsageAdapter())
    monkeypatch.setattr(values.MutexValue, "inc", broken_inc)
    async with rig_.client() as client:
        for _ in range(3):
            assert_normal_answer(await client.post("/v1/chat", json=chat_body()))
    names = failed_metrics(all_logs)
    assert names.count("gateway_fallbacks_total") == 1
    assert len(names) == len(set(names))


def test_a_queue_depth_gauge_that_cannot_watch_the_queue_is_reported_once_and_the_recorder_is_built(
    monkeypatch: pytest.MonkeyPatch, all_logs: Any
) -> None:
    from metrics_support import new_metrics
    from prometheus_client import Gauge
    from usage_support import make_recorder

    def broken_set_function(self: Any, f: Any) -> None:
        raise RuntimeError(MARKER)

    monkeypatch.setattr(Gauge, "set_function", broken_set_function)
    metrics = new_metrics()
    make_recorder(metrics=metrics)
    make_recorder(metrics=metrics)
    assert failed_metrics(all_logs) == ["gateway_usage_queue_depth"]
    assert not any(MARKER in r.getMessage() for r in failure_records(all_logs))
