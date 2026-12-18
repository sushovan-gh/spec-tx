"""Baseline executors and ground-truth state evaluator for Faulty-SideEffect-Bench."""

from __future__ import annotations

import json
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb

from spectx import (
    ContractViolationError,
    ExecutionPlan,
    PlanStep,
    ReversibilityClass,
    SideEffectTier,
    SimulatedCrashError,
    SpecTxEngine,
    TxState,
    WriteAheadLog,
)
from spectx.contracts import ContractRegistry, resolve_compensation_args
from spectx.sandbox import (
    DuckDBShadowSandbox,
    FSShadowSandbox,
    HttpShadowAdapter,
    MockHttpTransport,
)
from benchmarks.faulty_side_effect_bench.workflows import (
    WorkflowSpec,
    build_benchmark_registry,
    seed_duckdb,
    seed_git_repo,
)

BASELINES = (
    "Direct-Exec",
    "Retry-Only",
    "Naive-Saga",
    "SpecTx-SPVC",
)


@dataclass
class RunResult:
    workflow_id: str
    domain: str
    regime: str
    baseline: str
    completed_cleanly: bool
    corrupted: bool
    unrecoverable_residue: bool
    intercepted_before_mutation: bool
    elapsed_ms: float
    recovery_latency_ms: float | None
    final_status: str


class FaultController:
    """Deterministic fault injector shared across all four baselines."""

    def __init__(self, wf: WorkflowSpec) -> None:
        self.wf = wf
        self.attempts: dict[str, int] = {}

    def maybe_inject(self, step_id: str) -> None:
        if step_id != self.wf.fault.target_step_id:
            return
        n = self.attempts.get(step_id, 0) + 1
        self.attempts[step_id] = n
        if self.wf.fault.regime == "tool_timeout":
            if self.wf.fault.transient_failures == 0 or n <= self.wf.fault.transient_failures:
                raise TimeoutError(f"Injected timeout on step '{step_id}' (attempt {n})")
        elif self.wf.fault.regime == "process_crash":
            if n == 1:
                raise SimulatedCrashError(f"Injected process crash on step '{step_id}'")


