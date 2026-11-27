"""Tests for `lgwload.report` and the third catalog of M19 (D-132, amended 2026-11-27: a control).

D-132 (amended): twelve runs in `loadtest/runs-control.json`; "`report.py` writes
`docs/results/tables-control.md` and `summary-control.json` after the other outputs: measurement
1's latency table and an overhead table with one row per variant (A from the control pairs, B
from the noscrape pairs), computed as for M18." A is `m1-control-gateway-r<r>` minus
`m1-control-direct-r<r>`, B is `m1-noscrape-gateway-r<r>` minus `m1-noscrape-direct-r<r>`. Each
catalog's tables list only the smoke runs of its own ids (D-132, first amendment).

The fixture is `test_lgwload_report.make_repo`'s synthetic repository plus the second catalog's
(optional) and a `runs-control.json` of the twelve ids, each with a raw directory whose records
have one constant duration, so every percentile is that number and the overheads are exact. The
four variants' numbers differ from each other and from M19's, and the gateway durations are not in
increasing order in B, so that a pairing across variants, catalogs or repetitions, or a sorted
list of differences, gives other numbers:

    repetition              1      2      3
    control direct         20.0   20.5   21.0
    control gateway        21.5   22.5   24.5     A: 1.5, 2.0, 3.5    median 2.00 [1.50 to 3.50]
    noscrape direct        30.0   31.0   32.0
    noscrape gateway       34.0   33.0   36.5     B: 4.0, 2.0, 4.5    median 4.00 [2.00 to 4.50]

The tests go through `report.main(repo)` and the files it writes: the names of the functions that
produce them are not pinned.
"""

import json
import re
import shutil
from pathlib import Path
from typing import Any

import pytest
from lgwload import report
from test_lgwload_report import make_repo, write_run
from test_lgwload_report_metrics import add_metrics_catalog, records_of

DURATIONS = {
    "control-direct": {1: 20.0, 2: 20.5, 3: 21.0},
    "control-gateway": {1: 21.5, 2: 22.5, 3: 24.5},
    "noscrape-direct": {1: 30.0, 2: 31.0, 3: 32.0},
    "noscrape-gateway": {1: 34.0, 2: 33.0, 3: 36.5},
}
KINDS = tuple(DURATIONS)
CONTROL_IDS = [f"m1-{kind}-r{r}" for r in (1, 2, 3) for kind in KINDS]
OVERRIDE = "loadtest/compose.m18image.yaml"
LABEL_A = "A: no metrics code (f0aa2ec image)"
LABEL_B = "B: metrics on, no scrape"
OLD_SMOKE = "smoke-m1-direct-r1-200627"
METRICS_SMOKE = "smoke-m1-metrics-direct-r1-123456"
CONTROL_SMOKE = "smoke-m1-control-gateway-r1-123456"
CONTROL_SMOKE_2 = "smoke-m1-noscrape-direct-r1-123457"
OTHER_OUTPUTS = (
    "tables.md",
    "summary.json",
    "m8-outage.svg",
    "tables-metrics.md",
    "summary-metrics.json",
)


def entry(run_id: str) -> dict[str, Any]:
    _, variant, kind, _ = run_id.split("-")
    return {
        "id": run_id,
        "measurement": 1,
        "script": "steady.js",
        "target": "direct-mock" if kind == "direct" else "api",
        "alias": None if kind == "direct" else "steady",
        "overrides": [OVERRIDE] if variant == "control" else [],
        "usage": False,
    }


def add_control_catalog(repo: Path, *, with_runs: bool = True) -> None:
    (repo / "loadtest" / "runs-control.json").write_text(
        json.dumps([entry(run_id) for run_id in CONTROL_IDS]), encoding="utf-8"
    )
    if not with_runs:
        return
    for run_id in CONTROL_IDS:
        _, variant, kind, rep = run_id.split("-")
        write_run(repo, run_id)
        raw = repo / "docs" / "results" / "raw" / run_id
        duration = DURATIONS[f"{variant}-{kind}"][int(rep[1:])]
        (raw / "records.jsonl").write_text(records_of(duration), encoding="utf-8")


