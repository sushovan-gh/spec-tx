# SpecTx: Speculative Transaction Engine for Side-Effecting Agents

**Author:** Sushovan Mandal, Independent Researcher

SpecTx is an open-source **Speculative Prepare-Verify-Commit (SPVC)** runtime for multi-tool, side-effecting agents. Instead of letting an agent mutate production databases, repositories, and external APIs directly—where a mid-run hallucination, tool timeout, or process crash leaves partial corruption—SpecTx executes multi-step plans inside isolated copy-on-write shadow sandboxes, verifies pre-commit invariants, and commits through a durable Write-Ahead Log (WAL) backed by a crash-recovery saga compensation daemon.

## Core Capabilities

1. **Speculative Prepare-Verify-Commit (SPVC) Runtime** (`spectx.engine`):
   - Validates every tool call against a typed reversibility/idempotency manifest before execution.
   - Executes multi-step plans in isolated shadow sandboxes without touching production state.
   - Evaluates declarative pre-commit post-conditions across database, filesystem, and staged HTTP state before committing.
2. **Copy-on-Write Shadow Sandboxes** (`spectx.sandbox`):
   - **DuckDB Shadow Sandbox** (`duckdb_shadow.py`): Snapshot-isolated DuckDB execution with SQL invariant checks and atomic `os.replace` commit or zero-trace discard.
   - **Filesystem / Git-Worktree Shadow Sandbox** (`fs_shadow.py`): Detached `git worktree` (with automatic directory-copy fallback for non-git paths), structural diffing, invariant checks, and atomic apply/discard.
   - **Staged HTTP Adapter** (`http_shadow.py`): Buffers mutating HTTP calls during speculation, enforces idempotency keys, checks staged payload invariants, dispatches on commit, and executes compensating calls on abort or crash recovery.
3. **Typed MCP Reversibility & Idempotency Contracts** (`spectx.contracts`):
   - Classifies tools into `reversible`, `compensable`, and `irreversible` with ordered blast-radius tiers (`tier0_read_only` through `tier3_external_irreversible`).
   - Enforces mandatory `compensation_tool` declarations and argument mappings for compensable tools, plus policy ceilings (`max_tier`, `allow_irreversible`).
4. **Durable WAL & Crash-Recovery Daemon** (`spectx.wal`):
   - SQLite WAL configured with `PRAGMA journal_mode=WAL` and `PRAGMA synchronous=FULL`.
   - `RecoveryDaemon` scans incomplete transactions after a crash and executes idempotent reverse-order saga compensation while tracking any unrecoverable residue.

## Quick Start

```bash
uv venv .venv
uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/pytest -v
```

## Architecture & Benchmark Design

See [`docs/architecture.md`](docs/architecture.md) for the formal SPVC state machine, adapter isolation semantics, MCP manifest schema, crash-recovery protocol, and `Faulty-SideEffect-Bench` evaluation design.

## License

MIT
