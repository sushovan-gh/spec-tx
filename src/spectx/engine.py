"""Speculative Prepare-Verify-Commit (SPVC) transaction coordinator."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable

from spectx.contracts import (
    ContractRegistry,
    ExecutionPlan,
    PlanStep,
    SideEffectTier,
    ToolContract,
    VerificationResult,
)
from spectx.sandbox.duckdb_shadow import DuckDBShadowSandbox
from spectx.sandbox.fs_shadow import FSShadowSandbox
from spectx.sandbox.http_shadow import HttpShadowAdapter
from spectx.wal import (
    RecoveryDaemon,
    RecoveryReport,
    StepState,
    TxState,
    WriteAheadLog,
)


class SimulatedCrashError(BaseException):
    """Test/benchmark fault that mimics an abrupt process crash mid-commit.

    Inherits from BaseException so it bypasses normal rollback handlers and
    leaves the WAL in its exact pre-crash durable state for RecoveryDaemon.
    """


@dataclass
class TxOutcome:
    tx_id: str
    state: TxState
    step_results: dict[str, Any] = field(default_factory=dict)
    verification_results: list[VerificationResult] = field(default_factory=list)
    recovery_report: RecoveryReport | None = None
    error: str | None = None
    elapsed_ms: float = 0.0

    @property
    def failed_conditions(self) -> list[VerificationResult]:
        return [r for r in self.verification_results if not r.passed]


DuckDBHandler = Callable[[DuckDBShadowSandbox, dict[str, Any]], dict[str, Any]]
FSHandler = Callable[[FSShadowSandbox, dict[str, Any]], dict[str, Any]]


class SpecTxEngine:
    """Coordinates SPVC execution across shadow sandboxes, contracts, and WAL."""

    def __init__(
        self,
        *,
        registry: ContractRegistry,
        wal: WriteAheadLog,
        duckdb_sandbox: DuckDBShadowSandbox | None = None,
        fs_sandbox: FSShadowSandbox | None = None,
        http_adapter: HttpShadowAdapter | None = None,
        max_tier: SideEffectTier = SideEffectTier.EXTERNAL_COMPENSABLE,
        allow_irreversible: bool = False,
        require_idempotency_keys: bool = True,
    ) -> None:
        self.registry = registry
        self.wal = wal
        self.duckdb_sandbox = duckdb_sandbox
        self.fs_sandbox = fs_sandbox
        self.http_adapter = http_adapter
        self.max_tier = max_tier
        self.allow_irreversible = allow_irreversible
        self.require_idempotency_keys = require_idempotency_keys

        self._duckdb_handlers: dict[str, DuckDBHandler] = {}
        self._fs_handlers: dict[str, FSHandler] = {}

    def register_duckdb_handler(self, tool_name: str, handler: DuckDBHandler) -> None:
        self._duckdb_handlers[tool_name] = handler

    def register_fs_handler(self, tool_name: str, handler: FSHandler) -> None:
        self._fs_handlers[tool_name] = handler

    def build_recovery_daemon(self) -> RecoveryDaemon:
        def _dispatch_comp(
            comp_tool: str, comp_args: dict[str, Any], comp_key: str | None
        ) -> Any:
            if self.http_adapter is None:
                raise RuntimeError(
                    f"Cannot execute compensation '{comp_tool}': no HttpShadowAdapter configured"
                )
            return self.http_adapter.execute_compensation(
                comp_tool, comp_args, idempotency_key=comp_key
            )

        return RecoveryDaemon(
            wal=self.wal,
            registry=self.registry,
            compensation_dispatcher=_dispatch_comp,
        )

    def execute(
        self,
        plan: ExecutionPlan,
        *,
        on_before_step_commit: Callable[[PlanStep], None] | None = None,
        on_before_adapter_commit: Callable[[str], None] | None = None,
    ) -> TxOutcome:
        start = time.perf_counter()

        # Phase 0: Static contract & tier policy validation before any state change.
        contracts = self.registry.validate_plan(
            plan,
            max_tier=self.max_tier,
            allow_irreversible=self.allow_irreversible,
            require_idempotency_keys=self.require_idempotency_keys,
        )
        step_contracts = list(zip(plan.steps, contracts))
        used_adapters = {c.adapter for c in contracts}

        self.wal.begin_transaction(plan)
        step_results: dict[str, Any] = {}
        verification_results: list[VerificationResult] = []

        duckdb_active = False
        fs_active = False
        http_active = False

        try:
            # Phase 1: Speculative Prepare in isolated copy-on-write shadow sandboxes.
            if "duckdb" in used_adapters:
                if self.duckdb_sandbox is None:
                    raise RuntimeError("Plan uses duckdb adapter but none is configured")
                self.duckdb_sandbox.begin(plan.tx_id)
                duckdb_active = True

            if "fs" in used_adapters:
                if self.fs_sandbox is None:
                    raise RuntimeError("Plan uses fs adapter but none is configured")
                self.fs_sandbox.begin(plan.tx_id)
                fs_active = True

            if "http" in used_adapters:
                if self.http_adapter is None:
                    raise RuntimeError("Plan uses http adapter but none is configured")
                self.http_adapter.begin()
                http_active = True

            for seq, (step, contract) in enumerate(step_contracts):
                idem_key = self._resolve_idempotency_key(step, contract)
                self.wal.record_step(
                    tx_id=plan.tx_id,
                    seq=seq,
                    step_id=step.step_id,
                    tool=step.tool,
                    adapter=contract.adapter,
                    reversibility=contract.reversibility,
                    compensation_tool=contract.compensation_tool,
                    idempotency_key=idem_key,
                    args=step.args,
                    state=StepState.STAGED,
                )
                step_results[step.step_id] = self._prepare_step(
                    step, contract, idem_key
                )

            # Phase 2: Pre-commit invariant verification against shadow state.
            self.wal.transition(plan.tx_id, TxState.VERIFYING)
            if duckdb_active and self.duckdb_sandbox is not None:
                verification_results.extend(
                    self.duckdb_sandbox.verify(plan.post_conditions)
                )
            if fs_active and self.fs_sandbox is not None:
                verification_results.extend(
                    self.fs_sandbox.verify(plan.post_conditions)
                )
            if http_active and self.http_adapter is not None:
                verification_results.extend(
                    self.http_adapter.verify(plan.post_conditions)
                )
            for cond in plan.post_conditions:
                if cond.adapter == "plan":
                    try:
                        passed = bool(cond.predicate(step_results))
                        detail = "plan predicate evaluated"
                    except Exception as exc:
                        passed = False
                        detail = f"verification error: {exc}"
                    verification_results.append(
                        VerificationResult(
                            name=cond.name,
                            adapter="plan",
                            passed=passed,
                            detail=detail,
                        )
                    )

            failed = [r for r in verification_results if not r.passed]
            if failed:
                err_msg = "Post-condition failed: " + ", ".join(r.name for r in failed)
                self.wal.transition(plan.tx_id, TxState.ABORTING, error=err_msg)
                self._discard_all(duckdb_active, fs_active, http_active)
                self.wal.transition(plan.tx_id, TxState.ABORTED)
                return TxOutcome(
                    tx_id=plan.tx_id,
                    state=TxState.ABORTED,
                    step_results=step_results,
                    verification_results=verification_results,
                    error=err_msg,
                    elapsed_ms=(time.perf_counter() - start) * 1000.0,
                )

        except Exception as exc:
            err_msg = f"Speculative prepare failed: {exc}"
            self.wal.transition(plan.tx_id, TxState.ABORTING, error=err_msg)
            self._discard_all(duckdb_active, fs_active, http_active)
            self.wal.transition(plan.tx_id, TxState.ABORTED)
            return TxOutcome(
                tx_id=plan.tx_id,
                state=TxState.ABORTED,
                step_results=step_results,
                verification_results=verification_results,
                error=err_msg,
                elapsed_ms=(time.perf_counter() - start) * 1000.0,
            )

        # Phase 3: Durable WAL-backed Commit.
        self.wal.transition(plan.tx_id, TxState.COMMITTING)
        try:
            # 3a. Dispatch staged external HTTP steps first so any failure
            # prevents local DB/FS shadows from ever touching production.
            if http_active and self.http_adapter is not None:
                for seq, (step, contract) in enumerate(step_contracts):
                    if contract.adapter != "http":
                        continue
                    if on_before_step_commit is not None:
                        on_before_step_commit(step)
                    self.wal.update_step(plan.tx_id, seq, StepState.DISPATCHED)
                    try:
                        live_resp = self.http_adapter.dispatch_staged(step.step_id)
                    except Exception:
                        self.wal.update_step(plan.tx_id, seq, StepState.FAILED)
                        raise
                    step_results[step.step_id] = live_resp
                    self.wal.update_step(
                        plan.tx_id, seq, StepState.COMMITTED, result=live_resp
                    )
                self.http_adapter.discard()
                http_active = False

            # 3b. Atomic DuckDB shadow swap.
            if duckdb_active and self.duckdb_sandbox is not None:
                if on_before_adapter_commit is not None:
                    on_before_adapter_commit("duckdb")
                self.duckdb_sandbox.commit()
                duckdb_active = False
                for seq, (step, contract) in enumerate(step_contracts):
                    if contract.adapter == "duckdb":
                        self.wal.update_step(
                            plan.tx_id,
                            seq,
                            StepState.COMMITTED,
                            result=step_results.get(step.step_id),
                        )

            # 3c. Atomic filesystem / git-worktree shadow apply.
            if fs_active and self.fs_sandbox is not None:
                if on_before_adapter_commit is not None:
                    on_before_adapter_commit("fs")
                diff = self.fs_sandbox.commit()
                fs_active = False
                for seq, (step, contract) in enumerate(step_contracts):
                    if contract.adapter == "fs":
                        self.wal.update_step(
                            plan.tx_id,
                            seq,
                            StepState.COMMITTED,
                            result={
                                "created": diff.created,
                                "modified": diff.modified,
                                "deleted": diff.deleted,
                            },
                        )

            self.wal.transition(plan.tx_id, TxState.COMMITTED)
            return TxOutcome(
                tx_id=plan.tx_id,
                state=TxState.COMMITTED,
                step_results=step_results,
                verification_results=verification_results,
                elapsed_ms=(time.perf_counter() - start) * 1000.0,
            )

        except Exception as exc:
            # Non-crash commit failure: discard uncommitted shadows and run saga compensation.
            self._discard_all(duckdb_active, fs_active, http_active)
            err_msg = f"Commit failed: {exc}"
            self.wal.transition(plan.tx_id, TxState.COMPENSATING, error=err_msg)
            daemon = self.build_recovery_daemon()
            report = daemon.recover_transaction(plan.tx_id)
            return TxOutcome(
                tx_id=plan.tx_id,
                state=report.final_state,
                step_results=step_results,
                verification_results=verification_results,
                recovery_report=report,
                error=err_msg,
                elapsed_ms=(time.perf_counter() - start) * 1000.0,
            )

    def _resolve_idempotency_key(
        self, step: PlanStep, contract: ToolContract
    ) -> str | None:
        if step.idempotency_key:
            return step.idempotency_key
        if contract.idempotency_key_field:
            raw = step.args.get(contract.idempotency_key_field)
            if raw is not None:
                return str(raw)
        return None

    def _prepare_step(
        self, step: PlanStep, contract: ToolContract, idem_key: str | None
    ) -> dict[str, Any]:
        if contract.adapter == "duckdb":
            assert self.duckdb_sandbox is not None
            if step.tool in self._duckdb_handlers:
                return self._duckdb_handlers[step.tool](self.duckdb_sandbox, step.args)
            rows = self.duckdb_sandbox.execute(
                step.args["sql"], step.args.get("params")
            )
            return {"rows": [list(r) for r in rows]}

        if contract.adapter == "fs":
            assert self.fs_sandbox is not None
            if step.tool in self._fs_handlers:
                return self._fs_handlers[step.tool](self.fs_sandbox, step.args)
            op = step.args.get("op", step.tool)
            if op in ("write", "write_file", "fs_write"):
                rel = self.fs_sandbox.write_file(step.args["path"], step.args["content"])
                return {"written": rel}
            if op in ("delete", "delete_file", "fs_delete"):
                rel = self.fs_sandbox.delete_file(step.args["path"])
                return {"deleted": rel}
            if op in ("read", "read_file", "fs_read"):
                return {"content": self.fs_sandbox.read_file(step.args["path"])}
            raise ValueError(f"Unsupported default fs tool operation: {op}")

        if contract.adapter == "http":
            assert self.http_adapter is not None
            return self.http_adapter.stage(
                step_id=step.step_id,
                contract=contract,
                args=step.args,
                idempotency_key=idem_key,
            )

        raise ValueError(f"Unsupported adapter '{contract.adapter}'")

    def _discard_all(
        self, duckdb_active: bool, fs_active: bool, http_active: bool
    ) -> None:
        if duckdb_active and self.duckdb_sandbox is not None:
            self.duckdb_sandbox.discard()
        if fs_active and self.fs_sandbox is not None:
            self.fs_sandbox.discard()
        if http_active and self.http_adapter is not None:
            self.http_adapter.discard()
