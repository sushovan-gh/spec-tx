"""Copy-on-write shadow sandbox for DuckDB databases."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import duckdb

from spectx.contracts import PostCondition, VerificationResult


class DuckDBShadowSandbox:
    """Executes SQL mutations in an isolated snapshot copy before atomic commit."""

    def __init__(self, prod_db_path: str | Path, shadow_root: str | Path | None = None) -> None:
        self.prod_db_path = Path(prod_db_path)
        self.shadow_root = Path(shadow_root) if shadow_root else self.prod_db_path.parent
        self._shadow_dir: Path | None = None
        self._shadow_db_path: Path | None = None
        self._conn: duckdb.DuckDBPyConnection | None = None
        self._statements: list[tuple[str, list[Any] | None]] = []

    @property
    def active(self) -> bool:
        return self._conn is not None

    @property
    def shadow_db_path(self) -> Path | None:
        return self._shadow_db_path

    def begin(self, tx_id: str) -> Path:
        if self._conn is not None:
            raise RuntimeError("DuckDBShadowSandbox is already active")

        self.prod_db_path.parent.mkdir(parents=True, exist_ok=True)
        self.shadow_root.mkdir(parents=True, exist_ok=True)
        self._shadow_dir = Path(
            tempfile.mkdtemp(prefix=f"spectx-duckdb-{tx_id}-", dir=self.shadow_root)
        )
        self._shadow_db_path = self._shadow_dir / self.prod_db_path.name

        if self.prod_db_path.exists():
            # Checkpoint any pending WAL frames into the main file before copying.
            prod_conn = duckdb.connect(str(self.prod_db_path))
            try:
                prod_conn.execute("CHECKPOINT;")
            finally:
                prod_conn.close()
            shutil.copy2(self.prod_db_path, self._shadow_db_path)

        self._conn = duckdb.connect(str(self._shadow_db_path))
        self._statements = []
        return self._shadow_db_path

    def execute(self, sql: str, params: list[Any] | None = None) -> list[tuple[Any, ...]]:
        if self._conn is None:
            raise RuntimeError("DuckDBShadowSandbox.begin() must be called first")
        self._statements.append((sql, list(params) if params is not None else None))
        res = self._conn.execute(sql, params) if params is not None else self._conn.execute(sql)
        if res.description is None:
            return []
        return res.fetchall()

    def query_scalar(self, sql: str, params: list[Any] | None = None) -> Any:
        if self._conn is None:
            raise RuntimeError("DuckDBShadowSandbox.begin() must be called first")
        res = self._conn.execute(sql, params) if params is not None else self._conn.execute(sql)
        row = res.fetchone()
        return row[0] if row is not None else None

    def verify(self, conditions: list[PostCondition]) -> list[VerificationResult]:
        if self._conn is None:
            raise RuntimeError("DuckDBShadowSandbox.begin() must be called first")
        results: list[VerificationResult] = []
        for cond in conditions:
            if cond.adapter != "duckdb":
                continue
            try:
                if cond.query:
                    val = self.query_scalar(cond.query)
                    passed = bool(cond.predicate(val))
                    detail = f"query returned {val!r}"
                else:
                    passed = bool(cond.predicate(self._conn))
                    detail = "connection predicate evaluated"
            except Exception as exc:
                passed = False
                detail = f"verification error: {exc}"
            results.append(
                VerificationResult(
                    name=cond.name,
                    adapter="duckdb",
                    passed=passed,
                    detail=detail,
                )
            )
        return results

    def commit(self) -> None:
        if self._conn is None or self._shadow_db_path is None:
            raise RuntimeError("DuckDBShadowSandbox is not active")

        self._conn.execute("CHECKPOINT;")
        self._conn.close()
        self._conn = None

        # Atomic same-filesystem swap into production path.
        staged_prod = self.prod_db_path.parent / f".{self.prod_db_path.name}.spectx.tmp"
        shutil.copy2(self._shadow_db_path, staged_prod)
        wal_sidecar = Path(f"{self.prod_db_path}.wal")
        if wal_sidecar.exists():
            wal_sidecar.unlink()
        os.replace(staged_prod, self.prod_db_path)
        self._cleanup_dir()

    def discard(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        self._cleanup_dir()

    def _cleanup_dir(self) -> None:
        if self._shadow_dir is not None and self._shadow_dir.exists():
            shutil.rmtree(self._shadow_dir, ignore_errors=True)
        self._shadow_dir = None
        self._shadow_db_path = None
        self._statements = []
