"""Unit tests for MCP manifest loader, invariant helpers, Postgres shadow, and FS strategy."""

from pathlib import Path

from spectx.contracts import ContractRegistry, PostCondition
from spectx.invariants import (
    conservation_invariant,
    file_contains_check,
    http_budget_guard,
    http_unique_idempotency_keys,
    json_file_schema_check,
    non_negative_column,
    row_count_bounds,
)
from spectx.sandbox import (
    FSShadowSandbox,
    PostgresShadowSandbox,
    StagedHttpRequest,
)


class _FakePgRunner:
    def __init__(self) -> None:
        self.log: list[tuple[str, str]] = []

    def execute_sql(self, dbname: str, sql: str) -> str:
        self.log.append((dbname, sql))
        if "SELECT SUM" in sql:
            return "500"
        return "OK"


def test_mcp_manifest_file_roundtrip(tmp_path: Path) -> None:
    sample = Path(__file__).resolve().parents[1] / "examples" / "mcp_manifest.json"
    reg = ContractRegistry.from_mcp_manifest(sample)
    assert len(reg.all_contracts()) == 7
    assert reg.get("charge_payment").compensation_tool == "refund_payment"

    out_path = tmp_path / "exported_manifest.json"
    reg.to_mcp_manifest(out_path)
    reloaded = ContractRegistry.from_mcp_manifest(out_path)
    assert len(reloaded.all_contracts()) == 7


def test_postgres_shadow_sandbox_commit_and_discard() -> None:
    runner = _FakePgRunner()
    pg = PostgresShadowSandbox(prod_db="ledger_prod", runner=runner)
    shadow = pg.begin("tx-pg-1")
    assert shadow.startswith("spectx_sh_tx_pg_1")
    pg.execute("UPDATE accounts SET bal = bal - 10 WHERE id = 1")
    res = pg.verify(
        [
            PostCondition(
                name="sum_check",
                adapter="postgres",
                query="SELECT SUM(bal) FROM accounts",
                predicate=lambda v: int(v) == 500,
            )
        ]
    )
    assert len(res) == 1 and res[0].passed
    pg.commit()
    assert not pg.active
    assert any(db == "ledger_prod" and "BEGIN;" in sql and "COMMIT;" in sql for db, sql in runner.log)
    assert any(db == "postgres" and "DROP DATABASE IF EXISTS" in sql for db, sql in runner.log)


def test_invariant_helpers() -> None:
    rc = row_count_bounds("rc", "items", min_rows=1, max_rows=5)
    assert rc.predicate(3) and not rc.predicate(0) and not rc.predicate(6)

    cons = conservation_invariant("sum", "SELECT SUM(x) FROM t", 100)
    assert cons.predicate(100) and not cons.predicate(99)

    nn = non_negative_column("nn", "t", "bal")
    assert nn.predicate(0) and not nn.predicate(-1)

    js = json_file_schema_check("cfg", "config.json", ["env", "version"])
    assert js.predicate('{"env": "prod", "version": 2}')
    assert not js.predicate('{"env": "prod"}')
    assert not js.predicate("{broken json")

    fc = file_contains_check("txt", "a.txt", required_substrings=["ok"], forbidden_substrings=["ERR"])
    assert fc.predicate("status: ok") and not fc.predicate("status: ok ERR")

    reqs = [
        StagedHttpRequest("s1", "charge", "POST", "https://x", {"amount": 40}, "k1"),
        StagedHttpRequest("s2", "charge", "POST", "https://x", {"amount": 50}, "k2"),
    ]
    assert http_budget_guard("cap", 100).predicate(reqs)
    assert not http_budget_guard("cap", 80).predicate(reqs)
    assert http_unique_idempotency_keys("uniq").predicate(reqs)
    assert not http_unique_idempotency_keys("uniq").predicate([reqs[0], reqs[0]])


def test_fs_shadow_copy_strategy_selector(tmp_path: Path) -> None:
    d = tmp_path / "dir"
    d.mkdir()
    (d / "a.txt").write_text("hello", encoding="utf-8")
    sb = FSShadowSandbox(d, shadow_root=tmp_path / "sh", strategy="copy")
    sb.begin("tx-copy")
    assert sb.active_strategy == "copy"
    sb.discard()
    assert sb.active_strategy is None