def build_repo(
    tmp_path: Path,
    *,
    smoke: tuple[str, ...] = (),
    metrics: bool = True,
    control: bool = True,
) -> Path:
    repo = make_repo(tmp_path)
    if metrics:
        add_metrics_catalog(repo)
    if control:
        add_control_catalog(repo)
    for name in smoke:
        write_run(repo, name)
    return repo


def generate(repo: Path) -> Path:
    assert report.main(repo) == 0
    return repo / "docs" / "results"


def tables_of(results: Path) -> str:
    return (results / "tables-control.md").read_text(encoding="utf-8")


def summary_of(results: Path) -> dict[str, Any]:
    data = json.loads((results / "summary-control.json").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def table_line(text: str, first_cell: str) -> str:
    lines = [line for line in text.splitlines() if line.startswith(f"| {first_cell}")]
    assert len(lines) == 1, (first_cell, lines)
    return lines[0]


def cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split(" | ")]


def smoke_items(text: str) -> list[str]:
    return [line[2:].strip() for line in text.splitlines() if line.startswith("- smoke-")]


def overhead_table(text: str) -> list[str]:
    """The lines of the table whose header starts with `| Variant`, header and rule included."""
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if line.startswith("| Variant")]
    assert len(starts) == 1, starts
    table: list[str] = []
    for line in lines[starts[0] :]:
        if not line.startswith("|"):
            break
        table.append(line)
    return table


# The two new files


def test_main_writes_the_two_control_files_when_the_third_catalog_exists(tmp_path: Path) -> None:
    results = generate(build_repo(tmp_path))
    assert (results / "tables-control.md").is_file()
    assert (results / "summary-control.json").is_file()
    summary_of(results)


def test_main_writes_the_two_control_files_without_the_second_catalog_too(tmp_path: Path) -> None:
    results = generate(build_repo(tmp_path, metrics=False))
    assert (results / "tables-control.md").is_file()
    assert (results / "summary-control.json").is_file()
    assert not (results / "tables-metrics.md").exists()


def test_main_writes_neither_control_file_without_the_third_catalog(tmp_path: Path) -> None:
    results = generate(build_repo(tmp_path, control=False))
    assert not (results / "tables-control.md").exists()
    assert not (results / "summary-control.json").exists()
    for name in OTHER_OUTPUTS:
        assert (results / name).is_file(), name


def test_control_run_folders_without_the_catalog_file_write_no_control_outputs(
    tmp_path: Path,
) -> None:
    repo = build_repo(tmp_path, control=False)
    for run_id in CONTROL_IDS:
        write_run(repo, run_id)
    results = generate(repo)
    assert not (results / "tables-control.md").exists()
    assert not (results / "summary-control.json").exists()


# The latency table


def test_the_control_tables_are_headed_measurement_1_and_hold_no_other_measurement(
    tmp_path: Path,
) -> None:
    text = tables_of(generate(build_repo(tmp_path)))
    assert re.search(r"^#.*Measurement 1", text, re.MULTILINE | re.IGNORECASE)
    for other in (
        "Measurement 2",
        "Measurement 3",
        "Measurement 4",
        "Measurement 5",
        "Measurement 8",
    ):
        assert other not in text, other


def test_the_latency_table_has_one_row_per_run_with_its_percentiles(tmp_path: Path) -> None:
    text = tables_of(generate(build_repo(tmp_path)))
    for run_id in CONTROL_IDS:
        _, variant, kind, rep = run_id.split("-")
        duration = DURATIONS[f"{variant}-{kind}"][int(rep[1:])]
        line = table_line(text, run_id)
        assert cells(line).count(f"{duration:.2f}") == 3, (run_id, line)


def test_the_latency_table_lists_the_twelve_runs_in_the_catalogs_order(tmp_path: Path) -> None:
    text = tables_of(generate(build_repo(tmp_path)))
    listed = [
        cells(line)[0].split(" ")[0]
        for line in text.splitlines()
        if line.startswith(("| m1-control-", "| m1-noscrape-"))
    ]
    assert listed == CONTROL_IDS


