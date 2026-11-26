"""Static checks of the second run catalog and of `run.ps1`'s lookup (M19, D-132), no Docker.

D-132: nine new ids in `loadtest/runs-metrics.json`, in this order: `m1-metrics-direct-r1`,
`m1-metrics-gateway-r1`, `m1-metrics-nokeycache-r1`, then the same three for r2 and r3. "Each entry
is shaped like its `m1-*` twin in `loadtest/runs.json` (script `steady.js`, target, alias `steady`,
the `compose.nokeycache.yaml` override for the nokeycache runs, no usage query). `runs.json` is
unchanged ... An id must be unique across both catalogs." And "`.\\loadtest\\run.ps1 -Run <id>`
finds an id in `runs.json` or in `runs-metrics.json`, and everything else it does is unchanged".

The first catalog is pinned by `test_loadtest_files.py` (30 runs, field for field) and is not
touched. A content test cannot run PowerShell; what it can pin is that the code (comments
stripped) reads both files, looks the id up in the two, and still fails with an `unknown run id`
error when neither has it, before anything the run does. What it cannot prove is that an id from
the second catalog really starts a run: that is the owner's smoke run (D-132, "Smoke runs of the
three kinds come first").
"""

import json
import re
from pathlib import Path
from typing import Any

LOADTEST = Path(__file__).resolve().parent.parent / "loadtest"
REPO_ROOT = LOADTEST.parent
SCRIPT = LOADTEST / "run.ps1"
TENANT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
EXPECTED_IDS = [
    f"m1-metrics-{kind}-r{r}" for r in (1, 2, 3) for kind in ("direct", "gateway", "nokeycache")
]


def read(name: str) -> list[dict[str, Any]]:
    data = json.loads((LOADTEST / name).read_text(encoding="utf-8"))
    assert isinstance(data, list)
    return data


def twin_id(run_id: str) -> str:
    return run_id.replace("-metrics", "", 1)


# The catalog


def test_the_second_catalog_is_a_json_array_of_exactly_nine_runs_in_d_132s_order() -> None:
    assert [run["id"] for run in read("runs-metrics.json")] == EXPECTED_IDS


def test_each_entry_is_its_m1_twin_with_only_the_id_changed() -> None:
    first = {run["id"]: run for run in read("runs.json")}
    for run in read("runs-metrics.json"):
        twin = first[twin_id(run["id"])]
        assert {**run, "id": twin["id"]} == twin, run["id"]


def test_the_entries_hold_the_values_d_132_lists() -> None:
    for run in read("runs-metrics.json"):
        kind = run["id"].split("-")[2]
        assert set(run) == {"id", "measurement", "script", "target", "alias", "overrides", "usage"}
        assert run["measurement"] == 1
        assert run["script"] == "steady.js"
        assert run["usage"] is False
        assert run["target"] == ("direct-mock" if kind == "direct" else "api")
        assert run["alias"] == (None if kind == "direct" else "steady")
        assert run["overrides"] == (
            ["loadtest/compose.nokeycache.yaml"] if kind == "nokeycache" else []
        )


def test_the_ids_are_unique_across_both_catalogs_and_valid_tenant_ids() -> None:
    first = [run["id"] for run in read("runs.json")]
    ids = first + [run["id"] for run in read("runs-metrics.json")]
    assert len(ids) == 39
    assert len(set(ids)) == len(ids)
    for run_id in ids:
        assert TENANT_ID.fullmatch(run_id), run_id


def test_no_second_catalog_id_is_a_prefix_or_rerun_name_of_a_first_catalog_id() -> None:
    # `report.py` finds reruns by `<id>-rerun<k>` and smoke folders by `smoke-<id>-<time>`.
    first = [run["id"] for run in read("runs.json")]
    for run in read("runs-metrics.json"):
        for other in first:
            assert not run["id"].startswith(other + "-"), (run["id"], other)
            assert not other.startswith(run["id"] + "-"), (run["id"], other)


def test_the_files_each_entry_names_exist() -> None:
    for run in read("runs-metrics.json"):
        assert (LOADTEST / "k6" / run["script"]).is_file(), run["id"]
        for override in run["overrides"]:
            assert (REPO_ROOT / override).is_file(), (run["id"], override)


def test_the_first_catalog_is_still_thirty_runs_with_no_metrics_id() -> None:
    runs = read("runs.json")
    assert len(runs) == 30
    assert not [run["id"] for run in runs if "metrics" in run["id"]]


# run.ps1


def code() -> str:
    """run.ps1 with its comment-based help block and whole-line `#` comments removed."""
    text = SCRIPT.read_text(encoding="utf-8")
    text = re.sub(r"<#.*?#>", "", text, flags=re.DOTALL)
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    return "\n".join(lines)


def test_run_ps1_names_both_catalogs() -> None:
    text = code()
    assert "runs-metrics.json" in text
    assert re.search(r"runs\.json", text)


def test_the_catalogs_are_read_as_json_files() -> None:
    text = code()
    assert "Get-Content" in text
    assert "ConvertFrom-Json" in text


def test_the_id_is_looked_up_in_the_two_catalogs_before_it_is_called_unknown() -> None:
    text = code()
    lookup = text.index("-eq $Run")
    unknown = text.index("unknown run id")
    assert text.index("runs-metrics.json") < unknown
    assert re.search(r"runs\.json", text[:unknown])
    assert lookup < unknown


def test_an_unknown_id_is_still_an_error() -> None:
    text = code()
    assert re.search(r"throw[^\n]*unknown run id", text)


def test_the_catalogs_are_read_before_the_run_does_anything() -> None:
    text = code()
    docker = re.search(r"Invoke-Native\s+'docker'|&\s*docker\b", text)
    assert docker is not None
    assert text.index("runs-metrics.json") < docker.start()
    assert text.index("runs-metrics.json") < text.index("New-Item")


def test_the_runs_id_is_the_found_entrys_id_whichever_catalog_it_came_from() -> None:
    text = code()
    assert "$entry.id" in text
