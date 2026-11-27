"""Tests for the request metrics: `gateway_requests_total`, `gateway_request_duration_seconds`,
`gateway_stream_first_byte_seconds` (M19, D-127, D-128, FLOW.md section 14).

Written from D-127's table and label rules. Every test drives a request through `create_app` (a
scripted router on alias `fast`, one shared `Metrics`) and reads exact counts and exact labels:

- `gateway_requests_total` is one per request the app answers, `/healthz` excepted, labelled with
  the alias `Router.select` accepted (else `-`), the status the client got in decimal, and the
  cache result (`hit`, `miss` when the cache was looked up and had no usable entry whatever
  followed, `bypass` for everything else). A 200, 4xx (401, 404, 405, 413, 422, 400, 429), 5xx
  (502, 504, 503 shed) and 499 each have their own test. The client's unknown `model` text is
  never a label.
- `gateway_request_duration_seconds` is observed for the same requests, per `alias` and `stream`
  (`true` only when the validated body said so, `false` for a body that was never parsed). Real
  delays (0.2 s) show that it is measured from the request's start to its end, and that a bucket
  below the delay stays empty.
- `gateway_stream_first_byte_seconds` is one observation per stream that reached its first event
  (D-068): none for a failure before it, none for a non-streaming request; a stream that fails
  after its first event is still a 200 and has its first byte.

The metric's own failure paths are in `test_metrics_failopen.py`; the limiter's decisions in
`test_metrics_ratelimit.py`.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from auth_support import TEST_KEY
from cache_support import FakeCache, answer
from cache_support import unavailable as cache_unavailable
from metrics_support import (
    bucket_count,
    labels_of,
    present,
    rig,
    samples,
    total,
    value,
)
from ratelimit_support import DISCONNECT, FakeLimiter, asgi, bearer, content_length, deny, shed
from stream_support import (
    Done,
    Fail,
    Text,
    chat_body,
    stream_body,
    timeout_error,
    unavailable,
)
from usage_support import Answer, UsageAdapter

from llmgateway.schema import ChatRequest, StreamDelta

REQUESTS = "gateway_requests_total"
DURATION = "gateway_request_duration_seconds"
FIRST_BYTE = "gateway_stream_first_byte_seconds"
UNKNOWN_MODEL_MARKER = "planted-unknown-model-marker-7c1"
USE = {"x-gateway-cache": "use"}
STORED = {
    "provider": "claude",
    "provider_instance": "stored-instance",
    "model": "claude-haiku-5-5",
    "content": "the stored content",
}
DELAY = 0.2


def counted(rig_: Any, alias: str, status: int, cache: str) -> float:
    return value(rig_.metrics, REQUESTS, alias=alias, status=str(status), cache=cache)


def only_request_series(rig_: Any) -> dict[tuple[str, str, str], float]:
    return {
        (s.labels["alias"], s.labels["status"], s.labels["cache"]): s.value
        for s in samples(rig_.metrics)
        if s.name == REQUESTS
    }


class SlowAdapter(UsageAdapter):
    """Waits `DELAY` real seconds before answering, or before a stream's first event."""

    async def complete(self, request: ChatRequest) -> Any:
        await asyncio.sleep(DELAY)
        return await super().complete(request)

    async def stream(self, request: ChatRequest) -> AsyncIterator[Any]:
        await asyncio.sleep(DELAY)
        async for event in super().stream(request):
            yield event


class LateEndAdapter(UsageAdapter):
    """A stream whose first event is at once and whose end comes `DELAY` real seconds later."""

    async def stream(self, request: ChatRequest) -> AsyncIterator[Any]:
        yield StreamDelta(text="first")
        await asyncio.sleep(DELAY)
        async for event in super().stream(request):
            yield event


# A 200


@pytest.mark.asyncio
async def test_a_plain_200_is_one_request_with_the_alias_status_200_and_cache_bypass() -> None:
    rig_ = rig()
    async with rig_.client() as client:
        assert (await client.post("/v1/chat", json=chat_body())).status_code == 200
    assert only_request_series(rig_) == {("fast", "200", "bypass"): 1.0}
    assert value(rig_.metrics, f"{DURATION}_count", alias="fast", stream="false") == 1
    assert total(rig_.metrics, f"{DURATION}_count") == 1
    assert total(rig_.metrics, f"{FIRST_BYTE}_count") == 0


