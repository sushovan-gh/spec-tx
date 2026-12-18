"""CLI runner for Faulty-SideEffect-Bench (128 workflows x 4 baselines = 512 runs)."""

from __future__ import annotations

import argparse
import csv
import json
import statistics
from pathlib import Path
from typing import Any

from benchmarks.faulty_side_effect_bench.baselines import BASELINES, RunResult, run_single
from benchmarks.faulty_side_effect_bench.workflows import DOMAINS, REGIMES, generate_workflows


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = (len(s) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(s) - 1)
    if f == c:
        return s[f]
    return s[f] + (k - f) * (s[c] - s[f])


def _aggregate(rows: list[RunResult]) -> dict[str, Any]:
    total = len(rows)
    faulty = [r for r in rows if r.regime != "clean"]
    clean = [r for r in rows if r.regime == "clean"]
    halluc = [r for r in rows if r.regime == "mid_run_hallucination"]
    rec_latencies = [
        r.recovery_latency_ms
        for r in faulty
        if r.recovery_latency_ms is not None
    ]
    clean_latencies = [r.elapsed_ms for r in clean]

    return {
        "n_total": total,
        "n_clean": len(clean),
        "n_faulty": len(faulty),
        "clean_completion_rate_pct": round(
            100.0 * sum(1 for r in clean if r.completed_cleanly and not r.corrupted) / max(len(clean), 1),
            2,
        ),
        "pcr_pct": round(100.0 * sum(1 for r in rows if r.corrupted) / max(total, 1), 2),
        "pcr_faulty_pct": round(100.0 * sum(1 for r in faulty if r.corrupted) / max(len(faulty), 1), 2),
        "urr_pct": round(100.0 * sum(1 for r in faulty if r.unrecoverable_residue) / max(len(faulty), 1), 2),
        "hallucination_interception_pct": round(
            100.0 * sum(1 for r in halluc if r.intercepted_before_mutation) / max(len(halluc), 1),
            2,
        ),
        "clean_latency_p50_ms": round(_percentile(clean_latencies, 50), 3),
        "clean_latency_p95_ms": round(_percentile(clean_latencies, 95), 3),
        "clean_latency_mean_ms": round(statistics.mean(clean_latencies), 3) if clean_latencies else 0.0,
        "recovery_latency_p50_ms": round(_percentile(rec_latencies, 50), 3) if rec_latencies else None,
        "recovery_latency_p95_ms": round(_percentile(rec_latencies, 95), 3) if rec_latencies else None,
        "recovery_latency_p99_ms": round(_percentile(rec_latencies, 99), 3) if rec_latencies else None,
    }


def _build_summary(results: list[RunResult], seed: int, per_cell: int) -> dict[str, Any]:
    by_baseline: dict[str, Any] = {}
    for b in BASELINES:
        b_rows = [r for r in results if r.baseline == b]
        by_baseline[b] = _aggregate(b_rows)

    direct_p50 = by_baseline["Direct-Exec"]["clean_latency_p50_ms"]
    direct_p95 = by_baseline["Direct-Exec"]["clean_latency_p95_ms"]
    for b in BASELINES:
        p50 = by_baseline[b]["clean_latency_p50_ms"]
        p95 = by_baseline[b]["clean_latency_p95_ms"]
        by_baseline[b]["clean_overhead_p50_ms"] = round(p50 - direct_p50, 3)
        by_baseline[b]["clean_overhead_p50_pct"] = round(
            100.0 * (p50 - direct_p50) / max(direct_p50, 1e-6), 2
        )
        by_baseline[b]["clean_overhead_p95_ms"] = round(p95 - direct_p95, 3)

    by_baseline_regime: dict[str, dict[str, Any]] = {}
    for b in BASELINES:
        by_baseline_regime[b] = {}
        for reg in REGIMES:
            subset = [r for r in results if r.baseline == b and r.regime == reg]
            by_baseline_regime[b][reg] = _aggregate(subset)

    by_baseline_domain: dict[str, dict[str, Any]] = {}
    for b in BASELINES:
        by_baseline_domain[b] = {}
        for dom in DOMAINS:
            subset = [r for r in results if r.baseline == b and r.domain == dom]
            by_baseline_domain[b][dom] = _aggregate(subset)

    return {
        "benchmark": "Faulty-SideEffect-Bench",
        "seed": seed,
        "per_cell": per_cell,
        "total_workflows": len(DOMAINS) * len(REGIMES) * per_cell,
        "total_runs": len(results),
        "domains": list(DOMAINS),
        "regimes": list(REGIMES),
        "baselines": list(BASELINES),
        "by_baseline": by_baseline,
        "by_baseline_regime": by_baseline_regime,
        "by_baseline_domain": by_baseline_domain,
    }


