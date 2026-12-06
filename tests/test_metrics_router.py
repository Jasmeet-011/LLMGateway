"""Tests for the router's metrics: `gateway_provider_attempts_total`, `gateway_breaker_state` and
`gateway_fallbacks_total` (M19, D-127, D-095, D-059, D-061, FLOW.md sections 5, 6 and 14).

Attempts (`provider_instance`, `outcome`), one per adapter call whose outcome the provider
decided, where the router reports the attempt to its meter, whether or not a meter is set:

- one value per kind: `success`, `timeout` (a provider timeout, the router's own `attempt_timeout`,
  a stream's `stream_idle`), `unavailable` (a 503, a malformed 2xx, a stream with no end),
  `rate_limited`, `bad_request`, `auth`, and `other` for a `ProviderError` subclass with no row;
- every retry is its own attempt; a breaker refusal makes no call and adds nothing; an abandoned
  attempt (a cancellation, a bug, a client that left) adds nothing;
- a stream counts once, when it ends: `success` at its end, or the kind of the failure that
  ended it, and nothing while it is still being read.

Breaker transitions (`provider_instance`, `from_state`, `to_state`): +1 on every state change of a
config instance's breaker, where the gauge is set (D-127, amended), and nothing for a refusal, a
neutral outcome or a late result.

Breaker state (`provider_instance`): 0 for every config instance as soon as the router is built,
then 2 when the breaker opens, 1 when its first probe is let through after the cooldown, and 0
when that probe succeeds, read after each step on the fake clock. Only config instances ever
appear.

Fallbacks (`alias`, `from_instance`, `to_instance`): one per move to the next entry, for plain
requests and for streams, and none for an error that does not fall back (a bad request).

The router is driven directly where the claim is about the router, and through the app where the
claim is about what a request does.
"""

import asyncio
from typing import Any

import pytest
from metrics_support import (
    attach_metrics,
    labels_of,
    new_metrics,
    present,
    rig,
    samples,
    series_of,
    total,
    value,
)
from stream_support import (
    ALIAS,
    COOLDOWN,
    FIRST,
    HANG_LIMIT,
    SECOND,
    THIRD,
    Client,
    Done,
    Fail,
    Gateway,
    Hold,
    OddProviderError,
    Silence,
    Text,
    auth_error,
    bad_request,
    chat_body,
    drain,
    malformed,
    rate_limited,
    timeout_error,
    truncated_2xx,
    unavailable,
    until,
)
from usage_support import Answer, Meters, UsageAdapter

from llmgateway.breaker import BreakerPolicy
from llmgateway.providers.base import ProviderError
from llmgateway.router import ClientDisconnected
from llmgateway.schema import ChatRequest

ATTEMPTS = "gateway_provider_attempts_total"
BREAKER = "gateway_breaker_state"
TRANSITIONS = "gateway_breaker_transitions_total"
FALLBACKS = "gateway_fallbacks_total"
INSTANCES = {FIRST.instance, SECOND.instance, THIRD.instance}


def plain() -> ChatRequest:
    return ChatRequest.model_validate(chat_body())


def tripwire() -> BreakerPolicy:
    """One failure opens the breaker."""
    return BreakerPolicy(window_size=1, failure_threshold=1, cooldown=COOLDOWN)


def attempts(metrics: Any) -> dict[tuple[str, str], float]:
    return {
        (s.labels["provider_instance"], s.labels["outcome"]): s.value
        for s in samples(metrics)
        if s.name == ATTEMPTS and s.value
    }


def transitions(metrics: Any, instance: str = FIRST.instance) -> dict[tuple[str, str], float]:
    """The (from_state, to_state) pairs of one instance that were counted, with their counts."""
    return {
        (s.labels["from_state"], s.labels["to_state"]): s.value
        for s in samples(metrics)
        if s.name == TRANSITIONS and s.labels["provider_instance"] == instance and s.value
    }


def fallbacks(metrics: Any) -> dict[tuple[str, str, str], float]:
    return {
        (s.labels["alias"], s.labels["from_instance"], s.labels["to_instance"]): s.value
        for s in samples(metrics)
        if s.name == FALLBACKS and s.value
    }


def with_metrics(*adapters: Any, **settings: Any) -> tuple[Gateway, Any]:
    gateway = Gateway(*adapters, **settings)
    metrics = new_metrics()
    attach_metrics(gateway, metrics)
    return gateway, metrics


# One outcome of each kind, plain requests