@pytest.mark.asyncio
async def test_each_request_adds_one_and_the_counts_are_exact() -> None:
    rig_ = rig()
    async with rig_.client() as client:
        for _ in range(4):
            await client.post("/v1/chat", json=chat_body())
    assert counted(rig_, "fast", 200, "bypass") == 4
    assert value(rig_.metrics, f"{DURATION}_count", alias="fast", stream="false") == 4


@pytest.mark.asyncio
async def test_healthz_is_not_counted_and_has_no_duration() -> None:
    rig_ = rig()
    async with rig_.client() as client:
        for _ in range(3):
            response = await client.get("/healthz", headers={"authorization": "Bearer nope"})
            assert response.status_code == 200
    async with rig_.client() as client:
        await client.post("/v1/chat", json=chat_body())
    assert only_request_series(rig_) == {("fast", "200", "bypass"): 1.0}
    assert total(rig_.metrics, f"{DURATION}_count") == 1


@pytest.mark.asyncio
async def test_healthz_alone_leaves_no_request_or_duration_series_at_all() -> None:
    rig_ = rig()
    async with rig_.client() as client:
        await client.get("/healthz")
    assert not [s for s in samples(rig_.metrics) if s.name == REQUESTS]
    assert total(rig_.metrics, f"{DURATION}_count") == 0


# 4xx: the alias is `-`


@pytest.mark.asyncio
async def test_a_401_has_alias_dash_status_401_and_cache_bypass() -> None:
    rig_ = rig()
    async with rig_.client() as client:
        response = await client.post(
            "/v1/chat", json=chat_body(), headers={"authorization": "Bearer lgw_bad"}
        )
        assert response.status_code == 401
        missing = await client.post("/v1/chat", json=chat_body(), headers={"authorization": ""})
    assert missing.status_code == 401
    assert only_request_series(rig_) == {("-", "401", "bypass"): 2.0}
    assert value(rig_.metrics, f"{DURATION}_count", alias="-", stream="false") == 2


@pytest.mark.asyncio
async def test_a_422_has_alias_dash_even_when_the_model_names_a_real_alias() -> None:
    rig_ = rig()
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json={"model": "fast"})
    assert response.status_code == 422
    assert only_request_series(rig_) == {("-", "422", "bypass"): 1.0}
    # A body that was not valid is not a validated body that said stream: true.
    assert value(rig_.metrics, f"{DURATION}_count", alias="-", stream="false") == 1


@pytest.mark.asyncio
async def test_a_422_with_stream_true_but_a_bad_body_is_stream_false() -> None:
    rig_ = rig()
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json={"model": "fast", "stream": True})
    assert response.status_code == 422
    assert value(rig_.metrics, f"{DURATION}_count", alias="-", stream="false") == 1
    assert value(rig_.metrics, f"{DURATION}_count", alias="-", stream="true") == 0


@pytest.mark.asyncio
async def test_an_unparseable_json_body_is_a_422_with_stream_false() -> None:
    rig_ = rig()
    async with rig_.client() as client:
        response = await client.post(
            "/v1/chat", content=b"{not json", headers={"content-type": "application/json"}
        )
    assert response.status_code == 422
    assert only_request_series(rig_) == {("-", "422", "bypass"): 1.0}
    assert value(rig_.metrics, f"{DURATION}_count", alias="-", stream="false") == 1


@pytest.mark.asyncio
async def test_an_unknown_model_is_a_400_with_alias_dash_and_the_text_is_never_a_label() -> None:
    rig_ = rig()
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=chat_body(model=UNKNOWN_MODEL_MARKER))
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unknown_model"
    assert only_request_series(rig_) == {("-", "400", "bypass"): 1.0}
    assert UNKNOWN_MODEL_MARKER not in rig_.metrics.render().decode()
    assert labels_of(rig_.metrics, REQUESTS, "alias") == {"-"}
    assert labels_of(rig_.metrics, f"{DURATION}_count", "alias") == {"-"}


@pytest.mark.asyncio
async def test_an_unknown_model_with_stream_true_is_stream_true_and_still_alias_dash() -> None:
    rig_ = rig()
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=stream_body(model=UNKNOWN_MODEL_MARKER))
    assert response.status_code == 400
    assert value(rig_.metrics, f"{DURATION}_count", alias="-", stream="true") == 1
    assert total(rig_.metrics, f"{FIRST_BYTE}_count") == 0


