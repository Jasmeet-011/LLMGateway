"""Tests for the usage metrics: `gateway_tokens_total`, `gateway_cost_nanodollars_total` and
`gateway_usage_queue_depth` (M19, D-127 "Tokens and cost", D-099, D-101, D-113).

- Tokens and cost move in the usage recorder's meter, by the usage record's provider-reported
  `input_tokens` and `output_tokens` and its integer `cost_nanousd`, under the attempt's config
  instance. Priced numbers: the fake price table has haiku at 100 and 500 nano-dollars per input
  and output token, so 12 input and 3 output tokens cost 2,700.
- A stream cut short adds the provider's last counts (D-097); a stream the provider reported nothing
  for adds nothing, even though its record holds `delivered_chars` and an estimate (D-101).
- A cache hit adds no tokens and no cost, although its row holds the stored answer's counts (D-113).
- The real mock provider's call adds its word-count tokens and a cost of 0.
- Queue depth is the number of records queued and not yet taken by the writer, read when the
  registry is collected: a store that blocks keeps the records in the queue or in the writer's
  hands, and the gauge goes back down when the store answers.

The metrics are moved by the meter, so a test needs no write: the recorder is closed at the end
only to stop its writer task.
"""

from collections.abc import Sequence
from typing import Any

import pytest
from auth_support import make_authenticator
from cache_support import FakeCache, answer
from metrics_support import Rig, attach_metrics, new_metrics, present, rig, total, value
from stream_support import (
    CLAUDE_ENTRY,
    SECOND,
    Done,
    Fail,
    Gateway,
    Text,
    app_client,
    chat_body,
    chat_request,
    drain,
    stream_body,
    unavailable,
    until,
)
from usage_support import (
    PRINCIPAL,
    Answer,
    FakeUsageStore,
    Report,
    UsageAdapter,
    make_record,
    make_recorder,
)

from llmgateway.app import create_app

TOKENS = "gateway_tokens_total"
COST = "gateway_cost_nanodollars_total"
DEPTH = "gateway_usage_queue_depth"
CLAUDE = CLAUDE_ENTRY.instance
ENTRIES = (CLAUDE_ENTRY,)
PRICE_IN, PRICE_OUT = 100, 500


def claude(*scripts: Any, results: Sequence[Any] = ()) -> UsageAdapter:
    return UsageAdapter(*scripts, results=results, provider_type="claude")


async def finish(rig_: Rig) -> None:
    await rig_.recorder.aclose()


def store_of(rig_: Rig) -> FakeUsageStore:
    assert rig_.usage_store is not None
    return rig_.usage_store


# Tokens and cost of a call


@pytest.mark.asyncio
async def test_a_success_adds_its_provider_counts_and_its_cost_under_its_instance() -> None:
    rig_ = rig(
        claude(results=[Answer(input_tokens=12, output_tokens=3)]), entries=ENTRIES, record=True
    )
    async with rig_.client() as client:
        assert (await client.post("/v1/chat", json=chat_body())).status_code == 200
    assert value(rig_.metrics, TOKENS, provider_instance=CLAUDE, direction="input") == 12
    assert value(rig_.metrics, TOKENS, provider_instance=CLAUDE, direction="output") == 3
    assert (
        value(rig_.metrics, COST, provider_instance=CLAUDE) == 12 * PRICE_IN + 3 * PRICE_OUT == 2700
    )
    await finish(rig_)


@pytest.mark.asyncio
async def test_calls_add_up_and_the_cost_is_an_exact_integer() -> None:
    rig_ = rig(
        claude(results=[Answer(input_tokens=12, output_tokens=3)]), entries=ENTRIES, record=True
    )
    async with rig_.client() as client:
        for _ in range(3):
            await client.post("/v1/chat", json=chat_body())
    assert value(rig_.metrics, TOKENS, provider_instance=CLAUDE, direction="input") == 36
    assert value(rig_.metrics, TOKENS, provider_instance=CLAUDE, direction="output") == 9
    cost = value(rig_.metrics, COST, provider_instance=CLAUDE)
    assert cost == 8100
    assert cost == int(cost)
    await finish(rig_)