OUTCOMES = [
    pytest.param(Answer(), "success", id="success"),
    pytest.param(Fail(timeout_error()), "timeout", id="provider_timeout"),
    pytest.param(Fail(unavailable()), "unavailable", id="unavailable_503"),
    pytest.param(Fail(malformed()), "unavailable", id="malformed_2xx_is_unavailable"),
    pytest.param(Fail(rate_limited()), "rate_limited", id="rate_limited"),
    pytest.param(Fail(bad_request()), "bad_request", id="bad_request"),
    pytest.param(Fail(auth_error()), "auth", id="auth"),
    pytest.param(Fail(OddProviderError("odd")), "other", id="other_provider_error"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("step", "outcome"), OUTCOMES)
async def test_one_attempt_of_each_kind_adds_exactly_one_to_its_outcome(
    step: Any, outcome: str
) -> None:
    gateway, metrics = with_metrics(UsageAdapter(results=[step]))
    try:
        await gateway.router.serve(plain())
    except ProviderError:
        assert not isinstance(step, Answer)
    assert attempts(metrics) == {(FIRST.instance, outcome): 1.0}
    assert total(metrics, ATTEMPTS) == 1


@pytest.mark.asyncio
async def test_the_routers_own_attempt_timeout_is_a_timeout_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, metrics = with_metrics(UsageAdapter(results=[Silence(HANG_LIMIT)]))
    gateway.virtual_time(monkeypatch)
    with pytest.raises(ProviderError):
        await gateway.router.serve(plain())
    assert attempts(metrics) == {(FIRST.instance, "timeout"): 1.0}


@pytest.mark.asyncio
async def test_attempts_are_counted_without_a_meter_and_once_with_one() -> None:
    plain_gateway, plain_metrics = with_metrics(UsageAdapter())
    await plain_gateway.router.serve(plain())
    metered_gateway, metered_metrics = with_metrics(UsageAdapter())
    await metered_gateway.router.serve(plain(), meter=Meters())
    assert attempts(plain_metrics) == {(FIRST.instance, "success"): 1.0}
    assert attempts(metered_metrics) == {(FIRST.instance, "success"): 1.0}


@pytest.mark.asyncio
async def test_a_meter_that_raises_does_not_stop_the_attempt_from_being_counted() -> None:
    gateway, metrics = with_metrics(UsageAdapter())
    await gateway.router.serve(plain(), meter=Meters(error=RuntimeError("meter bug")))
    assert attempts(metrics) == {(FIRST.instance, "success"): 1.0}


@pytest.mark.asyncio
async def test_every_retry_is_its_own_attempt() -> None:
    adapter = UsageAdapter(results=[Fail(unavailable()), Fail(timeout_error()), Answer()])
    gateway, metrics = with_metrics(adapter, retry={"max_attempts": 3})
    await gateway.router.serve(plain())
    assert adapter.complete_calls == 3
    assert attempts(metrics) == {
        (FIRST.instance, "unavailable"): 1.0,
        (FIRST.instance, "timeout"): 1.0,
        (FIRST.instance, "success"): 1.0,
    }


@pytest.mark.asyncio
async def test_all_retries_failing_counts_each_one() -> None:
    adapter = UsageAdapter(results=[Fail(unavailable())])
    gateway, metrics = with_metrics(adapter, retry={"max_attempts": 3})
    with pytest.raises(ProviderError):
        await gateway.router.serve(plain())
    assert attempts(metrics) == {(FIRST.instance, "unavailable"): 3.0}


@pytest.mark.asyncio
async def test_a_failure_that_does_not_retry_is_counted_once() -> None:
    adapter = UsageAdapter(results=[Fail(bad_request())])
    gateway, metrics = with_metrics(adapter, retry={"max_attempts": 3})
    with pytest.raises(ProviderError):
        await gateway.router.serve(plain())
    assert adapter.complete_calls == 1
    assert attempts(metrics) == {(FIRST.instance, "bad_request"): 1.0}


@pytest.mark.asyncio
async def test_each_fallback_entry_is_counted_under_its_own_instance() -> None:
    first = UsageAdapter(results=[Fail(unavailable())])
    second = UsageAdapter(results=[Fail(timeout_error())])
    third = UsageAdapter(results=[Answer()])
    gateway, metrics = with_metrics(first, second, third)
    await gateway.router.serve(plain())
    assert attempts(metrics) == {
        (FIRST.instance, "unavailable"): 1.0,
        (SECOND.instance, "timeout"): 1.0,
        (THIRD.instance, "success"): 1.0,
    }


# What is not an attempt


@pytest.mark.asyncio
async def test_a_breaker_refusal_makes_no_call_and_adds_no_attempt() -> None:
    adapter = UsageAdapter(results=[Fail(unavailable())])
    gateway, metrics = with_metrics(adapter, breaker_policy=tripwire())
    with pytest.raises(ProviderError):
        await gateway.router.serve(plain())
    assert attempts(metrics) == {(FIRST.instance, "unavailable"): 1.0}
    for _ in range(3):
        with pytest.raises(ProviderError):
            await gateway.router.serve(plain())
    assert adapter.complete_calls == 1
    assert attempts(metrics) == {(FIRST.instance, "unavailable"): 1.0}


@pytest.mark.asyncio
async def test_a_cancellation_during_the_call_is_not_an_attempt() -> None:
    hold = Hold()
    gateway, metrics = with_metrics(UsageAdapter(results=[hold]))
    task = asyncio.ensure_future(gateway.router.serve(plain()))
    await until(hold.reached.is_set, "the adapter to be called", task=task)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert total(metrics, ATTEMPTS) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bug",
    [
        pytest.param(RuntimeError("bug"), id="runtime_error"),
        pytest.param(KeyError("bug"), id="key_error"),
    ],
)
async def test_a_bug_in_the_adapter_is_not_an_attempt(bug: Exception) -> None:
    gateway, metrics = with_metrics(UsageAdapter(results=[Fail(bug)]))
    with pytest.raises(type(bug)):
        await gateway.router.serve(plain())
    assert total(metrics, ATTEMPTS) == 0


