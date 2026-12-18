"""Generate publication-quality matplotlib figures from Faulty-SideEffect-Bench results."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

COLORS = {
    "Direct-Exec": "#c0392b",
    "Retry-Only": "#e67e22",
    "Naive-Saga": "#2980b9",
    "SpecTx-SPVC": "#27ae60",
}

DOMAIN_LABELS = {
    "db_transactional": "DB Transactional",
    "fs_git_refactor": "FS / Git Refactor",
    "http_saga_pipeline": "HTTP Saga",
    "hybrid_cross_tier": "Hybrid Cross-Tier",
}


def generate_figures(results_dir: Path, figures_dir: Path) -> list[Path]:
    figures_dir.mkdir(parents=True, exist_ok=True)
    summary = json.loads((results_dir / "summary.json").read_text(encoding="utf-8"))
    with (results_dir / "per_workflow.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))

    baselines = summary["baselines"]
    domains = summary["domains"]

    plt.rcParams.update(
        {
            "font.size": 10,
            "axes.titlesize": 11,
            "axes.labelsize": 10,
            "legend.fontsize": 9,
            "figure.dpi": 150,
            "axes.grid": True,
            "grid.alpha": 0.25,
        }
    )

    generated: list[Path] = []

    # Figure 1: PCR across fault regimes + Overall PCR vs URR
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11.5, 4.3))
    fault_regimes = ["mid_run_hallucination", "tool_timeout", "process_crash"]
    regime_labels = ["Mid-Run\nHallucination", "Tool\nTimeout", "Process\nCrash"]
    x = np.arange(len(fault_regimes))
    width = 0.19

    for idx, b in enumerate(baselines):
        vals = [summary["by_baseline_regime"][b][r]["pcr_pct"] for r in fault_regimes]
        bars = ax1.bar(x + (idx - 1.5) * width, vals, width, label=b, color=COLORS[b])
        for bar, v in zip(bars, vals):
            ax1.text(
                bar.get_x() + bar.get_width() / 2,
                v + 1.8,
                f"{v:.0f}%",
                ha="center",
                va="bottom",
                fontsize=7.5,
            )
    ax1.set_xticks(x)
    ax1.set_xticklabels(regime_labels)
    ax1.set_ylabel("Production Corruption Rate (%)")
    ax1.set_ylim(0, 116)
    ax1.set_title("(a) PCR by Fault Regime")

    metrics_x = np.arange(2)
    for idx, b in enumerate(baselines):
        m = summary["by_baseline"][b]
        vals = [m["pcr_pct"], m["urr_pct"]]
        bars = ax2.bar(metrics_x + (idx - 1.5) * width, vals, width, label=b, color=COLORS[b])
        for bar, v in zip(bars, vals):
            ax2.text(
                bar.get_x() + bar.get_width() / 2,
                v + 1.8,
                f"{v:.1f}%",
                ha="center",
                va="bottom",
                fontsize=7.5,
            )
    ax2.set_xticks(metrics_x)
    ax2.set_xticklabels(["Overall PCR (%)", "Faulty URR (%)"])
    ax2.set_ylabel("Rate (%)")
    ax2.set_ylim(0, 115)
    ax2.set_title("(b) Overall Corruption & Unrecoverable Residue")

    handles, labels = ax1.get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper center", ncol=4, frameon=True, bbox_to_anchor=(0.5, 1.06))
    fig.tight_layout()
    for ext in ("pdf", "png"):
        p = figures_dir / f"fig1_corruption_residue.{ext}"
        fig.savefig(p, bbox_inches="tight", dpi=300)
        generated.append(p)
    plt.close(fig)

    # Figure 2: Clean-run speculation latency (p50 & p95) + SpecTx recovery latency by domain
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11.5, 4.3))
    x_dom = np.arange(len(domains))
    w2 = 0.34
    direct_p50s = [summary["by_baseline_domain"]["Direct-Exec"][d]["clean_latency_p50_ms"] for d in domains]
    direct_p95s = [summary["by_baseline_domain"]["Direct-Exec"][d]["clean_latency_p95_ms"] for d in domains]
    spectx_p50s = [summary["by_baseline_domain"]["SpecTx-SPVC"][d]["clean_latency_p50_ms"] for d in domains]
    spectx_p95s = [summary["by_baseline_domain"]["SpecTx-SPVC"][d]["clean_latency_p95_ms"] for d in domains]

    ax1.bar(
        x_dom - w2 / 2,
        direct_p50s,
        w2,
        yerr=[np.zeros(len(domains)), np.maximum(0, np.array(direct_p95s) - np.array(direct_p50s))],
        capsize=4,
        label="Direct-Exec (p50, err=p95)",
        color=COLORS["Direct-Exec"],
        alpha=0.88,
    )
    ax1.bar(
        x_dom + w2 / 2,
        spectx_p50s,
        w2,
        yerr=[np.zeros(len(domains)), np.maximum(0, np.array(spectx_p95s) - np.array(spectx_p50s))],
        capsize=4,
        label="SpecTx-SPVC (p50, err=p95)",
        color=COLORS["SpecTx-SPVC"],
        alpha=0.88,
    )
    ax1.set_xticks(x_dom)
    ax1.set_xticklabels([DOMAIN_LABELS[d] for d in domains], rotation=12, ha="right")
    ax1.set_ylabel("Latency (ms)")
    ax1.set_title("(a) Clean-Run Speculation Latency by Domain")
    ax1.legend(loc="upper left", frameon=True)

    rec_data = []
    for d in domains:
        vals = [
            float(r["recovery_latency_ms"])
            for r in rows
            if r["baseline"] == "SpecTx-SPVC"
            and r["domain"] == d
            and r["regime"] != "clean"
            and r["recovery_latency_ms"]
        ]
        rec_data.append(vals if vals else [0.0])

    bp = ax2.boxplot(rec_data, tick_labels=[DOMAIN_LABELS[d] for d in domains], patch_artist=True)
    for box in bp["boxes"]:
        box.set_facecolor("#27ae60")
        box.set_alpha(0.65)
    ax2.set_xticklabels([DOMAIN_LABELS[d] for d in domains], rotation=12, ha="right")
    ax2.set_ylabel("Recovery Latency (ms)")
    ax2.set_title("(b) SpecTx-SPVC Abort & Crash Recovery Latency")

    fig.tight_layout()
    for ext in ("pdf", "png"):
        p = figures_dir / f"fig2_latency_overhead.{ext}"
        fig.savefig(p, bbox_inches="tight", dpi=300)
        generated.append(p)
    plt.close(fig)

    # Figure 3: Domain breakdown of PCR and Hallucination Interception Rate
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11.5, 4.3))
    x_dom = np.arange(len(domains))
    width = 0.19
    for idx, b in enumerate(baselines):
        vals = [summary["by_baseline_domain"][b][d]["pcr_pct"] for d in domains]
        ax1.bar(x_dom + (idx - 1.5) * width, vals, width, label=b, color=COLORS[b])
    ax1.set_xticks(x_dom)
    ax1.set_xticklabels([DOMAIN_LABELS[d] for d in domains], rotation=12, ha="right")
    ax1.set_ylabel("Production Corruption Rate (%)")
    ax1.set_ylim(0, 112)
    ax1.set_title("(a) PCR by Workflow Domain")

    for idx, b in enumerate(baselines):
        vals = [
            summary["by_baseline_domain"][b][d]["hallucination_interception_pct"]
            for d in domains
        ]
        ax2.bar(x_dom + (idx - 1.5) * width, vals, width, label=b, color=COLORS[b])
    ax2.set_xticks(x_dom)
    ax2.set_xticklabels([DOMAIN_LABELS[d] for d in domains], rotation=12, ha="right")
    ax2.set_ylabel("Hallucination Interception Rate (%)")
    ax2.set_ylim(0, 115)
    ax2.set_title("(b) Pre-Mutation Hallucination Interception")

    handles, labels = ax1.get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper center", ncol=4, frameon=True, bbox_to_anchor=(0.5, 1.06))
    fig.tight_layout()
    for ext in ("pdf", "png"):
        p = figures_dir / f"fig3_domain_breakdown.{ext}"
        fig.savefig(p, bbox_inches="tight", dpi=300)
        generated.append(p)
    plt.close(fig)

    return generated


def main() -> None:
    root = Path(__file__).resolve().parents[2]
    paths = generate_figures(root / "benchmarks" / "results", root / "paper" / "figures")
    print(f"Generated {len(paths)} figure files:")
    for p in paths:
        print(f"  {p.relative_to(root)} ({p.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