@pytest.mark.asyncio
async def test_a_zero_count_adds_zero_and_a_call_with_no_recorder_adds_nothing() -> None:
    rig_ = rig(
        claude(results=[Answer(input_tokens=0, output_tokens=0)]), entries=ENTRIES, record=True
    )
    async with rig_.client() as client:
        await client.post("/v1/chat", json=chat_body())
    assert total(rig_.metrics, TOKENS) == 0
    assert total(rig_.metrics, COST) == 0
    await finish(rig_)

    bare = rig(claude(results=[Answer(input_tokens=12, output_tokens=3)]), entries=ENTRIES)
    async with bare.client() as client:
        assert (await client.post("/v1/chat", json=chat_body())).status_code == 200
    assert total(bare.metrics, TOKENS) == 0
    assert total(bare.metrics, COST) == 0


@pytest.mark.asyncio
async def test_a_failed_call_with_no_counts_adds_nothing() -> None:
    rig_ = rig(claude(results=[Fail(unavailable())]), entries=ENTRIES, record=True)
    async with rig_.client() as client:
        assert (await client.post("/v1/chat", json=chat_body())).status_code == 502
    assert total(rig_.metrics, TOKENS) == 0
    assert total(rig_.metrics, COST) == 0
    await finish(rig_)


@pytest.mark.asyncio
async def test_a_fallback_adds_tokens_only_under_the_instance_that_answered() -> None:
    first = claude(results=[Fail(unavailable())])
    second = UsageAdapter(provider_type="mock", results=[Answer(input_tokens=5, output_tokens=6)])
    rig_ = rig(first, second, entries=(CLAUDE_ENTRY, SECOND), record=True)
    async with rig_.client() as client:
        assert (await client.post("/v1/chat", json=chat_body())).status_code == 200
    assert value(rig_.metrics, TOKENS, provider_instance=SECOND.instance, direction="input") == 5
    assert value(rig_.metrics, TOKENS, provider_instance=SECOND.instance, direction="output") == 6
    assert value(rig_.metrics, TOKENS, provider_instance=CLAUDE, direction="input") == 0
    await finish(rig_)


@pytest.mark.asyncio
async def test_the_real_mock_provider_adds_its_word_counts_and_a_cost_of_zero() -> None:
    metrics = new_metrics()
    recorder, _ = make_recorder(metrics=metrics)
    app = create_app(authenticator=make_authenticator(), recorder=recorder, metrics=metrics)
    body = {"model": "mock", "messages": [{"role": "user", "content": "say hi"}], "max_tokens": 8}
    async with app_client(app) as client:
        response = await client.post("/v1/chat", json=body)
    assert response.status_code == 200
    usage = response.json()["usage"]
    assert usage["input_tokens"] > 0
    assert (
        value(metrics, TOKENS, provider_instance="mock", direction="input") == usage["input_tokens"]
    )
    assert (
        value(metrics, TOKENS, provider_instance="mock", direction="output")
        == usage["output_tokens"]
    )
    assert value(metrics, COST, provider_instance="mock") == 0
    await recorder.aclose()


# Streams


@pytest.mark.asyncio
async def test_a_stream_that_ends_adds_the_counts_of_its_end() -> None:
    rig_ = rig(
        claude([Text("a"), Done(input_tokens=4, output_tokens=6)]), entries=ENTRIES, record=True
    )
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=stream_body())
    assert response.status_code == 200
    assert value(rig_.metrics, TOKENS, provider_instance=CLAUDE, direction="input") == 4
    assert value(rig_.metrics, TOKENS, provider_instance=CLAUDE, direction="output") == 6
    assert value(rig_.metrics, COST, provider_instance=CLAUDE) == 4 * PRICE_IN + 6 * PRICE_OUT
    await finish(rig_)


