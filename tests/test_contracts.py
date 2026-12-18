"""Unit tests for typed MCP reversibility and idempotency contracts."""

import pytest

from spectx.contracts import (
    ContractNotFoundError,
    ContractRegistry,
    ContractViolationError,
    ExecutionPlan,
    PlanStep,
    ReversibilityClass,
    SideEffectTier,
    ToolContract,
    resolve_compensation_args,
)


def test_tool_contract_validation_rules() -> None:
    with pytest.raises(ContractViolationError, match="compensation_tool"):
        ToolContract(
            name="create_invoice",
            adapter="http",
            reversibility=ReversibilityClass.COMPENSABLE,
            side_effect_tier=SideEffectTier.EXTERNAL_COMPENSABLE,
        )

    with pytest.raises(ContractViolationError, match="cannot declare a compensation_tool"):
        ToolContract(
            name="wire_transfer",
            adapter="http",
            reversibility=ReversibilityClass.IRREVERSIBLE,
            side_effect_tier=SideEffectTier.EXTERNAL_IRREVERSIBLE,
            compensation_tool="cancel_wire",
        )

    with pytest.raises(ContractViolationError, match="tier3_external_irreversible"):
        ToolContract(
            name="bad_tier3",
            adapter="http",
            reversibility=ReversibilityClass.REVERSIBLE,
            side_effect_tier=SideEffectTier.EXTERNAL_IRREVERSIBLE,
        )

    with pytest.raises(ContractViolationError, match="Read-only tool"):
        ToolContract(
            name="bad_read",
            adapter="duckdb",
            reversibility=ReversibilityClass.IRREVERSIBLE,
            side_effect_tier=SideEffectTier.READ_ONLY,
        )


def test_registry_manifest_roundtrip_and_plan_validation() -> None:
    registry = ContractRegistry()
    registry.register_many(
        [
            ToolContract(
                name="db_exec",
                adapter="duckdb",
                reversibility=ReversibilityClass.REVERSIBLE,
                side_effect_tier=SideEffectTier.LOCAL_REVERSIBLE,
            ),
            ToolContract(
                name="create_order",
                adapter="http",
                reversibility=ReversibilityClass.COMPENSABLE,
                side_effect_tier=SideEffectTier.EXTERNAL_COMPENSABLE,
                idempotent=True,
                idempotency_key_field="request_id",
                compensation_tool="cancel_order",
                compensation_arg_map={
                    "order_id": "result.order_id",
                    "reason": "const:spvc_rollback",
                },
            ),
            ToolContract(
                name="cancel_order",
                adapter="http",
                reversibility=ReversibilityClass.REVERSIBLE,
                side_effect_tier=SideEffectTier.EXTERNAL_COMPENSABLE,
                idempotent=True,
            ),
            ToolContract(
                name="send_email",
                adapter="http",
                reversibility=ReversibilityClass.IRREVERSIBLE,
                side_effect_tier=SideEffectTier.EXTERNAL_IRREVERSIBLE,
            ),
        ]
    )

    reloaded = ContractRegistry.from_manifest(registry.to_manifest())
    assert len(reloaded.all_contracts()) == 4
    assert reloaded.get("create_order").compensation_tool == "cancel_order"

    # Valid plan passes
    good_plan = ExecutionPlan(
        tx_id="tx-valid",
        steps=[
            PlanStep(step_id="s1", tool="db_exec", args={"sql": "SELECT 1"}),
            PlanStep(
                step_id="s2",
                tool="create_order",
                args={"amount": 50, "request_id": "req-1"},
            ),
        ],
    )
    resolved = reloaded.validate_plan(good_plan)
    assert [c.name for c in resolved] == ["db_exec", "create_order"]

    # Unregistered tool rejected
    with pytest.raises(ContractNotFoundError):
        reloaded.validate_plan(
            ExecutionPlan(tx_id="tx-missing", steps=[PlanStep(step_id="s1", tool="unknown")])
        )

    # Tier ceiling enforced
    with pytest.raises(ContractViolationError, match="exceeding max_tier"):
        reloaded.validate_plan(good_plan, max_tier=SideEffectTier.LOCAL_REVERSIBLE)

    # Irreversible blocked unless explicitly allowed
    irrev_plan = ExecutionPlan(
        tx_id="tx-irrev",
        steps=[PlanStep(step_id="s1", tool="send_email", args={"to": "a@example.com"})],
    )
    with pytest.raises(ContractViolationError, match="exceeding max_tier"):
        reloaded.validate_plan(irrev_plan, max_tier=SideEffectTier.EXTERNAL_COMPENSABLE)
    with pytest.raises(ContractViolationError, match="irreversible"):
        reloaded.validate_plan(
            irrev_plan,
            max_tier=SideEffectTier.EXTERNAL_IRREVERSIBLE,
            allow_irreversible=False,
        )
    assert len(
        reloaded.validate_plan(
            irrev_plan,
            max_tier=SideEffectTier.EXTERNAL_IRREVERSIBLE,
            allow_irreversible=True,
        )
    ) == 1

    # Missing idempotency key rejected
    with pytest.raises(ContractViolationError, match="requires idempotency key"):
        reloaded.validate_plan(
            ExecutionPlan(
                tx_id="tx-no-key",
                steps=[PlanStep(step_id="s1", tool="create_order", args={"amount": 50})],
            )
        )


def test_resolve_compensation_args() -> None:
    contract = ToolContract(
        name="charge_card",
        adapter="http",
        reversibility=ReversibilityClass.COMPENSABLE,
        side_effect_tier=SideEffectTier.EXTERNAL_COMPENSABLE,
        compensation_tool="refund_card",
        compensation_arg_map={
            "charge_id": "result.id",
            "amount": "args.amount",
            "reason": "const:crash_recovery",
        },
    )
    resolved = resolve_compensation_args(
        contract,
        step_args={"amount": 120, "currency": "USD"},
        step_result={"id": "ch_999"},
    )
    assert resolved == {
        "charge_id": "ch_999",
        "amount": 120,
        "reason": "crash_recovery",
    }

    with pytest.raises(ContractViolationError, match="missing in step result"):
        resolve_compensation_args(contract, step_args={"amount": 120}, step_result={})
