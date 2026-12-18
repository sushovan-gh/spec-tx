# SpecTx: Speculative Transaction Engine for Side-Effecting AI Agents

**Author:** Sushovan Mandal, Independent Researcher

SpecTx is an open-source **Speculative Prepare-Verify-Commit (SPVC)** runtime for multi-tool, side-effecting AI agents. Instead of dispatching tool calls eagerly against production databases, repositories, and external APIs—where mid-run hallucinations, tool timeouts, or process crashes leave partial corruption—SpecTx executes multi-step plans inside isolated copy-on-write shadow sandboxes, verifies pre-commit invariants, and commits through a durable SQLite Write-Ahead Log (WAL) backed by a cold-start crash-recovery compensation daemon.

## Key Capabilities

1. **Typed MCP Reversibility & Idempotency Contracts** (`src/spectx/contracts.py`, `examples/mcp_manifest.json`):
   - Classifies tools as `reversible`, `compensable`, or `irreversible` across ordered blast-radius tiers (`tier0_read_only` to `tier3_external_irreversible`).
   - Enforces mandatory `compensation_tool` bindings, idempotency key fields, and static plan admission before any WAL write or sandbox creation.
2. **Copy-on-Write Shadow Sandboxes** (`src/spectx/sandbox/`):
   - **DuckDB** (`duckdb_shadow.py`): Checkpointed snapshot copy, SQL post-condition verification, and atomic `os.replace` commit/discard.
   - **PostgreSQL** (`postgres_shadow.py`): `CREATE DATABASE ... WITH TEMPLATE` shadow cloning with atomic `BEGIN...COMMIT` replay.
   - **Filesystem / Git-Worktree** (`fs_shadow.py`): Detached `git worktree` (with automatic directory-copy fallback and strategy selection), structural diffing, path-escape guards, and atomic apply/discard.
   - **Staged HTTP** (`http_shadow.py`): Dry-run request buffering, idempotency key validation, staged budget/invariant verification, sequential commit dispatch, and compensating calls.
3. **Durable WAL & Cold-Start Crash Recovery** (`src/spectx/wal.py`):
   - SQLite WAL with `PRAGMA journal_mode=WAL` and `PRAGMA synchronous=FULL`.
   - `RecoveryDaemon` replays incomplete transactions in reverse order with deterministic compensation idempotency keys (`comp:<key>`).
4. **Pre-Commit Invariant Helpers** (`src/spectx/invariants.py`):
   - Built-in guards for row-count bounds, scalar conservation, non-negative columns, JSON schema validation, text checks, HTTP budget caps, and unique idempotency keys.

## Benchmark Results (`Faulty-SideEffect-Bench`)

Executed on 128 deterministic multi-step workflows across 4 domains (`db_transactional`, `fs_git_refactor`, `http_saga_pipeline`, `hybrid_cross_tier`) × 4 fault regimes (`clean`, `mid_run_hallucination`, `tool_timeout`, `process_crash`) × 4 baselines (**512 total runs**, seed=42):

| Baseline | PCR (%) | URR (%) | Halluc. Int. (%) | Clean p50 (ms) | Clean p95 (ms) | Clean Overhead p50 | Recovery p50 / p95 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `Direct-Exec` | 75.0 | 100.0 | 0.0 | 17.61 | 53.52 | 0.00 ms (0.0%) | --- |
| `Retry-Only` | 68.8 | 91.7 | 0.0 | 17.38 | 52.22 | -0.24 ms (-1.4%) | --- |
| `Naive-Saga` | 68.8 | 91.7 | 0.0 | 17.13 | 52.13 | -0.49 ms (-2.8%) | 0.01 / 0.02 |
| **`SpecTx-SPVC`** | **0.0** | **0.0** | **100.0** | **31.07** | **58.42** | **+13.46 ms (+76.4%)** | **2.27 / 50.82** |

Raw per-run logs, aggregated JSON metrics, and auto-generated LaTeX tables live in [`benchmarks/results/`](benchmarks/results/).

## Reproducibility

```bash
# 1. Set up environment and run unit + integration tests
uv venv .venv
uv pip install --python .venv/bin/python -e ".[dev]" matplotlib
.venv/bin/pytest -v

# 2. Run the full 512-run Faulty-SideEffect-Bench suite and regenerate figures
.venv/bin/python -m benchmarks.faulty_side_effect_bench.run --seed 42 --per-cell 8
.venv/bin/python -m benchmarks.faulty_side_effect_bench.plot

# 3. Compile the research paper (paper/main.pdf)
cd paper && pdflatex main && bibtex main && pdflatex main && pdflatex main
```

## Paper & Documentation

- Research paper: [`paper/main.pdf`](paper/main.pdf) (source: [`paper/main.tex`](paper/main.tex), bibliography: [`paper/references.bib`](paper/references.bib))
- Architecture specification: [`docs/architecture.md`](docs/architecture.md)

## License

MIT