@pytest.mark.asyncio
async def test_a_stream_cut_short_adds_the_providers_last_reported_counts() -> None:
    script = [Report(1, 0), Text("a"), Report(5, 7), Text("b"), Fail(unavailable())]
    rig_ = rig(claude(script), entries=ENTRIES, record=True)
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=stream_body())
    assert response.status_code == 200
    assert "event: error" in response.text
    assert value(rig_.metrics, TOKENS, provider_instance=CLAUDE, direction="input") == 5
    assert value(rig_.metrics, TOKENS, provider_instance=CLAUDE, direction="output") == 7
    assert (
        value(rig_.metrics, COST, provider_instance=CLAUDE) == 5 * PRICE_IN + 7 * PRICE_OUT == 4000
    )
    await finish(rig_)


@pytest.mark.asyncio
async def test_a_cut_short_stream_with_no_provider_counts_adds_no_tokens() -> None:
    rig_ = rig(
        claude([Text("abcdefghij"), Text("klmnopqrst"), Fail(unavailable())]),
        entries=ENTRIES,
        record=True,
    )
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=stream_body())
    assert response.status_code == 200
    await until(lambda: len(store_of(rig_).records) == 1, "the row to be written")
    (record,) = store_of(rig_).records
    # The premise: the row holds characters and an estimate, and no provider count.
    assert record.input_tokens is None
    assert record.delivered_chars == 20
    assert record.estimated_output_tokens is not None
    assert record.estimated_output_tokens > 0
    # D-101: neither of them is a token count the provider reported.
    assert total(rig_.metrics, TOKENS) == 0
    assert total(rig_.metrics, COST) == 0
    await finish(rig_)


@pytest.mark.asyncio
async def test_a_stream_the_client_left_adds_its_last_reported_counts_but_is_no_attempt() -> None:
    # D-127: "every attempt record with counts adds them ... streams cut short with the provider's
    # last counts": an abandoned stream's row has them, though its outcome is not an attempt.
    metrics = new_metrics()
    recorder, _ = make_recorder(metrics=metrics)
    gateway = Gateway(claude([Report(2, 3), Text("a"), Text("b"), Done()]), entries=ENTRIES)
    attach_metrics(gateway, metrics)
    meter = recorder.meter(request_id="gw_left", principal=PRINCIPAL, alias="fast")
    served = await gateway.router.open_stream(chat_request(), meter=meter)
    await served.aclose("client_gone")
    assert value(metrics, TOKENS, provider_instance=CLAUDE, direction="input") == 2
    assert value(metrics, TOKENS, provider_instance=CLAUDE, direction="output") == 3
    assert total(metrics, "gateway_provider_attempts_total") == 0
    await recorder.aclose()


@pytest.mark.asyncio
async def test_a_stream_drained_through_the_router_adds_once() -> None:
    metrics = new_metrics()
    recorder, _ = make_recorder(metrics=metrics)
    gateway = Gateway(claude([Text("a"), Done(input_tokens=3, output_tokens=4)]), entries=ENTRIES)
    meter = recorder.meter(request_id="gw_once", principal=PRINCIPAL, alias="fast")
    await drain(await gateway.router.open_stream(chat_request(), meter=meter))
    assert value(metrics, TOKENS, provider_instance=CLAUDE, direction="input") == 3
    await recorder.aclose()


# Cache hits


@pytest.mark.asyncio
async def test_a_cache_hit_adds_no_tokens_and_no_cost_though_its_row_has_counts() -> None:
    stored = answer(provider_instance=CLAUDE, model="claude-haiku-5-5", provider="claude")
    rig_ = rig(claude(), entries=ENTRIES, record=True, cache=FakeCache(get=[stored]))
    async with rig_.client() as client:
        response = await client.post(
            "/v1/chat", json=chat_body(), headers={"x-gateway-cache": "use"}
        )
    assert response.headers["x-gateway-cache"] == "hit"
    await until(lambda: len(store_of(rig_).records) == 1, "the row to be written")
    (record,) = store_of(rig_).records
    assert record.cache_hit is True
    assert (record.input_tokens, record.output_tokens) == (4, 5)
    assert total(rig_.metrics, TOKENS) == 0
    assert total(rig_.metrics, COST) == 0
    await finish(rig_)