@pytest.mark.asyncio
async def test_a_case_different_alias_is_not_the_alias() -> None:
    rig_ = rig()
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=chat_body(model="FAST"))
    assert response.status_code == 400
    assert labels_of(rig_.metrics, REQUESTS, "alias") == {"-"}
    assert "FAST" not in rig_.metrics.render().decode()


@pytest.mark.asyncio
async def test_a_404_and_a_405_with_a_valid_key_have_alias_dash() -> None:
    rig_ = rig()
    async with rig_.client() as client:
        assert (await client.get("/nowhere")).status_code == 404
        assert (await client.get("/v1/chat")).status_code == 405
    assert only_request_series(rig_) == {("-", "404", "bypass"): 1.0, ("-", "405", "bypass"): 1.0}
    assert value(rig_.metrics, f"{DURATION}_count", alias="-", stream="false") == 2
    # The path of a 404 is a URL, and never a label (D-128).
    assert "nowhere" not in rig_.metrics.render().decode()


@pytest.mark.asyncio
async def test_a_413_has_alias_dash_status_413() -> None:
    rig_ = rig(max_body_bytes=1024)
    result = await asgi(
        rig_.app, headers=bearer(TEST_KEY), body=json.dumps(chat_body()).encode() + b" " * 2048
    )
    assert result.status == 413
    assert only_request_series(rig_) == {("-", "413", "bypass"): 1.0}


@pytest.mark.asyncio
async def test_a_429_from_the_limiter_has_alias_dash_status_429_and_cache_bypass() -> None:
    rig_ = rig(limiter=FakeLimiter(deny(3)))
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=chat_body())
    assert response.status_code == 429
    assert only_request_series(rig_) == {("-", "429", "bypass"): 1.0}


@pytest.mark.asyncio
async def test_a_request_shed_by_the_limiter_is_a_503_with_alias_dash() -> None:
    rig_ = rig(limiter=FakeLimiter(shed()))
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=chat_body())
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "rate_limit_timeout"
    assert only_request_series(rig_) == {("-", "503", "bypass"): 1.0}


# 499


@pytest.mark.asyncio
async def test_a_client_that_leaves_while_its_body_is_read_is_a_499_with_alias_dash() -> None:
    rig_ = rig()
    result = await asgi(
        rig_.app, headers=[*bearer(TEST_KEY), *content_length(10)], messages=[DISCONNECT]
    )
    assert result.status == 499
    assert only_request_series(rig_) == {("-", "499", "bypass"): 1.0}
    assert value(rig_.metrics, f"{DURATION}_count", alias="-", stream="false") == 1


# 5xx: the alias is the one that was accepted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "status"),
    [
        pytest.param(unavailable(), 502, id="unavailable_is_502"),
        pytest.param(timeout_error(), 504, id="timeout_is_504"),
    ],
)
async def test_a_provider_failure_after_the_alias_was_accepted_keeps_the_alias(
    error: Any, status: int
) -> None:
    rig_ = rig(UsageAdapter(results=[Fail(error)]))
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=chat_body())
    assert response.status_code == status
    assert only_request_series(rig_) == {("fast", str(status), "bypass"): 1.0}
    assert value(rig_.metrics, f"{DURATION}_count", alias="fast", stream="false") == 1


@pytest.mark.asyncio
async def test_an_internal_error_is_a_500_with_the_alias() -> None:
    rig_ = rig(UsageAdapter(results=[Fail(RuntimeError("a bug"))]))
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=chat_body())
    assert response.status_code == 500
    assert counted(rig_, "fast", 500, "bypass") == 1


# The cache label


@pytest.mark.asyncio
async def test_a_hit_is_cache_hit() -> None:
    cache = FakeCache(get=[answer(**STORED)])
    rig_ = rig(cache=cache)
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=chat_body(), headers=USE)
    assert response.headers["x-gateway-cache"] == "hit"
    assert only_request_series(rig_) == {("fast", "200", "hit"): 1.0}
    # A hit made no provider call, so there is no attempt (D-127).
    assert total(rig_.metrics, "gateway_provider_attempts_total") == 0


@pytest.mark.asyncio
async def test_a_lookup_with_no_entry_is_cache_miss() -> None:
    cache = FakeCache()
    rig_ = rig(cache=cache)
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=chat_body(), headers=USE)
    assert response.headers["x-gateway-cache"] == "miss"
    assert only_request_series(rig_) == {("fast", "200", "miss"): 1.0}


