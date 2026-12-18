"""Durable SQLite Write-Ahead Log and crash-recovery compensation daemon."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from spectx.contracts import (
    ContractRegistry,
    ExecutionPlan,
    ReversibilityClass,
    resolve_compensation_args,
)


class TxState(str, Enum):
    """Formal SPVC transaction lifecycle states."""

    PREPARING = "PREPARING"
    VERIFYING = "VERIFYING"
    COMMITTING = "COMMITTING"
    COMMITTED = "COMMITTED"
    ABORTING = "ABORTING"
    ABORTED = "ABORTED"
    COMPENSATING = "COMPENSATING"
    COMPENSATED = "COMPENSATED"
    COMPENSATION_FAILED = "COMPENSATION_FAILED"


TERMINAL_STATES: frozenset[TxState] = frozenset(
    {
        TxState.COMMITTED,
        TxState.ABORTED,
        TxState.COMPENSATED,
        TxState.COMPENSATION_FAILED,
    }
)


class StepState(str, Enum):
    """Lifecycle state of an individual step in the durable WAL."""

    STAGED = "STAGED"
    DISPATCHED = "DISPATCHED"
    COMMITTED = "COMMITTED"
    FAILED = "FAILED"
    COMPENSATED = "COMPENSATED"
    COMPENSATION_FAILED = "COMPENSATION_FAILED"


@dataclass(frozen=True)
class TxRecord:
    tx_id: str
    state: TxState
    plan_json: dict[str, Any]
    error: str | None
    created_at: float
    updated_at: float


@dataclass(frozen=True)
class StepRecord:
    tx_id: str
    seq: int
    step_id: str
    tool: str
    adapter: str
    reversibility: ReversibilityClass
    compensation_tool: str | None
    idempotency_key: str | None
    args: dict[str, Any]
    result: dict[str, Any] | None
    state: StepState
    updated_at: float


@dataclass
class RecoveryReport:
    tx_id: str
    initial_state: TxState
    final_state: TxState
    compensated_steps: list[str] = field(default_factory=list)
    failed_compensations: list[str] = field(default_factory=list)
    unrecoverable_residue: list[str] = field(default_factory=list)
    recovery_latency_ms: float = 0.0
    error: str | None = None


class WriteAheadLog:
    """Crash-durable SQLite WAL with FULL fsync semantics."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=FULL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS transactions (
                    tx_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    plan_json TEXT NOT NULL,
                    error TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tx_steps (
                    tx_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    step_id TEXT NOT NULL,
                    tool TEXT NOT NULL,
                    adapter TEXT NOT NULL,
                    reversibility TEXT NOT NULL,
                    compensation_tool TEXT,
                    idempotency_key TEXT,
                    args_json TEXT NOT NULL,
                    result_json TEXT,
                    state TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (tx_id, seq),
                    FOREIGN KEY (tx_id) REFERENCES transactions(tx_id)
                );
                """
            )

    def begin_transaction(self, plan: ExecutionPlan) -> None:
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO transactions (tx_id, state, plan_json, error, created_at, updated_at)
                VALUES (?, ?, ?, NULL, ?, ?)
                """,
                (
                    plan.tx_id,
                    TxState.PREPARING.value,
                    json.dumps(plan.to_serializable()),
                    now,
                    now,
                ),
            )

    def transition(
        self, tx_id: str, new_state: TxState, *, error: str | None = None
    ) -> None:
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE transactions
                SET state = ?, error = COALESCE(?, error), updated_at = ?
                WHERE tx_id = ?
                """,
                (new_state.value, error, now, tx_id),
            )

    def record_step(
        self,
        *,
        tx_id: str,
        seq: int,
        step_id: str,
        tool: str,
        adapter: str,
        reversibility: ReversibilityClass,
        compensation_tool: str | None,
        idempotency_key: str | None,
        args: dict[str, Any],
        state: StepState = StepState.STAGED,
        result: dict[str, Any] | None = None,
    ) -> None:
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO tx_steps (
                    tx_id, seq, step_id, tool, adapter, reversibility,
                    compensation_tool, idempotency_key, args_json, result_json,
                    state, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tx_id,
                    seq,
                    step_id,
                    tool,
                    adapter,
                    reversibility.value,
                    compensation_tool,
                    idempotency_key,
                    json.dumps(args),
                    json.dumps(result) if result is not None else None,
                    state.value,
                    now,
                ),
            )

    def update_step(
        self,
        tx_id: str,
        seq: int,
        state: StepState,
        *,
        result: dict[str, Any] | None = None,
    ) -> None:
        now = time.time()
        with self._connect() as conn:
            if result is not None:
                conn.execute(
                    """
                    UPDATE tx_steps
                    SET state = ?, result_json = ?, updated_at = ?
                    WHERE tx_id = ? AND seq = ?
                    """,
                    (state.value, json.dumps(result), now, tx_id, seq),
                )
            else:
                conn.execute(
                    """
                    UPDATE tx_steps
                    SET state = ?, updated_at = ?
                    WHERE tx_id = ? AND seq = ?
                    """,
                    (state.value, now, tx_id, seq),
                )

    def get_transaction(self, tx_id: str) -> TxRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM transactions WHERE tx_id = ?", (tx_id,)
            ).fetchone()
        if row is None:
            return None
        return TxRecord(
            tx_id=row["tx_id"],
            state=TxState(row["state"]),
            plan_json=json.loads(row["plan_json"]),
            error=row["error"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def get_steps(self, tx_id: str) -> list[StepRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tx_steps WHERE tx_id = ? ORDER BY seq ASC", (tx_id,)
            ).fetchall()
        return [
            StepRecord(
                tx_id=row["tx_id"],
                seq=row["seq"],
                step_id=row["step_id"],
                tool=row["tool"],
                adapter=row["adapter"],
                reversibility=ReversibilityClass(row["reversibility"]),
                compensation_tool=row["compensation_tool"],
                idempotency_key=row["idempotency_key"],
                args=json.loads(row["args_json"]),
                result=json.loads(row["result_json"]) if row["result_json"] else None,
                state=StepState(row["state"]),
                updated_at=row["updated_at"],
            )
            for row in rows
        ]

    def list_incomplete_transactions(self) -> list[TxRecord]:
        placeholders = ",".join("?" for _ in TERMINAL_STATES)
        terminal_vals = [s.value for s in TERMINAL_STATES]
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM transactions WHERE state NOT IN ({placeholders}) ORDER BY created_at ASC",
                terminal_vals,
            ).fetchall()
        return [
            TxRecord(
                tx_id=row["tx_id"],
                state=TxState(row["state"]),
                plan_json=json.loads(row["plan_json"]),
                error=row["error"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
            for row in rows
        ]


CompensationDispatcher = Callable[[str, dict[str, Any], str | None], Any]


class RecoveryDaemon:
    """Replays incomplete WAL records and executes reverse-order saga compensation."""

    def __init__(
        self,
        wal: WriteAheadLog,
        registry: ContractRegistry,
        compensation_dispatcher: CompensationDispatcher,
        *,
        reversible_rollback: Callable[[StepRecord], None] | None = None,
    ) -> None:
        self.wal = wal
        self.registry = registry
        self.compensation_dispatcher = compensation_dispatcher
        self.reversible_rollback = reversible_rollback

    def recover_all(self) -> list[RecoveryReport]:
        reports: list[RecoveryReport] = []
        for tx in self.wal.list_incomplete_transactions():
            reports.append(self.recover_transaction(tx.tx_id))
        return reports

    def recover_transaction(self, tx_id: str) -> RecoveryReport:
        start = time.perf_counter()
        tx = self.wal.get_transaction(tx_id)
        if tx is None:
            raise KeyError(f"Transaction '{tx_id}' not found in WAL")

        initial_state = tx.state
        if initial_state in TERMINAL_STATES:
            return RecoveryReport(
                tx_id=tx_id,
                initial_state=initial_state,
                final_state=initial_state,
                recovery_latency_ms=(time.perf_counter() - start) * 1000.0,
            )

        # Crashes before COMMITTING never touched production state.
        if initial_state in (TxState.PREPARING, TxState.VERIFYING):
            self.wal.transition(
                tx_id,
                TxState.ABORTED,
                error=tx.error or "Recovered pre-commit crash; shadow discarded",
            )
            return RecoveryReport(
                tx_id=tx_id,
                initial_state=initial_state,
                final_state=TxState.ABORTED,
                recovery_latency_ms=(time.perf_counter() - start) * 1000.0,
            )

        # COMMITTING / ABORTING / COMPENSATING require reverse-order compensation.
        self.wal.transition(tx_id, TxState.COMPENSATING)
        steps = self.wal.get_steps(tx_id)

        compensated: list[str] = []
        failed: list[str] = []
        residue: list[str] = []
        last_error: str | None = None

        for step in reversed(steps):
            if step.state not in (StepState.COMMITTED, StepState.DISPATCHED):
                continue

            if step.reversibility is ReversibilityClass.IRREVERSIBLE:
                residue.append(step.step_id)
                continue

            if step.reversibility is ReversibilityClass.REVERSIBLE:
                if self.reversible_rollback is not None:
                    try:
                        self.reversible_rollback(step)
                        self.wal.update_step(tx_id, step.seq, StepState.COMPENSATED)
                        compensated.append(step.step_id)
                    except Exception as exc:
                        self.wal.update_step(
                            tx_id, step.seq, StepState.COMPENSATION_FAILED
                        )
                        failed.append(step.step_id)
                        last_error = str(exc)
                continue

            # COMPENSABLE step
            contract = self.registry.get(step.tool)
            assert contract.compensation_tool is not None
            try:
                comp_args = resolve_compensation_args(
                    contract, step.args, step.result
                )
                comp_key = (
                    f"comp:{step.idempotency_key}"
                    if step.idempotency_key
                    else f"comp:{tx_id}:{step.step_id}"
                )
                self.compensation_dispatcher(
                    contract.compensation_tool, comp_args, comp_key
                )
                self.wal.update_step(tx_id, step.seq, StepState.COMPENSATED)
                compensated.append(step.step_id)
            except Exception as exc:
                self.wal.update_step(tx_id, step.seq, StepState.COMPENSATION_FAILED)
                failed.append(step.step_id)
                last_error = str(exc)

        if failed or residue:
            final_state = (
                TxState.COMPENSATION_FAILED if failed else TxState.COMPENSATED
            )
            err_msg = last_error
            if residue and not err_msg:
                err_msg = f"Unrecoverable irreversible steps: {', '.join(residue)}"
            self.wal.transition(tx_id, final_state, error=err_msg)
        else:
            final_state = TxState.COMPENSATED
            self.wal.transition(tx_id, final_state)

        elapsed_ms = (time.perf_counter() - start) * 1000.0
        return RecoveryReport(
            tx_id=tx_id,
            initial_state=initial_state,
            final_state=final_state,
            compensated_steps=compensated,
            failed_compensations=failed,
            unrecoverable_residue=residue,
            recovery_latency_ms=elapsed_ms,
            error=last_error,
        )
