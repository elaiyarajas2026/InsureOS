"""MCP-style tool registry (SPEC §5: agents act on core systems only through tools).

Each tool has a typed input and output model, so arguments are validated before execution and results
are validated after it. `list_tools()` returns MCP-shaped descriptors ({name, description, inputSchema}).

Governance enforced on every call:
* an agent may only call tools in its `allowed_tools` (ToolPermissionError otherwise);
* tools with side effects are blocked during the *analyze* phase - they run only in the *act* phase,
  i.e. after the governance gate passed or a human approved (GOV-AUTH §2.1). Read-only tools, and
  side-effect tools marked `safe_before_approval` (e.g. drafting a document), are always allowed;
* every call is timed and recorded as a ToolCallRecord for the audit ledger.
"""
from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.agents import ToolCallRecord

Phase = Literal["analyze", "act", "api"]
SUMMARY_LIMIT = 2_000


class ToolError(RuntimeError):
    pass


class ToolPermissionError(ToolError):
    pass


class ToolNotFoundError(ToolError):
    pass


@dataclass
class ToolContext:
    """Per-run execution context handed to tools."""

    session: AsyncSession
    trace_id: str
    agent_id: str
    run_id: str | None = None
    allowed_tools: frozenset[str] | None = None  # None = unrestricted (API / tests)
    phase: Phase = "analyze"
    records: list[ToolCallRecord] = field(default_factory=list)

    async def call(self, name: str, args: dict[str, Any] | BaseModel | None = None, **kwargs: Any) -> Any:
        return await registry.call(self, name, args if args is not None else kwargs)


@dataclass
class ToolSpec:
    name: str
    description: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    fn: Callable[[ToolContext, Any], Awaitable[Any]]
    side_effects: bool = False
    safe_before_approval: bool = False
    tags: tuple[str, ...] = ()

    def descriptor(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_model.model_json_schema(),
            "outputSchema": self.output_model.model_json_schema(),
            "annotations": {"readOnlyHint": not self.side_effects, "idempotentHint": True,
                            "requiresApproval": self.side_effects and not self.safe_before_approval},
            "tags": list(self.tags),
        }


def _summary(out: BaseModel) -> dict[str, Any] | str:
    data = out.model_dump(mode="json")
    text = json.dumps(data, default=str)
    if len(text) <= SUMMARY_LIMIT:
        return data
    return {"truncated": True, "bytes": len(text), "preview": text[:SUMMARY_LIMIT]}


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> ToolSpec:
        if spec.name in self._tools:
            raise ValueError(f"tool {spec.name!r} already registered")
        self._tools[spec.name] = spec
        return spec

    def tool(self, name: str, description: str, *, input_model: type[BaseModel], output_model: type[BaseModel],
             side_effects: bool = False, safe_before_approval: bool = False, tags: tuple[str, ...] = ()):
        def deco(fn):
            self.register(ToolSpec(name, description, input_model, output_model, fn, side_effects,
                                   safe_before_approval, tags))
            return fn
        return deco

    def get(self, name: str) -> ToolSpec:
        try:
            return self._tools[name]
        except KeyError:
            raise ToolNotFoundError(f"unknown tool {name!r}") from None

    def names(self) -> list[str]:
        return sorted(self._tools)

    def list_tools(self, names: list[str] | None = None) -> list[dict[str, Any]]:
        return [self._tools[n].descriptor() for n in sorted(names or self._tools) if n in self._tools]

    async def call(self, ctx: ToolContext, name: str, args: dict[str, Any] | BaseModel) -> Any:
        spec = self.get(name)
        if ctx.allowed_tools is not None and name not in ctx.allowed_tools:
            raise ToolPermissionError(f"agent {ctx.agent_id} is not permitted to call {name!r}")
        if spec.side_effects and not spec.safe_before_approval and ctx.phase == "analyze":
            raise ToolPermissionError(
                f"{name!r} changes state and may only run after the governance gate (GOV-AUTH §2.1); "
                "propose it as an action instead")
        raw = args.model_dump() if isinstance(args, BaseModel) else dict(args)
        start = time.perf_counter()
        try:
            payload = spec.input_model.model_validate(raw)
        except ValidationError as exc:
            ctx.records.append(ToolCallRecord(tool_name=name, arguments=raw, latency_ms=0, success=False,
                                              error=f"invalid arguments: {exc.error_count()} error(s)"))
            raise
        try:
            out = spec.output_model.model_validate(await spec.fn(ctx, payload))
        except Exception as exc:
            ctx.records.append(ToolCallRecord(tool_name=name, arguments=payload.model_dump(mode="json"),
                                              latency_ms=int((time.perf_counter() - start) * 1000),
                                              success=False, error=f"{type(exc).__name__}: {exc}"))
            raise
        ctx.records.append(ToolCallRecord(tool_name=name, arguments=payload.model_dump(mode="json"),
                                          result_summary=_summary(out),
                                          latency_ms=int((time.perf_counter() - start) * 1000)))
        return out


registry = ToolRegistry()
tool = registry.tool