@pytest.mark.asyncio
async def test_a_client_that_left_before_a_retry_counts_only_the_attempt_that_ran() -> None:
    adapter = UsageAdapter(results=[Fail(unavailable())])
    gateway, metrics = with_metrics(adapter, retry={"max_attempts": 3})
    with pytest.raises(ClientDisconnected):
        await gateway.router.serve(plain(), is_disconnected=Client(True))
    assert attempts(metrics) == {(FIRST.instance, "unavailable"): 1.0}


# Streams count once, when they end


@pytest.mark.asyncio
async def test_a_stream_is_nothing_while_it_is_read_and_one_success_at_its_end() -> None:
    gateway, metrics = with_metrics(UsageAdapter([Text("a"), Text("b"), Done()]))
    served = await gateway.open()
    assert total(metrics, ATTEMPTS) == 0
    await drain(served)
    assert attempts(metrics) == {(FIRST.instance, "success"): 1.0}


@pytest.mark.asyncio
async def test_a_stream_whose_first_event_is_its_end_is_a_success_at_once() -> None:
    gateway, metrics = with_metrics(UsageAdapter([Done()]))
    served = await gateway.open()
    await drain(served)
    assert attempts(metrics) == {(FIRST.instance, "success"): 1.0}


STREAM_FAILURES = [
    pytest.param(unavailable(), "unavailable", id="unavailable"),
    pytest.param(timeout_error(), "timeout", id="timeout"),
    pytest.param(rate_limited(), "rate_limited", id="rate_limited"),
    pytest.param(auth_error(), "auth", id="auth"),
    pytest.param(OddProviderError("odd"), "other", id="other"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "outcome"), STREAM_FAILURES)
async def test_a_stream_that_fails_after_its_first_event_is_counted_once_as_that_failure(
    error: ProviderError, outcome: str
) -> None:
    gateway, metrics = with_metrics(UsageAdapter([Text("a"), Fail(error)]))
    served = await gateway.open()
    assert total(metrics, ATTEMPTS) == 0
    _, failure = await drain(served)
    assert failure is error
    assert attempts(metrics) == {(FIRST.instance, outcome): 1.0}


@pytest.mark.asyncio
async def test_a_stream_that_fails_before_its_first_event_is_counted_once() -> None:
    gateway, metrics = with_metrics(UsageAdapter([Fail(unavailable())]))
    with pytest.raises(ProviderError):
        await gateway.open()
    assert attempts(metrics) == {(FIRST.instance, "unavailable"): 1.0}


@pytest.mark.asyncio
async def test_a_stream_before_its_first_event_counts_each_retry() -> None:
    adapter = UsageAdapter([Fail(unavailable())], [Text("a"), Done()])
    gateway, metrics = with_metrics(adapter, retry={"max_attempts": 2})
    await drain(await gateway.open())
    assert attempts(metrics) == {
        (FIRST.instance, "unavailable"): 1.0,
        (FIRST.instance, "success"): 1.0,
    }


@pytest.mark.asyncio
async def test_a_stream_with_no_end_event_is_unavailable() -> None:
    gateway, metrics = with_metrics(UsageAdapter([Text("a"), Fail(truncated_2xx())]))
    await drain(await gateway.open())
    assert attempts(metrics) == {(FIRST.instance, "unavailable"): 1.0}