@pytest.mark.asyncio
async def test_a_bad_entry_is_a_miss_too() -> None:
    cache = FakeCache(get=[cache_unavailable("bad_entry", "ValueError")])
    rig_ = rig(cache=cache)
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=chat_body(), headers=USE)
    assert response.headers["x-gateway-cache"] == "miss"
    assert only_request_series(rig_) == {("fast", "200", "miss"): 1.0}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "error_type"),
    [
        pytest.param("timeout", "TimeoutError", id="timeout"),
        pytest.param("store_error", "ConnectionError", id="store_error"),
        pytest.param("circuit_open", "CircuitOpen", id="circuit_open"),
    ],
)
async def test_a_cache_that_cannot_answer_is_bypass(reason: str, error_type: str) -> None:
    cache = FakeCache(get=[cache_unavailable(reason, error_type)])
    rig_ = rig(cache=cache)
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=chat_body(), headers=USE)
    assert response.headers["x-gateway-cache"] == "bypass"
    assert only_request_series(rig_) == {("fast", "200", "bypass"): 1.0}


@pytest.mark.asyncio
async def test_a_request_not_opted_in_and_a_request_with_no_cache_at_all_are_bypass() -> None:
    cache = FakeCache(get=[answer(**STORED)])
    with_cache, without = rig(cache=cache), rig()
    async with with_cache.client() as client:
        await client.post("/v1/chat", json=chat_body())
    async with without.client() as client:
        await client.post("/v1/chat", json=chat_body(), headers=USE)
    assert only_request_series(with_cache) == {("fast", "200", "bypass"): 1.0}
    assert only_request_series(without) == {("fast", "200", "bypass"): 1.0}
    assert cache.gets == []


@pytest.mark.asyncio
async def test_a_miss_followed_by_a_provider_error_is_still_a_miss() -> None:
    cache = FakeCache()
    rig_ = rig(UsageAdapter(results=[Fail(unavailable())]), cache=cache)
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=chat_body(), headers=USE)
    assert response.status_code == 502
    assert only_request_series(rig_) == {("fast", "502", "miss"): 1.0}


@pytest.mark.asyncio
async def test_a_stream_is_bypass_even_when_opted_in() -> None:
    cache = FakeCache(get=[answer(**STORED)])
    rig_ = rig(cache=cache)
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=stream_body(), headers=USE)
    assert response.status_code == 200
    assert only_request_series(rig_) == {("fast", "200", "bypass"): 1.0}
    assert cache.gets == []


@pytest.mark.asyncio
async def test_hit_miss_and_bypass_are_counted_apart() -> None:
    cache = FakeCache(get=[answer(**STORED), None, cache_unavailable("store_error")])
    rig_ = rig(cache=cache)
    async with rig_.client() as client:
        for _ in range(3):
            await client.post("/v1/chat", json=chat_body(), headers=USE)
        await client.post("/v1/chat", json=chat_body())
    assert only_request_series(rig_) == {
        ("fast", "200", "hit"): 1.0,
        ("fast", "200", "miss"): 1.0,
        ("fast", "200", "bypass"): 2.0,
    }


# Streams


@pytest.mark.asyncio
async def test_a_stream_is_stream_true_and_has_one_first_byte() -> None:
    rig_ = rig()
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=stream_body())
    assert response.status_code == 200
    assert only_request_series(rig_) == {("fast", "200", "bypass"): 1.0}
    assert value(rig_.metrics, f"{DURATION}_count", alias="fast", stream="true") == 1
    assert value(rig_.metrics, f"{DURATION}_count", alias="fast", stream="false") == 0
    assert value(rig_.metrics, f"{FIRST_BYTE}_count", alias="fast") == 1


@pytest.mark.asyncio
async def test_a_non_streaming_request_has_no_first_byte_observation() -> None:
    rig_ = rig()
    async with rig_.client() as client:
        await client.post("/v1/chat", json=chat_body())
    assert total(rig_.metrics, f"{FIRST_BYTE}_count") == 0
    assert total(rig_.metrics, f"{FIRST_BYTE}_sum") == 0


@pytest.mark.asyncio
async def test_a_stream_that_fails_before_its_first_event_has_no_first_byte() -> None:
    rig_ = rig(UsageAdapter([Fail(unavailable())]))
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=stream_body())
    assert response.status_code == 502
    assert only_request_series(rig_) == {("fast", "502", "bypass"): 1.0}
    assert value(rig_.metrics, f"{DURATION}_count", alias="fast", stream="true") == 1
    assert total(rig_.metrics, f"{FIRST_BYTE}_count") == 0


