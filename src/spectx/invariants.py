"""Reusable pre-commit invariant assertion helpers for SpecTx plans."""

from __future__ import annotations

import json
from typing import Any, Sequence

from spectx.contracts import PostCondition


def row_count_bounds(
    name: str,
    table: str,
    *,
    min_rows: int = 0,
    max_rows: int | None = None,
    adapter: str = "duckdb",
) -> PostCondition:
    """Assert that a table's row count stays within [min_rows, max_rows]."""

    def _pred(count: Any) -> bool:
        if count is None:
            return False
        n = int(count)
        if n < min_rows:
            return False
        if max_rows is not None and n > max_rows:
            return False
        return True

    return PostCondition(
        name=name,
        adapter=adapter,
        query=f"SELECT COUNT(*) FROM {table}",
        predicate=_pred,
        description=f"Row count of {table} in [{min_rows}, {max_rows}]",
    )


def conservation_invariant(
    name: str,
    query: str,
    expected_value: int | float,
    *,
    tolerance: float = 0.0,
    adapter: str = "duckdb",
) -> PostCondition:
    """Assert a scalar conservation/checksum query equals expected_value."""

    def _pred(val: Any) -> bool:
        if val is None:
            return False
        return abs(float(val) - float(expected_value)) <= tolerance

    return PostCondition(
        name=name,
        adapter=adapter,
        query=query,
        predicate=_pred,
        description=f"Conservation invariant {query} == {expected_value}",
    )


def non_negative_column(
    name: str,
    table: str,
    column: str,
    *,
    adapter: str = "duckdb",
) -> PostCondition:
    """Assert MIN(column) >= 0 across all rows in table."""

    return PostCondition(
        name=name,
        adapter=adapter,
        query=f"SELECT MIN({column}) FROM {table}",
        predicate=lambda v: v is not None and float(v) >= 0.0,
        description=f"Non-negative invariant on {table}.{column}",
    )


def json_file_schema_check(
    name: str,
    path: str,
    required_keys: Sequence[str],
) -> PostCondition:
    """Assert a shadow file is valid JSON object containing all required_keys."""
    req = list(required_keys)

    def _pred(content: Any) -> bool:
        if not isinstance(content, str):
            return False
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            return False
        return isinstance(parsed, dict) and all(k in parsed for k in req)

    return PostCondition(
        name=name,
        adapter="fs",
        path=path,
        predicate=_pred,
        description=f"JSON schema keys {req} in {path}",
    )


def file_contains_check(
    name: str,
    path: str,
    *,
    required_substrings: Sequence[str] = (),
    forbidden_substrings: Sequence[str] = (),
) -> PostCondition:
    """Assert a shadow text file contains required substrings and no forbidden ones."""
    req = list(required_substrings)
    forb = list(forbidden_substrings)

    def _pred(content: Any) -> bool:
        if not isinstance(content, str):
            return False
        return all(s in content for s in req) and all(s not in content for s in forb)

    return PostCondition(
        name=name,
        adapter="fs",
        path=path,
        predicate=_pred,
        description=f"Text content guard on {path}",
    )


def http_budget_guard(
    name: str,
    max_total_amount: float,
    *,
    amount_field: str = "amount",
) -> PostCondition:
    """Assert total staged HTTP payload amount does not exceed max_total_amount."""

    def _pred(staged: Any) -> bool:
        total = sum(float(r.payload.get(amount_field, 0.0)) for r in staged)
        return total <= max_total_amount

    return PostCondition(
        name=name,
        adapter="http",
        predicate=_pred,
        description=f"Staged HTTP total {amount_field} <= {max_total_amount}",
    )


def http_unique_idempotency_keys(name: str) -> PostCondition:
    """Assert every staged HTTP mutation carries a distinct non-empty idempotency key."""

    def _pred(staged: Any) -> bool:
        keys = [r.idempotency_key for r in staged]
        return all(bool(k) for k in keys) and len(keys) == len(set(keys))

    return PostCondition(
        name=name,
        adapter="http",
        predicate=_pred,
        description="All staged HTTP requests have unique non-empty idempotency keys",
    )
