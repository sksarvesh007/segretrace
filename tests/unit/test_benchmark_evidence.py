"""Verify the published measurements offline without fetching or executing upstream code."""

import json
from pathlib import Path

import pytest

from benchmarks.public.__main__ import summarize
from benchmarks.public.large import MANIFEST, comparison, report
from segretrace import StressReport

DATA = Path(__file__).resolve().parents[2] / "docs/benchmarks"


def test_scanner_inventory_checks_and_totals():
    scans = json.loads((DATA / "large-repos.json").read_text())
    assert scans["targets"].keys() == MANIFEST.keys()
    for name, row in scans["targets"].items():
        assert row == comparison(MANIFEST[name], row["current"], row["baseline"])
        assert row["current"]["diagnostics"] == []
        assert all(s["hits"] == row["current"]["files"] for s in row["current"]["samples"])
        if name in scans["follow_up"]:
            for result in scans["follow_up"][name].values():
                assert result["inventory_sha256"] == row["current"]["inventory_sha256"]
    assert report(scans["targets"])["totals"] == scans["totals"]


@pytest.mark.parametrize("filename", ["http-large.json", "http-retest.json"])
def test_http_payloads_sql_counts_and_tracing_evidence(filename):
    data = json.loads((DATA / filename).read_text())
    responses = {}
    calls = repeated = controls = requests = 0
    for row in data["current"]:
        name = row["name"]
        # The reviewer can use a different interpreter and OS than the benchmark host.
        computed = summarize(name, row["runs"])
        computed.pop("system")
        assert row["system"] and row["concurrency"] == 1
        assert computed == {k: v for k, v in row.items() if k not in {"system", "concurrency"}}
        responses[name] = row["runs"][0]["response_sha256"]
        for batch in row["runs"]:
            size = batch["requests"]
            if batch["traced"]:
                assert not batch["unmatched"] and not batch["dropped"] and not batch["edits"]
                assert (
                    batch["matched"]
                    == batch["recorded"]
                    == size * (11 if name == "webui-fanout" else 1)
                )
                assert batch["signals"].get("sync_on_loop", 0) == (
                    size if name == "webui-before" else 0
                )
                hits = batch["signals"].get("repeated_read", 0)
                assert hits == (size * 10 if name == "webui-fanout" else 0)
                repeated += hits
                requests += size
                calls += batch["recorded"]
            else:
                controls += size
    assert responses["webui-fanout"] == responses["webui-batched"]
    totals = data["current_totals"]
    assert calls == totals["matched"] == totals["recorded"]
    assert requests == controls == totals["controls"] == totals["requests"]
    assert repeated == totals["repeated_reads"]


def test_postgres_trace_counts_and_synthetic_audit():
    data = json.loads((DATA / "scale.json").read_text())
    total = recorded = 0
    for stage in data["postgres"].values():
        for run in stage:
            assert run["passed"]
            size = run["settings"]["requests"]
            for batch in run["runs"]:
                assert not batch["errors"] and not batch["checked_out"]
                total += size
                if batch["traced"]:
                    assert (
                        batch["recorded"] == size
                        and not batch["unmatched"]
                        and not batch["dropped"]
                    )
                    recorded += size
    assert data["total_postgres_requests"] == total == 2 * recorded
    assert data["total_postgres_recorded"] == recorded
    replay = data["synthetic_disk_audit"]
    assert replay["synthetic_events"] == replay["scopes_per_shard"] * replay["shards"] * 5
    assert replay["flagged_reads"] * 5 == replay["synthetic_events"] * 4


@pytest.mark.parametrize(("size", "requests", "workers"), [("smoke", 80, 4), ("load", 5200, 8)])
def test_orm_benchmark_attribution_and_budgets(size, requests, workers):
    data = json.loads((DATA / "orm-paths.json").read_text())
    expected = {
        "langflow": [(1, 200, 1, 2)],
        "fastcrud": [(2, 101, 1, 0)],
        "optuna": [(4, 0, 1, 0)],
        "starletteadmin": [(1, 0, 0, 0), (1, 1, 1, 1)],
    }
    assert data["targets"].keys() == expected.keys()
    for name, target in data["targets"].items():
        for phase in ("before", "after"):
            result = StressReport.model_validate(target[size][phase])
            assert result.passed == (phase == "after")
            assert result.requests_per_batch == requests and result.concurrency == workers
            assert not result.diagnostics and not result.eligible_edits
            assert result.unmatched == result.dropped == result.unattributed == 0
            assert result.recorded == sum(path.sql for path in result.paths)
            assert sum(path.requests for path in result.paths) == requests
            for path, counts in zip(result.paths, expected[name], strict=True):
                sql, loads = counts[:2] if phase == "before" else counts[2:]
                assert path.requests == requests // len(result.paths)
                assert path.peak_sql == sql and path.sql == sql * path.requests
                assert path.peak_orm_loads == loads and path.orm_loads == loads * path.requests
                assert sum(o.calls for o in path.observations) == path.sql
                assert all(o.site and o.operation == "SELECT" for o in path.observations)
