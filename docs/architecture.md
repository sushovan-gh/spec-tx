# SpecTx Architecture Specification

## 1. Motivation & Threat Model

Tool-using agents increasingly execute multi-step workflows spanning relational stores, code repositories, and external REST/SaaS APIs. Standard agent runtimes dispatch each tool call eagerly against production state. Under realistic operational faults—**mid-run hallucinations** (bad SQL predicates, wrong file paths, malformed payloads), **tool timeouts**, and **abrupt process crashes**—eager execution produces silent production corruption and unrecoverable partial side effects.

SpecTx treats an agent's multi-tool workflow as a **speculative transaction** governed by three principles:

1. **No production mutation before verification** for shadowable local state (databases, filesystems) and staged external requests.
2. **Explicit typed reversibility contracts** declaring whether every tool is `reversible`, `compensable`, or `irreversible`, along with its blast-radius tier and compensation binding.
3. **Durable WAL-backed commit and crash recovery** guaranteeing that partial external commits are deterministically compensated in reverse order after failures or crashes.

---

## 2. Speculative Prepare-Verify-Commit (SPVC) State Machine

Every execution plan `P = (tx_id, [s_0, ..., s_{k-1}], [v_0, ..., v_{m-1}])` transitions through a formal state machine persisted in SQLite WAL:

```
                 validate_plan() fails
   [INIT] ──────────────────────────────────► (Rejected before WAL)
     │
     ▼
  PREPARING ──(step error / crash)──► ABORTING ──► ABORTED
     │                                               ▲
     │ all steps staged in shadow                    │
     ▼                                               │
  VERIFYING ──(post-condition fails / crash)─────────┘
     │
     │ all post-conditions pass
     ▼
  COMMITTING ──(all steps & shadows committed)──► COMMITTED
     │
     │ commit error or crash recovery
     ▼
  COMPENSATING ──(all compensations succeed)──► COMPENSATED
     │
     └──(compensation error)──► COMPENSATION_FAILED
```

### Safety Invariants

- **Zero Production Corruption on Pre-Commit Abort**: Any fault or failed post-condition during `PREPARING` or `VERIFYING` discards all shadow sandboxes and staged HTTP buffers; production DB, filesystem, and external endpoints observe zero mutations.
- **Deterministic Commit Ordering**: External staged HTTP calls dispatch first with WAL step transitions (`STAGED -> DISPATCHED -> COMMITTED`) before local shadow DB/FS swaps, minimizing the window of cross-adapter divergence.
- **Idempotent Reverse-Order Recovery**: If a failure or crash interrupts `COMMITTING`, `RecoveryDaemon` replays `tx_steps` in descending `seq` order, invoking each committed/dispatched compensable step's `compensation_tool` with a deterministic compensation idempotency key (`comp:<idempotency_key>`).

---

## 3. Copy-on-Write Shadow Sandboxes

| Adapter | Shadow Mechanism | Commit Mechanism | Abort Mechanism |
| --- | --- | --- | --- |
| **DuckDB** (`DuckDBShadowSandbox`) | Checkpoint + snapshot copy into isolated temp directory (Postgres schema/branch clone planned for multi-tenant deployments) | Checkpoint shadow DB, copy to same-FS temp file, atomic `os.replace` into production path | Close connection and remove shadow directory |
| **Filesystem** (`FSShadowSandbox`) | Detached `git worktree add --detach` when production directory is a git repo (with dirty-file sync); isolated directory snapshot fallback otherwise (Linux `overlayfs` mount planned for large trees) | Compute structural diff (`created`, `modified`, `deleted`) and atomically replace changed files in production | `git worktree remove --force` and delete shadow parent |
| **HTTP** (`HttpShadowAdapter`) | Buffer `StagedHttpRequest` objects in memory; validate contract & idempotency key; return dry-run preview without hitting network | Dispatch staged requests sequentially with `Idempotency-Key` headers, logging each live response to WAL | Clear staging buffer (zero network traffic) |

---

## 4. Typed MCP Reversibility & Idempotency Manifest

Each tool registered with `ContractRegistry` carries a typed `ToolContract`:

- `name`: Unique tool identifier.
- `adapter`: Target adapter (`duckdb`, `fs`, `http`).
- `reversibility`:
  - `reversible`: Local state fully isolated by CoW shadow rollback.
  - `compensable`: External mutation that cannot be rolled back atomically but has a registered inverse `compensation_tool` and `compensation_arg_map`.
  - `irreversible`: External mutation with no inverse (blocked by default unless `allow_irreversible=True` and `max_tier=tier3_external_irreversible`).
- `side_effect_tier`: Ordered blast-radius ceiling:
  - `tier0_read_only` (rank 0)
  - `tier1_local_reversible` (rank 1)
  - `tier2_external_compensable` (rank 2)
  - `tier3_external_irreversible` (rank 3)
- `idempotent` & `idempotency_key_field`: Enforces idempotency keys on staged external mutations so retries and crash recovery never duplicate side effects.
- `compensation_tool` & `compensation_arg_map`: Declaratively maps compensation inputs from `args.<field>`, `result.<field>`, or `const:<value>`.

---

## 5. Durable WAL & Crash-Recovery Compensation Daemon

`WriteAheadLog` uses SQLite in `journal_mode=WAL` with `synchronous=FULL` so every transaction and step state transition is fsynced before returning.

On startup after a process crash, `RecoveryDaemon.recover_all()`:
1. Queries all non-terminal transactions (`PREPARING`, `VERIFYING`, `COMMITTING`, `ABORTING`, `COMPENSATING`).
2. Transitions pre-commit crashes (`PREPARING`, `VERIFYING`) directly to `ABORTED`.
3. For `COMMITTING` / `COMPENSATING` transactions, iterates `tx_steps` in reverse `seq` order:
   - Skips steps still in `STAGED` or already `COMPENSATED`.
   - Executes `compensation_tool` for `COMPENSABLE` steps and marks them `COMPENSATED`.
   - Records any committed `IRREVERSIBLE` steps in `RecoveryReport.unrecoverable_residue`.
4. Measures wall-clock `recovery_latency_ms` for benchmark reporting.

---

## 6. `Faulty-SideEffect-Bench` Evaluation Design (Planned Phase 2)

To evaluate SpecTx rigorously against eager execution and naive retry baselines, `Faulty-SideEffect-Bench` will consist of **120+ reproducible multi-step workflows** spanning database migrations, repository edits, and multi-endpoint HTTP sagas under three injected fault classes:

1. **Mid-Run Hallucinations**: Invalid SQL/schema mutations, invariant-violating ledger updates, or out-of-policy HTTP payloads injected mid-plan.
2. **Tool Timeouts & Transient API Failures**: Deterministic timeout/5xx injection during speculative prepare or mid-commit dispatch.
3. **Abrupt Process Crashes**: Hard termination (`SimulatedCrashError` / subprocess `SIGKILL`) mid-commit to validate WAL durability and `RecoveryDaemon` convergence.

### Primary Metrics

- **Production Corruption Rate (PCR)**: Fraction of fault-injected runs leaving production DB or filesystem state violating post-conditions.
- **Unrecoverable Residue Rate (URR)**: Fraction of aborted/crashed runs leaving uncompensated external side effects.
- **Recovery Latency (RL)**: Median and p95 wall-clock milliseconds from crash detection to terminal `COMPENSATED` / `ABORTED` state.
