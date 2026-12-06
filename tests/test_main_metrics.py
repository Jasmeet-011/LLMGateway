"""Tests for the startup path of M19: the metrics settings and the wiring of one `Metrics`
(D-126, D-127, FLOW.md sections 13 and 14).

`llmgateway.main` reads `LLMGATEWAY_METRICS_PORT` and `LLMGATEWAY_METRICS_ADDR` after
`LLMGATEWAY_MAX_BODY_BYTES`, builds one `Metrics`, and gives it to the router, the usage recorder
and `create_app`, with `metrics_address=(addr, port)`. Pinned in child processes that run the real
startup path, as `test_main_ratelimit.py` does:

- a bad value of either setting stops startup with `llmgateway: configuration error: <message>`,
  the message of the `config.py` function exactly, no traceback, no planted value;
- an earlier error wins: a bad body limit with a bad metrics setting reports the body limit;
- importing `main` starts no server (the lifespan does);
- the served app is wired: inside the lifespan, three chat requests, an unknown model and a scrape
  of the metrics port (no key) show, in one exposition, the app's request counts, the router's
  attempts and breaker gauge, the recorder's tokens and queue depth, and the limiter's decisions;
  `/metrics` on the public app is not that exposition;
- a metrics port that is already taken is one `metrics_unavailable` WARNING line and the app still
  serves.

The conftest gives every test a metrics port nothing listens on; a child inherits it.
"""

import json
import os
import re
import subprocess
import sys
from typing import Any

import pytest
from auth_support import AUTH_HEADERS, child_prelude
from metrics_support import free_port, occupied_port, scraped_value

import llmgateway.config as config_module
from llmgateway.config import ConfigError

PREFIX = "llmgateway: configuration error:"
MARKER = "planted-main-metrics-marker"
DB_MARKER = "planted-main-metrics-db-marker"
UNREACHABLE_DB = f"postgresql://gateway:{DB_MARKER}@127.0.0.1:1/gateway"
UNREACHABLE_REDIS = f"redis://:{MARKER}@127.0.0.1:1/0"
PORT = "LLMGATEWAY_METRICS_PORT"
ADDR = "LLMGATEWAY_METRICS_ADDR"
BODY = "LLMGATEWAY_MAX_BODY_BYTES"

STARTUP_VARS = (
    "LLMGATEWAY_PROVIDER",
    "LLMGATEWAY_CONFIG",
    "LLMGATEWAY_FAULTS",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "LLMGATEWAY_DATABASE_URL",
    "LLMGATEWAY_KEY_CACHE_SECONDS",
    "LLMGATEWAY_REDIS_URL",
    "LLMGATEWAY_RATE_LIMIT_BURST",
    "LLMGATEWAY_RATE_LIMIT_PER_SECOND",
    BODY,
    PORT,
    ADDR,
)


def _env(**overrides: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in STARTUP_VARS}
    env["LLMGATEWAY_DATABASE_URL"] = UNREACHABLE_DB
    env["LLMGATEWAY_REDIS_URL"] = UNREACHABLE_REDIS
    env.update(overrides)
    return env


def _import_main(env: dict[str, str]) -> "subprocess.CompletedProcess[str]":
    # The command is fixed text, not outside input.
    return subprocess.run(
        [sys.executable, "-c", "import llmgateway.main"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _message(function: str, env: dict[str, str]) -> str:
    with pytest.raises(ConfigError) as info:
        getattr(config_module, function)(env)
    return str(info.value)


def _assert_stops_with(
    result: "subprocess.CompletedProcess[str]", function: str, env: dict[str, str]
) -> None:
    assert result.returncode == 1, result.stderr
    assert result.stderr == f"{PREFIX} {_message(function, env)}\n", result.stderr
    assert "Traceback" not in result.stderr
    assert result.stdout == ""
    for value in (MARKER, DB_MARKER):
        assert value not in result.stderr + result.stdout


# Each bad value, alone


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("", id="empty"),
        pytest.param("0", id="zero"),
        pytest.param("65536", id="over"),
        pytest.param("+9100", id="sign"),
        pytest.param(" 9100", id="space"),
        pytest.param(MARKER, id="text"),
    ],
)
def test_startup_with_a_bad_metrics_port_stops_cleanly_naming_the_variable(value: str) -> None:
    env = _env(**{PORT: value})
    result = _import_main(env)
    _assert_stops_with(result, "metrics_port", env)
    assert PORT in result.stderr


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("", id="empty"),
        pytest.param("localhost", id="localhost"),
        pytest.param("example.com", id="hostname"),
        pytest.param("300.1.1.1", id="octet_over_255"),
        pytest.param(f"{MARKER}.invalid", id="text"),
    ],
)
def test_startup_with_a_bad_metrics_address_stops_cleanly_naming_the_variable(value: str) -> None:
    env = _env(**{ADDR: value})
    result = _import_main(env)
    _assert_stops_with(result, "metrics_addr", env)
    assert ADDR in result.stderr