@pytest.mark.asyncio
async def test_a_stream_idle_timeout_is_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    gateway, metrics = with_metrics(UsageAdapter([Text("a"), Silence(HANG_LIMIT), Done()]))
    gateway.virtual_time(monkeypatch)
    _, failure = await drain(await gateway.open())
    assert isinstance(failure, ProviderError)
    assert attempts(metrics) == {(FIRST.instance, "timeout"): 1.0}


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["client_gone", "client_stalled", "send_failed"])
async def test_a_stream_the_client_abandoned_is_not_an_attempt(reason: str) -> None:
    gateway, metrics = with_metrics(UsageAdapter([Text("a"), Text("b"), Done()]))
    served = await gateway.open()
    await served.aclose(reason)
    assert total(metrics, ATTEMPTS) == 0


@pytest.mark.asyncio
async def test_a_stream_opened_with_a_client_that_left_is_not_an_attempt() -> None:
    hold = Hold()
    gateway, metrics = with_metrics(UsageAdapter([hold]))
    task = asyncio.ensure_future(gateway.open())
    await until(hold.reached.is_set, "the stream to be called", task=task)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert total(metrics, ATTEMPTS) == 0


# Attempts through the app


@pytest.mark.asyncio
async def test_a_request_through_the_app_counts_its_attempts_with_no_recorder() -> None:
    rig_ = rig(UsageAdapter(results=[Answer()]))
    async with rig_.client() as client:
        await client.post("/v1/chat", json=chat_body())
    assert attempts(rig_.metrics) == {(FIRST.instance, "success"): 1.0}


@pytest.mark.asyncio
async def test_a_hit_from_the_cache_makes_no_attempt() -> None:
    from cache_support import FakeCache, answer

    cache = FakeCache(get=[answer()])
    rig_ = rig(cache=cache)
    async with rig_.client() as client:
        response = await client.post(
            "/v1/chat", json=chat_body(), headers={"x-gateway-cache": "use"}
        )
    assert response.headers["x-gateway-cache"] == "hit"
    assert total(rig_.metrics, ATTEMPTS) == 0


# Breaker state


def test_every_config_instance_reads_0_as_soon_as_the_router_is_built() -> None:
    gateway, metrics = with_metrics(UsageAdapter(), UsageAdapter(), UsageAdapter())
    assert gateway.router is not None
    for instance in INSTANCES:
        assert present(metrics, BREAKER, provider_instance=instance)
        assert value(metrics, BREAKER, provider_instance=instance) == 0
    assert labels_of(metrics, BREAKER, "provider_instance") == INSTANCES


def test_an_instance_shared_by_two_aliases_is_one_series() -> None:
    from llmgateway.router import Route, Router

    adapter = UsageAdapter()
    metrics = new_metrics()
    Router(
        {
            "one": [Route(provider="shared", model="m1", adapter=adapter)],
            "two": [Route(provider="shared", model="m2", adapter=adapter)],
        },
        metrics=metrics,
    )
    assert series_of(metrics, BREAKER) == {(("provider_instance", "shared"),): 0.0}


@pytest.mark.asyncio
async def test_closed_open_half_open_closed_reads_0_2_1_0_after_each_step() -> None:
    gateway, metrics = with_metrics(UsageAdapter(), breaker_policy=tripwire())
    breaker = gateway.breaker()
    read = [value(metrics, BREAKER, provider_instance=FIRST.instance)]
    assert present(metrics, BREAKER, provider_instance=FIRST.instance)

    permit = breaker.acquire()
    assert permit is not None
    breaker.record_failure(permit)
    assert breaker.state == "open"
    read.append(value(metrics, BREAKER, provider_instance=FIRST.instance))

    gateway.clock.advance(COOLDOWN)
    probe = breaker.acquire()
    assert probe is not None
    assert breaker.state == "half_open"
    read.append(value(metrics, BREAKER, provider_instance=FIRST.instance))

    breaker.record_success(probe)
    assert breaker.state == "closed"
    read.append(value(metrics, BREAKER, provider_instance=FIRST.instance))

    assert read == [0, 2, 1, 0]


@pytest.mark.asyncio
async def test_a_failed_probe_reopens_the_breaker_and_reads_2_again() -> None:
    gateway, metrics = with_metrics(UsageAdapter(), breaker_policy=tripwire())
    gateway.half_open()
    breaker = gateway.breaker()
    probe = breaker.acquire()
    assert probe is not None
    assert value(metrics, BREAKER, provider_instance=FIRST.instance) == 1
    breaker.record_failure(probe)
    assert breaker.state == "open"
    assert value(metrics, BREAKER, provider_instance=FIRST.instance) == 2


