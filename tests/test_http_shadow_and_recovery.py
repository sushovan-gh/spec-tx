"""Tests for staged HTTP adapter, saga compensation, and WAL crash recovery."""

from pathlib import Path

import duckdb
import pytest

from spectx import (
    ContractRegistry,
    ExecutionPlan,
    PlanStep,
    PostCondition,
    ReversibilityClass,
    SideEffectTier,
    SimulatedCrashError,
    SpecTxEngine,
    StepState,
    ToolContract,
    TxState,
    WriteAheadLog,
)
from spectx.sandbox import (
    DuckDBShadowSandbox,
    FSShadowSandbox,
    HttpShadowAdapter,
    MockHttpTransport,
)


def _build_registry() -> ContractRegistry:
    reg = ContractRegistry()
    reg.register_many(
        [
            ToolContract(
                name="sql_exec",
                adapter="duckdb",
                reversibility=ReversibilityClass.REVERSIBLE,
                side_effect_tier=SideEffectTier.LOCAL_REVERSIBLE,
            ),
            ToolContract(
                name="fs_write",
                adapter="fs",
                reversibility=ReversibilityClass.REVERSIBLE,
                side_effect_tier=SideEffectTier.LOCAL_REVERSIBLE,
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
        ]
    )
    return reg


def _build_http_adapter(transport: MockHttpTransport) -> HttpShadowAdapter:
    adapter = HttpShadowAdapter(transport)
    adapter.register_tool(
        "reserve_inventory",
        lambda a: ("POST", "https://api.example.test/inventory/reserve", {"sku": a["sku"], "qty": a["qty"]}),
    )
    adapter.register_tool(
        "release_inventory",
        lambda a: ("POST", "https://api.example.test/inventory/release", {"reservation_id": a["reservation_id"], "sku": a["sku"]}),
    )
    adapter.register_tool(
        "charge_payment",
        lambda a: ("POST", "https://api.example.test/payments/charge", {"amount": a["amount"]}),
    )
    adapter.register_tool(
        "refund_payment",
        lambda a: ("POST", "https://api.example.test/payments/refund", {"charge_id": a["charge_id"], "reason": a["reason"]}),
    )
    return adapter


def test_http_shadow_abort_makes_zero_live_calls(tmp_path: Path) -> None:
    transport = MockHttpTransport()
    adapter = _build_http_adapter(transport)
    engine = SpecTxEngine(
        registry=_build_registry(),
        wal=WriteAheadLog(tmp_path / "wal.sqlite"),
        http_adapter=adapter,
    )

    plan = ExecutionPlan(
        tx_id="tx-http-abort",
        steps=[
            PlanStep(
                step_id="s1",
                tool="charge_payment",
                args={"amount": 9999, "req_id": "pay-over-limit"},
            )
        ],
        post_conditions=[
            PostCondition(
                name="payout_cap",
                adapter="http",
                predicate=lambda staged: sum(r.payload.get("amount", 0) for r in staged) <= 500,
            )
        ],
    )

    outcome = engine.execute(plan)
    assert outcome.state is TxState.ABORTED
    assert len(transport.calls) == 0


def test_mid_commit_http_failure_compensates_and_discards_local_shadows(tmp_path: Path) -> None:
    db_path = tmp_path / "orders.duckdb"
    conn = duckdb.connect(str(db_path))
    conn.execute("CREATE TABLE orders (id VARCHAR, status VARCHAR);")
    conn.close()

    fs_dir = tmp_path / "artifacts"
    fs_dir.mkdir()

    transport = MockHttpTransport()
    transport.register_endpoint(
        "POST",
        "https://api.example.test/inventory/reserve",
        lambda payload, headers: {"reservation_id": "res-42", "sku": payload["sku"]},
    )

    def _fail_payment(payload: dict, headers: dict) -> dict:
        raise TimeoutError("payment gateway timed out")

    transport.register_endpoint("POST", "https://api.example.test/payments/charge", _fail_payment)
    transport.register_endpoint(
        "POST",
        "https://api.example.test/inventory/release",
        lambda payload, headers: {"released": payload["reservation_id"]},
    )

    wal = WriteAheadLog(tmp_path / "wal.sqlite")
    engine = SpecTxEngine(
        registry=_build_registry(),
        wal=wal,
        duckdb_sandbox=DuckDBShadowSandbox(db_path, shadow_root=tmp_path / "db-shadow"),
        fs_sandbox=FSShadowSandbox(fs_dir, shadow_root=tmp_path / "fs-shadow"),
        http_adapter=_build_http_adapter(transport),
    )

    plan = ExecutionPlan(
        tx_id="tx-saga-fail",
        steps=[
            PlanStep(
                step_id="db_insert",
                tool="sql_exec",
                args={"sql": "INSERT INTO orders VALUES ('ord-1', 'confirmed')"},
            ),
            PlanStep(
                step_id="write_receipt",
                tool="fs_write",
                args={"path": "ord-1.txt", "content": "confirmed"},
            ),
            PlanStep(
                step_id="reserve",
                tool="reserve_inventory",
                args={"sku": "WIDGET-1", "qty": 2, "req_id": "res-req-1"},
            ),
            PlanStep(
                step_id="charge",
                tool="charge_payment",
                args={"amount": 100, "req_id": "pay-req-1"},
            ),
        ],
    )

    outcome = engine.execute(plan)
    assert outcome.state is TxState.COMPENSATED
    assert outcome.recovery_report is not None
    assert outcome.recovery_report.compensated_steps == ["reserve"]

    # Compensation call was dispatched with deterministic idempotency key.
    release_calls = [c for c in transport.calls if c["url"].endswith("/inventory/release")]
    assert len(release_calls) == 1
    assert release_calls[0]["payload"] == {"reservation_id": "res-42", "sku": "WIDGET-1"}
    assert release_calls[0]["headers"]["Idempotency-Key"] == "comp:res-req-1"

    # Uncommitted DB and FS shadows never touched production.
    check_conn = duckdb.connect(str(db_path))
    assert check_conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
    check_conn.close()
    assert not (fs_dir / "ord-1.txt").exists()


def test_simulated_mid_commit_crash_and_recovery_daemon(tmp_path: Path) -> None:
    wal_path = tmp_path / "durable-wal.sqlite"
    transport = MockHttpTransport()
    transport.register_endpoint(
        "POST",
        "https://api.example.test/inventory/reserve",
        lambda payload, headers: {"reservation_id": "res-crash-1"},
    )
    transport.register_endpoint(
        "POST",
        "https://api.example.test/payments/charge",
        lambda payload, headers: {"charge_id": "ch-crash-1"},
    )
    transport.register_endpoint(
        "POST",
        "https://api.example.test/inventory/release",
        lambda payload, headers: {"released": payload["reservation_id"]},
    )

    reg = _build_registry()
    engine = SpecTxEngine(
        registry=reg,
        wal=WriteAheadLog(wal_path),
        http_adapter=_build_http_adapter(transport),
    )

    plan = ExecutionPlan(
        tx_id="tx-crash-mid-commit",
        steps=[
            PlanStep(
                step_id="s_reserve",
                tool="reserve_inventory",
                args={"sku": "SKU-9", "qty": 1, "req_id": "k-res-9"},
            ),
            PlanStep(
                step_id="s_charge",
                tool="charge_payment",
                args={"amount": 250, "req_id": "k-pay-9"},
            ),
        ],
    )

    def _crash_before_charge(step: PlanStep) -> None:
        if step.step_id == "s_charge":
            raise SimulatedCrashError("SIGKILL injected mid-commit")

    with pytest.raises(SimulatedCrashError):
        engine.execute(plan, on_before_step_commit=_crash_before_charge)

    # Simulate fresh process restart opening the durable WAL from disk.
    restarted_wal = WriteAheadLog(wal_path)
    tx_record = restarted_wal.get_transaction("tx-crash-mid-commit")
    assert tx_record is not None
    assert tx_record.state is TxState.COMMITTING

    steps_before = restarted_wal.get_steps("tx-crash-mid-commit")
    assert [s.state for s in steps_before] == [StepState.COMMITTED, StepState.STAGED]

    restarted_engine = SpecTxEngine(
        registry=_build_registry(),
        wal=restarted_wal,
        http_adapter=_build_http_adapter(transport),
    )
    daemon = restarted_engine.build_recovery_daemon()
    reports = daemon.recover_all()

    assert len(reports) == 1
    rep = reports[0]
    assert rep.tx_id == "tx-crash-mid-commit"
    assert rep.initial_state is TxState.COMMITTING
    assert rep.final_state is TxState.COMPENSATED
    assert rep.compensated_steps == ["s_reserve"]
    assert rep.failed_compensations == []
    assert rep.unrecoverable_residue == []
    assert rep.recovery_latency_ms >= 0.0

    # WAL reflects terminal COMPENSATED state.
    assert restarted_wal.get_transaction("tx-crash-mid-commit").state is TxState.COMPENSATED
    steps_after = restarted_wal.get_steps("tx-crash-mid-commit")
    assert steps_after[0].state is StepState.COMPENSATED
    assert steps_after[1].state is StepState.STAGED

    # Second recovery pass is a clean no-op (idempotent).
    calls_before = len(transport.calls)
    assert daemon.recover_all() == []
    assert len(transport.calls) == calls_before


def test_end_to_end_multi_adapter_commit(tmp_path: Path) -> None:
    db_path = tmp_path / "app.duckdb"
    conn = duckdb.connect(str(db_path))
    conn.execute("CREATE TABLE orders (id VARCHAR, amount INTEGER);")
    conn.close()

    fs_dir = tmp_path / "workspace"
    fs_dir.mkdir()

    transport = MockHttpTransport()
    transport.register_endpoint(
        "POST",
        "https://api.example.test/inventory/reserve",
        lambda payload, headers: {"reservation_id": "res-ok-1"},
    )
    transport.register_endpoint(
        "POST",
        "https://api.example.test/payments/charge",
        lambda payload, headers: {"charge_id": "ch-ok-1"},
    )

    engine = SpecTxEngine(
        registry=_build_registry(),
        wal=WriteAheadLog(tmp_path / "wal.sqlite"),
        duckdb_sandbox=DuckDBShadowSandbox(db_path, shadow_root=tmp_path / "db-s"),
        fs_sandbox=FSShadowSandbox(fs_dir, shadow_root=tmp_path / "fs-s"),
        http_adapter=_build_http_adapter(transport),
    )

    plan = ExecutionPlan(
        tx_id="tx-e2e-ok",
        steps=[
            PlanStep(
                step_id="db_order",
                tool="sql_exec",
                args={"sql": "INSERT INTO orders VALUES ('ord-100', 75)"},
            ),
            PlanStep(
                step_id="fs_receipt",
                tool="fs_write",
                args={"path": "receipts/ord-100.txt", "content": "order=ord-100 amount=75\n"},
            ),
            PlanStep(
                step_id="http_reserve",
                tool="reserve_inventory",
                args={"sku": "BOOK-1", "qty": 1, "req_id": "r-100"},
            ),
            PlanStep(
                step_id="http_charge",
                tool="charge_payment",
                args={"amount": 75, "req_id": "p-100"},
            ),
        ],
        post_conditions=[
            PostCondition(
                name="order_inserted",
                adapter="duckdb",
                query="SELECT SUM(amount) FROM orders",
                predicate=lambda v: v == 75,
            ),
            PostCondition(
                name="receipt_written",
                adapter="fs",
                path="receipts/ord-100.txt",
                predicate=lambda txt: txt is not None and "ord-100" in txt,
            ),
            PostCondition(
                name="two_http_staged",
                adapter="http",
                predicate=lambda reqs: len(reqs) == 2,
            ),
        ],
    )

    outcome = engine.execute(plan)
    assert outcome.state is TxState.COMMITTED
    assert len(outcome.verification_results) == 3
    assert all(r.passed for r in outcome.verification_results)

    verify_conn = duckdb.connect(str(db_path))
    assert verify_conn.execute("SELECT id, amount FROM orders").fetchall() == [("ord-100", 75)]
    verify_conn.close()
    assert (fs_dir / "receipts/ord-100.txt").exists()
    assert len(transport.calls) == 2
