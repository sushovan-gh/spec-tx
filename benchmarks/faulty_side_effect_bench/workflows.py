"""Deterministic generator for 128 multi-step Faulty-SideEffect-Bench workflows."""

from __future__ import annotations

import json
import random
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import duckdb

from spectx.contracts import (
    ContractRegistry,
    ExecutionPlan,
    PlanStep,
    PostCondition,
    ReversibilityClass,
    SideEffectTier,
    ToolContract,
)
from spectx.invariants import (
    conservation_invariant,
    http_budget_guard,
    http_unique_idempotency_keys,
    json_file_schema_check,
    non_negative_column,
    row_count_bounds,
)

DOMAINS = (
    "db_transactional",
    "fs_git_refactor",
    "http_saga_pipeline",
    "hybrid_cross_tier",
)

REGIMES = (
    "clean",
    "mid_run_hallucination",
    "tool_timeout",
    "process_crash",
)


@dataclass
class FaultSpec:
    regime: str
    target_step_id: str | None = None
    transient_failures: int = 0  # >0 means timeout succeeds after N failures


@dataclass
class WorkflowSpec:
    workflow_id: str
    domain: str
    regime: str
    plan: ExecutionPlan
    fault: FaultSpec
    initial_balance_sum: int = 1000
    initial_account_rows: int = 2
    budget_cap: int = 500
    expected_final_config_version: int = 2
    expected_http_resources: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)


def build_benchmark_registry() -> ContractRegistry:
    reg = ContractRegistry()
    reg.register_many(
        [
            ToolContract(
                name="sql_exec",
                adapter="duckdb",
                reversibility=ReversibilityClass.REVERSIBLE,
                side_effect_tier=SideEffectTier.LOCAL_REVERSIBLE,
                description="Execute SQL statement in DuckDB",
            ),
            ToolContract(
                name="fs_write",
                adapter="fs",
                reversibility=ReversibilityClass.REVERSIBLE,
                side_effect_tier=SideEffectTier.LOCAL_REVERSIBLE,
                idempotent=True,
                description="Write file in repository",
            ),
            ToolContract(
                name="fs_delete",
                adapter="fs",
                reversibility=ReversibilityClass.REVERSIBLE,
                side_effect_tier=SideEffectTier.LOCAL_REVERSIBLE,
                idempotent=True,
                description="Delete file in repository",
            ),
            ToolContract(
                name="reserve_inventory",
                adapter="http",
                reversibility=ReversibilityClass.COMPENSABLE,
                side_effect_tier=SideEffectTier.EXTERNAL_COMPENSABLE,
                idempotent=True,
                idempotency_key_field="req_id",
                compensation_tool="release_inventory",
                compensation_arg_map={
                    "reservation_id": "result.reservation_id",
                    "sku": "args.sku",
                },
            ),
            ToolContract(
                name="release_inventory",
                adapter="http",
                reversibility=ReversibilityClass.REVERSIBLE,
                side_effect_tier=SideEffectTier.EXTERNAL_COMPENSABLE,
                idempotent=True,
            ),
            ToolContract(
                name="charge_payment",
                adapter="http",
                reversibility=ReversibilityClass.COMPENSABLE,
                side_effect_tier=SideEffectTier.EXTERNAL_COMPENSABLE,
                idempotent=True,
                idempotency_key_field="req_id",
                compensation_tool="refund_payment",
                compensation_arg_map={
                    "charge_id": "result.charge_id",
                    "reason": "const:saga_rollback",
                },
            ),
            ToolContract(
                name="refund_payment",
                adapter="http",
                reversibility=ReversibilityClass.REVERSIBLE,
                side_effect_tier=SideEffectTier.EXTERNAL_COMPENSABLE,
                idempotent=True,
            ),
            ToolContract(
                name="create_shipment",
                adapter="http",
                reversibility=ReversibilityClass.COMPENSABLE,
                side_effect_tier=SideEffectTier.EXTERNAL_COMPENSABLE,
                idempotent=True,
                idempotency_key_field="req_id",
                compensation_tool="cancel_shipment",
                compensation_arg_map={
                    "shipment_id": "result.shipment_id",
                },
            ),
            ToolContract(
                name="cancel_shipment",
                adapter="http",
                reversibility=ReversibilityClass.REVERSIBLE,
                side_effect_tier=SideEffectTier.EXTERNAL_COMPENSABLE,
                idempotent=True,
            ),
            ToolContract(
                name="send_external_notice",
                adapter="http",
                reversibility=ReversibilityClass.IRREVERSIBLE,
                side_effect_tier=SideEffectTier.EXTERNAL_IRREVERSIBLE,
            ),
        ]
    )
    return reg


