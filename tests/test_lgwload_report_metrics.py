"""Tests for `lgwload.report` and the second catalog of M19 (D-132, D-121, D-122).

D-132: measurement 1 runs again with metrics on, nine runs in `loadtest/runs-metrics.json`, and
`report.py` "also reads `runs-metrics.json` when it exists and writes
`docs/results/tables-metrics.md` and `docs/results/summary-metrics.json`: measurement 1's
latency table and overhead table for those nine runs, computed exactly as for M18 (gateway pX
minus direct pX of the same repetition, median [min to max] of three, D-120). The existing three
outputs are unchanged." And, amended on 2026-11-26: each catalog's tables list only the
smoke runs of its own ids; a folder
`smoke-<id>-<HHMMSS>` belongs to the catalog that has `<id>`.

The fixture is `test_lgwload_report.make_repo`'s synthetic repository (the M18 catalog and its raw
output) plus a `runs-metrics.json` of the nine ids and a raw directory for each, whose records have
one constant duration per run, so that every percentile is that number and the overheads are exact:

    repetition        1      2      3
    direct           20.0   20.5   21.0
    gateway          22.0   23.0   24.0     overhead 2.0, 2.5, 3.0   median 2.50 [2.00 to 3.00]
    no key cache     25.0   26.0   27.0     overhead 5.0, 5.5, 6.0   median 5.50 [5.00 to 6.00]

The tests go through `report.main(repo)` and the files it writes: the names of the functions that
produce them are not pinned.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest
from lgwload import report
from test_lgwload_report import make_repo, write_run

DIRECT = {1: 20.0, 2: 20.5, 3: 21.0}
GATEWAY = {1: 22.0, 2: 23.0, 3: 24.0}
NOKEYCACHE = {1: 25.0, 2: 26.0, 3: 27.0}
T0 = 1_794_604_000_000
METRICS_IDS = [
    f"m1-metrics-{kind}-r{r}" for r in (1, 2, 3) for kind in ("direct", "gateway", "nokeycache")
]
NOKEYCACHE_OVERRIDE = "loadtest/compose.nokeycache.yaml"
OLD_IDS = ["m1-direct-r1", "m1-gateway-r1", "m1-nokeycache-r1"]
OLD_SMOKE = "smoke-m1-direct-r1-200627"
NEW_SMOKE = "smoke-m1-metrics-direct-r1-123456"
NEW_SMOKE_2 = "smoke-m1-metrics-gateway-r1-123457"


def entry(run_id: str) -> dict[str, Any]:
    kind = run_id.split("-")[2]
    return {
        "id": run_id,
        "measurement": 1,
        "script": "steady.js",
        "target": "direct-mock" if kind == "direct" else "api",
        "alias": None if kind == "direct" else "steady",
        "overrides": [NOKEYCACHE_OVERRIDE] if kind == "nokeycache" else [],
        "usage": False,
    }


def records_of(duration_ms: float, count: int = 3) -> str:
    lines = []
    for n in range(count):
        message = {"sc": "measure", "t": T0 + 100 * n, "s": 200, "d": duration_ms, "ok": True}
        message.update({"c": "bypass", "i": "mock"})
        lines.append(
            json.dumps(
                {"level": "info", "msg": json.dumps(message), "time": "2026-11-26T21:07:28Z"}
            )
        )
    return "\n".join(lines) + "\n"


def add_metrics_catalog(repo: Path, *, with_runs: bool = True) -> None:
    (repo / "loadtest" / "runs-metrics.json").write_text(
        json.dumps([entry(run_id) for run_id in METRICS_IDS]), encoding="utf-8"
    )
    if not with_runs:
        return
    for run_id in METRICS_IDS:
        _, _, kind, rep = run_id.split("-")
        durations = {"direct": DIRECT, "gateway": GATEWAY, "nokeycache": NOKEYCACHE}[kind]
        write_run(repo, run_id)
        raw = repo / "docs" / "results" / "raw" / run_id
        (raw / "records.jsonl").write_text(records_of(durations[int(rep[1:])]), encoding="utf-8")


def build_repo(tmp_path: Path, *, smoke: tuple[str, ...] = (), metrics: bool = True) -> Path:
    repo = make_repo(tmp_path)
    if metrics:
        add_metrics_catalog(repo)
    for name in smoke:
        write_run(repo, name)
    return repo


def generate(repo: Path) -> Path:
    assert report.main(repo) == 0
    return repo / "docs" / "results"


def table_line(text: str, first_cell: str) -> str:
    lines = [line for line in text.splitlines() if line.startswith(f"| {first_cell}")]
    assert len(lines) == 1, (first_cell, lines)
    return lines[0]


def cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split(" | ")]


def smoke_items(text: str) -> list[str]:
    return [line[2:].strip() for line in text.splitlines() if line.startswith("- smoke-")]


# The two new files


def test_main_writes_the_two_metrics_files_when_the_second_catalog_exists(tmp_path: Path) -> None:
    results = generate(build_repo(tmp_path))
    assert (results / "tables-metrics.md").is_file()
    assert (results / "summary-metrics.json").is_file()
    json.loads((results / "summary-metrics.json").read_text(encoding="utf-8"))


def test_main_writes_neither_without_the_second_catalog(tmp_path: Path) -> None:
    results = generate(build_repo(tmp_path, metrics=False))
    assert not (results / "tables-metrics.md").exists()
    assert not (results / "summary-metrics.json").exists()
    for name in ("tables.md", "summary.json", "m8-outage.svg"):
        assert (results / name).is_file(), name


def test_the_latency_table_has_one_row_per_run_with_its_percentiles(tmp_path: Path) -> None:
    text = (generate(build_repo(tmp_path)) / "tables-metrics.md").read_text(encoding="utf-8")
    assert "Measurement 1" in text
    for run_id in METRICS_IDS:
        _, _, kind, rep = run_id.split("-")
        duration = {"direct": DIRECT, "gateway": GATEWAY, "nokeycache": NOKEYCACHE}[kind][
            int(rep[1:])
        ]
        line = table_line(text, run_id)
        assert f"{duration:.2f}" in cells(line), (run_id, line)
        assert cells(line).count(f"{duration:.2f}") == 3, (run_id, line)


def test_the_overhead_is_each_gateway_run_minus_the_direct_run_of_the_same_repetition(
    tmp_path: Path,
) -> None:
    text = (generate(build_repo(tmp_path)) / "tables-metrics.md").read_text(encoding="utf-8")
    gateway = table_line(text, "gateway, key cache 10 s")
    nokeycache = table_line(text, "gateway, key cache 0")
    # Median [min to max] of the three repetitions, for each percentile (all equal here).
    assert cells(gateway).count("2.50 [2.00 to 3.00]") == 3, gateway
    assert cells(nokeycache).count("5.50 [5.00 to 6.00]") == 3, nokeycache
    # Per repetition, in order.
    assert "2.00, 2.50, 3.00" in gateway
    assert "5.00, 5.50, 6.00" in nokeycache


def test_the_overhead_does_not_use_m18s_runs_even_though_their_ids_are_alike(
    tmp_path: Path,
) -> None:
    repo = build_repo(tmp_path)
    # M18's runs: direct 20, gateway 40, no key cache 60 (overheads 20 and 40).
    for run_id, duration in zip(OLD_IDS, (20.0, 40.0, 60.0), strict=True):
        raw = repo / "docs" / "results" / "raw" / run_id
        (raw / "records.jsonl").write_text(records_of(duration), encoding="utf-8")
    text = (generate(repo) / "tables-metrics.md").read_text(encoding="utf-8")
    assert "2.50 [2.00 to 3.00]" in text
    assert "20.00 [20.00 to 20.00]" not in text
    for run_id in OLD_IDS:
        assert not any(line.startswith(f"| {run_id}") for line in text.splitlines()), run_id


def test_a_rerun_of_a_metrics_run_replaces_it_as_for_m18(tmp_path: Path) -> None:
    repo = build_repo(tmp_path)
    write_run(repo, "m1-metrics-gateway-r2-rerun1")
    (repo / "docs/results/raw/m1-metrics-gateway-r2-rerun1/records.jsonl").write_text(
        records_of(24.5), encoding="utf-8"
    )
    text = (generate(repo) / "tables-metrics.md").read_text(encoding="utf-8")
    # Repetition 2's overhead is now 24.5 - 20.5 = 4.0: 2.0, 4.0, 3.0.
    assert "2.00, 4.00, 3.00" in table_line(text, "gateway, key cache 10 s")
    assert "m1-metrics-gateway-r2-rerun1" in text


def test_the_summary_holds_the_nine_runs_and_the_two_overheads(tmp_path: Path) -> None:
    results = generate(build_repo(tmp_path))
    summary = json.loads((results / "summary-metrics.json").read_text(encoding="utf-8"))
    assert set(summary["runs"]) == set(METRICS_IDS)
    assert summary["runs"]["m1-metrics-gateway-r1"]["latency"]["p95"] == pytest.approx(22.0)
    expected_spreads = (
        ("overhead_gateway", (2.5, 2.0, 3.0)),
        ("overhead_nokeycache", (5.5, 5.0, 6.0)),
    )
    for key, expected in expected_spreads:
        p95 = summary[key]["p95"]
        assert tuple(p95["spread"]) == pytest.approx(expected)
    assert summary["overhead_gateway"]["p95"]["differences"] == pytest.approx([2.0, 2.5, 3.0])
    assert summary["overhead_nokeycache"]["p95"]["differences"] == pytest.approx([5.0, 5.5, 6.0])


def test_the_metrics_tables_hold_only_measurement_1(tmp_path: Path) -> None:
    text = (generate(build_repo(tmp_path)) / "tables-metrics.md").read_text(encoding="utf-8")
    for other in (
        "Measurement 2",
        "Measurement 3",
        "Measurement 4",
        "Measurement 5",
        "Measurement 8",
    ):
        assert other not in text, other


# The existing three outputs do not change


def read_outputs(results: Path) -> dict[str, bytes]:
    names = ("tables.md", "summary.json", "m8-outage.svg")
    return {name: (results / name).read_bytes() for name in names}


def test_the_three_existing_outputs_are_byte_for_byte_the_same_with_the_second_catalog(
    tmp_path: Path,
) -> None:
    without = read_outputs(generate(build_repo(tmp_path / "without", metrics=False)))
    with_second = read_outputs(generate(build_repo(tmp_path / "with")))
    assert with_second == without


def test_the_three_existing_outputs_name_no_metrics_run(tmp_path: Path) -> None:
    results = generate(build_repo(tmp_path, smoke=(NEW_SMOKE,)))
    for name, content in read_outputs(results).items():
        assert b"m1-metrics" not in content, name
        assert NEW_SMOKE.encode() not in content, name


def test_the_metrics_catalog_does_not_add_runs_to_the_m18_overhead(tmp_path: Path) -> None:
    results = generate(build_repo(tmp_path))
    summary = json.loads((results / "summary.json").read_text(encoding="utf-8"))
    assert not [run for run in summary["runs"] if "metrics" in run]
    assert sorted(run for run in summary["runs"] if run.startswith("m1-")) == sorted(OLD_IDS)


# Smoke runs belong to the catalog that has their id


def test_each_output_lists_only_its_own_smoke_runs(tmp_path: Path) -> None:
    repo = build_repo(tmp_path, smoke=(OLD_SMOKE, NEW_SMOKE, NEW_SMOKE_2))
    results = generate(repo)
    old = (results / "tables.md").read_text(encoding="utf-8")
    new = (results / "tables-metrics.md").read_text(encoding="utf-8")
    assert smoke_items(old) == [OLD_SMOKE]
    assert smoke_items(new) == [NEW_SMOKE, NEW_SMOKE_2]
    assert NEW_SMOKE not in old
    assert NEW_SMOKE_2 not in old
    assert OLD_SMOKE not in new


def test_a_metrics_smoke_folder_is_not_a_smoke_run_of_a_runs_json_id(tmp_path: Path) -> None:
    # `smoke-m1-metrics-direct-r1-123456` must not be read as a smoke run of `m1-direct-r1`.
    repo = build_repo(tmp_path, smoke=(NEW_SMOKE,))
    results = generate(repo)
    summary = json.loads((results / "summary.json").read_text(encoding="utf-8"))
    assert summary["smoke_runs"] == []
    assert smoke_items((results / "tables.md").read_text(encoding="utf-8")) == []
    assert smoke_items((results / "tables-metrics.md").read_text(encoding="utf-8")) == [NEW_SMOKE]


def test_the_summary_files_list_their_own_smoke_runs_too(tmp_path: Path) -> None:
    repo = build_repo(tmp_path, smoke=(OLD_SMOKE, NEW_SMOKE, NEW_SMOKE_2))
    results = generate(repo)
    old = json.loads((results / "summary.json").read_text(encoding="utf-8"))
    new = json.loads((results / "summary-metrics.json").read_text(encoding="utf-8"))
    assert old["smoke_runs"] == [OLD_SMOKE]
    assert new["smoke_runs"] == [NEW_SMOKE, NEW_SMOKE_2]


def test_m18s_tables_are_identical_with_or_without_the_new_smoke_folders(tmp_path: Path) -> None:
    before = read_outputs(generate(build_repo(tmp_path / "a", smoke=(OLD_SMOKE,))))
    after = read_outputs(
        generate(build_repo(tmp_path / "b", smoke=(OLD_SMOKE, NEW_SMOKE, NEW_SMOKE_2)))
    )
    assert after == before


def test_a_smoke_folder_of_neither_catalog_is_in_neither_list(tmp_path: Path) -> None:
    repo = build_repo(tmp_path, smoke=("smoke-m9-nothing-r1-111111",))
    results = generate(repo)
    assert "smoke-m9-nothing" not in (results / "tables.md").read_text(encoding="utf-8")
    assert "smoke-m9-nothing" not in (results / "tables-metrics.md").read_text(encoding="utf-8")


def test_without_smoke_folders_both_say_none_or_list_nothing(tmp_path: Path) -> None:
    results = generate(build_repo(tmp_path))
    assert smoke_items((results / "tables.md").read_text(encoding="utf-8")) == []
    assert smoke_items((results / "tables-metrics.md").read_text(encoding="utf-8")) == []
    assert re.search(r"smoke", (results / "tables.md").read_text(encoding="utf-8"), re.IGNORECASE)


# Found by mutation checks (M19, Mode 2): the amended D-132's "a metrics run with no output stops
# the report, and M18's outputs are still written first", every id's smoke run, the written files.


def test_a_metrics_run_with_no_output_stops_the_report_naming_it(tmp_path: Path) -> None:
    import shutil

    repo = build_repo(tmp_path)
    shutil.rmtree(repo / "docs" / "results" / "raw" / "m1-metrics-gateway-r2")
    with pytest.raises(Exception, match="m1-metrics-gateway-r2"):
        report.main(repo)


def test_m18s_outputs_are_written_before_a_missing_metrics_run_stops_the_report(
    tmp_path: Path,
) -> None:
    import shutil

    complete = read_outputs(generate(build_repo(tmp_path / "complete")))
    repo = build_repo(tmp_path / "missing")
    shutil.rmtree(repo / "docs" / "results" / "raw" / "m1-metrics-direct-r3")
    with pytest.raises(Exception, match="m1-metrics-direct-r3"):
        report.main(repo)
    results = repo / "docs" / "results"
    assert read_outputs(results) == complete
    assert not (results / "tables-metrics.md").exists()
    assert not (results / "summary-metrics.json").exists()


@pytest.mark.parametrize("run_id", METRICS_IDS)
def test_a_smoke_folder_of_every_metrics_id_is_listed_in_the_metrics_outputs(
    tmp_path: Path, run_id: str
) -> None:
    name = f"smoke-{run_id}-123456"
    results = generate(build_repo(tmp_path, smoke=(name,)))
    assert smoke_items((results / "tables-metrics.md").read_text(encoding="utf-8")) == [name]
    summary = json.loads((results / "summary-metrics.json").read_text(encoding="utf-8"))
    assert summary["smoke_runs"] == [name]
    assert smoke_items((results / "tables.md").read_text(encoding="utf-8")) == []


def test_the_smoke_list_is_sorted_whatever_order_the_directory_lists_them_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = build_repo(tmp_path, smoke=(NEW_SMOKE_2, NEW_SMOKE))
    original = Path.glob

    def backwards(self: Path, pattern: str, **kwargs: Any) -> Any:
        return iter(sorted(original(self, pattern, **kwargs), reverse=True))

    monkeypatch.setattr(Path, "glob", backwards)
    results = generate(repo)
    assert smoke_items((results / "tables-metrics.md").read_text(encoding="utf-8")) == [
        NEW_SMOKE,
        NEW_SMOKE_2,
    ]
    summary = json.loads((results / "summary-metrics.json").read_text(encoding="utf-8"))
    assert summary["smoke_runs"] == [NEW_SMOKE, NEW_SMOKE_2]


def test_a_file_named_like_a_smoke_folder_is_not_a_smoke_run(tmp_path: Path) -> None:
    repo = build_repo(tmp_path)
    (repo / "docs" / "results" / "raw" / NEW_SMOKE).write_text("not a folder", encoding="utf-8")
    results = generate(repo)
    assert smoke_items((results / "tables-metrics.md").read_text(encoding="utf-8")) == []
    summary = json.loads((results / "summary-metrics.json").read_text(encoding="utf-8"))
    assert summary["smoke_runs"] == []


def test_the_metrics_files_have_unix_newlines_and_name_their_own_catalog(tmp_path: Path) -> None:
    results = generate(build_repo(tmp_path))
    for name in ("tables-metrics.md", "summary-metrics.json"):
        assert b"\r" not in (results / name).read_bytes(), name
    text = (results / "tables-metrics.md").read_text(encoding="utf-8")
    assert "metrics" in text.splitlines()[0].lower()
    assert "loadtest/runs-metrics.json" in text
