"""Smoke test for Faulty-SideEffect-Bench runner and baselines."""

from pathlib import Path

from benchmarks.faulty_side_effect_bench.run import run_benchmark


def test_benchmark_smoke_single_cell(tmp_path: Path) -> None:
    summary = run_benchmark(seed=7, per_cell=1, output_dir=tmp_path)
    assert summary["total_workflows"] == 16
    assert summary["total_runs"] == 64
    assert (tmp_path / "per_workflow.csv").exists()
    assert (tmp_path / "summary.json").exists()
    assert (tmp_path / "tables.tex").exists()

    spectx = summary["by_baseline"]["SpecTx-SPVC"]
    direct = summary["by_baseline"]["Direct-Exec"]
    assert spectx["pcr_pct"] == 0.0
    assert spectx["urr_pct"] == 0.0
    assert spectx["hallucination_interception_pct"] == 100.0
    assert direct["pcr_pct"] > 0.0