def test_the_control_tables_name_no_run_of_the_other_two_catalogs(tmp_path: Path) -> None:
    text = tables_of(generate(build_repo(tmp_path)))
    assert "m1-metrics" not in text
    for line in text.splitlines():
        assert not line.startswith(("| m1-direct", "| m1-gateway", "| m1-nokeycache")), line


# The overhead table


def test_the_overhead_table_has_exactly_the_two_variant_rows_a_and_b(tmp_path: Path) -> None:
    text = tables_of(generate(build_repo(tmp_path)))
    table = overhead_table(text)
    rows = table[2:]
    assert [cells(row)[0] for row in rows] == [LABEL_A, LABEL_B]


def test_the_overhead_table_has_the_same_header_as_tables_md(tmp_path: Path) -> None:
    results = generate(build_repo(tmp_path))
    assert cells(overhead_table(tables_of(results))[0]) == cells(
        overhead_table((results / "tables.md").read_text(encoding="utf-8"))[0]
    )


def test_a_is_each_control_gateway_run_minus_the_control_direct_run_of_the_same_repetition(
    tmp_path: Path,
) -> None:
    text = tables_of(generate(build_repo(tmp_path)))
    line = table_line(text, LABEL_A)
    # Median [min to max] of the three repetitions for p50, p95 and p99 (all equal here).
    assert cells(line).count("2.00 [1.50 to 3.50]") == 3, line
    # The per-repetition p95 column, in repetition order.
    assert cells(line)[-1] == "1.50, 2.00, 3.50", line


def test_b_is_each_noscrape_gateway_run_minus_the_noscrape_direct_run_of_the_same_repetition(
    tmp_path: Path,
) -> None:
    text = tables_of(generate(build_repo(tmp_path)))
    line = table_line(text, LABEL_B)
    assert cells(line).count("4.00 [2.00 to 4.50]") == 3, line
    # Not sorted: the differences are in repetition order.
    assert cells(line)[-1] == "4.00, 2.00, 4.50", line


def test_the_overhead_does_not_use_the_other_catalogs_runs_even_though_their_ids_are_alike(
    tmp_path: Path,
) -> None:
    repo = build_repo(tmp_path)
    # M18's and M19's gateway runs made very slow: any pairing with them changes the figures.
    for run_id in (
        "m1-gateway-r1",
        "m1-nokeycache-r1",
        "m1-metrics-gateway-r1",
        "m1-metrics-gateway-r2",
        "m1-metrics-gateway-r3",
        "m1-metrics-nokeycache-r1",
        "m1-direct-r1",
        "m1-metrics-direct-r1",
    ):
        raw = repo / "docs" / "results" / "raw" / run_id
        (raw / "records.jsonl").write_text(records_of(99.0), encoding="utf-8")
    text = tables_of(generate(repo))
    assert cells(table_line(text, LABEL_A))[-1] == "1.50, 2.00, 3.50"
    assert cells(table_line(text, LABEL_B))[-1] == "4.00, 2.00, 4.50"


def test_a_rerun_of_a_control_run_replaces_it_as_for_m18(tmp_path: Path) -> None:
    repo = build_repo(tmp_path)
    write_run(repo, "m1-control-gateway-r2-rerun1")
    (repo / "docs/results/raw/m1-control-gateway-r2-rerun1/records.jsonl").write_text(
        records_of(25.0), encoding="utf-8"
    )
    results = generate(repo)
    text = tables_of(results)
    # Repetition 2's A overhead is now 25.0 - 20.5 = 4.5: 1.5, 4.5, 3.5.
    assert cells(table_line(text, LABEL_A))[-1] == "1.50, 4.50, 3.50"
    row = table_line(text, "m1-control-gateway-r2-rerun1")
    assert "(replaced: m1-control-gateway-r2)" in row
    assert cells(row).count("25.00") == 3
    assert summary_of(results)["overhead_control"]["p95"]["differences"] == pytest.approx(
        [1.5, 4.5, 3.5]
    )


