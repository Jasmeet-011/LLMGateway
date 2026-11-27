"""Tests for how `/metrics` is served (M19, D-126, D-128, FLOW.md section 14), on real sockets.

- With `metrics_address=(host, port)` the lifespan starts prometheus-client's HTTP server after the
  Redis pools are warmed, and stops it at shutdown before the router and the rest are closed: the
  port answers `GET /metrics` with no key (200, the exposition, `gateway_requests_total` in it)
  while the app is up, shows the state at the time of the scrape, refuses connections after, and
  can be bound again. Its thread ends with it.
- The scrape needs no help from the event loop: a blocking scrape made from the loop's own thread
  is answered, because the server runs on its own thread.
- Without `metrics_address` no server and no thread is started.
- The public app never serves metrics: `GET /metrics` is 401 `invalid_api_key` without a key and
  404 `not_found` with one, and neither body holds a metric name, whether or not a metrics server
  is running.
- A port that cannot be bound (in use, or an address the host does not have) is one
  `metrics_unavailable reason=bind error=<class>` WARNING on `llmgateway.metrics`, and the app
  still starts, answers `/healthz` and `/v1/chat`, and keeps its metrics in memory.
"""

import asyncio
import socket
import threading
from typing import Any

import httpx
import pytest
from auth_support import AUTH_HEADERS, make_authenticator
from metrics_support import (
    Rig,
    free_port,
    new_metrics,
    occupied_port,
    rig,
    samples,
    scrape_client,
    scraped_value,
    value,
)
from ratelimit_support import FakeLimiter
from stream_support import app_client, chat_body

from llmgateway.app import create_app

HOST = "127.0.0.1"
REQUESTS = "gateway_requests_total"


def port_open(port: int) -> bool:
    try:
        with socket.create_connection((HOST, port), timeout=1.0):
            return True
    except OSError:
        return False


def url(port: int) -> str:
    return f"http://{HOST}:{port}/metrics"


def serving(rig_: Rig, port: int | None, **extra: Any) -> Any:
    """The rig's app again, with a metrics server on `port` (none when `port` is None)."""
    return create_app(
        router=rig_.gateway.router,
        authenticator=make_authenticator(rig_.keys),
        metrics=rig_.metrics,
        metrics_address=None if port is None else (HOST, port),
        **extra,
    )


class Probe:
    """Stands in for a part of the app and writes down whether the metrics port is open."""

    def __init__(self, name: str, port: int, log: list[str]) -> None:
        self.name, self.port, self.log = name, port, log

    async def warm(self) -> None:
        self.log.append(f"{self.name}.warm open={port_open(self.port)}")

    async def aclose(self) -> None:
        self.log.append(f"{self.name}.close open={port_open(self.port)}")


def new_threads(before: set[threading.Thread]) -> list[threading.Thread]:
    """Threads started since `before` and still alive, not counting the event loop's executor
    workers (`asyncio_0`, ...), which `asyncio.to_thread` leaves behind until the loop closes."""
    return [
        t
        for t in threading.enumerate()
        if t not in before and t.is_alive() and not t.name.startswith("asyncio_")
    ]


async def server_threads_gone(before: set[threading.Thread]) -> list[threading.Thread]:
    for _ in range(100):
        if not new_threads(before):
            break
        await asyncio.sleep(0.02)
    return new_threads(before)


# Serving


@pytest.mark.asyncio
async def test_the_metrics_port_answers_a_scrape_with_no_key_while_the_app_is_up() -> None:
    port = free_port()
    rig_ = rig()
    app = serving(rig_, port)
    async with app.router.lifespan_context(app):
        async with app_client(app) as api:
            assert (await api.post("/v1/chat", json=chat_body())).status_code == 200
        async with scrape_client() as client:
            response = await client.get(url(port))
    assert response.status_code == 200
    assert "text/plain" in response.headers["content-type"]
    assert (
        scraped_value(
            response.text, "gateway_requests_total", alias="fast", status="200", cache="bypass"
        )
        == 1.0
    )
    assert response.text.count("# TYPE ") == 11
    assert "_created" not in response.text


