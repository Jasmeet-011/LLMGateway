"""Static checks of the third run catalog, its image override and `run.ps1`'s lookup (M19, D-132,
amended 2026-11-27 "a control, to separate the causes"), no Docker.

D-132 (amended): twelve ids in a new catalog, `loadtest/runs-control.json`, "in this order for r1,
then r2, then r3: `m1-control-direct-r<r>`, `m1-control-gateway-r<r>` (A, with the override),
`m1-noscrape-direct-r<r>`, `m1-noscrape-gateway-r<r>` (B). Script `steady.js`, alias `steady` for
the gateway runs, no usage query. `run.ps1` finds ids in all three catalogs." Variant A runs both
`api` and `direct-mock` on the image tagged `llmgateway:m18` "through the override
`loadtest/compose.m18image.yaml`"; variant B uses the M19 image, so its entries carry no override.
Earlier entries: ids are unique across catalogs, and `runs.json` and `runs-metrics.json` do not
change.

The builder's interface (from the task): every entry has measurement 1, script `steady.js` and
usage false; direct entries target `direct-mock` with alias null, gateway entries target `api`
with alias `steady`; every `m1-control-*` entry (direct and gateway) has the override
`loadtest/compose.m18image.yaml`, every `m1-noscrape-*` entry has none. The override file sets
`image: llmgateway:m18` for exactly the services `api` and `direct-mock` and nothing else.

A content test cannot run PowerShell. For `run.ps1` it pins what is visible in the code (comments
stripped): the three catalogs are named and read before the standby check, before any docker call
and before `New-Item`; an unknown id and an id found more than once still throw; no `Test-Path`
is added. It cannot prove that an id from the third catalog really starts a run, or that the
override reaches `docker compose`: that is the owner's smoke run ("Smoke runs of the four kinds
come first").
"""

import json
import re
from pathlib import Path
from typing import Any

from test_loadtest_files import image_of, service_block, strip_comment
from test_loadtest_run_script import code, first_docker_call, if_blocks

LOADTEST = Path(__file__).resolve().parent.parent / "loadtest"
REPO_ROOT = LOADTEST.parent
OVERRIDE = LOADTEST / "compose.m18image.yaml"
OVERRIDE_PATH = "loadtest/compose.m18image.yaml"
TENANT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
KINDS = ("control-direct", "control-gateway", "noscrape-direct", "noscrape-gateway")
EXPECTED_IDS = [f"m1-{kind}-r{r}" for r in (1, 2, 3) for kind in KINDS]
METRICS_IDS = [
    f"m1-metrics-{kind}-r{r}" for r in (1, 2, 3) for kind in ("direct", "gateway", "nokeycache")
]
ENTRY_FIELDS = {"id", "measurement", "script", "target", "alias", "overrides", "usage"}


def read(name: str) -> list[dict[str, Any]]:
    data = json.loads((LOADTEST / name).read_text(encoding="utf-8"))
    assert isinstance(data, list)
    return data


def expected_entry(run_id: str) -> dict[str, Any]:
    _, variant, kind, _ = run_id.split("-")
    direct = kind == "direct"
    return {
        "id": run_id,
        "measurement": 1,
        "script": "steady.js",
        "target": "direct-mock" if direct else "api",
        "alias": None if direct else "steady",
        "overrides": [OVERRIDE_PATH] if variant == "control" else [],
        "usage": False,
    }


# The catalog


def test_the_third_catalog_is_a_json_array_of_exactly_twelve_runs_in_d_132s_order() -> None:
    assert [run["id"] for run in read("runs-control.json")] == EXPECTED_IDS


def test_each_entry_holds_exactly_the_values_the_amendment_lists_in_order() -> None:
    assert read("runs-control.json") == [expected_entry(run_id) for run_id in EXPECTED_IDS]


def test_each_entry_has_the_same_field_set_as_the_entries_of_runs_json() -> None:
    for run in read("runs-control.json"):
        assert set(run) == ENTRY_FIELDS, run["id"]
    for run in read("runs.json"):
        assert set(run) == ENTRY_FIELDS, run["id"]


