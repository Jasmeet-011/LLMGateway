"""What the integration tests share: D-081's guard, and the `docker compose` helpers (D-094).

Not a test module. `tests/test_compose_stack.py` and `tests/test_compose_stack_auth.py`
import it, and `tests/test_integration_guard.py` copies it next to a copy of each of them,
so the guard can run an integration file alone, with no Docker.

The guard is `base_url()`. Every integration test calls it FIRST, inside the test, before
any docker command and before any request. It fails and never skips (D-081): a CI job that
lost the variable must not go green with nothing tested. It needs the scheme to be `http`
or `https` and the parsed host to be exactly `127.0.0.1` or `localhost`.

Keys are made and revoked only with the real CLI in the api container, and the table is read
only with `psql` in the postgres container (D-094). Nothing here imports the gateway's code,
so a mistake there cannot hide a bug in it. Postgres's port stays unpublished.
"""

import functools
import hashlib
import os
import re
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

VARIABLE = "LLMGATEWAY_BASE_URL"
LOCAL_HOSTS = ("127.0.0.1", "localhost")
# A stack that is up answers at once; a stalled build host is the only reason to wait.
TIMEOUT = 30.0
# One docker command: a start of Postgres is the slowest of them.
DOCKER_TIMEOUT = 180.0

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILE = REPO_ROOT / "compose.yaml"
KEY_PATTERN = re.compile(r"lgw_([0-9a-f]{16})_([0-9a-f]{64})")

BODY = {
    "model": "mock",
    "messages": [{"role": "user", "content": "say hello to the compose stack"}],
    "max_tokens": 32,
}


def local_url(value: str, *, what: str) -> str:
    """`value` if it is an http(s) URL with a local parsed host; otherwise a failure naming `what`.

    D-081's two rules, in one place for every address a test may talk to: the stack's own
    (`base_url`) and, since M16 (D-109), the second gateway's (`second_gateway_url`).
    """
    parts = urlsplit(value.strip())
    host = parts.hostname
    if parts.scheme not in ("http", "https") or host not in LOCAL_HOSTS:
        pytest.fail(
            f"{what} must be an http(s) URL whose host is one of {', '.join(LOCAL_HOSTS)}: "
            "these tests only ever talk to a local stack, and no request was sent."
        )
    return value.strip().rstrip("/")


def base_url() -> str:
    """The stack's address, or a failure that says why not. Never a skip (D-081)."""
    value = os.environ.get(VARIABLE, "")
    if not value.strip():
        pytest.fail(
            f"{VARIABLE} is unset or empty: these tests need the Compose stack and its "
            f"address, for example {VARIABLE}=http://127.0.0.1:8000. They fail and never "
            "skip, so a run that lost the variable cannot pass with nothing tested."
        )
    return local_url(value, what=VARIABLE)


# The second gateway of the exactness test (D-109), published by the test on this address only.
SECOND_GATEWAY_PORT = 8001


def second_gateway_url() -> str:
    """The second gateway's address, after the same guard as the stack's own (D-081, D-109).

    Calls `base_url()` first, so a run with the variable unset or not local fails before any
    docker command, exactly as every other integration test does.
    """
    base_url()
    return local_url(f"http://127.0.0.1:{SECOND_GATEWAY_PORT}", what="the second gateway address")


# Prometheus's UI, published by the stack on this loopback address only (D-131), and the gateway's
# metrics port, which the stack must not publish at all.
PROMETHEUS_PORT = 9090
METRICS_PORT = 9100


def prometheus_url() -> str:
    """Prometheus's address, after the same guard as the stack's own (D-081, D-131).

    Calls `base_url()` first, so a run with the variable unset or not local fails before any
    docker command or request, exactly as every other integration test does.
    """
    base_url()
    return local_url(f"http://127.0.0.1:{PROMETHEUS_PORT}", what="the Prometheus address")


def bearer(key: str) -> dict[str, str]:
    return {"authorization": f"Bearer {key}"}


@contextmanager
def gateway(key: str | None = None) -> Iterator[httpx.Client]:
    """A client for the stack, sending `key` as a bearer token when one is given."""
    headers = bearer(key) if key is not None else None
    with httpx.Client(base_url=base_url(), timeout=TIMEOUT, headers=headers) as client:
        yield client