def _generate_latex_tables(summary: dict[str, Any]) -> str:
    lines: list[str] = [
        "% Auto-generated from benchmarks/results/summary.json by Faulty-SideEffect-Bench",
        r"\begin{table}[t]",
        r"\centering",
        r"\caption{Overall safety and latency comparison on \textsc{Faulty-SideEffect-Bench} (128 workflows $\times$ 4 baselines = 512 runs).}",
        r"\label{tab:overall-results}",
        r"\small",
        r"\begin{tabular}{lrrrrrr}",
        r"\toprule",
        r"Baseline & PCR (\%) & URR (\%) & Halluc. Int. (\%) & Clean p50 (ms) & Clean p95 (ms) & Rec. p50/p95 (ms) \\",
        r"\midrule",
    ]
    for b in BASELINES:
        m = summary["by_baseline"][b]
        rec_str = (
            f"{m['recovery_latency_p50_ms']:.2f} / {m['recovery_latency_p95_ms']:.2f}"
            if m["recovery_latency_p50_ms"] is not None
            else "---"
        )
        lines.append(
            f"{b} & {m['pcr_pct']:.1f} & {m['urr_pct']:.1f} & {m['hallucination_interception_pct']:.1f} "
            f"& {m['clean_latency_p50_ms']:.2f} & {m['clean_latency_p95_ms']:.2f} & {rec_str} \\\\"
        )
    lines.extend(
        [
            r"\bottomrule",
            r"\end{tabular}",
            r"\end{table}",
            "",
            r"\begin{table}[t]",
            r"\centering",
            r"\caption{Production Corruption Rate (PCR, \%) by fault regime across all 4 baselines.}",
            r"\label{tab:regime-pcr}",
            r"\small",
            r"\begin{tabular}{lrrrr}",
            r"\toprule",
            r"Baseline & Clean & Hallucination & Tool Timeout & Process Crash \\",
            r"\midrule",
        ]
    )
    for b in BASELINES:
        r = summary["by_baseline_regime"][b]
        lines.append(
            f"{b} & {r['clean']['pcr_pct']:.1f} & {r['mid_run_hallucination']['pcr_pct']:.1f} "
            f"& {r['tool_timeout']['pcr_pct']:.1f} & {r['process_crash']['pcr_pct']:.1f} \\\\"
        )
    lines.extend(
        [
            r"\bottomrule",
            r"\end{tabular}",
            r"\end{table}",
            "",
        ]
    )
    return "\n".join(lines)


def run_benchmark(
    *,
    seed: int = 42,
    per_cell: int = 8,
    output_dir: Path | None = None,
) -> dict[str, Any]:
    out = output_dir or (Path(__file__).resolve().parents[1] / "results")
    out.mkdir(parents=True, exist_ok=True)

    workflows = generate_workflows(seed=seed, per_cell=per_cell)
    results: list[RunResult] = []
    for wf in workflows:
        for baseline in BASELINES:
            results.append(run_single(wf, baseline))

    csv_path = out / "per_workflow.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "workflow_id",
                "domain",
                "regime",
                "baseline",
                "completed_cleanly",
                "corrupted",
                "unrecoverable_residue",
                "intercepted_before_mutation",
                "elapsed_ms",
                "recovery_latency_ms",
                "final_status",
            ]
        )
        for r in results:
            writer.writerow(
                [
                    r.workflow_id,
                    r.domain,
                    r.regime,
                    r.baseline,
                    r.completed_cleanly,
                    r.corrupted,
                    r.unrecoverable_residue,
                    r.intercepted_before_mutation,
                    f"{r.elapsed_ms:.4f}",
                    "" if r.recovery_latency_ms is None else f"{r.recovery_latency_ms:.4f}",
                    r.final_status,
                ]
            )

    summary = _build_summary(results, seed=seed, per_cell=per_cell)
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    (out / "tables.tex").write_text(_generate_latex_tables(summary), encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Faulty-SideEffect-Bench")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--per-cell", type=int, default=8)
    parser.add_argument("--output-dir", type=Path, default=None)
    args = parser.parse_args()

    summary = run_benchmark(seed=args.seed, per_cell=args.per_cell, output_dir=args.output_dir)
    print(f"Completed {summary['total_runs']} runs across {summary['total_workflows']} workflows.")
    for b in BASELINES:
        m = summary["by_baseline"][b]
        print(
            f"  {b:12s} | PCR={m['pcr_pct']:5.1f}% | URR={m['urr_pct']:5.1f}% "
            f"| HallucInt={m['hallucination_interception_pct']:5.1f}% "
            f"| Clean p50={m['clean_latency_p50_ms']:6.2f}ms p95={m['clean_latency_p95_ms']:6.2f}ms "
            f"| Rec p50={m['recovery_latency_p50_ms']}ms p95={m['recovery_latency_p95_ms']}ms"
        )


if __name__ == "__main__":
    main()
