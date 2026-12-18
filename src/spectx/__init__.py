"""SpecTx: Speculative Transaction Engine for side-effecting AI agents."""

from spectx.contracts import (
    ContractNotFoundError,
    ContractRegistry,
    ContractViolationError,
    ExecutionPlan,
    PlanStep,
    PostCondition,
    ReversibilityClass,
    SideEffectTier,
    ToolContract,
    VerificationResult,
)
from spectx.engine import SimulatedCrashError, SpecTxEngine, TxOutcome
from spectx.wal import (
    RecoveryDaemon,
    RecoveryReport,
    StepRecord,
    StepState,
    TxRecord,
    TxState,
    WriteAheadLog,
)

__all__ = [
    "ContractNotFoundError",
    "ContractRegistry",
    "ContractViolationError",
    "ExecutionPlan",
    "PlanStep",
    "PostCondition",
    "RecoveryDaemon",
    "RecoveryReport",
    "ReversibilityClass",
    "SideEffectTier",
    "SimulatedCrashError",
    "SpecTxEngine",
    "StepRecord",
    "StepState",
    "ToolContract",
    "TxOutcome",
    "TxRecord",
    "TxState",
    "VerificationResult",
    "WriteAheadLog",
]