@pytest.mark.parametrize(
    ("variable", "value", "function"),
    [
        pytest.param(PORT, "0", "metrics_port", id="port"),
        pytest.param(ADDR, "localhost", "metrics_addr", id="address"),
    ],
)
def test_an_earlier_startup_error_is_the_one_reported(
    variable: str, value: str, function: str
) -> None:
    env = _env(**{BODY: "1023", variable: value})
    result = _import_main(env)
    _assert_stops_with(result, "max_body_bytes", env)
    assert BODY in result.stderr
    assert variable not in result.stderr


@pytest.mark.parametrize(
    "settings",
    [
        pytest.param({}, id="defaults"),
        pytest.param({PORT: "65535"}, id="highest_port"),
        pytest.param({PORT: "1", ADDR: "0.0.0.0"}, id="all_interfaces"),  # noqa: S104
        pytest.param({ADDR: "::1"}, id="ipv6"),
        pytest.param({ADDR: "::"}, id="ipv6_any"),
    ],
)
def test_valid_metrics_settings_start_without_error(settings: dict[str, str]) -> None:
    env = _env(**settings)
    if not settings:
        env.pop(PORT, None)
    result = _import_main(env)
    assert result.returncode == 0, result.stderr
    assert "Traceback" not in result.stderr
    assert "configuration error" not in result.stderr


def test_importing_main_starts_no_metrics_server() -> None:
    port = free_port()
    script = (
        "import socket\n"
        "import llmgateway.main\n"
        f"s = socket.socket(); s.settimeout(1.0)\n"
        f"print(s.connect_ex(('127.0.0.1', {port})) != 0)\n"
    )
    # The script is fixed text above, not outside input.
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script],
        env=_env(**{PORT: str(port), ADDR: "127.0.0.1"}),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "True"


# The served app


STORE_PRELUDE = """
import llmgateway.usagestore as _usagestore


class _FakeUsageStore:
    def __init__(self, dsn, **kwargs):
        pass

    async def write(self, records):
        pass

    async def aclose(self):
        pass


_usagestore.PostgresUsageStore = _FakeUsageStore
"""

WIRING_PROBE = """
import asyncio
import json
import os

import httpx
import llmgateway.main as main


async def probe():
    port = int(os.environ["LLMGATEWAY_METRICS_PORT"])
    chat = {"model": "mock", "messages": [{"role": "user", "content": "say hi"}], "max_tokens": 8}
    statuses = []
    async with main.app.router.lifespan_context(main.app):
        transport = httpx.ASGITransport(app=main.app)
        headers = {"authorization": os.environ["PROBE_AUTHORIZATION"]}
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", headers=headers
        ) as client:
            for _ in range(3):
                statuses.append((await client.post("/v1/chat", json=chat)).status_code)
            unknown = dict(chat, model="no-such-alias")
            statuses.append((await client.post("/v1/chat", json=unknown)).status_code)
            public = await client.get("/metrics")
        async with httpx.AsyncClient(trust_env=False) as scraper:
            scraped = await scraper.get(f"http://127.0.0.1:{port}/metrics")
    print(json.dumps({
        "statuses": statuses,
        "public": [public.status_code, "gateway_" in public.text],
        "scrape_status": scraped.status_code,
        "scrape": scraped.text,
    }))


asyncio.run(probe())
"""


def _run_probe(env: dict[str, str]) -> "subprocess.CompletedProcess[str]":
    script = child_prelude() + STORE_PRELUDE + WIRING_PROBE
    # The script is fixed text above, not outside input.
    return subprocess.run(  # noqa: S603
        [sys.executable, "-c", script],
        env={**env, "PROBE_AUTHORIZATION": AUTH_HEADERS["authorization"]},
        capture_output=True,
        text=True,
        check=False,
    )