def test_every_control_entry_has_the_m18_image_override_and_no_noscrape_entry_has_any() -> None:
    for run in read("runs-control.json"):
        if run["id"].startswith("m1-control-"):
            assert run["overrides"] == [OVERRIDE_PATH], run["id"]
        else:
            assert run["id"].startswith("m1-noscrape-"), run["id"]
            assert run["overrides"] == [], run["id"]


def test_the_direct_control_run_uses_the_override_too_so_both_services_run_one_image() -> None:
    direct = [r for r in read("runs-control.json") if r["id"].startswith("m1-control-direct")]
    assert [r["overrides"] for r in direct] == [[OVERRIDE_PATH]] * 3


def test_a_variants_gateway_run_follows_its_direct_run_of_the_same_repetition() -> None:
    ids = [run["id"] for run in read("runs-control.json")]
    for r in (1, 2, 3):
        for variant in ("control", "noscrape"):
            direct = ids.index(f"m1-{variant}-direct-r{r}")
            assert ids.index(f"m1-{variant}-gateway-r{r}") == direct + 1


def test_the_files_each_entry_names_exist() -> None:
    for run in read("runs-control.json"):
        assert (LOADTEST / "k6" / run["script"]).is_file(), run["id"]
        for override in run["overrides"]:
            assert (REPO_ROOT / override).is_file(), (run["id"], override)


# Across the three catalogs


def all_ids() -> list[str]:
    names = ("runs.json", "runs-metrics.json", "runs-control.json")
    return [run["id"] for name in names for run in read(name)]


def test_the_ids_are_unique_across_the_three_catalogs_and_valid_tenant_ids() -> None:
    ids = all_ids()
    assert len(ids) == 51
    assert len(set(ids)) == len(ids)
    for run_id in ids:
        assert TENANT_ID.fullmatch(run_id), run_id


def test_no_control_id_is_a_prefix_or_rerun_name_of_another_catalogs_id() -> None:
    # `report.py` finds reruns by `<id>-rerun<k>` and smoke folders by `smoke-<id>-<time>`.
    others = [run["id"] for name in ("runs.json", "runs-metrics.json") for run in read(name)]
    for run in read("runs-control.json"):
        for other in others:
            assert not run["id"].startswith(other + "-"), (run["id"], other)
            assert not other.startswith(run["id"] + "-"), (run["id"], other)


def test_no_control_id_is_a_prefix_of_another_control_id() -> None:
    ids = [run["id"] for run in read("runs-control.json")]
    for run_id in ids:
        for other in ids:
            if other != run_id:
                assert not other.startswith(run_id + "-"), (run_id, other)


def test_the_first_two_catalogs_are_unchanged_in_size_and_ids() -> None:
    first = read("runs.json")
    assert len(first) == 30
    assert not [r["id"] for r in first if "control" in r["id"] or "noscrape" in r["id"]]
    assert [r["id"] for r in read("runs-metrics.json")] == METRICS_IDS


def test_the_second_catalog_entries_still_have_no_image_override() -> None:
    for run in read("runs-metrics.json"):
        assert OVERRIDE_PATH not in run["overrides"], run["id"]
    for run in read("runs.json"):
        assert OVERRIDE_PATH not in run["overrides"], run["id"]


# compose.m18image.yaml