@pytest.mark.asyncio
async def test_a_stream_that_fails_after_its_first_event_is_a_200_with_a_first_byte() -> None:
    rig_ = rig(UsageAdapter([Text("a"), Fail(unavailable())]))
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=stream_body())
    assert response.status_code == 200
    assert "event: error" in response.text
    assert only_request_series(rig_) == {("fast", "200", "bypass"): 1.0}
    assert value(rig_.metrics, f"{FIRST_BYTE}_count", alias="fast") == 1


@pytest.mark.asyncio
async def test_a_stream_whose_first_event_is_its_end_still_has_a_first_byte() -> None:
    rig_ = rig(UsageAdapter([Done()]))
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=stream_body())
    assert response.status_code == 200
    assert value(rig_.metrics, f"{FIRST_BYTE}_count", alias="fast") == 1


@pytest.mark.asyncio
async def test_two_streams_are_two_first_bytes() -> None:
    rig_ = rig()
    async with rig_.client() as client:
        await client.post("/v1/chat", json=stream_body())
        await client.post("/v1/chat", json=stream_body())
        await client.post("/v1/chat", json=chat_body())
    assert value(rig_.metrics, f"{FIRST_BYTE}_count", alias="fast") == 2
    assert value(rig_.metrics, f"{DURATION}_count", alias="fast", stream="true") == 2
    assert value(rig_.metrics, f"{DURATION}_count", alias="fast", stream="false") == 1


# Measured times (real delays)


@pytest.mark.asyncio
async def test_the_duration_of_a_slow_request_is_in_the_sum_and_above_the_small_buckets() -> None:
    rig_ = rig(SlowAdapter(results=[Answer()]))
    async with rig_.client() as client:
        await client.post("/v1/chat", json=chat_body())
    labels = {"alias": "fast", "stream": "false"}
    assert value(rig_.metrics, f"{DURATION}_sum", **labels) >= DELAY * 0.9
    assert bucket_count(rig_.metrics, DURATION, "0.1", **labels) == 0
    assert bucket_count(rig_.metrics, DURATION, "0.03", **labels) == 0
    assert bucket_count(rig_.metrics, DURATION, "120", **labels) == 1
    assert bucket_count(rig_.metrics, DURATION, "inf", **labels) == 1


@pytest.mark.asyncio
async def test_the_first_byte_of_a_slow_stream_is_when_its_first_event_came() -> None:
    rig_ = rig(SlowAdapter([Text("a"), Done()]))
    async with rig_.client() as client:
        await client.post("/v1/chat", json=stream_body())
    assert value(rig_.metrics, f"{FIRST_BYTE}_sum", alias="fast") >= DELAY * 0.9
    assert bucket_count(rig_.metrics, FIRST_BYTE, "0.1", alias="fast") == 0
    assert bucket_count(rig_.metrics, FIRST_BYTE, "120", alias="fast") == 1


@pytest.mark.asyncio
async def test_a_streams_duration_is_its_whole_length_and_its_first_byte_is_not() -> None:
    rig_ = rig(LateEndAdapter([Done()]))
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=stream_body())
    assert response.status_code == 200
    first = value(rig_.metrics, f"{FIRST_BYTE}_sum", alias="fast")
    whole = value(rig_.metrics, f"{DURATION}_sum", alias="fast", stream="true")
    assert value(rig_.metrics, f"{FIRST_BYTE}_count", alias="fast") == 1
    assert first < DELAY * 0.5, first
    assert whole >= DELAY * 0.9, whole
    assert present(rig_.metrics, f"{DURATION}_sum", alias="fast", stream="true")


# Found by a mutation check (M19, Mode 2): a stream's first byte is timed from the request reaching
# the gateway, so time spent before the handler (here, the limiter) is in it.


class SlowLimiter(FakeLimiter):
    """Takes `DELAY` real seconds to decide, which is before the handler runs."""

    async def take(self, key_id: str) -> Any:
        await asyncio.sleep(DELAY)
        return await super().take(key_id)


@pytest.mark.asyncio
async def test_the_first_byte_is_timed_from_the_request_reaching_the_gateway() -> None:
    rig_ = rig(UsageAdapter([Text("a"), Done()]), limiter=SlowLimiter())
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=stream_body())
    assert response.status_code == 200
    assert value(rig_.metrics, f"{FIRST_BYTE}_count", alias="fast") == 1
    assert value(rig_.metrics, f"{FIRST_BYTE}_sum", alias="fast") >= DELAY * 0.9
