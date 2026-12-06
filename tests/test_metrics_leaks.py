"""The leak test of D-128: no tenant, key id, request id or planted content in any metric
(M19, D-128, PLAN.md "a test scrapes /metrics after traffic from two tenants").

Traffic from two tenants, each with its own key (and so its own key id), goes through apps that
share one `Metrics`: plain, streamed, cached (a miss then a hit), fallen back, failed, limited,
recorded in the usage queue, and refused (401 with a planted bad key, 422, 400 with a planted
unknown `model`). Planted values that cannot appear by accident:

- both tenant ids and both key ids (16 hex characters of a fixed, unusual pattern);
- every `x-request-id` the gateway returned, collected from the responses themselves;
- a marker in each prompt, in the system prompt, in a stop sequence, in the provider's answer, in
  an unknown `model`, and in a bad key.

The exposition is read two ways: `Metrics.render()` and the real `/metrics` body, scraped from the
metrics port over a socket. Neither holds any of them. The planted values are not printed by the
checks (Lesson 18): a failure says which kind leaked, not the value. Non-vacuity: the planted
values did reach the gateway (the usage rows hold both tenants and key ids), and the exposition
does hold series.

Bounded labels (D-128's table): every label name and value comes from the fixed sets, and the
number of series does not grow with the number of distinct client values.
"""

import itertools
import re
from typing import Any

import httpx
import pytest
from auth_support import FakeKeyStore, make_authenticator
from cache_support import FakeCache
from metrics_support import (
    METRIC_FAMILIES,
    free_port,
    new_metrics,
    rig,
    samples,
    scrape_client,
)
from ratelimit_support import FakeLimiter, allow, deny
from stream_support import (
    CLAUDE_ENTRY,
    FIRST,
    SECOND,
    Done,
    Fail,
    Text,
    app_client,
    chat_body,
    stream_body,
    unavailable,
    until,
)
from usage_support import Answer, FakeUsageStore, UsageAdapter

from llmgateway.app import create_app

# Fixed, unusual, never produced by the gateway itself.
TENANT_A = "tenant-leakcheck-alpha-3f9b"
TENANT_B = "tenant-leakcheck-beta-8d2c"
KEY_ID_A = "c0ffee5a17e0a001"
KEY_ID_B = "c0ffee5a17e0b002"
KEY_A = f"lgw_{KEY_ID_A}_{'ab' * 32}"
KEY_B = f"lgw_{KEY_ID_B}_{'cd' * 32}"
PLANTED = {
    "prompt": "leakcheck-prompt-marker-6e1",
    "system": "leakcheck-system-marker-9a4",
    "stop": "leakcheck-stop-marker-2b7",
    "answer": "leakcheck-answer-marker-5c8",
    "model": "leakcheck-model-marker-1d3",
    "bad key": "leakcheck-badkey-marker-7f0",
}
LABEL_VALUES: dict[str, Any] = {
    "alias": {"fast", "-"},
    "cache": {"hit", "miss", "bypass"},
    "stream": {"true", "false"},
    "outcome": {
        "success",
        "timeout",
        "unavailable",
        "rate_limited",
        "bad_request",
        "auth",
        "other",
    },
    "result": {"allowed", "refused", "unavailable"},
    "direction": {"input", "output"},
    "from_state": {"closed", "open", "half_open"},
    "to_state": {"closed", "open", "half_open"},
}
INSTANCES = {FIRST.instance, SECOND.instance, CLAUDE_ENTRY.instance}


def ids_in(responses: list[httpx.Response]) -> list[str]:
    ids = [r.headers["x-request-id"] for r in responses]
    assert ids and all(i.startswith("gw_leakid_") for i in ids), ids
    return ids


def forbidden(request_ids: list[str]) -> dict[str, str]:
    values = {
        "tenant a": TENANT_A,
        "tenant b": TENANT_B,
        "key id a": KEY_ID_A,
        "key id b": KEY_ID_B,
        **{f"planted {kind}": text for kind, text in PLANTED.items()},
    }
    values.update({f"request id {n}": rid for n, rid in enumerate(request_ids)})
    return values