@pytest.mark.asyncio
async def test_requests_that_fail_open_the_breaker_and_the_gauge_follows() -> None:
    rig_ = rig(UsageAdapter(results=[Fail(unavailable())]), breaker_policy=tripwire())
    async with rig_.client() as client:
        assert (await client.post("/v1/chat", json=chat_body())).status_code == 502
        assert value(rig_.metrics, BREAKER, provider_instance=FIRST.instance) == 2
        assert (await client.post("/v1/chat", json=chat_body())).status_code == 503
    assert value(rig_.metrics, BREAKER, provider_instance=FIRST.instance) == 2


@pytest.mark.asyncio
async def test_one_instances_breaker_does_not_move_anothers_gauge() -> None:
    gateway, metrics = with_metrics(UsageAdapter(), UsageAdapter(), breaker_policy=tripwire())
    gateway.trip(FIRST)
    assert value(metrics, BREAKER, provider_instance=FIRST.instance) == 2
    assert value(metrics, BREAKER, provider_instance=SECOND.instance) == 0
    assert present(metrics, BREAKER, provider_instance=SECOND.instance)


@pytest.mark.asyncio
async def test_a_neutral_outcome_that_changes_no_state_leaves_the_gauge_alone() -> None:
    gateway, metrics = with_metrics(UsageAdapter(results=[Fail(bad_request())]))
    with pytest.raises(ProviderError):
        await gateway.router.serve(plain())
    assert value(metrics, BREAKER, provider_instance=FIRST.instance) == 0
    assert gateway.breaker().state == "closed"


@pytest.mark.asyncio
async def test_only_config_instances_are_in_the_breaker_gauge_whatever_else_has_a_breaker() -> None:
    from cache_support import FakeCache
    from ratelimit_support import FakeLimiter

    rig_ = rig(UsageAdapter(), limiter=FakeLimiter(), cache=FakeCache())
    async with rig_.client() as client:
        await client.post("/v1/chat", json=chat_body(), headers={"x-gateway-cache": "use"})
    names = labels_of(rig_.metrics, BREAKER, "provider_instance")
    assert names == {FIRST.instance}
    assert not any(name.startswith("redis") for name in names)


def test_the_breaker_calls_on_change_with_the_old_and_the_new_state_after_each_change() -> None:
    from stream_support import FakeClock

    from llmgateway.breaker import CircuitBreaker

    clock = FakeClock()
    seen: list[tuple[str, str]] = []
    breaker = CircuitBreaker(
        "instance-x",
        tripwire(),
        clock=clock,
        wall_clock=clock,
        on_change=lambda old, new: seen.append((old, new)),
    )
    permit = breaker.acquire()
    assert permit is not None
    breaker.record_success(permit)
    assert seen == []
    permit = breaker.acquire()
    assert permit is not None
    breaker.record_failure(permit)
    assert seen == [("closed", "open")]
    assert breaker.acquire() is None
    assert seen == [("closed", "open")]
    clock.advance(COOLDOWN)
    probe = breaker.acquire()
    assert probe is not None
    assert seen == [("closed", "open"), ("open", "half_open")]
    breaker.record_failure(probe)
    assert seen[-1] == ("half_open", "open")
    clock.advance(COOLDOWN)
    probe = breaker.acquire()
    assert probe is not None
    breaker.record_success(probe)
    assert seen == [
        ("closed", "open"),
        ("open", "half_open"),
        ("half_open", "open"),
        ("open", "half_open"),
        ("half_open", "closed"),
    ]


def test_on_change_is_optional() -> None:
    from stream_support import FakeClock

    from llmgateway.breaker import CircuitBreaker

    clock = FakeClock()
    breaker = CircuitBreaker("instance-x", tripwire(), clock=clock, wall_clock=clock)
    permit = breaker.acquire()
    assert permit is not None
    breaker.record_failure(permit)
    assert breaker.state == "open"


# Breaker transitions (D-127, amended): +1 per state change, in the call that sets the gauge


