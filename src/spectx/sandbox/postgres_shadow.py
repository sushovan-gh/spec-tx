"""Copy-on-write shadow sandbox for PostgreSQL via TEMPLATE database cloning."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from typing import Any, Protocol

from spectx.contracts import PostCondition, VerificationResult


class PostgresCommandRunner(Protocol):
    """Abstraction over psql / driver execution for PostgreSQL shadow operations."""

    def execute_sql(self, dbname: str, sql: str) -> str: ...


class PsqlCommandRunner:
    """Executes SQL statements against PostgreSQL via the local psql CLI."""

    def __init__(self, conn_uri_base: str) -> None:
        self.conn_uri_base = conn_uri_base.rstrip("/")

    def execute_sql(self, dbname: str, sql: str) -> str:
        uri = f"{self.conn_uri_base}/{dbname}"
        res = subprocess.run(
            ["psql", uri, "-v", "ON_ERROR_STOP=1", "-At", "-c", sql],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"psql failed on '{dbname}': {res.stderr.strip()}")
        return res.stdout.strip()


@dataclass
class PostgresShadowSandbox:
    """Clones a PostgreSQL database using CREATE DATABASE ... WITH TEMPLATE for SPVC dry-runs."""

    prod_db: str
    runner: PostgresCommandRunner
    admin_db: str = "postgres"
    _shadow_db: str | None = None
    _statements: list[str] | None = None

    @property
    def active(self) -> bool:
        return self._shadow_db is not None

    @property
    def shadow_db(self) -> str | None:
        return self._shadow_db

    def _safe_ident(self, raw: str) -> str:
        cleaned = re.sub(r"[^a-zA-Z0-9_]", "_", raw).lower()
        return cleaned[:55]

    def begin(self, tx_id: str) -> str:
        if self._shadow_db is not None:
            raise RuntimeError("PostgresShadowSandbox is already active")
        shadow_name = f"spectx_sh_{self._safe_ident(tx_id)}"
        self.runner.execute_sql(
            self.admin_db,
            f'CREATE DATABASE "{shadow_name}" WITH TEMPLATE "{self.prod_db}";',
        )
        self._shadow_db = shadow_name
        self._statements = []
        return shadow_name

    def execute(self, sql: str) -> str:
        if self._shadow_db is None or self._statements is None:
            raise RuntimeError("PostgresShadowSandbox.begin() must be called first")
        self._statements.append(sql)
        return self.runner.execute_sql(self._shadow_db, sql)

    def query_scalar(self, sql: str) -> str:
        if self._shadow_db is None:
            raise RuntimeError("PostgresShadowSandbox.begin() must be called first")
        return self.runner.execute_sql(self._shadow_db, sql)

    def verify(self, conditions: list[PostCondition]) -> list[VerificationResult]:
        if self._shadow_db is None:
            raise RuntimeError("PostgresShadowSandbox.begin() must be called first")
        results: list[VerificationResult] = []
        for cond in conditions:
            if cond.adapter != "postgres":
                continue
            try:
                val = self.query_scalar(cond.query or "SELECT 1")
                passed = bool(cond.predicate(val))
                detail = f"postgres query returned {val!r}"
            except Exception as exc:
                passed = False
                detail = f"verification error: {exc}"
            results.append(
                VerificationResult(
                    name=cond.name,
                    adapter="postgres",
                    passed=passed,
                    detail=detail,
                )
            )
        return results

    def commit(self) -> None:
        if self._shadow_db is None or self._statements is None:
            raise RuntimeError("PostgresShadowSandbox is not active")
        # Replay verified statements inside a single atomic BEGIN...COMMIT block on prod_db.
        tx_block = "BEGIN;\n" + "\n".join(
            s.rstrip(";") + ";" for s in self._statements
        ) + "\nCOMMIT;"
        self.runner.execute_sql(self.prod_db, tx_block)
        self.discard()

    def discard(self) -> None:
        if self._shadow_db is None:
            return
        shadow_name = self._shadow_db
        self._shadow_db = None
        self._statements = None
        self.runner.execute_sql(
            self.admin_db,
            f'DROP DATABASE IF EXISTS "{shadow_name}" WITH (FORCE);',
        )