def assert_no_leak(text: str, request_ids: list[str]) -> None:
    for kind, secret in forbidden(request_ids).items():
        # Names the kind only: the value is not printed.
        assert secret not in text, f"a {kind} is in the exposition"


async def traffic(metrics: Any) -> tuple[list[httpx.Response], FakeUsageStore]:
    """Drives both tenants through apps sharing `metrics`; returns every response and the store."""
    counter = itertools.count(1)

    def new_id() -> str:
        return f"gw_leakid_{next(counter)}"

    keys = FakeKeyStore()
    keys.add(KEY_A, tenant=TENANT_A)
    keys.add(KEY_B, tenant=TENANT_B)
    answer = Answer(content=PLANTED["answer"], input_tokens=12, output_tokens=3)
    plain = rig(
        UsageAdapter(
            [Text(PLANTED["answer"]), Done(input_tokens=2, output_tokens=2)],
            results=[answer],
            provider_type="claude",
        ),
        metrics=metrics,
        entries=(CLAUDE_ENTRY,),
        record=True,
        cache=FakeCache(memory=True),
        keys=keys,
        id_factory=new_id,
    )
    falling = rig(
        UsageAdapter(results=[Fail(unavailable())]),
        UsageAdapter(results=[answer]),
        metrics=metrics,
        keys=keys,
        id_factory=new_id,
        limiter=FakeLimiter(allow(), allow(), deny(2), allow(), allow()),
    )
    responses: list[httpx.Response] = []
    use = {"x-gateway-cache": "use"}
    body = chat_body(system=PLANTED["system"], stop=[PLANTED["stop"]])
    for key in (KEY_A, KEY_B):
        auth = {"authorization": f"Bearer {key}"}
        async with app_client(plain.app) as client:
            for kwargs in (
                {"json": body, "headers": {**auth, **use}},
                {"json": body, "headers": {**auth, **use}},
                {"json": stream_body(system=PLANTED["system"]), "headers": auth},
                {"json": chat_body(model=PLANTED["model"]), "headers": auth},
                {"json": {"model": "fast", "messages": PLANTED["prompt"]}, "headers": auth},
                {
                    "json": body,
                    "headers": {"authorization": f"Bearer lgw_{PLANTED['bad key']}"},
                },
            ):
                responses.append(await client.post("/v1/chat", **kwargs))
        async with app_client(falling.app) as client:
            for _ in range(2):
                responses.append(await client.post("/v1/chat", json=body, headers=auth))
            responses.append(await client.get("/healthz", headers=auth))
    store = plain.usage_store
    assert store is not None
    await until(lambda: len(store.records) >= 4, "usage rows to be written")
    await plain.recorder.aclose()
    assert any(r.status_code == 429 for r in responses)
    assert any(r.status_code == 401 for r in responses)
    return responses, store


@pytest.mark.asyncio
async def test_render_holds_no_tenant_key_id_request_id_or_planted_value() -> None:
    metrics = new_metrics()
    responses, store = await traffic(metrics)
    text = metrics.render().decode("utf-8")
    # Non-vacuity: the planted values reached the gateway and the exposition has series.
    assert {r.tenant_id for r in store.records} == {TENANT_A, TENANT_B}
    assert {r.key_id for r in store.records} == {KEY_ID_A, KEY_ID_B}
    assert len(samples(metrics)) > 30
    assert 'gateway_requests_total{alias="fast"' in text
    assert_no_leak(text, ids_in(responses))


@pytest.mark.asyncio
async def test_the_real_metrics_body_scraped_from_the_port_holds_none_of_them_either() -> None:
    metrics = new_metrics()
    port = free_port()
    app = create_app(
        router=rig(metrics=metrics).gateway.router,
        authenticator=make_authenticator(),
        metrics=metrics,
        metrics_address=("127.0.0.1", port),
    )
    async with app.router.lifespan_context(app):
        responses, _ = await traffic(metrics)
        async with scrape_client() as client:
            scraped = await client.get(f"http://127.0.0.1:{port}/metrics")
    assert scraped.status_code == 200
    assert 'gateway_requests_total{alias="fast"' in scraped.text
    assert_no_leak(scraped.text, ids_in(responses))


