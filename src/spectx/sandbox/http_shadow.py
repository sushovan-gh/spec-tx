"""Staged HTTP adapter with dry-run buffering, idempotency, and compensation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from spectx.contracts import (
    ContractViolationError,
    PostCondition,
    ToolContract,
    VerificationResult,
)


@dataclass(frozen=True)
class StagedHttpRequest:
    """Buffered external HTTP mutation awaiting SPVC verification and commit."""

    step_id: str
    tool: str
    method: str
    url: str
    payload: dict[str, Any]
    idempotency_key: str | None = None
    headers: dict[str, str] = field(default_factory=dict)


class HttpTransport(Protocol):
    def send(
        self,
        method: str,
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
    ) -> dict[str, Any]: ...


class MockHttpTransport:
    """In-memory deterministic HTTP transport for tests and benchmarks."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self._handlers: dict[tuple[str, str], Callable[[dict[str, Any], dict[str, str]], dict[str, Any]]] = {}
        self._idempotency_cache: dict[str, dict[str, Any]] = {}

    def register_endpoint(
        self,
        method: str,
        url: str,
        handler: Callable[[dict[str, Any], dict[str, str]], dict[str, Any]],
    ) -> None:
        self._handlers[(method.upper(), url)] = handler

    def send(
        self,
        method: str,
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
    ) -> dict[str, Any]:
        key = headers.get("Idempotency-Key")
        if key and key in self._idempotency_cache:
            return dict(self._idempotency_cache[key])

        entry = {
            "method": method.upper(),
            "url": url,
            "payload": dict(payload),
            "headers": dict(headers),
        }
        self.calls.append(entry)

        handler = self._handlers.get((method.upper(), url))
        response = handler(payload, headers) if handler else {"ok": True, "url": url}
        if key:
            self._idempotency_cache[key] = dict(response)
        return response


HttpToolBuilder = Callable[[dict[str, Any]], tuple[str, str, dict[str, Any]]]


class HttpShadowAdapter:
    """Stages mutating HTTP tool calls during speculation and dispatches on commit."""

    def __init__(self, transport: HttpTransport) -> None:
        self.transport = transport
        self._tool_builders: dict[str, HttpToolBuilder] = {}
        self._staged: list[StagedHttpRequest] = []

    def register_tool(self, tool_name: str, builder: HttpToolBuilder) -> None:
        """Register a mapping from tool args -> (method, url, json_payload)."""
        self._tool_builders[tool_name] = builder

    @property
    def staged_requests(self) -> list[StagedHttpRequest]:
        return list(self._staged)

    def begin(self) -> None:
        self._staged = []

    def stage(
        self,
        *,
        step_id: str,
        contract: ToolContract,
        args: dict[str, Any],
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        if contract.name not in self._tool_builders:
            raise KeyError(f"No HTTP builder registered for tool '{contract.name}'")

        resolved_key = idempotency_key
        if not resolved_key and contract.idempotency_key_field:
            raw = args.get(contract.idempotency_key_field)
            resolved_key = str(raw) if raw is not None else None
        if contract.idempotency_key_field and not resolved_key:
            raise ContractViolationError(
                f"HTTP tool '{contract.name}' requires idempotency key '{contract.idempotency_key_field}'"
            )

        method, url, payload = self._tool_builders[contract.name](args)
        headers: dict[str, str] = {}
        if resolved_key:
            headers["Idempotency-Key"] = resolved_key

        req = StagedHttpRequest(
            step_id=step_id,
            tool=contract.name,
            method=method.upper(),
            url=url,
            payload=payload,
            idempotency_key=resolved_key,
            headers=headers,
        )
        self._staged.append(req)
        return {
            "staged": True,
            "step_id": step_id,
            "tool": contract.name,
            "method": req.method,
            "url": req.url,
            "idempotency_key": resolved_key,
        }

    def verify(self, conditions: list[PostCondition]) -> list[VerificationResult]:
        results: list[VerificationResult] = []
        snapshot = list(self._staged)
        for cond in conditions:
            if cond.adapter != "http":
                continue
            try:
                passed = bool(cond.predicate(snapshot))
                detail = f"evaluated over {len(snapshot)} staged HTTP request(s)"
            except Exception as exc:
                passed = False
                detail = f"verification error: {exc}"
            results.append(
                VerificationResult(
                    name=cond.name,
                    adapter="http",
                    passed=passed,
                    detail=detail,
                )
            )
        return results

    def dispatch_staged(self, step_id: str) -> dict[str, Any]:
        for req in self._staged:
            if req.step_id == step_id:
                return self.transport.send(req.method, req.url, req.payload, req.headers)
        raise KeyError(f"No staged HTTP request found for step_id '{step_id}'")

    def execute_compensation(
        self,
        compensation_tool: str,
        comp_args: dict[str, Any],
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        if compensation_tool not in self._tool_builders:
            raise KeyError(
                f"No HTTP builder registered for compensation tool '{compensation_tool}'"
            )
        method, url, payload = self._tool_builders[compensation_tool](comp_args)
        headers: dict[str, str] = {}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return self.transport.send(method.upper(), url, payload, headers)

    def discard(self) -> None:
        self._staged = []