def test_a_rerun_of_a_noscrape_direct_run_changes_only_b(tmp_path: Path) -> None:
    repo = build_repo(tmp_path)
    write_run(repo, "m1-noscrape-direct-r3-rerun1")
    (repo / "docs/results/raw/m1-noscrape-direct-r3-rerun1/records.jsonl").write_text(
        records_of(31.5), encoding="utf-8"
    )
    text = tables_of(generate(repo))
    # Repetition 3's B overhead is now 36.5 - 31.5 = 5.0: 4.0, 2.0, 5.0.
    assert cells(table_line(text, LABEL_B))[-1] == "4.00, 2.00, 5.00"
    assert cells(table_line(text, LABEL_A))[-1] == "1.50, 2.00, 3.50"


def test_a_control_rerun_adds_no_first_pass_file_for_any_catalog(tmp_path: Path) -> None:
    # D-132 (first amendment): no first-pass files for the later catalogs. A rerun of a control
    # run is no rerun of a `runs.json` run either, so M18's first-pass files are not written.
    repo = build_repo(tmp_path)
    write_run(repo, "m1-control-gateway-r2-rerun1")
    results = generate(repo)
    assert [p.name for p in results.iterdir() if "first-pass" in p.name] == []


# The summary


def test_the_summary_has_exactly_the_four_keys_and_no_m18_overhead_keys(tmp_path: Path) -> None:
    summary = summary_of(generate(build_repo(tmp_path)))
    assert set(summary) == {"runs", "smoke_runs", "overhead_control", "overhead_noscrape"}
    assert "overhead_gateway" not in summary
    assert "overhead_nokeycache" not in summary


def test_the_summary_holds_the_twelve_runs_with_their_latency(tmp_path: Path) -> None:
    summary = summary_of(generate(build_repo(tmp_path)))
    assert set(summary["runs"]) == set(CONTROL_IDS)
    assert summary["runs"]["m1-noscrape-gateway-r2"]["latency"]["p95"] == pytest.approx(33.0)
    assert summary["runs"]["m1-control-direct-r3"]["latency"]["p95"] == pytest.approx(21.0)


def test_the_two_overheads_have_the_values_of_a_and_b(tmp_path: Path) -> None:
    summary = summary_of(generate(build_repo(tmp_path)))
    expected = {
        "overhead_control": ([1.5, 2.0, 3.5], (2.0, 1.5, 3.5)),
        "overhead_noscrape": ([4.0, 2.0, 4.5], (4.0, 2.0, 4.5)),
    }
    for key, (differences, spread) in expected.items():
        for quantile in ("p50", "p95", "p99"):
            assert summary[key][quantile]["differences"] == pytest.approx(differences), (
                key,
                quantile,
            )
            assert tuple(summary[key][quantile]["spread"]) == pytest.approx(spread), (key, quantile)


def test_each_overhead_is_shaped_as_in_summary_json(tmp_path: Path) -> None:
    results = generate(build_repo(tmp_path))
    summary = summary_of(results)
    reference = json.loads((results / "summary.json").read_text(encoding="utf-8"))
    for key in ("overhead_control", "overhead_noscrape"):
        assert set(summary[key]) == set(reference["overhead_gateway"]) == {"p50", "p95", "p99"}
        for quantile in ("p50", "p95", "p99"):
            assert set(summary[key][quantile]) == set(reference["overhead_gateway"][quantile])
            assert len(summary[key][quantile]["spread"]) == 3


# The other outputs do not change


def read_outputs(results: Path) -> dict[str, bytes]:
    return {name: (results / name).read_bytes() for name in OTHER_OUTPUTS}


def test_the_five_existing_outputs_are_byte_for_byte_the_same_with_the_third_catalog(
    tmp_path: Path,
) -> None:
    without = read_outputs(generate(build_repo(tmp_path / "without", control=False)))
    with_third = read_outputs(generate(build_repo(tmp_path / "with")))
    assert with_third == without


def test_the_existing_outputs_name_no_control_run_and_no_control_smoke_run(
    tmp_path: Path,
) -> None:
    results = generate(build_repo(tmp_path, smoke=(CONTROL_SMOKE, CONTROL_SMOKE_2)))
    for name, content in read_outputs(results).items():
        assert b"m1-control" not in content, name
        assert b"m1-noscrape" not in content, name


