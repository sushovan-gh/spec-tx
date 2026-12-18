"""Typed reversibility and idempotency manifest contracts for SpecTx."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable


class ContractViolationError(ValueError):
    """Raised when a tool contract or execution plan violates safety policy."""


class ContractNotFoundError(KeyError):
    """Raised when a plan references a tool without a registered contract."""


class ReversibilityClass(str, Enum):
    """Reversibility classification for an agent tool."""

    REVERSIBLE = "reversible"
    COMPENSABLE = "compensable"
    IRREVERSIBLE = "irreversible"


class SideEffectTier(str, Enum):
    """Ordered blast-radius tiers for tool side effects."""

    READ_ONLY = "tier0_read_only"
    LOCAL_REVERSIBLE = "tier1_local_reversible"
    EXTERNAL_COMPENSABLE = "tier2_external_compensable"
    EXTERNAL_IRREVERSIBLE = "tier3_external_irreversible"

    @property
    def rank(self) -> int:
        return _TIER_RANK[self]


_TIER_RANK: dict[SideEffectTier, int] = {
    SideEffectTier.READ_ONLY: 0,
    SideEffectTier.LOCAL_REVERSIBLE: 1,
    SideEffectTier.EXTERNAL_COMPENSABLE: 2,
    SideEffectTier.EXTERNAL_IRREVERSIBLE: 3,
}


@dataclass(frozen=True)
class ToolContract:
    """Typed MCP reversibility and idempotency manifest entry for a single tool."""

    name: str
    adapter: str
    reversibility: ReversibilityClass
    side_effect_tier: SideEffectTier
    idempotent: bool = False
    idempotency_key_field: str | None = None
    compensation_tool: str | None = None
    compensation_arg_map: dict[str, str] = field(default_factory=dict)
    description: str = ""

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ContractViolationError("ToolContract.name must be non-empty")
        if not self.adapter or not self.adapter.strip():
            raise ContractViolationError(
                f"ToolContract '{self.name}' must specify an adapter"
            )
        if self.reversibility is ReversibilityClass.COMPENSABLE and not self.compensation_tool:
            raise ContractViolationError(
                f"Compensable tool '{self.name}' must declare a compensation_tool"
            )
        if self.reversibility is ReversibilityClass.IRREVERSIBLE and self.compensation_tool:
            raise ContractViolationError(
                f"Irreversible tool '{self.name}' cannot declare a compensation_tool"
            )
        if (
            self.side_effect_tier is SideEffectTier.EXTERNAL_IRREVERSIBLE
            and self.reversibility is not ReversibilityClass.IRREVERSIBLE
        ):
            raise ContractViolationError(
                f"Tool '{self.name}' in tier3_external_irreversible must have reversibility='irreversible'"
            )
        if (
            self.side_effect_tier is SideEffectTier.READ_ONLY
            and self.reversibility is not ReversibilityClass.REVERSIBLE
        ):
            raise ContractViolationError(
                f"Read-only tool '{self.name}' must have reversibility='reversible'"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "adapter": self.adapter,
            "reversibility": self.reversibility.value,
            "side_effect_tier": self.side_effect_tier.value,
            "idempotent": self.idempotent,
            "idempotency_key_field": self.idempotency_key_field,
            "compensation_tool": self.compensation_tool,
            "compensation_arg_map": dict(self.compensation_arg_map),
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ToolContract:
        return cls(
            name=data["name"],
            adapter=data["adapter"],
            reversibility=ReversibilityClass(data["reversibility"]),
            side_effect_tier=SideEffectTier(data["side_effect_tier"]),
            idempotent=bool(data.get("idempotent", False)),
            idempotency_key_field=data.get("idempotency_key_field"),
            compensation_tool=data.get("compensation_tool"),
            compensation_arg_map=dict(data.get("compensation_arg_map", {})),
            description=str(data.get("description", "")),
        )


@dataclass(frozen=True)
class VerificationResult:
    """Result of evaluating one pre-commit post-condition."""

    name: str
    adapter: str
    passed: bool
    detail: str = ""


@dataclass(frozen=True)
class PostCondition:
    """Pre-commit invariant evaluated against shadow state before committing."""

    name: str
    adapter: str
    predicate: Callable[[Any], bool]
    query: str | None = None
    path: str | None = None
    description: str = ""


@dataclass(frozen=True)
class PlanStep:
    """Single tool invocation inside an agent execution plan."""

    step_id: str
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    idempotency_key: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "tool": self.tool,
            "args": dict(self.args),
            "idempotency_key": self.idempotency_key,
        }


@dataclass(frozen=True)
class ExecutionPlan:
    """Multi-step tool execution plan with pre-commit post-conditions."""

    tx_id: str
    steps: list[PlanStep]
    post_conditions: list[PostCondition] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_serializable(self) -> dict[str, Any]:
        return {
            "tx_id": self.tx_id,
            "steps": [s.to_dict() for s in self.steps],
            "post_conditions": [
                {
                    "name": pc.name,
                    "adapter": pc.adapter,
                    "query": pc.query,
                    "path": pc.path,
                    "description": pc.description,
                }
                for pc in self.post_conditions
            ],
            "metadata": dict(self.metadata),
        }


def resolve_compensation_args(
    contract: ToolContract,
    step_args: dict[str, Any],
    step_result: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build arguments for a compensation tool from step args and live result."""
    if not contract.compensation_arg_map:
        return dict(step_args)

    result_data = step_result or {}
    resolved: dict[str, Any] = {}
    for target_key, source_expr in contract.compensation_arg_map.items():
        if source_expr.startswith("const:"):
            resolved[target_key] = source_expr[len("const:") :]
        elif source_expr.startswith("result."):
            field_name = source_expr[len("result.") :]
            if field_name not in result_data:
                raise ContractViolationError(
                    f"Compensation mapping '{target_key}={source_expr}' missing in step result for '{contract.name}'"
                )
            resolved[target_key] = result_data[field_name]
        elif source_expr.startswith("args."):
            field_name = source_expr[len("args.") :]
            if field_name not in step_args:
                raise ContractViolationError(
                    f"Compensation mapping '{target_key}={source_expr}' missing in step args for '{contract.name}'"
                )
            resolved[target_key] = step_args[field_name]
        else:
            raise ContractViolationError(
                f"Invalid compensation_arg_map expression '{source_expr}' for '{contract.name}'"
            )
    return resolved


