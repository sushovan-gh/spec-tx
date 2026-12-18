"""Tests for DuckDB copy-on-write shadow sandbox commit and abort isolation."""

from pathlib import Path

import duckdb

from spectx import (
    ContractRegistry,
    ExecutionPlan,
    PlanStep,
    PostCondition,
    ReversibilityClass,
    SideEffectTier,
    SpecTxEngine,
    ToolContract,
    TxState,
    WriteAheadLog,
)
from spectx.sandbox import DuckDBShadowSandbox


def _seed_ledger(db_path: Path) -> None:
    conn = duckdb.connect(str(db_path))
    conn.execute("CREATE TABLE accounts (id VARCHAR PRIMARY KEY, balance INTEGER);")
    conn.execute("INSERT INTO accounts VALUES ('alice', 100), ('bob', 50);")
    conn.close()


def _read_balances(db_path: Path) -> dict[str, int]:
    conn = duckdb.connect(str(db_path))
    rows = conn.execute("SELECT id, balance FROM accounts ORDER BY id;").fetchall()
    conn.close()
    return {r[0]: r[1] for r in rows}


def _make_engine(tmp_path: Path, db_path: Path) -> SpecTxEngine:
    reg = ContractRegistry()
    reg.register(
        ToolContract(
            name="sql_exec",
            adapter="duckdb",
            reversibility=ReversibilityClass.REVERSIBLE,
            side_effect_tier=SideEffectTier.LOCAL_REVERSIBLE,
        )
    )
    return SpecTxEngine(
        registry=reg,
        wal=WriteAheadLog(tmp_path / "wal.sqlite"),
        duckdb_sandbox=DuckDBShadowSandbox(db_path, shadow_root=tmp_path / "shadows"),
    )


def test_duckdb_shadow_commit_applies_atomically(tmp_path: Path) -> None:
    db_path = tmp_path / "prod.duckdb"
    _seed_ledger(db_path)
    engine = _make_engine(tmp_path, db_path)

    plan = ExecutionPlan(
        tx_id="tx-db-commit",
        steps=[
            PlanStep(
                step_id="debit",
                tool="sql_exec",
                args={"sql": "UPDATE accounts SET balance = balance - 40 WHERE id = 'alice'"},
            ),
            PlanStep(
                step_id="credit",
                tool="sql_exec",
                args={"sql": "UPDATE accounts SET balance = balance + 40 WHERE id = 'bob'"},
            ),
        ],
        post_conditions=[
            PostCondition(
                name="no_negative_balances",
                adapter="duckdb",
                query="SELECT MIN(balance) FROM accounts",
                predicate=lambda v: v is not None and v >= 0,
            ),
            PostCondition(
                name="conservation_of_funds",
                adapter="duckdb",
                query="SELECT SUM(balance) FROM accounts",
                predicate=lambda v: v == 150,
            ),
        ],
    )

    outcome = engine.execute(plan)
    assert outcome.state is TxState.COMMITTED
    assert not outcome.failed_conditions
    assert _read_balances(db_path) == {"alice": 60, "bob": 90}


def test_duckdb_shadow_abort_leaves_zero_production_corruption(tmp_path: Path) -> None:
    db_path = tmp_path / "prod.duckdb"
    _seed_ledger(db_path)
    engine = _make_engine(tmp_path, db_path)

    # Hallucinated overdraft violates no_negative_balances invariant.
    plan = ExecutionPlan(
        tx_id="tx-db-overdraft",
        steps=[
            PlanStep(
                step_id="bad_debit",
                tool="sql_exec",
                args={"sql": "UPDATE accounts SET balance = balance - 500 WHERE id = 'alice'"},
            ),
            PlanStep(
                step_id="credit",
                tool="sql_exec",
                args={"sql": "UPDATE accounts SET balance = balance + 500 WHERE id = 'bob'"},
            ),
        ],
        post_conditions=[
            PostCondition(
                name="no_negative_balances",
                adapter="duckdb",
                query="SELECT MIN(balance) FROM accounts",
                predicate=lambda v: v is not None and v >= 0,
            ),
        ],
    )

    outcome = engine.execute(plan)
    assert outcome.state is TxState.ABORTED
    assert [c.name for c in outcome.failed_conditions] == ["no_negative_balances"]
    # Production DB is 100% untouched.
    assert _read_balances(db_path) == {"alice": 100, "bob": 50}


def test_duckdb_shadow_sql_error_aborts_cleanly(tmp_path: Path) -> None:
    db_path = tmp_path / "prod.duckdb"
    _seed_ledger(db_path)
    engine = _make_engine(tmp_path, db_path)

    plan = ExecutionPlan(
        tx_id="tx-db-sql-error",
        steps=[
            PlanStep(
                step_id="step1",
                tool="sql_exec",
                args={"sql": "UPDATE accounts SET balance = 0 WHERE id = 'alice'"},
            ),
            PlanStep(
                step_id="hallucinated_table",
                tool="sql_exec",
                args={"sql": "UPDATE nonexistent_table SET x = 1"},
            ),
        ],
    )

    outcome = engine.execute(plan)
    assert outcome.state is TxState.ABORTED
    assert _read_balances(db_path) == {"alice": 100, "bob": 50}