@pytest.mark.asyncio
async def test_the_scrape_body_and_render_hold_the_same_series_names() -> None:
    metrics = new_metrics()
    port = free_port()
    app = create_app(
        router=rig(metrics=metrics).gateway.router,
        authenticator=make_authenticator(),
        metrics=metrics,
        metrics_address=("127.0.0.1", port),
    )
    async with app.router.lifespan_context(app):
        await traffic(metrics)
        async with scrape_client() as client:
            scraped = (await client.get(f"http://127.0.0.1:{port}/metrics")).text
    rendered = metrics.render().decode("utf-8")

    def names(text: str) -> set[str]:
        return {m.group(1) for m in re.finditer(r"^([a-z_]+)[{ ]", text, flags=re.MULTILINE)}

    assert names(scraped) == names(rendered)
    assert names(scraped) <= {
        *METRIC_FAMILIES,
        "gateway_request_duration_seconds_bucket",
        "gateway_request_duration_seconds_count",
        "gateway_request_duration_seconds_sum",
        "gateway_stream_first_byte_seconds_bucket",
        "gateway_stream_first_byte_seconds_count",
        "gateway_stream_first_byte_seconds_sum",
    }


@pytest.mark.asyncio
async def test_every_label_name_and_value_comes_from_a_fixed_set() -> None:
    metrics = new_metrics()
    await traffic(metrics)
    names = {"alias", "status", "cache", "stream", "provider_instance", "outcome", "from_instance"}
    names |= {"to_instance", "result", "direction", "from_state", "to_state", "le"}
    for sample in samples(metrics):
        assert set(sample.labels) <= names, sample.name
        for label, label_value in sample.labels.items():
            if label in LABEL_VALUES:
                assert label_value in LABEL_VALUES[label], (sample.name, label)
            elif label == "status":
                assert re.fullmatch(r"[1-5][0-9][0-9]", label_value), (sample.name, label)
            elif label in ("provider_instance", "from_instance", "to_instance"):
                assert label_value in INSTANCES, (sample.name, label)
            elif label == "le":
                float(label_value)


@pytest.mark.asyncio
async def test_the_help_texts_hold_no_planted_value() -> None:
    metrics = new_metrics()
    responses, _ = await traffic(metrics)
    helps = [
        line for line in metrics.render().decode("utf-8").splitlines() if line.startswith("# HELP")
    ]
    assert len(helps) == len(METRIC_FAMILIES)
    assert_no_leak("\n".join(helps), ids_in(responses))


@pytest.mark.asyncio
async def test_the_number_of_series_does_not_grow_with_what_clients_send() -> None:
    few, many = rig(), rig()
    async with few.client() as client:
        await client.post("/v1/chat", json=chat_body(model="unknown-0"))
        await client.get("/nowhere-0")
    async with many.client() as client:
        for n in range(40):
            response = await client.post("/v1/chat", json=chat_body(model=f"unknown-{n}-x{n * 7}"))
            assert response.status_code == 400
            await client.get(f"/nowhere-{n}")
    # 40 distinct unknown models and 40 distinct paths are the same series as one of each.
    assert len(samples(few.metrics)) == len(samples(many.metrics))
    for sample in samples(many.metrics):
        assert "unknown-" not in str(sample.labels)
        assert "nowhere" not in str(sample.labels)
    requests = [s for s in samples(many.metrics) if s.name == "gateway_requests_total"]
    assert {(s.labels["alias"], s.labels["status"]): s.value for s in requests} == {
        ("-", "400"): 40.0,
        ("-", "404"): 40.0,
    }


@pytest.mark.asyncio
async def test_no_exemplar_marker_is_in_the_exposition() -> None:
    metrics = new_metrics()
    responses, _ = await traffic(metrics)
    text = metrics.render().decode("utf-8")
    # An exemplar would be written after the value as ` # {trace_id="..."} value`.
    assert " # {" not in text
    assert "trace_id" not in text and "request_id" not in text
    assert ids_in(responses)