def code_lines(path: Path) -> list[str]:
    """The file's lines without blank lines and whole-line comments."""
    return [
        line.rstrip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def test_the_override_file_exists() -> None:
    assert OVERRIDE.is_file()


def test_the_override_names_exactly_the_services_api_and_direct_mock() -> None:
    lines = code_lines(OVERRIDE)
    assert lines[0] == "services:"
    services = [m.group(1) for line in lines[1:] if (m := re.fullmatch(r"  ([\w-]+):", line))]
    assert services == ["api", "direct-mock"] or services == ["direct-mock", "api"]


def test_the_override_sets_the_m18_image_for_both_services() -> None:
    assert image_of(OVERRIDE, "api") == "llmgateway:m18"
    assert image_of(OVERRIDE, "direct-mock") == "llmgateway:m18"


def test_each_service_in_the_override_holds_only_its_image_line() -> None:
    for name in ("api", "direct-mock"):
        body = [
            strip_comment(line)
            for line in service_block(OVERRIDE, name)
            if line.strip() and not line.lstrip().startswith("#")
        ]
        assert len(body) == 1, (name, body)
        assert re.fullmatch(r"image:\s*['\"]?llmgateway:m18['\"]?", body[0].strip()), body


def test_the_override_has_no_other_top_level_key_and_no_ports_environment_or_build() -> None:
    lines = code_lines(OVERRIDE)
    top = [line for line in lines if not line.startswith(" ")]
    assert top == ["services:"]
    text = "\n".join(lines)
    for word in ("ports", "environment", "build", "command", "volumes", "depends_on"):
        assert not re.search(rf"\b{word}\s*:", text), word
    assert "llmgateway:local" not in text


# run.ps1


def test_run_ps1_names_all_three_catalogs() -> None:
    text = code()
    for name in ("runs.json", "runs-metrics.json", "runs-control.json"):
        assert name in text, name


def test_the_catalogs_are_read_as_json_files() -> None:
    text = code()
    assert re.search(
        r"Get-Content[^\n]*runs-control\.json|runs-control\.json[^\n]*Get-Content", text
    )
    assert "ConvertFrom-Json" in text


def test_the_id_is_looked_up_in_all_three_catalogs_before_it_is_called_unknown() -> None:
    text = code()
    lookup = text.index("-eq $Run")
    unknown = text.index("unknown run id")
    assert text.index("runs-control.json") < unknown
    assert text.index("runs-metrics.json") < unknown
    assert re.search(r"runs\.json", text[:unknown])
    assert text.index("runs-control.json") < lookup


def test_an_unknown_id_is_still_an_error() -> None:
    assert re.search(r"throw[^\n]*unknown run id", code())


def test_an_id_found_more_than_once_is_still_an_error() -> None:
    text = code()
    duplicates = [
        body
        for _, condition, body in if_blocks(text)
        if re.search(r"\.Count\s+-gt\s+1\b", condition)
    ]
    assert len(duplicates) == 1, "expected one `if (<found>.Count -gt 1) { throw ... }`"
    assert re.search(r"\bthrow\b[^\n]*(more than one|twice|duplicate)", duplicates[0], re.I)


def test_an_unknown_id_throws_when_nothing_was_found_not_when_something_was() -> None:
    text = code()
    unknown = [
        (condition, body) for _, condition, body in if_blocks(text) if "unknown run id" in body
    ]
    assert len(unknown) == 1
    assert re.search(r"\.Count\s+-eq\s+0\b", unknown[0][0]), unknown[0][0]


def test_the_catalogs_are_read_before_the_standby_check_and_before_anything_the_run_does() -> None:
    text = code()
    control = text.index("runs-control.json")
    assert control < first_docker_call(text)
    assert control < text.index("New-Item")
    standby_check = text.index("Get-StandbyEvents -Newest")
    assert control < standby_check


def test_no_test_path_is_added_before_the_standby_read() -> None:
    # An existing test pins that the first Kernel-Power read precedes the first Test-Path; the
    # one `Test-Path $out` that exists today is the only one there may be.
    text = code()
    assert len(re.findall(r"\bTest-Path\b", text)) == 1
    assert text.index("Kernel-Power") < text.index("Test-Path")


def test_the_runs_id_is_the_found_entrys_id_whichever_catalog_it_came_from() -> None:
    assert "$entry.id" in code()


def test_the_entrys_overrides_are_added_to_the_compose_files() -> None:
    # The M18-image override reaches docker compose only through the entry's `overrides`.
    text = code()
    assert re.search(r"foreach\s*\(\s*\$override\s+in\s+\$entry\.overrides\s*\)", text)
    assert re.search(r"'-f',\s*\$override", text)