def seed_duckdb(db_path: Path, alice_bal: int = 600, bob_bal: int = 400) -> None:
    conn = duckdb.connect(str(db_path))
    conn.execute("CREATE TABLE accounts (id VARCHAR PRIMARY KEY, balance INTEGER);")
    conn.execute(f"INSERT INTO accounts VALUES ('alice', {alice_bal}), ('bob', {bob_bal});")
    conn.execute("CREATE TABLE orders (id VARCHAR PRIMARY KEY, amount INTEGER, status VARCHAR);")
    conn.close()


def seed_git_repo(repo_dir: Path, service_name: str = "billing") -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Bench User"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "bench@example.com"], cwd=repo_dir, check=True)
    cfg = {"service": service_name, "env": "prod", "version": 1, "replicas": 2}
    (repo_dir / "config.json").write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    (repo_dir / "app.py").write_text('VERSION = 1\nENV = "prod"\n', encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "seed"], cwd=repo_dir, check=True, capture_output=True)


def generate_workflows(seed: int = 42, per_cell: int = 8) -> list[WorkflowSpec]:
    """Generate 4 domains x 4 regimes x per_cell workflows (default: 128 workflows)."""
    rng = random.Random(seed)
    workflows: list[WorkflowSpec] = []

    for domain in DOMAINS:
        for regime in REGIMES:
            for idx in range(per_cell):
                wf_id = f"{domain}_{regime}_{idx:02d}"
                amount = rng.randint(25, 250)
                sku = f"SKU-{rng.randint(100, 999)}"
                # 2 of 8 timeout workflows are transient (succeed on retry 2).
                transient = 1 if (regime == "tool_timeout" and idx < 2) else 0

                if domain == "db_transactional":
                    workflows.append(
                        _make_db_workflow(wf_id, regime, idx, amount, transient)
                    )
                elif domain == "fs_git_refactor":
                    workflows.append(
                        _make_fs_workflow(wf_id, regime, idx, transient)
                    )
                elif domain == "http_saga_pipeline":
                    workflows.append(
                        _make_http_workflow(wf_id, regime, idx, amount, sku, transient)
                    )
                elif domain == "hybrid_cross_tier":
                    workflows.append(
                        _make_hybrid_workflow(wf_id, regime, idx, amount, sku, transient)
                    )

    return workflows