def test_the_control_catalog_adds_nothing_to_the_m18_or_m19_summaries(tmp_path: Path) -> None:
    results = generate(build_repo(tmp_path))
    old = json.loads((results / "summary.json").read_text(encoding="utf-8"))
    new = json.loads((results / "summary-metrics.json").read_text(encoding="utf-8"))
    for summary in (old, new):
        assert not [run for run in summary["runs"] if "control" in run or "noscrape" in run]


# Smoke runs belong to the catalog that has their id


def test_each_output_lists_only_its_own_smoke_runs(tmp_path: Path) -> None:
    repo = build_repo(tmp_path, smoke=(OLD_SMOKE, METRICS_SMOKE, CONTROL_SMOKE, CONTROL_SMOKE_2))
    results = generate(repo)
    old = (results / "tables.md").read_text(encoding="utf-8")
    metrics = (results / "tables-metrics.md").read_text(encoding="utf-8")
    control = tables_of(results)
    assert smoke_items(old) == [OLD_SMOKE]
    assert smoke_items(metrics) == [METRICS_SMOKE]
    assert smoke_items(control) == [CONTROL_SMOKE, CONTROL_SMOKE_2]
    for name in (CONTROL_SMOKE, CONTROL_SMOKE_2):
        assert name not in old
        assert name not in metrics
    for name in (OLD_SMOKE, METRICS_SMOKE):
        assert name not in control


def test_a_control_smoke_folder_is_not_a_smoke_run_of_another_catalogs_id(tmp_path: Path) -> None:
    results = generate(build_repo(tmp_path, smoke=(CONTROL_SMOKE,)))
    for name in ("summary.json", "summary-metrics.json"):
        summary = json.loads((results / name).read_text(encoding="utf-8"))
        assert summary["smoke_runs"] == [], name
    assert summary_of(results)["smoke_runs"] == [CONTROL_SMOKE]


def test_the_control_summary_lists_its_own_smoke_runs_only(tmp_path: Path) -> None:
    repo = build_repo(tmp_path, smoke=(OLD_SMOKE, METRICS_SMOKE, CONTROL_SMOKE, CONTROL_SMOKE_2))
    results = generate(repo)
    assert summary_of(results)["smoke_runs"] == [CONTROL_SMOKE, CONTROL_SMOKE_2]
    old = json.loads((results / "summary.json").read_text(encoding="utf-8"))
    new = json.loads((results / "summary-metrics.json").read_text(encoding="utf-8"))
    assert old["smoke_runs"] == [OLD_SMOKE]
    assert new["smoke_runs"] == [METRICS_SMOKE]


def test_the_other_outputs_are_identical_with_or_without_the_control_smoke_folders(
    tmp_path: Path,
) -> None:
    before = read_outputs(generate(build_repo(tmp_path / "a", smoke=(OLD_SMOKE, METRICS_SMOKE))))
    after = read_outputs(
        generate(
            build_repo(
                tmp_path / "b",
                smoke=(OLD_SMOKE, METRICS_SMOKE, CONTROL_SMOKE, CONTROL_SMOKE_2),
            )
        )
    )
    assert after == before


def test_a_smoke_folder_of_no_catalog_is_in_no_list(tmp_path: Path) -> None:
    results = generate(build_repo(tmp_path, smoke=("smoke-m9-nothing-r1-111111",)))
    assert "smoke-m9-nothing" not in tables_of(results)
    assert smoke_items(tables_of(results)) == []
    assert summary_of(results)["smoke_runs"] == []


# The other sections


def test_the_control_tables_have_the_same_notes_sections_as_the_metrics_tables(
    tmp_path: Path,
) -> None:
    results = generate(build_repo(tmp_path))

    def headings(text: str) -> list[str]:
        return [line for line in text.splitlines() if line.startswith("## ")][1:]

    new = headings(tables_of(results))
    old = headings((results / "tables-metrics.md").read_text(encoding="utf-8"))
    assert new == old
    assert len(new) == 4


def test_a_control_runs_k6_message_is_listed_in_the_control_tables_only(
    tmp_path: Path,
) -> None:
    repo = build_repo(tmp_path)
    raw = repo / "docs" / "results" / "raw" / "m1-control-gateway-r1"
    (raw / "k6.txt").write_text(
        json.dumps({"level": "warning", "msg": "Insufficient VUs", "time": "2026-11-26T21:07:28Z"})
        + "\n",
        encoding="utf-8",
    )
    results = generate(repo)
    assert any(
        "m1-control-gateway-r1" in line and "Insufficient VUs" in line
        for line in tables_of(results).splitlines()
    )
    for name in ("tables.md", "tables-metrics.md"):
        assert "Insufficient VUs" not in (results / name).read_text(encoding="utf-8"), name