@pytest.mark.asyncio
async def test_a_miss_that_calls_the_provider_adds_its_tokens_once() -> None:
    rig_ = rig(
        claude(results=[Answer(input_tokens=12, output_tokens=3)]),
        entries=ENTRIES,
        record=True,
        cache=FakeCache(),
    )
    async with rig_.client() as client:
        response = await client.post(
            "/v1/chat", json=chat_body(), headers={"x-gateway-cache": "use"}
        )
    assert response.headers["x-gateway-cache"] == "miss"
    assert value(rig_.metrics, TOKENS, provider_instance=CLAUDE, direction="input") == 12
    await finish(rig_)


# Queue depth


@pytest.mark.asyncio
async def test_the_queue_depth_is_the_records_queued_before_the_writer_takes_them() -> None:
    metrics = new_metrics()
    recorder, store = make_recorder(metrics=metrics, batch_size=1)
    store.hang()
    assert value(metrics, DEPTH) == 0
    for n in range(1, 4):
        recorder.record(make_record(n))
    # Nothing has awaited yet, so the writer has taken nothing: all three are queued.
    assert metrics.registry.get_sample_value(DEPTH) == 3
    await until(lambda: len(store.attempted) == 1, "the writer to take the first record")
    assert metrics.registry.get_sample_value(DEPTH) == 2
    store.release()
    await until(lambda: len(store.records) == 3, "the three records to be written")
    assert metrics.registry.get_sample_value(DEPTH) == 0
    await recorder.aclose()


@pytest.mark.asyncio
async def test_the_queue_depth_is_read_at_scrape_time_in_the_exposition() -> None:
    metrics = new_metrics()
    recorder, store = make_recorder(metrics=metrics, batch_size=1)
    store.hang()
    recorder.record(make_record(1))
    recorder.record(make_record(2))
    assert f"{DEPTH} 2.0" in metrics.render().decode()
    recorder.record(make_record(3))
    assert f"{DEPTH} 3.0" in metrics.render().decode()
    store.release()
    await until(lambda: len(store.records) == 3, "the records to be written")
    assert f"{DEPTH} 0.0" in metrics.render().decode()
    await recorder.aclose()


@pytest.mark.asyncio
async def test_each_recorders_depth_is_its_own_metrics() -> None:
    first, second = new_metrics(), new_metrics()
    recorder_a, store_a = make_recorder(metrics=first, batch_size=1)
    recorder_b, _ = make_recorder(metrics=second)
    store_a.hang()
    recorder_a.record(make_record(1))
    recorder_a.record(make_record(2))
    assert first.registry.get_sample_value(DEPTH) == 2
    assert second.registry.get_sample_value(DEPTH) == 0
    store_a.release()
    await until(lambda: len(store_a.records) == 2, "the records to be written")
    await recorder_a.aclose()
    await recorder_b.aclose()


@pytest.mark.asyncio
async def test_a_request_through_the_app_is_one_queued_record_while_the_store_blocks() -> None:
    rig_ = rig(UsageAdapter(), record=True)
    store = store_of(rig_)
    store.hang()
    async with rig_.client() as client:
        await client.post("/v1/chat", json=chat_body())
    # The writer took the one record and is stuck in the store, so the queue is empty again, and a
    # second request waits behind it only if the writer has not yet taken it.
    await until(lambda: len(store.attempted) == 1, "the first write")
    async with rig_.client() as client:
        await client.post("/v1/chat", json=chat_body())
        await client.post("/v1/chat", json=chat_body())
    assert value(rig_.metrics, DEPTH) == 2
    assert present(rig_.metrics, DEPTH)
    store.release()
    await until(lambda: len(store.records) == 3, "all records to be written")
    assert value(rig_.metrics, DEPTH) == 0
    await finish(rig_)