class ContractRegistry:
    """Registry of typed MCP tool contracts with plan-level policy enforcement."""

    def __init__(self) -> None:
        self._contracts: dict[str, ToolContract] = {}

    def register(self, contract: ToolContract) -> None:
        self._contracts[contract.name] = contract

    def register_many(self, contracts: list[ToolContract]) -> None:
        for contract in contracts:
            self.register(contract)

    def get(self, name: str) -> ToolContract:
        if name not in self._contracts:
            raise ContractNotFoundError(f"No ToolContract registered for '{name}'")
        return self._contracts[name]

    def has(self, name: str) -> bool:
        return name in self._contracts

    def all_contracts(self) -> list[ToolContract]:
        return list(self._contracts.values())

    def validate_plan(
        self,
        plan: ExecutionPlan,
        *,
        max_tier: SideEffectTier = SideEffectTier.EXTERNAL_COMPENSABLE,
        allow_irreversible: bool = False,
        require_idempotency_keys: bool = True,
    ) -> list[ToolContract]:
        """Validate every step in a plan against registered contracts and tier policy."""
        if not plan.tx_id or not plan.tx_id.strip():
            raise ContractViolationError("ExecutionPlan.tx_id must be non-empty")
        if not plan.steps:
            raise ContractViolationError("ExecutionPlan.steps must be non-empty")

        seen_step_ids: set[str] = set()
        resolved: list[ToolContract] = []
        for step in plan.steps:
            if step.step_id in seen_step_ids:
                raise ContractViolationError(
                    f"Duplicate step_id '{step.step_id}' in plan '{plan.tx_id}'"
                )
            seen_step_ids.add(step.step_id)

            contract = self.get(step.tool)
            if contract.side_effect_tier.rank > max_tier.rank:
                raise ContractViolationError(
                    f"Step '{step.step_id}' tool '{step.tool}' has tier "
                    f"'{contract.side_effect_tier.value}', exceeding max_tier '{max_tier.value}'"
                )
            if (
                contract.reversibility is ReversibilityClass.IRREVERSIBLE
                and not allow_irreversible
            ):
                raise ContractViolationError(
                    f"Step '{step.step_id}' tool '{step.tool}' is irreversible and blocked by policy"
                )
            if contract.reversibility is ReversibilityClass.COMPENSABLE:
                assert contract.compensation_tool is not None
                if not self.has(contract.compensation_tool):
                    raise ContractViolationError(
                        f"Compensation tool '{contract.compensation_tool}' for '{step.tool}' is not registered"
                    )
            if require_idempotency_keys and contract.idempotency_key_field:
                has_key = bool(step.idempotency_key) or bool(
                    step.args.get(contract.idempotency_key_field)
                )
                if not has_key:
                    raise ContractViolationError(
                        f"Step '{step.step_id}' tool '{step.tool}' requires idempotency key "
                        f"('{contract.idempotency_key_field}')"
                    )
            resolved.append(contract)
        return resolved

    def to_manifest(self) -> dict[str, Any]:
        return {
            "manifest_version": "1.0",
            "tools": [c.to_dict() for c in self._contracts.values()],
        }

    @classmethod
    def from_manifest(cls, manifest: dict[str, Any]) -> ContractRegistry:
        registry = cls()
        for entry in manifest.get("tools", []):
            registry.register(ToolContract.from_dict(entry))
        return registry

    def to_mcp_manifest(self, path: str | Path | None = None) -> dict[str, Any]:
        """Serialize registry to an MCP-compatible JSON manifest with x-spectx metadata."""
        import json
        from pathlib import Path as _Path

        manifest = {
            "schema_version": "spectx-mcp-manifest/v1",
            "tools": [
                {
                    "name": c.name,
                    "description": c.description,
                    "x-spectx": {
                        "adapter": c.adapter,
                        "reversibility": c.reversibility.value,
                        "side_effect_tier": c.side_effect_tier.value,
                        "idempotent": c.idempotent,
                        "idempotency_key_field": c.idempotency_key_field,
                        "compensation_tool": c.compensation_tool,
                        "compensation_arg_map": dict(c.compensation_arg_map),
                    },
                }
                for c in self._contracts.values()
            ],
        }
        if path is not None:
            out = _Path(path)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        return manifest

    @classmethod
    def from_mcp_manifest(cls, source: str | Path | dict[str, Any]) -> ContractRegistry:
        """Load and validate a typed MCP tool manifest from a dict or JSON file path."""
        import json
        from pathlib import Path as _Path

        if isinstance(source, (str, _Path)):
            data = json.loads(_Path(source).read_text(encoding="utf-8"))
        else:
            data = source

        if not isinstance(data, dict) or "tools" not in data:
            raise ContractViolationError("MCP manifest must be an object containing a 'tools' list")

        registry = cls()
        for entry in data["tools"]:
            meta = entry.get("x-spectx", entry)
            merged = {
                "name": entry["name"],
                "description": entry.get("description", meta.get("description", "")),
                "adapter": meta["adapter"],
                "reversibility": meta["reversibility"],
                "side_effect_tier": meta["side_effect_tier"],
                "idempotent": meta.get("idempotent", False),
                "idempotency_key_field": meta.get("idempotency_key_field"),
                "compensation_tool": meta.get("compensation_tool"),
                "compensation_arg_map": meta.get("compensation_arg_map", {}),
            }
            registry.register(ToolContract.from_dict(merged))
        return registry