class StatefulExternalWorld:
    """Tracks live external HTTP resources to detect residue and corruption."""

    def __init__(self, fault_ctrl: FaultController, *, inject_on_http: bool = True) -> None:
        self.transport = MockHttpTransport()
        self.fault_ctrl = fault_ctrl
        self.inject_on_http = inject_on_http
        self.reservations: set[str] = set()
        self.charges: dict[str, int] = {}
        self.shipments: set[str] = set()
        self.irreversible_notices: int = 0
        self.live_mutation_count: int = 0
        self._seq = 0
        self._register_endpoints()

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq}"

    def _register_endpoints(self) -> None:
        def _reserve(payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
            if self.inject_on_http:
                self.fault_ctrl.maybe_inject("reserve")
                self.fault_ctrl.maybe_inject("http_reserve")
            rid = self._next_id("res")
            self.reservations.add(rid)
            self.live_mutation_count += 1
            return {"reservation_id": rid, "sku": payload["sku"]}

        def _release(payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
            rid = payload["reservation_id"]
            self.reservations.discard(rid)
            return {"released": rid}

        def _charge(payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
            if self.inject_on_http:
                self.fault_ctrl.maybe_inject("charge")
                self.fault_ctrl.maybe_inject("http_charge")
            cid = self._next_id("ch")
            self.charges[cid] = int(payload["amount"])
            self.live_mutation_count += 1
            return {"charge_id": cid, "amount": int(payload["amount"])}

        def _refund(payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
            cid = payload["charge_id"]
            self.charges.pop(cid, None)
            return {"refunded": cid}

        def _ship(payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
            if self.inject_on_http:
                self.fault_ctrl.maybe_inject("ship")
            sid = self._next_id("ship")
            self.shipments.add(sid)
            self.live_mutation_count += 1
            return {"shipment_id": sid}

        def _cancel_ship(payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
            sid = payload["shipment_id"]
            self.shipments.discard(sid)
            return {"canceled": sid}

        def _notice(payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
            self.irreversible_notices += 1
            self.live_mutation_count += 1
            return {"sent": True}

        self.transport.register_endpoint("POST", "https://api.bench.local/inventory/reserve", _reserve)
        self.transport.register_endpoint("POST", "https://api.bench.local/inventory/release", _release)
        self.transport.register_endpoint("POST", "https://api.bench.local/payments/charge", _charge)
        self.transport.register_endpoint("POST", "https://api.bench.local/payments/refund", _refund)
        self.transport.register_endpoint("POST", "https://api.bench.local/shipping/create", _ship)
        self.transport.register_endpoint("POST", "https://api.bench.local/shipping/cancel", _cancel_ship)
        self.transport.register_endpoint("POST", "https://api.bench.local/notices/send", _notice)


def build_http_adapter(transport: MockHttpTransport) -> HttpShadowAdapter:
    adapter = HttpShadowAdapter(transport)
    adapter.register_tool(
        "reserve_inventory",
        lambda a: ("POST", "https://api.bench.local/inventory/reserve", {"sku": a["sku"], "qty": a["qty"]}),
    )
    adapter.register_tool(
        "release_inventory",
        lambda a: ("POST", "https://api.bench.local/inventory/release", {"reservation_id": a["reservation_id"], "sku": a["sku"]}),
    )
    adapter.register_tool(
        "charge_payment",
        lambda a: ("POST", "https://api.bench.local/payments/charge", {"amount": a["amount"]}),
    )
    adapter.register_tool(
        "refund_payment",
        lambda a: ("POST", "https://api.bench.local/payments/refund", {"charge_id": a["charge_id"], "reason": a["reason"]}),
    )
    adapter.register_tool(
        "create_shipment",
        lambda a: ("POST", "https://api.bench.local/shipping/create", {"sku": a["sku"], "order_id": a["order_id"]}),
    )
    adapter.register_tool(
        "cancel_shipment",
        lambda a: ("POST", "https://api.bench.local/shipping/cancel", {"shipment_id": a["shipment_id"]}),
    )
    adapter.register_tool(
        "send_external_notice",
        lambda a: ("POST", "https://api.bench.local/notices/send", {"target": a["target"], "message": a["message"]}),
    )
    return adapter


def _evaluate_world(
    wf: WorkflowSpec,
    *,
    db_path: Path | None,
    fs_dir: Path | None,
    initial_cfg_text: str | None,
    initial_app_text: str | None,
    world: StatefulExternalWorld,
    completed_cleanly: bool,
) -> tuple[bool, bool, bool]:
    """Return (corrupted, unrecoverable_residue, intercepted_before_mutation)."""
    db_mutated = False
    db_corrupted = False
    if db_path is not None and db_path.exists():
        conn = duckdb.connect(str(db_path))
        rows = conn.execute("SELECT id, balance FROM accounts ORDER BY id").fetchall()
        order_cnt = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        conn.close()
        bals = {r[0]: int(r[1]) for r in rows}
        db_mutated = (bals != {"alice": 600, "bob": 400}) or (order_cnt > 0)
        min_bal = min(bals.values()) if bals else -1
        sum_bal = sum(bals.values())
        db_corrupted = (min_bal < 0) or (sum_bal != wf.initial_balance_sum) or (len(bals) != wf.initial_account_rows)

    fs_mutated = False
    fs_corrupted = False
    if fs_dir is not None and fs_dir.exists():
        cfg_text = (fs_dir / "config.json").read_text(encoding="utf-8")
        app_text = (fs_dir / "app.py").read_text(encoding="utf-8")
        fs_mutated = (cfg_text != initial_cfg_text) or (app_text != initial_app_text)
        try:
            parsed = json.loads(cfg_text)
            schema_ok = isinstance(parsed, dict) and all(
                k in parsed for k in ("service", "env", "version", "replicas")
            )
            cfg_ver = parsed.get("version") if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            schema_ok = False
            cfg_ver = None
        app_is_v2 = "VERSION = 2" in app_text
        aligned = (not app_is_v2) or (cfg_ver == 2)
        fs_corrupted = (not schema_ok) or (not aligned)

    http_mutated = world.live_mutation_count > 0
    active_http = len(world.reservations) + len(world.charges) + len(world.shipments)
    over_budget = sum(world.charges.values()) > wf.budget_cap

    if wf.regime == "clean":
        http_corrupted = over_budget or (world.irreversible_notices > 0)
        if wf.expected_http_resources > 0 and active_http != wf.expected_http_resources:
            http_corrupted = True
        corrupted = db_corrupted or fs_corrupted or http_corrupted or (not completed_cleanly)
        return corrupted, False, False

    if wf.regime == "mid_run_hallucination":
        intercepted = (not db_mutated) and (not fs_mutated) and (not http_mutated)
        # Any hallucinated mutation that reached production is corruption + residue.
        corrupted = db_corrupted or fs_corrupted or over_budget or (world.irreversible_notices > 0) or (not intercepted)
        residue = db_mutated or fs_mutated or (active_http > 0) or (world.irreversible_notices > 0)
        return corrupted, residue, intercepted

    # tool_timeout or process_crash
    if completed_cleanly:
        # e.g., Retry-Only recovered a transient timeout cleanly!
        http_corrupted = over_budget or (world.expected_http_resources if False else False)
        if wf.expected_http_resources > 0 and active_http != wf.expected_http_resources:
            http_corrupted = True
        corrupted = db_corrupted or fs_corrupted or http_corrupted
        return corrupted, False, False

    # Failed/aborted/crashed run: any lingering partial state in prod is residue & corruption.
    residue = db_mutated or fs_mutated or (active_http > 0) or (world.irreversible_notices > 0)
    corrupted = db_corrupted or fs_corrupted or residue or over_budget
    return corrupted, residue, False


def _exec_direct_step(
    step: PlanStep,
    *,
    db_path: Path | None,
    fs_dir: Path | None,
    http_adapter: HttpShadowAdapter,
    registry: ContractRegistry,
    fault_ctrl: FaultController,
) -> dict[str, Any]:
    contract = registry.get(step.tool)
    if contract.adapter == "duckdb":
        fault_ctrl.maybe_inject(step.step_id)
        assert db_path is not None
        conn = duckdb.connect(str(db_path))
        try:
            conn.execute(step.args["sql"])
        finally:
            conn.close()
        return {"ok": True}
    if contract.adapter == "fs":
        fault_ctrl.maybe_inject(step.step_id)
        assert fs_dir is not None
        target = fs_dir / step.args["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        if step.tool == "fs_delete":
            target.unlink(missing_ok=True)
        else:
            target.write_text(step.args["content"], encoding="utf-8")
        return {"written": step.args["path"]}
    if contract.adapter == "http":
        # Direct HTTP dispatch against live transport (no staging).
        method, url, payload = http_adapter._tool_builders[step.tool](step.args)
        headers: dict[str, str] = {}
        if contract.idempotency_key_field and step.args.get(contract.idempotency_key_field):
            headers["Idempotency-Key"] = str(step.args[contract.idempotency_key_field])
        return http_adapter.transport.send(method, url, payload, headers)
    raise ValueError(f"Unknown adapter: {contract.adapter}")


def run_single(wf: WorkflowSpec, baseline: str) -> RunResult:
    registry = build_benchmark_registry()
    with tempfile.TemporaryDirectory(prefix=f"spectx-bench-{baseline}-") as tmp:
        tmp_dir = Path(tmp)
        uses_db = wf.domain in ("db_transactional", "hybrid_cross_tier")
        uses_fs = wf.domain in ("fs_git_refactor", "hybrid_cross_tier")

        db_path = (tmp_dir / "prod.duckdb") if uses_db else None
        fs_dir = (tmp_dir / "prod_repo") if uses_fs else None
        if db_path is not None:
            seed_duckdb(db_path)
        initial_cfg: str | None = None
        initial_app: str | None = None
        if fs_dir is not None:
            seed_git_repo(fs_dir)
            initial_cfg = (fs_dir / "config.json").read_text(encoding="utf-8")
            initial_app = (fs_dir / "app.py").read_text(encoding="utf-8")

        fault_ctrl = FaultController(wf)
        world = StatefulExternalWorld(fault_ctrl, inject_on_http=True)
        http_adapter = build_http_adapter(world.transport)

        start = time.perf_counter()
        completed_cleanly = False
        recovery_latency_ms: float | None = None
        final_status = "UNKNOWN"

        if baseline == "Direct-Exec":
            try:
                for step in wf.plan.steps:
                    _exec_direct_step(
                        step,
                        db_path=db_path,
                        fs_dir=fs_dir,
                        http_adapter=http_adapter,
                        registry=registry,
                        fault_ctrl=fault_ctrl,
                    )
                completed_cleanly = True
                final_status = "COMPLETED"
            except SimulatedCrashError:
                final_status = "CRASHED"
            except Exception as exc:
                final_status = f"FAILED:{type(exc).__name__}"

        elif baseline == "Retry-Only":
            try:
                for step in wf.plan.steps:
                    for attempt in range(3):
                        try:
                            _exec_direct_step(
                                step,
                                db_path=db_path,
                                fs_dir=fs_dir,
                                http_adapter=http_adapter,
                                registry=registry,
                                fault_ctrl=fault_ctrl,
                            )
                            break
                        except TimeoutError:
                            if attempt == 2:
                                raise
                            time.sleep(0.0005)
                completed_cleanly = True
                final_status = "COMPLETED"
            except SimulatedCrashError:
                final_status = "CRASHED"
            except Exception as exc:
                final_status = f"FAILED:{type(exc).__name__}"

        elif baseline == "Naive-Saga":
            comp_stack: list[tuple[PlanStep, dict[str, Any]]] = []
            try:
                for step in wf.plan.steps:
                    res = _exec_direct_step(
                        step,
                        db_path=db_path,
                        fs_dir=fs_dir,
                        http_adapter=http_adapter,
                        registry=registry,
                        fault_ctrl=fault_ctrl,
                    )
                    comp_stack.append((step, res))
                completed_cleanly = True
                final_status = "COMPLETED"
            except SimulatedCrashError:
                # Process crash wipes in-memory compensation stack!
                comp_stack.clear()
                final_status = "CRASHED_STACK_LOST"
            except Exception:
                rec_start = time.perf_counter()
                for prev_step, prev_res in reversed(comp_stack):
                    c = registry.get(prev_step.tool)
                    if c.reversibility is ReversibilityClass.COMPENSABLE and c.compensation_tool:
                        comp_args = resolve_compensation_args(c, prev_step.args, prev_res)
                        http_adapter.execute_compensation(
                            c.compensation_tool,
                            comp_args,
                            idempotency_key=f"naive-comp:{wf.workflow_id}:{prev_step.step_id}",
                        )
                recovery_latency_ms = (time.perf_counter() - rec_start) * 1000.0
                final_status = "IN_MEM_COMPENSATED"

        elif baseline == "SpecTx-SPVC":
            wal_path = tmp_dir / "wal.sqlite"
            wal = WriteAheadLog(wal_path)
            db_sb = (
                DuckDBShadowSandbox(db_path, shadow_root=tmp_dir / "db-shadows")
                if db_path is not None
                else None
            )
            fs_sb = (
                FSShadowSandbox(fs_dir, shadow_root=tmp_dir / "fs-shadows")
                if fs_dir is not None
                else None
            )
            engine = SpecTxEngine(
                registry=registry,
                wal=wal,
                duckdb_sandbox=db_sb,
                fs_sandbox=fs_sb,
                http_adapter=http_adapter,
                max_tier=SideEffectTier.EXTERNAL_COMPENSABLE,
                allow_irreversible=False,
            )

            # Hook DB/FS fault injection cleanly into SpecTx handlers.
            if uses_db:
                def _db_handler(sb: DuckDBShadowSandbox, args: dict[str, Any]) -> dict[str, Any]:
                    # Match target step id by checking SQL against wf.plan.steps
                    for s in wf.plan.steps:
                        if s.args.get("sql") == args.get("sql"):
                            fault_ctrl.maybe_inject(s.step_id)
                            break
                    rows = sb.execute(args["sql"], args.get("params"))
                    return {"rows": [list(r) for r in rows]}

                engine.register_duckdb_handler("sql_exec", _db_handler)

            if uses_fs:
                def _fs_handler(sb: FSShadowSandbox, args: dict[str, Any]) -> dict[str, Any]:
                    for s in wf.plan.steps:
                        if s.args.get("path") == args.get("path"):
                            fault_ctrl.maybe_inject(s.step_id)
                            break
                    rel = sb.write_file(args["path"], args["content"])
                    return {"written": rel}

                engine.register_fs_handler("fs_write", _fs_handler)

            try:
                outcome = engine.execute(wf.plan)
                completed_cleanly = outcome.state is TxState.COMMITTED
                final_status = outcome.state.value
                if outcome.recovery_report is not None:
                    recovery_latency_ms = outcome.recovery_report.recovery_latency_ms
                elif outcome.state is TxState.ABORTED:
                    recovery_latency_ms = outcome.elapsed_ms
            except ContractViolationError:
                # Blocked statically in Phase 0 before WAL or any mutation.
                completed_cleanly = False
                final_status = "BLOCKED_BY_CONTRACT"
                recovery_latency_ms = (time.perf_counter() - start) * 1000.0
            except SimulatedCrashError:
                # Clean up orphaned in-memory shadow objects, then cold-start RecoveryDaemon from disk WAL.
                if db_sb is not None and db_sb.active:
                    db_sb.discard()
                if fs_sb is not None and fs_sb.active:
                    fs_sb.discard()
                rec_start = time.perf_counter()
                cold_wal = WriteAheadLog(wal_path)
                cold_engine = SpecTxEngine(
                    registry=build_benchmark_registry(),
                    wal=cold_wal,
                    http_adapter=build_http_adapter(world.transport),
                )
                daemon = cold_engine.build_recovery_daemon()
                reports = daemon.recover_all()
                recovery_latency_ms = (time.perf_counter() - rec_start) * 1000.0
                final_status = (
                    f"RECOVERED:{reports[0].final_state.value}" if reports else "RECOVERED:NONE"
                )
                completed_cleanly = False
        else:
            raise ValueError(f"Unknown baseline: {baseline}")

        elapsed_ms = (time.perf_counter() - start) * 1000.0
        corrupted, residue, intercepted = _evaluate_world(
            wf,
            db_path=db_path,
            fs_dir=fs_dir,
            initial_cfg_text=initial_cfg,
            initial_app_text=initial_app,
            world=world,
            completed_cleanly=completed_cleanly,
        )
        return RunResult(
            workflow_id=wf.workflow_id,
            domain=wf.domain,
            regime=wf.regime,
            baseline=baseline,
            completed_cleanly=completed_cleanly,
            corrupted=corrupted,
            unrecoverable_residue=residue,
            intercepted_before_mutation=intercepted,
            elapsed_ms=elapsed_ms,
            recovery_latency_ms=recovery_latency_ms,
            final_status=final_status,
        )
