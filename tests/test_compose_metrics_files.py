"""Static checks of the Compose file and the Prometheus scrape config for M19 (D-126, D-131), with
no Docker. The running stack is checked by `test_compose_stack_metrics.py`.

D-131 says:

- the `api` service sets `LLMGATEWAY_METRICS_ADDR: "0.0.0.0"` and lists `9100` under `expose`; it
  has no `ports` entry for 9100, so the host cannot reach the metrics port, and its one published
  port stays `127.0.0.1:8000:8000`. No service publishes 9100, and no published port is on any
  address but the loopback one;
- a `prometheus` service runs the pinned image (tag plus digest, D-079, D-125), publishes only
  `127.0.0.1:9090:9090`, mounts `./prometheus/prometheus.yml` at `/etc/prometheus/prometheus.yml`
  read-only, has a `wget` healthcheck on `/-/ready` so `up --wait` waits for it, and does not
  depend on the api;
- `prometheus/prometheus.yml` has one job `llmgateway`, target `api:9100`, path `/metrics`,
  scrape interval 5 s and evaluation interval 5 s, and no rule files, alerting or remote write.

No YAML library is installed, so the files are read as text, as `test_compose_redis_settings.py`
does: a service's block, and in it a scalar or a list under a key at four spaces of indentation.
"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPOSE = REPO_ROOT / "compose.yaml"
PROMETHEUS = REPO_ROOT / "prometheus" / "prometheus.yml"
IMAGE = (
    "prom/prometheus:v3.16.0@sha256:"
    "e04987641b57704f408e31f6373ba4138ecf27cb4a165d24aabb6c38fddd0f06"
)
SERVICES = ("api", "migrate", "postgres", "redis", "prometheus")


def service_names() -> list[str]:
    lines = COMPOSE.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if re.fullmatch(r"services:\s*", line))
    names = []
    for line in lines[start + 1 :]:
        if line and not line.startswith(" ") and not line.startswith("#"):
            break
        match = re.fullmatch(r"  ([a-z][a-z0-9_-]*):\s*(#.*)?", line)
        if match:
            names.append(match.group(1))
    return names


def service_block(name: str) -> list[str]:
    lines = COMPOSE.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if re.fullmatch(rf"  {name}:\s*(#.*)?", line))
    block: list[str] = []
    for line in lines[start + 1 :]:
        if line.strip() and not line.startswith("    ") and not line.lstrip().startswith("#"):
            break
        block.append(line)
    return block


def strip_comment(value: str) -> str:
    return re.sub(r"\s+#.*$", "", value).strip()


def unquote(raw: str) -> str:
    match = re.fullmatch(r"(['\"])(.*)\1", raw.strip())
    return match.group(2) if match else raw.strip()


def scalar(block: list[str], key: str) -> str | None:
    for line in block:
        match = re.fullmatch(rf"    {key}:\s*(.+?)\s*", line)
        if match:
            return unquote(strip_comment(match.group(1)))
    return None


def items(block: list[str], key: str) -> list[str] | None:
    """The list under `key:` at four spaces, as a block sequence or a one-line flow sequence."""
    for index, line in enumerate(block):
        match = re.fullmatch(rf"    {key}:\s*(.*?)\s*", line)
        if match is None:
            continue
        rest = strip_comment(match.group(1))
        if rest.startswith("["):
            inner = rest.strip("[]")
            return [unquote(part) for part in inner.split(",") if part.strip()]
        found = []
        for following in block[index + 1 :]:
            if not following.strip() or following.lstrip().startswith("#"):
                continue
            item = re.fullmatch(r"\s{4,}-\s+(.*?)\s*", following)
            if item is None:
                break
            found.append(unquote(strip_comment(item.group(1))))
        return found
    return None


def environment(block: list[str]) -> dict[str, str]:
    start = next(i for i, line in enumerate(block) if re.fullmatch(r"    environment:\s*", line))
    found: dict[str, str] = {}
    for line in block[start + 1 :]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith("      "):
            break
        match = re.fullmatch(r"\s{6,}([^\s:]+):\s*(.*?)\s*", line)
        if match:
            found[match.group(1)] = unquote(strip_comment(match.group(2)))
    return found


# The services


def test_the_stack_is_the_four_services_plus_prometheus() -> None:
    assert sorted(service_names()) == sorted(SERVICES)


# The api


def test_the_api_listens_on_all_interfaces_of_the_compose_network() -> None:
    assert environment(service_block("api"))["LLMGATEWAY_METRICS_ADDR"] == "0.0.0.0"  # noqa: S104


def test_the_api_value_is_a_quoted_string_so_compose_passes_text() -> None:
    text = "\n".join(service_block("api"))
    assert re.search(r"LLMGATEWAY_METRICS_ADDR:\s*[\"']0\.0\.0\.0[\"']", text), text


def test_the_api_exposes_9100_and_only_that() -> None:
    assert items(service_block("api"), "expose") == ["9100"]


def test_the_api_publishes_only_the_public_port_on_loopback() -> None:
    assert items(service_block("api"), "ports") == ["127.0.0.1:8000:8000"]


def test_no_service_publishes_port_9100() -> None:
    for name in service_names():
        for entry in items(service_block(name), "ports") or []:
            assert "9100" not in entry, (name, entry)


def test_every_published_port_is_bound_to_the_loopback_address() -> None:
    published = {name: items(service_block(name), "ports") or [] for name in service_names()}
    assert published["api"] and published["prometheus"]
    for name, entries in published.items():
        for entry in entries:
            assert entry.startswith("127.0.0.1:"), (name, entry)


# The prometheus service


def test_prometheus_runs_the_pinned_image_by_tag_and_digest() -> None:
    block = service_block("prometheus")
    assert scalar(block, "image") == IMAGE
    assert re.fullmatch(r"prom/prometheus:v3\.16\.0@sha256:[0-9a-f]{64}", IMAGE)


def test_prometheus_publishes_its_ui_on_loopback_only_and_nothing_else() -> None:
    assert items(service_block("prometheus"), "ports") == ["127.0.0.1:9090:9090"]


def test_prometheus_mounts_its_scrape_config_read_only_and_nothing_else() -> None:
    assert items(service_block("prometheus"), "volumes") == [
        "./prometheus/prometheus.yml:/etc/prometheus/prometheus.yml:ro"
    ]


def test_prometheus_has_a_wget_healthcheck_on_the_ready_endpoint() -> None:
    block = "\n".join(service_block("prometheus"))
    assert "healthcheck:" in block
    health = block[block.index("healthcheck:") :]
    assert "wget" in health
    assert "/-/ready" in health


def test_prometheus_does_not_depend_on_the_api() -> None:
    block = "\n".join(service_block("prometheus"))
    assert "depends_on" not in block


def test_prometheus_keeps_no_named_volume_for_its_data() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    top = text[text.rindex("\nvolumes:") :]
    assert "prometheus" not in top


# The scrape config


def config_lines() -> list[str]:
    return [
        strip_comment(line)
        for line in PROMETHEUS.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def test_the_scrape_config_exists_and_is_not_empty() -> None:
    assert PROMETHEUS.is_file()
    assert config_lines()


def test_the_scrape_config_has_one_job_named_llmgateway() -> None:
    text = "\n".join(config_lines())
    jobs = re.findall(r"job_name:\s*[\"']?([A-Za-z0-9_-]+)[\"']?\s*$", text, flags=re.MULTILINE)
    assert jobs == ["llmgateway"]


def targets_of(lines: list[str]) -> list[str]:
    found: list[str] = []
    for index, line in enumerate(lines):
        match = re.fullmatch(r"\s*(?:-\s+)?targets:\s*(.*?)\s*", line)
        if match is None:
            continue
        rest = match.group(1)
        if rest.startswith("["):
            found += [unquote(part) for part in rest.strip("[]").split(",") if part.strip()]
            continue
        for following in lines[index + 1 :]:
            item = re.fullmatch(r"\s*-\s+(.*?)\s*", following)
            if item is None:
                break
            found.append(unquote(item.group(1)))
    return found


def test_the_job_scrapes_the_api_on_9100_and_nothing_else() -> None:
    lines = config_lines()
    assert targets_of(lines) == ["api:9100"]
    assert "static_configs" in " ".join(lines)


def test_the_job_path_is_metrics() -> None:
    text = "\n".join(config_lines())
    assert re.findall(r"metrics_path:\s*[\"']?(\S+?)[\"']?\s*$", text, flags=re.MULTILINE) == [
        "/metrics"
    ]


def test_the_scrape_interval_and_the_evaluation_interval_are_5_seconds() -> None:
    text = "\n".join(config_lines())
    assert re.findall(r"scrape_interval:\s*(\S+)", text) == ["5s"]
    assert re.findall(r"evaluation_interval:\s*(\S+)", text) == ["5s"]


def test_the_scrape_config_has_no_rules_alerting_remote_write_or_other_target() -> None:
    text = "\n".join(config_lines())
    for word in (
        "rule_files",
        "alerting",
        "remote_write",
        "remote_read",
        "alertmanagers",
        "file_sd_configs",
        "kubernetes_sd_configs",
        "basic_auth",
        "bearer_token",
        "authorization",
    ):
        assert word not in text, word
    assert "localhost" not in text
    assert "host.docker.internal" not in text


def test_no_secret_or_key_is_in_the_scrape_config() -> None:
    text = PROMETHEUS.read_text(encoding="utf-8")
    assert "lgw_" not in text
    assert "password" not in text.lower()


# Found by a mutation check (M19, Mode 2): Prometheus scrapes `api:9100`, so the api may not move
# the metrics port elsewhere.


def test_the_api_does_not_move_the_metrics_port_off_9100() -> None:
    assert environment(service_block("api")).get("LLMGATEWAY_METRICS_PORT", "9100") == "9100"