def test_main_wires_one_metrics_into_the_app_the_router_the_recorder_and_the_limiter(
    refusing_redis: int,
) -> None:
    port = free_port()
    env = _env(
        LLMGATEWAY_REDIS_URL=f"redis://127.0.0.1:{refusing_redis}/0",
        **{PORT: str(port), ADDR: "127.0.0.1"},
    )
    result = _run_probe(env)
    assert result.returncode == 0, result.stderr
    out: dict[str, Any] = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["statuses"] == [200, 200, 200, 400]
    assert out["public"] == [404, False]
    assert out["scrape_status"] == 200
    scrape: str = out["scrape"]
    # The app's counts.
    requests = "gateway_requests_total"
    assert scraped_value(scrape, requests, alias="mock", status="200", cache="bypass") == 3.0
    assert scraped_value(scrape, requests, alias="-", status="400", cache="bypass") == 1.0
    assert scraped_value(scrape, requests, alias="-", status="404", cache="bypass") == 1.0
    duration = "gateway_request_duration_seconds_count"
    assert scraped_value(scrape, duration, alias="mock", stream="false") == 3.0
    # The router's: attempts, and the breaker gauge at 0 for the one config instance.
    attempts = "gateway_provider_attempts_total"
    assert scraped_value(scrape, attempts, provider_instance="mock", outcome="success") == 3.0
    assert scraped_value(scrape, "gateway_breaker_state", provider_instance="mock") == 0.0
    assert "redis" not in scrape
    # The recorder's: the mock's word counts, a cost of 0, and a queue-depth line.
    tokens = scraped_value(
        scrape, "gateway_tokens_total", provider_instance="mock", direction="input"
    )
    assert tokens is not None
    assert tokens > 0
    assert re.search(r"^gateway_usage_queue_depth [0-9.]+$", scrape, flags=re.MULTILINE)
    # The limiter's: Redis refuses at once, so every request that reached it was let through.
    decisions = re.findall(r'gateway_ratelimit_decisions_total\{result="(\w+)"\} ([0-9.]+)', scrape)
    assert decisions == [("unavailable", "5.0")]
    assert MARKER not in result.stderr + result.stdout
    assert DB_MARKER not in result.stderr + result.stdout
    assert "Traceback" not in result.stderr


SERVE_PROBE = """
import asyncio
import json
import os

import httpx
import llmgateway.main as main


async def probe():
    chat = {"model": "mock", "messages": [{"role": "user", "content": "say hi"}], "max_tokens": 8}
    statuses = []
    async with main.app.router.lifespan_context(main.app):
        transport = httpx.ASGITransport(app=main.app)
        headers = {"authorization": os.environ["PROBE_AUTHORIZATION"]}
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", headers=headers
        ) as client:
            statuses.append((await client.get("/healthz")).status_code)
            statuses.append((await client.post("/v1/chat", json=chat)).status_code)
    print(json.dumps(statuses))


asyncio.run(probe())
"""


def test_main_with_a_taken_metrics_port_writes_one_warning_and_still_serves(
    refusing_redis: int,
) -> None:
    with occupied_port() as port:
        env = _env(
            LLMGATEWAY_REDIS_URL=f"redis://127.0.0.1:{refusing_redis}/0",
            **{PORT: str(port), ADDR: "127.0.0.1"},
        )
        # The script is fixed text above, not outside input.
        result = subprocess.run(  # noqa: S603
            [sys.executable, "-c", child_prelude() + STORE_PRELUDE + SERVE_PROBE],
            env={**env, "PROBE_AUTHORIZATION": AUTH_HEADERS["authorization"]},
            capture_output=True,
            text=True,
            check=False,
        )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip().splitlines()[-1]) == [200, 200]
    lines = [line for line in result.stderr.splitlines() if "llmgateway.metrics" in line]
    assert len(lines) == 1, result.stderr
    assert re.fullmatch(
        r".* WARNING llmgateway\.metrics metrics_unavailable reason=bind "
        r"error=(OSError|PermissionError)",
        lines[0],
    ), lines[0]
    assert "Traceback" not in result.stderr


# Found by a mutation check (M19, Mode 2): `router_from_env` and `recorder_from_env` hand the
# metrics they are given to the router and the recorder.

HELPERS_PROBE = """
import json
import os

import llmgateway.main as main
from llmgateway.config import load_config
from llmgateway.metrics import Metrics

for_router, for_recorder = Metrics(), Metrics()
main.router_from_env(os.environ, for_router)
main.recorder_from_env(os.environ, main.checked_prices(load_config(os.environ)), for_recorder)
print(json.dumps({
    "breaker": for_router.registry.get_sample_value(
        "gateway_breaker_state", {"provider_instance": "mock"}
    ),
    "queue": for_recorder.registry.get_sample_value("gateway_usage_queue_depth"),
}))
"""


def test_the_env_helpers_give_the_metrics_they_are_passed_to_the_router_and_the_recorder() -> None:
    script = child_prelude() + STORE_PRELUDE + HELPERS_PROBE
    # The script is fixed text above, not outside input.
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script], env=_env(), capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    out: dict[str, Any] = json.loads(result.stdout.strip().splitlines()[-1])
    assert out == {"breaker": 0.0, "queue": 0.0}