def test_a_full_cycle_adds_one_to_exactly_its_three_transitions() -> None:
    gateway, metrics = with_metrics(UsageAdapter(), breaker_policy=tripwire())
    breaker = gateway.breaker()
    assert transitions(metrics) == {}

    permit = breaker.acquire()
    assert permit is not None
    breaker.record_failure(permit)
    assert transitions(metrics) == {("closed", "open"): 1.0}
    assert value(metrics, BREAKER, provider_instance=FIRST.instance) == 2

    gateway.clock.advance(COOLDOWN)
    probe = breaker.acquire()
    assert probe is not None
    assert transitions(metrics) == {("closed", "open"): 1.0, ("open", "half_open"): 1.0}
    assert value(metrics, BREAKER, provider_instance=FIRST.instance) == 1

    breaker.record_success(probe)
    assert transitions(metrics) == {
        ("closed", "open"): 1.0,
        ("open", "half_open"): 1.0,
        ("half_open", "closed"): 1.0,
    }
    assert value(metrics, BREAKER, provider_instance=FIRST.instance) == 0
    # Nothing else: not (half_open, open) and not (open, closed), which this cycle never made.
    instance = FIRST.instance
    assert (
        value(
            metrics,
            TRANSITIONS,
            provider_instance=instance,
            from_state="half_open",
            to_state="open",
        )
        == 0
    )
    assert (
        value(
            metrics, TRANSITIONS, provider_instance=instance, from_state="open", to_state="closed"
        )
        == 0
    )
    assert total(metrics, TRANSITIONS) == 3


def test_a_second_cycle_adds_one_more_to_each() -> None:
    gateway, metrics = with_metrics(UsageAdapter(), breaker_policy=tripwire())
    breaker = gateway.breaker()
    for _ in range(2):
        permit = breaker.acquire()
        assert permit is not None
        breaker.record_failure(permit)
        gateway.clock.advance(COOLDOWN)
        probe = breaker.acquire()
        assert probe is not None
        breaker.record_success(probe)
    assert transitions(metrics) == {
        ("closed", "open"): 2.0,
        ("open", "half_open"): 2.0,
        ("half_open", "closed"): 2.0,
    }


def test_a_failed_probe_adds_half_open_to_open() -> None:
    gateway, metrics = with_metrics(UsageAdapter(), breaker_policy=tripwire())
    gateway.half_open()
    breaker = gateway.breaker()
    probe = breaker.acquire()
    assert probe is not None
    breaker.record_failure(probe)
    assert breaker.state == "open"
    assert transitions(metrics) == {
        ("closed", "open"): 1.0,
        ("open", "half_open"): 1.0,
        ("half_open", "open"): 1.0,
    }
    assert value(metrics, BREAKER, provider_instance=FIRST.instance) == 2


def test_a_refusal_adds_no_transition() -> None:
    gateway, metrics = with_metrics(UsageAdapter(), breaker_policy=tripwire())
    gateway.trip()
    assert transitions(metrics) == {("closed", "open"): 1.0}
    for _ in range(3):
        assert gateway.breaker().acquire() is None
    assert transitions(metrics) == {("closed", "open"): 1.0}


def test_a_second_caller_while_the_probe_is_out_adds_no_transition() -> None:
    gateway, metrics = with_metrics(UsageAdapter(), breaker_policy=tripwire())
    gateway.half_open()
    breaker = gateway.breaker()
    assert breaker.acquire() is not None
    assert breaker.acquire() is None
    assert transitions(metrics) == {("closed", "open"): 1.0, ("open", "half_open"): 1.0}


def test_a_neutral_outcome_adds_no_transition_even_for_the_probe() -> None:
    gateway, metrics = with_metrics(UsageAdapter(), breaker_policy=tripwire())
    breaker = gateway.breaker()
    permit = breaker.acquire()
    assert permit is not None
    breaker.record_neutral(permit)
    assert transitions(metrics) == {}
    gateway.half_open()
    probe = breaker.acquire()
    assert probe is not None
    before = transitions(metrics)
    breaker.record_neutral(probe)
    assert transitions(metrics) == before


def test_a_late_result_from_before_the_change_adds_no_transition() -> None:
    policy = BreakerPolicy(window_size=2, failure_threshold=1, cooldown=COOLDOWN)
    gateway, metrics = with_metrics(UsageAdapter(), breaker_policy=policy)
    breaker = gateway.breaker()
    slow = breaker.acquire()
    quick = breaker.acquire()
    assert slow is not None
    assert quick is not None
    breaker.record_failure(quick)
    assert transitions(metrics) == {("closed", "open"): 1.0}
    breaker.record_success(slow)
    breaker.record_failure(slow)
    assert transitions(metrics) == {("closed", "open"): 1.0}
    assert breaker.state == "open"


def test_outcomes_below_the_threshold_add_no_transition() -> None:
    policy = BreakerPolicy(window_size=4, failure_threshold=3, cooldown=COOLDOWN)
    gateway, metrics = with_metrics(UsageAdapter(), breaker_policy=policy)
    breaker = gateway.breaker()
    for ok in (True, False, True, False):
        permit = breaker.acquire()
        assert permit is not None
        if ok:
            breaker.record_success(permit)
        else:
            breaker.record_failure(permit)
    assert breaker.state == "closed"
    assert total(metrics, TRANSITIONS) == 0