def compose(
    *args: str, timeout: float = DOCKER_TIMEOUT, stdin: str | None = None
) -> "subprocess.CompletedProcess[str]":
    """`docker compose -f <repo>/compose.yaml <args>`. The caller has passed `base_url()`."""
    # The command is `docker compose` on this repo's own file, with arguments written in
    # the tests (or hex ids and fixed SQL), not outside input.
    return subprocess.run(  # noqa: S603
        ["docker", "compose", "-f", str(COMPOSE_FILE), *args],  # noqa: S607
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def docker(*args: str, timeout: float = DOCKER_TIMEOUT) -> "subprocess.CompletedProcess[str]":
    """Plain `docker <args>`, for the one thing Compose cannot name: a container by its name.

    Used only to remove or inspect the second gateway the exactness test started (D-109).
    The caller has passed `base_url()`.
    """
    # The command is `docker` with arguments written in the tests, not outside input.
    return subprocess.run(  # noqa: S603
        ["docker", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def cli(*args: str) -> "subprocess.CompletedProcess[str]":
    return compose("exec", "-T", "api", "python", "-m", "llmgateway.keys", *args)


def create_key(tenant: str = "integration-test") -> str:
    """A new key from the real CLI: exit 0, the key alone on stdout."""
    result = cli("create", "--tenant", tenant)
    assert result.returncode == 0, result.stderr
    key = result.stdout.strip()
    assert KEY_PATTERN.fullmatch(key), "the CLI's stdout is not a key"
    assert result.stdout == key + "\n"
    return key


def key_id_of(key: str) -> str:
    match = KEY_PATTERN.fullmatch(key)
    assert match is not None
    return match.group(1)


def secret_of(key: str) -> str:
    match = KEY_PATTERN.fullmatch(key)
    assert match is not None
    return match.group(2)


def revoke_key(key: str) -> None:
    result = cli("revoke", key_id_of(key))
    assert result.returncode == 0, result.stderr
    assert result.stdout in (
        f"revoked key_id={key_id_of(key)}\n",
        f"already revoked key_id={key_id_of(key)}\n",
    )


@functools.cache
def shared_key() -> str:
    """One key for the tests that only need to be let in. Made after the guard has passed."""
    return create_key("integration-shared")


def sha256_hex(key: str) -> str:
    return hashlib.sha256(key.encode("ascii")).hexdigest()


# Values never go into SQL text (CLAUDE.md: parameterized SQL only). The statements below
# name psql variables, `:'name'`, which psql quotes as literals; `psql(..., name=value)`
# sets them. Column lists are fixed text written in the tests.
ROW_BY_KEY_ID = "SELECT {columns} FROM api_keys WHERE key_id = :'key_id'"

# A row with an all-zero hash, for tests that need a chosen creation time.
INSERT_ROW = (
    "INSERT INTO api_keys (key_id, tenant_id, key_hash, created_at) "
    "VALUES (:'key_id', :'tenant', decode(repeat('00', 32), 'hex'), :'created_at')"
)

DELETE_TENANT = "DELETE FROM api_keys WHERE tenant_id = :'tenant'"


def row_sql(columns: str) -> str:
    """`SELECT <columns>` for the row whose id is the `key_id` variable."""
    return ROW_BY_KEY_ID.format(columns=columns)


def psql(sql: str, **variables: str) -> "subprocess.CompletedProcess[str]":
    """One statement in the stack's Postgres: unaligned, tuples only (`-At`).

    The statement goes in on standard input, because psql substitutes variables only in
    what it reads, not in `-c`. `ON_ERROR_STOP` makes a failed statement a non-zero exit.
    """
    settings = [arg for name, value in variables.items() for arg in ("-v", f"{name}={value}")]
    return compose(
        "exec",
        "-T",
        "postgres",
        "psql",
        "-U",
        "llmgateway",
        "-d",
        "llmgateway",
        "-At",
        "-v",
        "ON_ERROR_STOP=1",
        *settings,
        stdin=sql + ";\n",
    )