@pytest.mark.asyncio
async def test_a_scrape_shows_the_state_at_the_time_and_not_the_state_at_startup() -> None:
    port = free_port()
    rig_ = rig()
    app = serving(rig_, port)
    async with app.router.lifespan_context(app), app_client(app) as api, scrape_client() as scraper:
        before = (await scraper.get(url(port))).text
        await api.post("/v1/chat", json=chat_body())
        await api.post("/v1/chat", json=chat_body())
        after = (await scraper.get(url(port))).text
    assert "gateway_requests_total{" not in before
    assert (
        scraped_value(after, "gateway_requests_total", alias="fast", status="200", cache="bypass")
        == 2.0
    )


@pytest.mark.asyncio
async def test_a_blocking_scrape_from_the_event_loops_own_thread_is_answered() -> None:
    port = free_port()
    app = serving(rig(), port)
    async with app.router.lifespan_context(app):
        with httpx.Client(trust_env=False, timeout=5.0) as blocking:
            # This call holds the event loop's thread; only a server on another thread can answer.
            response = blocking.get(url(port))  # noqa: ASYNC212  # noqa: ASYNC212
    assert response.status_code == 200
    assert "# TYPE gateway_requests_total counter" in response.text


@pytest.mark.asyncio
async def test_without_a_metrics_address_no_server_thread_is_started() -> None:
    before = set(threading.enumerate())
    app = serving(rig(), None)
    async with app.router.lifespan_context(app):
        assert new_threads(before) == []


@pytest.mark.asyncio
async def test_the_server_runs_in_one_thread_that_ends_with_the_lifespan() -> None:
    before = set(threading.enumerate())
    port = free_port()
    app = serving(rig(), port)
    async with app.router.lifespan_context(app):
        assert len(new_threads(before)) == 1
    assert await server_threads_gone(before) == []


@pytest.mark.asyncio
async def test_the_server_starts_after_the_warm_and_is_gone_before_any_part_closes() -> None:
    port = free_port()
    log: list[str] = []
    app = create_app(
        router=Probe("router", port, log),  # type: ignore[arg-type]
        authenticator=make_authenticator(),
        limiter=Probe("limiter", port, log),  # type: ignore[arg-type]
        metrics=new_metrics(),
        metrics_address=(HOST, port),
    )
    async with app.router.lifespan_context(app):
        log.append(f"serving open={port_open(port)}")
    assert log == [
        "limiter.warm open=False",
        "serving open=True",
        "router.close open=False",
        "limiter.close open=False",
    ]


@pytest.mark.asyncio
async def test_after_shutdown_the_port_refuses_and_can_be_bound_again() -> None:
    port = free_port()
    for _ in range(2):
        app = serving(rig(), port)
        async with app.router.lifespan_context(app), scrape_client() as client:
            assert (await client.get(url(port))).status_code == 200
        async with scrape_client() as client:
            with pytest.raises(httpx.ConnectError):
                await client.get(url(port))


@pytest.mark.asyncio
async def test_the_scrape_is_not_a_request_of_the_gateway() -> None:
    port = free_port()
    rig_ = rig()
    app = serving(rig_, port)
    async with app.router.lifespan_context(app), scrape_client() as client:
        for _ in range(3):
            assert (await client.get(url(port))).status_code == 200
    assert not [s for s in samples(rig_.metrics) if s.name == REQUESTS]


# The public app


@pytest.mark.asyncio
@pytest.mark.parametrize("with_server", [False, True], ids=["no_server", "server_running"])
async def test_metrics_on_the_public_app_is_401_without_a_key_and_404_with_one(
    with_server: bool,
) -> None:
    rig_ = rig()
    app = serving(rig_, free_port() if with_server else None)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Traffic first, so that there is something to leak.
            assert (
                await client.post("/v1/chat", json=chat_body(), headers=AUTH_HEADERS)
            ).status_code == 200
            without = await client.get("/metrics")
            wrong = await client.get("/metrics", headers={"authorization": "Bearer lgw_x"})
            with_key = await client.get("/metrics", headers=AUTH_HEADERS)
            root = await client.get("/", headers=AUTH_HEADERS)
    assert without.status_code == 401
    assert without.json()["error"]["code"] == "invalid_api_key"
    assert wrong.status_code == 401
    assert with_key.status_code == 404
    assert with_key.json()["error"]["code"] == "not_found"
    assert root.status_code == 404
    for response in (without, wrong, with_key, root):
        assert "gateway_" not in response.text
        assert "# TYPE" not in response.text
        assert "text/plain" not in response.headers.get("content-type", "")


# A port that cannot be bound