def test_transitions_are_counted_per_instance() -> None:
    gateway, metrics = with_metrics(UsageAdapter(), UsageAdapter(), breaker_policy=tripwire())
    gateway.trip(SECOND)
    assert transitions(metrics, SECOND.instance) == {("closed", "open"): 1.0}
    assert transitions(metrics, FIRST.instance) == {}
    assert labels_of(metrics, TRANSITIONS, "provider_instance") == {SECOND.instance}


@pytest.mark.asyncio
async def test_requests_that_open_the_breaker_count_the_transition_through_the_app() -> None:
    rig_ = rig(UsageAdapter(results=[Fail(unavailable())]), breaker_policy=tripwire())
    async with rig_.client() as client:
        await client.post("/v1/chat", json=chat_body())
        await client.post("/v1/chat", json=chat_body())
    assert transitions(rig_.metrics) == {("closed", "open"): 1.0}


def test_only_the_three_states_are_transition_labels_and_no_redis_breaker_has_any() -> None:
    from cache_support import FakeCache
    from ratelimit_support import FakeLimiter

    rig_ = rig(UsageAdapter(), limiter=FakeLimiter(), cache=FakeCache())
    gateway = rig_.gateway
    gateway.half_open()
    probe = gateway.breaker().acquire()
    assert probe is not None
    gateway.breaker().record_failure(probe)
    seen = labels_of(rig_.metrics, TRANSITIONS, "from_state") | labels_of(
        rig_.metrics, TRANSITIONS, "to_state"
    )
    assert seen == {"closed", "open", "half_open"}
    assert labels_of(rig_.metrics, TRANSITIONS, "provider_instance") == {FIRST.instance}


# Fallbacks


@pytest.mark.asyncio
async def test_a_move_to_the_next_entry_is_one_fallback_with_alias_from_and_to() -> None:
    gateway, metrics = with_metrics(
        UsageAdapter(results=[Fail(unavailable())]), UsageAdapter(results=[Answer()])
    )
    await gateway.router.serve(plain())
    assert fallbacks(metrics) == {(ALIAS, FIRST.instance, SECOND.instance): 1.0}


@pytest.mark.asyncio
async def test_two_moves_are_two_fallbacks_each_under_its_own_pair() -> None:
    gateway, metrics = with_metrics(
        UsageAdapter(results=[Fail(unavailable())]),
        UsageAdapter(results=[Fail(timeout_error())]),
        UsageAdapter(results=[Answer()]),
    )
    await gateway.router.serve(plain())
    assert fallbacks(metrics) == {
        (ALIAS, FIRST.instance, SECOND.instance): 1.0,
        (ALIAS, SECOND.instance, THIRD.instance): 1.0,
    }


@pytest.mark.asyncio
async def test_retries_before_a_move_do_not_add_fallbacks() -> None:
    gateway, metrics = with_metrics(
        UsageAdapter(results=[Fail(unavailable())]),
        UsageAdapter(results=[Answer()]),
        retry={"max_attempts": 3},
    )
    await gateway.router.serve(plain())
    assert fallbacks(metrics) == {(ALIAS, FIRST.instance, SECOND.instance): 1.0}


@pytest.mark.asyncio
async def test_a_bad_request_does_not_fall_back_so_there_is_no_fallback() -> None:
    gateway, metrics = with_metrics(
        UsageAdapter(results=[Fail(bad_request())]), UsageAdapter(results=[Answer()])
    )
    with pytest.raises(ProviderError):
        await gateway.router.serve(plain())
    assert total(metrics, FALLBACKS) == 0


@pytest.mark.asyncio
async def test_a_request_that_needs_no_fallback_has_none() -> None:
    gateway, metrics = with_metrics(UsageAdapter(), UsageAdapter())
    await gateway.router.serve(plain())
    assert total(metrics, FALLBACKS) == 0


@pytest.mark.asyncio
async def test_a_refused_first_entry_is_a_move_without_an_attempt_on_it() -> None:
    gateway, metrics = with_metrics(UsageAdapter(), UsageAdapter(), breaker_policy=tripwire())
    gateway.trip(FIRST)
    await gateway.router.serve(plain())
    assert fallbacks(metrics) == {(ALIAS, FIRST.instance, SECOND.instance): 1.0}
    assert attempts(metrics) == {(SECOND.instance, "success"): 1.0}


