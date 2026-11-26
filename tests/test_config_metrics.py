"""Tests for the M19 settings in `llmgateway/config.py` (D-126, FLOW.md section 14).

`metrics_port(environ)` reads `LLMGATEWAY_METRICS_PORT`: a whole number from 1 to 65535 in decimal
digits, 9100 when unset. `metrics_addr(environ)` reads `LLMGATEWAY_METRICS_ADDR`: an IPv4 or IPv6
address literal as Python's `ipaddress.ip_address` takes it, `127.0.0.1` when unset and returned as
given. Anything else raises `ConfigError` whose message names the variable and never the value
(a planted marker or an unusual number is in every rejected input, Lesson 9). A name such as
`localhost` is not an address literal, and neither is a host with a port or brackets.

A variable that is set but empty or blank is set, and wrong. Each function reads only its own
variable. Not pinned, because no sentence says: leading zeros in the port (`0009100`), non-ASCII
decimal digits, and the order in which the port and the address are checked.
"""

import ipaddress
from typing import Any

import pytest

import llmgateway.config as config
from llmgateway.config import ConfigError

PORT = "LLMGATEWAY_METRICS_PORT"
ADDR = "LLMGATEWAY_METRICS_ADDR"
MARKER = "planted-metrics-config-marker"


def message_of(function: str, environ: dict[str, str]) -> str:
    with pytest.raises(ConfigError) as info:
        getattr(config, function)(environ)
    return str(info.value)


# The port


def test_an_unset_port_is_9100() -> None:
    assert config.metrics_port({}) == 9100


@pytest.mark.parametrize(
    ("text", "port"),
    [("1", 1), ("80", 80), ("9100", 9100), ("9101", 9101), ("65535", 65535), ("65534", 65534)],
)
def test_a_port_from_1_to_65535_in_decimal_digits_is_returned_as_a_number(
    text: str, port: int
) -> None:
    result = config.metrics_port({PORT: text})
    assert result == port
    assert type(result) is int


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("", id="empty"),
        pytest.param("   ", id="blank"),
        pytest.param("\t", id="tab"),
        pytest.param("0", id="zero"),
        pytest.param("65536", id="just_over"),
        pytest.param("70123", id="over"),
        pytest.param("99999999999999999999999999", id="far_over"),
        pytest.param("-48213", id="negative"),
        pytest.param("+48213", id="plus_sign"),
        pytest.param(" 48213", id="leading_space"),
        pytest.param("48213 ", id="trailing_space"),
        pytest.param("48.213", id="decimal_point"),
        pytest.param("48213.0", id="float"),
        pytest.param("4.8213e4", id="exponent"),
        pytest.param("0x48213", id="hex"),
        pytest.param("48_213", id="underscore"),
        pytest.param("48213abc", id="digits_then_letters"),
        pytest.param(MARKER, id="text"),
        pytest.param(f"{MARKER}:48213", id="host_and_port"),
    ],
)
def test_a_bad_port_is_an_error_naming_the_variable_and_never_the_value(text: str) -> None:
    message = message_of("metrics_port", {PORT: text})
    assert PORT in message
    assert MARKER not in message
    if len(text.strip()) >= 4:
        assert text.strip() not in message
        assert "48213" not in message
        assert "70123" not in message


def test_the_port_error_is_a_config_error_and_one_line() -> None:
    message = message_of("metrics_port", {PORT: MARKER})
    assert "\n" not in message
    assert message.startswith(PORT)


def test_the_port_function_reads_only_its_own_variable() -> None:
    assert config.metrics_port({ADDR: "not an address", "LLMGATEWAY_REDIS_URL": MARKER}) == 9100
    assert config.metrics_port({ADDR: "::1", PORT: "9200"}) == 9200


# The address


def test_an_unset_address_is_loopback() -> None:
    assert config.metrics_addr({}) == "127.0.0.1"


@pytest.mark.parametrize(
    "text",
    [
        "127.0.0.1",
        "0.0.0.0",  # noqa: S104
        "192.168.10.5",
        "10.0.0.1",
        "255.255.255.255",
        "::1",
        "::",
        "2001:db8::1",
        "fe80::1",
    ],
)
def test_an_ip_literal_is_returned_as_given(text: str) -> None:
    ipaddress.ip_address(text)
    result = config.metrics_addr({ADDR: text})
    assert result == text
    assert isinstance(result, str)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("", id="empty"),
        pytest.param("   ", id="blank"),
        pytest.param("localhost", id="localhost_is_not_an_ip_literal"),
        pytest.param("LOCALHOST", id="localhost_upper"),
        pytest.param("example.com", id="hostname"),
        pytest.param(f"{MARKER}.invalid", id="hostname_with_marker"),
        pytest.param(MARKER, id="text"),
        pytest.param(f"10.0.0.{MARKER}", id="ip_then_text"),
        pytest.param("999.168.77.5", id="octet_over_255"),
        pytest.param("172.16.77", id="three_octets"),
        pytest.param("172.77", id="two_octets"),
        pytest.param("172.16.77.5.9", id="five_octets"),
        pytest.param("172.16.77.5:9100", id="with_port"),
        pytest.param("[::1]", id="bracketed_ipv6"),
        pytest.param("[::1]:9100", id="bracketed_ipv6_with_port"),
        pytest.param(" 172.16.77.5", id="leading_space"),
        pytest.param("172.16.77.5 ", id="trailing_space"),
        pytest.param("172.16.77.5/24", id="network"),
        pytest.param("2001:db8::1/64", id="ipv6_network"),
        pytest.param("0x7f.0.0.1", id="hex_octet"),
        pytest.param("2130706433", id="integer_form"),
        pytest.param("::g", id="bad_ipv6"),
    ],
)
def test_a_bad_address_is_an_error_naming_the_variable_and_never_the_value(text: str) -> None:
    message = message_of("metrics_addr", {ADDR: text})
    assert ADDR in message
    assert MARKER not in message
    # A value made of digits is checked as itself; a plain name such as `localhost` is not, since
    # a message may say what an address is not.
    if any(ch.isdigit() for ch in text) and len(text.strip()) >= 4:
        assert text.strip() not in message
        assert "172.16.77" not in message
        assert "999.168" not in message


def test_the_address_function_reads_only_its_own_variable() -> None:
    environ: dict[str, Any] = {PORT: "nonsense", "LLMGATEWAY_REDIS_URL": MARKER}
    assert config.metrics_addr(environ) == "127.0.0.1"
    assert config.metrics_addr({**environ, ADDR: "0.0.0.0"}) == "0.0.0.0"  # noqa: S104  # noqa: S104


def test_the_two_settings_name_their_own_variable_and_not_the_others() -> None:
    assert ADDR not in message_of("metrics_port", {PORT: "x", ADDR: "y"})
    assert PORT not in message_of("metrics_addr", {PORT: "x", ADDR: "y"})