def metrics_records(caplog: pytest.LogCaptureFixture) -> list[Any]:
    return [r for r in caplog.records if r.name == "llmgateway.metrics"]


@pytest.mark.asyncio
async def test_a_port_in_use_is_one_warning_and_the_app_still_serves(all_logs: Any) -> None:
    with occupied_port() as port:
        limiter = FakeLimiter()
        rig_ = rig(limiter=limiter)
        app = serving(rig_, port, limiter=limiter)
        async with app.router.lifespan_context(app), app_client(app) as client:
            assert (await client.get("/healthz")).status_code == 200
            assert (await client.post("/v1/chat", json=chat_body())).status_code == 200
    records = metrics_records(all_logs)
    assert [r.levelname for r in records] == ["WARNING"]
    assert records[0].getMessage() in (
        "metrics_unavailable reason=bind error=OSError",
        "metrics_unavailable reason=bind error=PermissionError",
    )
    # The metrics are still kept, in memory.
    assert value(rig_.metrics, REQUESTS, alias="fast", status="200", cache="bypass") == 1


@pytest.mark.asyncio
async def test_an_address_the_host_does_not_have_is_the_same_one_warning(all_logs: Any) -> None:
    app = create_app(
        router=rig().gateway.router,
        authenticator=make_authenticator(),
        metrics=new_metrics(),
        # TEST-NET-1 (RFC 5737): never assigned to a host.
        metrics_address=("192.0.2.1", free_port()),
    )
    async with app.router.lifespan_context(app):
        pass
    assert [(r.levelname, r.getMessage()) for r in metrics_records(all_logs)] == [
        ("WARNING", "metrics_unavailable reason=bind error=OSError")
    ]


@pytest.mark.asyncio
async def test_a_bind_failure_line_holds_no_address_port_trace_or_error_text(
    all_logs: Any,
) -> None:
    with occupied_port() as port:
        app = serving(rig(), port)
        async with app.router.lifespan_context(app):
            pass
    records = metrics_records(all_logs)
    assert len(records) == 1
    assert str(port) not in records[0].getMessage()
    assert HOST not in records[0].getMessage()
    assert records[0].exc_info is None
    assert "Traceback" not in all_logs.text


@pytest.mark.asyncio
async def test_a_server_that_starts_writes_no_metrics_line_at_warning_or_above(
    all_logs: Any,
) -> None:
    app = serving(rig(), free_port())
    async with app.router.lifespan_context(app):
        pass
    assert [r for r in metrics_records(all_logs) if r.levelno >= 30] == []


# Found by a mutation check (M19, Mode 2): shutting the server down on the event loop's own thread
# would pass every other test here, since `serve_forever` ends within half a second either way.


@pytest.mark.asyncio
async def test_stop_server_shuts_down_off_the_loop_thread_then_closes_the_socket() -> None:
    from typing import cast

    from llmgateway.metrics import stop_server

    loop_thread = threading.get_ident()
    calls: list[tuple[str, int]] = []

    class FakeServer:
        def shutdown(self) -> None:
            calls.append(("shutdown", threading.get_ident()))

        def server_close(self) -> None:
            calls.append(("server_close", threading.get_ident()))

    await stop_server(cast(Any, FakeServer()))
    assert [name for name, _ in calls] == ["shutdown", "server_close"]
    assert calls[0][1] != loop_thread


@pytest.mark.asyncio
async def test_a_server_that_cannot_be_stopped_still_lets_every_part_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import llmgateway.app as app_module
    from llmgateway.metrics import stop_server as real_stop

    async def stop_then_fail(server: Any) -> None:
        await real_stop(server)  # so the test leaves no thread or port behind
        raise RuntimeError("stop failed")

    monkeypatch.setattr(app_module, "stop_server", stop_then_fail)
    port = free_port()
    log: list[str] = []
    app = create_app(
        router=Probe("router", port, log),  # type: ignore[arg-type]
        authenticator=make_authenticator(),
        limiter=Probe("limiter", port, log),  # type: ignore[arg-type]
        metrics=new_metrics(),
        metrics_address=(HOST, port),
    )
    with pytest.raises(RuntimeError, match="stop failed"):
        async with app.router.lifespan_context(app):
            pass
    assert [entry.split(" ")[0] for entry in log] == [
        "limiter.warm",
        "router.close",
        "limiter.close",
    ]