@pytest.mark.asyncio
async def test_a_stream_that_falls_back_before_its_first_event_is_a_fallback() -> None:
    gateway, metrics = with_metrics(
        UsageAdapter([Fail(unavailable())]), UsageAdapter([Text("a"), Done()])
    )
    await drain(await gateway.open())
    assert fallbacks(metrics) == {(ALIAS, FIRST.instance, SECOND.instance): 1.0}
    assert attempts(metrics) == {
        (FIRST.instance, "unavailable"): 1.0,
        (SECOND.instance, "success"): 1.0,
    }


@pytest.mark.asyncio
async def test_a_stream_that_fails_after_its_first_event_never_falls_back() -> None:
    gateway, metrics = with_metrics(
        UsageAdapter([Text("a"), Fail(unavailable())]), UsageAdapter([Text("b"), Done()])
    )
    await drain(await gateway.open())
    assert total(metrics, FALLBACKS) == 0


@pytest.mark.asyncio
async def test_fallbacks_through_the_app_are_counted_with_the_alias() -> None:
    rig_ = rig(UsageAdapter(results=[Fail(unavailable())]), UsageAdapter(results=[Answer()]))
    async with rig_.client() as client:
        assert (await client.post("/v1/chat", json=chat_body())).status_code == 200
        assert (await client.post("/v1/chat", json=chat_body())).status_code == 200
    assert fallbacks(rig_.metrics) == {(ALIAS, FIRST.instance, SECOND.instance): 2.0}


@pytest.mark.asyncio
async def test_a_stream_request_through_the_app_that_falls_back_is_counted() -> None:
    rig_ = rig(UsageAdapter([Fail(unavailable())]), UsageAdapter([Text("a"), Done()]))
    async with rig_.client() as client:
        response = await client.post("/v1/chat", json={**chat_body(), "stream": True})
    assert response.status_code == 200
    assert fallbacks(rig_.metrics) == {(ALIAS, FIRST.instance, SECOND.instance): 1.0}


# Found by mutation checks (M19, Mode 2): a hook that ran before the state moved, a fallback counted
# for a move the client's disconnect stopped, and a breaker built twice for a shared instance.


def test_the_breaker_is_already_in_its_new_state_when_on_change_is_called() -> None:
    from stream_support import FakeClock

    from llmgateway.breaker import CircuitBreaker

    clock = FakeClock()
    held: list[Any] = []
    states_seen: list[tuple[str, str, str]] = []

    def on_change(old: str, new: str) -> None:
        states_seen.append((old, new, held[0].state))

    breaker = CircuitBreaker(
        "instance-x", tripwire(), clock=clock, wall_clock=clock, on_change=on_change
    )
    held.append(breaker)
    permit = breaker.acquire()
    assert permit is not None
    breaker.record_failure(permit)
    clock.advance(COOLDOWN)
    probe = breaker.acquire()
    assert probe is not None
    breaker.record_success(probe)
    # The third field is what the breaker itself reports inside the callback: the state it moved to.
    assert states_seen == [
        ("closed", "open", "open"),
        ("open", "half_open", "half_open"),
        ("half_open", "closed", "closed"),
    ]


@pytest.mark.asyncio
async def test_a_client_that_left_before_the_move_to_the_next_entry_counts_no_fallback() -> None:
    gateway, metrics = with_metrics(
        UsageAdapter(results=[Fail(unavailable())]), UsageAdapter(results=[Answer()])
    )
    with pytest.raises(ClientDisconnected):
        await gateway.router.serve(plain(), is_disconnected=Client(True))
    assert total(metrics, FALLBACKS) == 0
    assert attempts(metrics) == {(FIRST.instance, "unavailable"): 1.0}


def test_two_aliases_sharing_an_instance_set_its_gauge_from_one_breaker_not_two() -> None:
    from metrics_support import metrics_module
    from stream_support import SequenceRandom

    from llmgateway.router import Router

    built: list[str] = []

    class Spy(metrics_module().Metrics):  # type: ignore[misc]
        def breaker_built(self, instance: str) -> None:
            built.append(instance)
            super().breaker_built(instance)

    gateway = Gateway(UsageAdapter(), UsageAdapter())
    metrics = Spy()
    router = Router(
        {ALIAS: gateway.routes, "other": gateway.routes},
        policy=gateway.policy,
        breaker_policy=gateway.breaker_policy,
        sleep=gateway.sleep,
        clock=gateway.clock,
        random=SequenceRandom(0.5),
        wall_clock=gateway.wall,
        metrics=metrics,
    )
    assert sorted(built) == sorted([FIRST.instance, SECOND.instance])
    assert router.breaker(FIRST.instance) is router.breaker(FIRST.instance)
    assert labels_of(metrics, BREAKER, "provider_instance") == {FIRST.instance, SECOND.instance}