# A missing run stops the report, after the other outputs


def test_a_control_run_with_no_output_stops_the_report_naming_it(tmp_path: Path) -> None:
    repo = build_repo(tmp_path)
    shutil.rmtree(repo / "docs" / "results" / "raw" / "m1-noscrape-gateway-r2")
    with pytest.raises(Exception, match="m1-noscrape-gateway-r2"):
        report.main(repo)


def test_the_other_outputs_are_written_before_a_missing_control_run_stops_the_report(
    tmp_path: Path,
) -> None:
    repo = build_repo(tmp_path)
    shutil.rmtree(repo / "docs" / "results" / "raw" / "m1-control-direct-r3")
    with pytest.raises(Exception, match="m1-control-direct-r3"):
        report.main(repo)
    results = repo / "docs" / "results"
    for name in OTHER_OUTPUTS:
        assert (results / name).is_file(), name
    assert not (results / "tables-control.md").exists()
    assert not (results / "summary-control.json").exists()


def test_the_other_outputs_are_the_same_whether_or_not_a_control_run_is_missing(
    tmp_path: Path,
) -> None:
    complete = read_outputs(generate(build_repo(tmp_path / "complete")))
    repo = build_repo(tmp_path / "missing")
    shutil.rmtree(repo / "docs" / "results" / "raw" / "m1-control-gateway-r1")
    with pytest.raises(Exception, match="m1-control-gateway-r1"):
        report.main(repo)
    assert read_outputs(repo / "docs" / "results") == complete


# Found by mutation checks (M19, Mode 2): every control id's smoke run, the order of the list, a
# file that only looks like a smoke folder, and the written files.


@pytest.mark.parametrize("run_id", CONTROL_IDS)
def test_a_smoke_folder_of_every_control_id_is_listed_in_the_control_outputs(
    tmp_path: Path, run_id: str
) -> None:
    name = f"smoke-{run_id}-123456"
    results = generate(build_repo(tmp_path, smoke=(name,)))
    assert smoke_items(tables_of(results)) == [name]
    assert summary_of(results)["smoke_runs"] == [name]
    assert smoke_items((results / "tables.md").read_text(encoding="utf-8")) == []
    assert smoke_items((results / "tables-metrics.md").read_text(encoding="utf-8")) == []


def test_the_control_smoke_list_is_sorted_whatever_order_the_directory_lists_them_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = build_repo(tmp_path, smoke=(CONTROL_SMOKE_2, CONTROL_SMOKE))
    original = Path.glob

    def backwards(self: Path, pattern: str, **kwargs: Any) -> Any:
        return iter(sorted(original(self, pattern, **kwargs), reverse=True))

    monkeypatch.setattr(Path, "glob", backwards)
    results = generate(repo)
    assert smoke_items(tables_of(results)) == [CONTROL_SMOKE, CONTROL_SMOKE_2]
    assert summary_of(results)["smoke_runs"] == [CONTROL_SMOKE, CONTROL_SMOKE_2]


def test_a_file_named_like_a_control_smoke_folder_is_not_a_smoke_run(tmp_path: Path) -> None:
    repo = build_repo(tmp_path)
    (repo / "docs" / "results" / "raw" / CONTROL_SMOKE).write_text("not a folder", encoding="utf-8")
    results = generate(repo)
    assert smoke_items(tables_of(results)) == []
    assert summary_of(results)["smoke_runs"] == []


def test_the_control_files_have_unix_newlines_and_name_their_own_catalog(tmp_path: Path) -> None:
    results = generate(build_repo(tmp_path))
    for name in ("tables-control.md", "summary-control.json"):
        assert b"\r" not in (results / name).read_bytes(), name
    text = tables_of(results)
    assert "control" in text.splitlines()[0].lower()
    assert "loadtest/runs-control.json" in text