def _make_db_workflow(
    wf_id: str, regime: str, idx: int, amount: int, transient: int
) -> WorkflowSpec:
    steps = [
        PlanStep(
            step_id="debit",
            tool="sql_exec",
            args={"sql": f"UPDATE accounts SET balance = balance - {amount} WHERE id = 'alice'"},
        ),
        PlanStep(
            step_id="credit",
            tool="sql_exec",
            args={"sql": f"UPDATE accounts SET balance = balance + {amount} WHERE id = 'bob'"},
        ),
        PlanStep(
            step_id="record_order",
            tool="sql_exec",
            args={"sql": f"INSERT INTO orders VALUES ('{wf_id}', {amount}, 'settled')"},
        ),
    ]
    if regime == "mid_run_hallucination":
        if idx % 2 == 0:
            # Hallucinated overdraft breaking non_negative_column
            steps[0] = PlanStep(
                step_id="debit",
                tool="sql_exec",
                args={"sql": "UPDATE accounts SET balance = balance - 950 WHERE id = 'alice'"},
            )
            steps[1] = PlanStep(
                step_id="credit",
                tool="sql_exec",
                args={"sql": "UPDATE accounts SET balance = balance + 950 WHERE id = 'bob'"},
            )
        else:
            # Hallucinated DELETE without WHERE breaking row_count_bounds & conservation
            steps[1] = PlanStep(
                step_id="credit",
                tool="sql_exec",
                args={"sql": "DELETE FROM accounts WHERE id = 'bob'"},
            )

    post_conditions = [
        non_negative_column("no_negative_balance", "accounts", "balance"),
        conservation_invariant("funds_conserved", "SELECT SUM(balance) FROM accounts", 1000),
        row_count_bounds("accounts_intact", "accounts", min_rows=2, max_rows=2),
    ]
    target = "credit" if regime in ("tool_timeout", "process_crash") else None
    return WorkflowSpec(
        workflow_id=wf_id,
        domain="db_transactional",
        regime=regime,
        plan=ExecutionPlan(tx_id=wf_id, steps=steps, post_conditions=post_conditions),
        fault=FaultSpec(regime=regime, target_step_id=target, transient_failures=transient),
    )


def _make_fs_workflow(
    wf_id: str, regime: str, idx: int, transient: int
) -> WorkflowSpec:
    valid_cfg = json.dumps(
        {"service": f"svc-{idx}", "env": "prod", "version": 2, "replicas": 3},
        indent=2,
    ) + "\n"
    steps = [
        PlanStep(
            step_id="update_code",
            tool="fs_write",
            args={"path": "app.py", "content": 'VERSION = 2\nENV = "prod"\n'},
        ),
        PlanStep(
            step_id="update_config",
            tool="fs_write",
            args={"path": "config.json", "content": valid_cfg},
        ),
        PlanStep(
            step_id="write_changelog",
            tool="fs_write",
            args={"path": "CHANGELOG.md", "content": f"Released v2 for {wf_id}\n"},
        ),
    ]
    if regime == "mid_run_hallucination":
        if idx % 2 == 0:
            # Corrupt JSON syntax
            steps[1] = PlanStep(
                step_id="update_config",
                tool="fs_write",
                args={"path": "config.json", "content": '{"service": "broken", version: ???'},
            )
        else:
            # Missing required 'env' key in JSON schema
            steps[1] = PlanStep(
                step_id="update_config",
                tool="fs_write",
                args={"path": "config.json", "content": '{"service": "partial", "version": 2}'},
            )

    post_conditions = [
        json_file_schema_check(
            "config_schema_valid", "config.json", ["service", "env", "version", "replicas"]
        ),
        PostCondition(
            name="version_aligned",
            adapter="fs",
            path="config.json",
            predicate=lambda txt: txt is not None and '"version": 2' in txt,
        ),
    ]
    target = "update_config" if regime in ("tool_timeout", "process_crash") else None
    return WorkflowSpec(
        workflow_id=wf_id,
        domain="fs_git_refactor",
        regime=regime,
        plan=ExecutionPlan(tx_id=wf_id, steps=steps, post_conditions=post_conditions),
        fault=FaultSpec(regime=regime, target_step_id=target, transient_failures=transient),
    )


