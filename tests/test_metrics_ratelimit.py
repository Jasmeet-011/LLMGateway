"""Tests for `gateway_ratelimit_decisions_total` (M19, D-127, D-106, D-107, FLOW.md section 14).

One count per request the limiter middleware handles, `/healthz` excepted, labelled `result`:

- `allowed`: the bucket gave a token;
- `refused`: a 429;
- `unavailable`: Redis gave no decision, whether the request was let through (a store error, a
  bad reply, the limiter's breaker open: status 200) or shed (a timeout: status 503
  `rate_limit_timeout`). The request's own status in `gateway_requests_total` tells them apart.

Each is driven through the app with `ratelimit_support.FakeLimiter` (the same `RateLimiter`
protocol the real limiter has). A request the limiter never sees (a 401 from auth, a 413 from the
body limit, `/healthz`) is not a decision, and an app with no limiter has none.
"""

import json
from typing import Any

import pytest
from auth_support import TEST_KEY
from metrics_support import labels_of, rig, samples, total, value
from ratelimit_support import FakeLimiter, allow, asgi, bearer, deny, shed, unavailable
from stream_support import chat_body

DECISIONS = "gateway_ratelimit_decisions_total"
REQUESTS = "gateway_requests_total"


def decisions(rig_: Any) -> dict[str, float]:
    return {s.labels["result"]: s.value for s in samples(rig_.metrics) if s.name == DECISIONS}


@pytest.mark.asyncio
async def test_an_allowed_request_is_one_allowed_decision() -> None:
    limiter = FakeLimiter(allow())
    rig_ = rig(limiter=limiter)
    async with rig_.client() as client:
        assert (await client.post("/v1/chat", json=chat_body())).status_code == 200
    assert decisions(rig_) == {"allowed": 1.0}
    assert limiter.keys != []


@pytest.mark.asyncio
async def test_a_refused_request_is_one_refused_decision_and_a_429() -> None:
    rig_ = rig(limiter=FakeLimiter(deny(7)))
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=chat_body())
    assert response.status_code == 429
    assert decisions(rig_) == {"refused": 1.0}
    assert value(rig_.metrics, REQUESTS, alias="-", status="429", cache="bypass") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(unavailable("store_error", "ConnectionError"), id="store_error"),
        pytest.param(unavailable("bad_reply", "ValueError"), id="bad_reply"),
        pytest.param(unavailable("circuit_open", "CircuitOpen"), id="breaker_open"),
    ],
)
async def test_a_request_let_through_because_redis_gave_no_decision_is_unavailable_and_a_200(
    error: Any,
) -> None:
    rig_ = rig(limiter=FakeLimiter(error))
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=chat_body())
    assert response.status_code == 200
    assert decisions(rig_) == {"unavailable": 1.0}
    assert value(rig_.metrics, REQUESTS, alias="fast", status="200", cache="bypass") == 1


@pytest.mark.asyncio
async def test_a_request_shed_on_a_timeout_is_unavailable_and_a_503_not_refused() -> None:
    rig_ = rig(limiter=FakeLimiter(shed()))
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json=chat_body())
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "rate_limit_timeout"
    assert decisions(rig_) == {"unavailable": 1.0}
    assert value(rig_.metrics, DECISIONS, result="refused") == 0
    assert value(rig_.metrics, REQUESTS, alias="-", status="503", cache="bypass") == 1


@pytest.mark.asyncio
async def test_each_request_is_one_decision_in_the_order_the_limiter_gave_them() -> None:
    limiter = FakeLimiter(
        allow(), deny(1), unavailable("store_error", "OSError"), shed(), allow(), allow()
    )
    rig_ = rig(limiter=limiter)
    statuses = []
    async with rig_.client() as client:
        for _ in range(6):
            statuses.append((await client.post("/v1/chat", json=chat_body())).status_code)
    assert statuses == [200, 429, 200, 503, 200, 200]
    assert decisions(rig_) == {"allowed": 3.0, "refused": 1.0, "unavailable": 2.0}
    assert total(rig_.metrics, DECISIONS) == len(limiter.keys) == 6


@pytest.mark.asyncio
async def test_a_malformed_body_and_an_unknown_alias_are_still_allowed_decisions() -> None:
    # D-107: every request that gets this far counts against the limit, whatever its body.
    rig_ = rig(limiter=FakeLimiter())
    async with rig_.client() as client:
        assert (await client.post("/v1/chat", json={"model": "fast"})).status_code == 422
        assert (await client.post("/v1/chat", json=chat_body(model="nope"))).status_code == 400
    assert decisions(rig_) == {"allowed": 2.0}


@pytest.mark.asyncio
async def test_healthz_is_not_a_decision_and_never_reaches_the_limiter() -> None:
    limiter = FakeLimiter()
    rig_ = rig(limiter=limiter)
    async with rig_.client() as client:
        for _ in range(3):
            assert (await client.get("/healthz")).status_code == 200
    assert limiter.keys == []
    assert decisions(rig_) == {}


@pytest.mark.asyncio
async def test_a_401_never_reaches_the_limiter_so_it_is_no_decision() -> None:
    limiter = FakeLimiter()
    rig_ = rig(limiter=limiter)
    async with rig_.client() as client:
        response = await client.post(
            "/v1/chat", json=chat_body(), headers={"authorization": "Bearer lgw_bad"}
        )
    assert response.status_code == 401
    assert limiter.keys == []
    assert decisions(rig_) == {}


@pytest.mark.asyncio
async def test_a_413_is_decided_before_the_limiter_so_it_is_no_decision() -> None:
    limiter = FakeLimiter()
    rig_ = rig(limiter=limiter, max_body_bytes=1024)
    result = await asgi(
        rig_.app, headers=bearer(TEST_KEY), body=json.dumps(chat_body()).encode() + b" " * 2048
    )
    assert result.status == 413
    assert limiter.keys == []
    assert decisions(rig_) == {}


@pytest.mark.asyncio
async def test_an_app_with_no_limiter_has_no_decisions() -> None:
    rig_ = rig()
    async with rig_.client() as client:
        assert (await client.post("/v1/chat", json=chat_body())).status_code == 200
    assert decisions(rig_) == {}


@pytest.mark.asyncio
async def test_the_result_label_only_ever_has_the_three_values() -> None:
    limiter = FakeLimiter(allow(), deny(1), shed(), unavailable("store_error", "OSError"))
    rig_ = rig(limiter=limiter)
    async with rig_.client() as client:
        for _ in range(4):
            await client.post("/v1/chat", json=chat_body())
    assert labels_of(rig_.metrics, DECISIONS, "result") == {"allowed", "refused", "unavailable"}