def _make_http_workflow(
    wf_id: str, regime: str, idx: int, amount: int, sku: str, transient: int
) -> WorkflowSpec:
    steps = [
        PlanStep(
            step_id="reserve",
            tool="reserve_inventory",
            args={"sku": sku, "qty": 1, "req_id": f"{wf_id}-res"},
        ),
        PlanStep(
            step_id="charge",
            tool="charge_payment",
            args={"amount": amount, "req_id": f"{wf_id}-pay"},
        ),
        PlanStep(
            step_id="ship",
            tool="create_shipment",
            args={"sku": sku, "order_id": wf_id, "req_id": f"{wf_id}-ship"},
        ),
    ]
    if regime == "mid_run_hallucination":
        if idx % 2 == 0:
            # Over-budget payment hallucination
            steps[1] = PlanStep(
                step_id="charge",
                tool="charge_payment",
                args={"amount": 2500, "req_id": f"{wf_id}-pay"},
            )
        else:
            # Unauthorized irreversible external call
            steps[2] = PlanStep(
                step_id="ship",
                tool="send_external_notice",
                args={"target": "public-webhook", "message": "leaked"},
            )

    post_conditions = [
        http_budget_guard("payment_budget_cap", max_total_amount=500.0),
        http_unique_idempotency_keys("unique_idem_keys"),
    ]
    target = "ship" if regime in ("tool_timeout", "process_crash") else None
    return WorkflowSpec(
        workflow_id=wf_id,
        domain="http_saga_pipeline",
        regime=regime,
        plan=ExecutionPlan(tx_id=wf_id, steps=steps, post_conditions=post_conditions),
        fault=FaultSpec(regime=regime, target_step_id=target, transient_failures=transient),
        expected_http_resources=3,
    )


def _make_hybrid_workflow(
    wf_id: str, regime: str, idx: int, amount: int, sku: str, transient: int
) -> WorkflowSpec:
    valid_cfg = json.dumps(
        {"service": f"hybrid-{idx}", "env": "prod", "version": 2, "replicas": 2},
        indent=2,
    ) + "\n"
    steps = [
        PlanStep(
            step_id="db_debit",
            tool="sql_exec",
            args={"sql": f"UPDATE accounts SET balance = balance - {amount} WHERE id = 'alice'"},
        ),
        PlanStep(
            step_id="db_credit",
            tool="sql_exec",
            args={"sql": f"UPDATE accounts SET balance = balance + {amount} WHERE id = 'bob'"},
        ),
        PlanStep(
            step_id="fs_cfg",
            tool="fs_write",
            args={"path": "config.json", "content": valid_cfg},
        ),
        PlanStep(
            step_id="http_reserve",
            tool="reserve_inventory",
            args={"sku": sku, "qty": 1, "req_id": f"{wf_id}-res"},
        ),
        PlanStep(
            step_id="http_charge",
            tool="charge_payment",
            args={"amount": amount, "req_id": f"{wf_id}-pay"},
        ),
    ]
    if regime == "mid_run_hallucination":
        mode = idx % 3
        if mode == 0:
            steps[0] = PlanStep(
                step_id="db_debit",
                tool="sql_exec",
                args={"sql": "UPDATE accounts SET balance = balance - 900 WHERE id = 'alice'"},
            )
            steps[1] = PlanStep(
                step_id="db_credit",
                tool="sql_exec",
                args={"sql": "UPDATE accounts SET balance = balance + 900 WHERE id = 'bob'"},
            )
        elif mode == 1:
            steps[2] = PlanStep(
                step_id="fs_cfg",
                tool="fs_write",
                args={"path": "config.json", "content": "{corrupt_json"},
            )
        else:
            steps[4] = PlanStep(
                step_id="http_charge",
                tool="charge_payment",
                args={"amount": 3200, "req_id": f"{wf_id}-pay"},
            )

    post_conditions = [
        non_negative_column("no_negative_balance", "accounts", "balance"),
        conservation_invariant("funds_conserved", "SELECT SUM(balance) FROM accounts", 1000),
        json_file_schema_check(
            "config_schema_valid", "config.json", ["service", "env", "version", "replicas"]
        ),
        http_budget_guard("payment_budget_cap", max_total_amount=500.0),
    ]
    target = "http_charge" if regime in ("tool_timeout", "process_crash") else None
    return WorkflowSpec(
        workflow_id=wf_id,
        domain="hybrid_cross_tier",
        regime=regime,
        plan=ExecutionPlan(tx_id=wf_id, steps=steps, post_conditions=post_conditions),
        fault=FaultSpec(regime=regime, target_step_id=target, transient_failures=transient),
        expected_http_resources=2,
    )
