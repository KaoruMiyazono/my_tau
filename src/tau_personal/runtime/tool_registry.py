"""Explicit audited managed-tool descriptors, not discovery by name/schema alone."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from tau_agent.tools import AgentToolResult, ToolExecutor
from tau_agent.types import JSONValue
from tau_personal.alwayson.approval_freeze import canonical, parse_arguments_json, text
from tau_personal.alwayson.approval_models import ApprovalFailure, ToolIdentity


@dataclass(frozen=True, slots=True)
class ManagedTool:
    name: str
    label: str
    revision: str
    schema: str = field(repr=False)
    executor: ToolExecutor = field(repr=False)
    validate: Callable[[Mapping[str, JSONValue]], None] = field(repr=False)
    preview: Callable[[Mapping[str, JSONValue]], str] = field(repr=False)
    filter_result: Callable[[AgentToolResult], AgentToolResult] = field(repr=False)
    effect_contract: str = field(repr=False)
    timeout: float = 60.0
    read_only: bool = False

    def __post_init__(self) -> None:
        if (
            not re.fullmatch(r"managed_[a-z][a-z0-9_]{0,63}", self.name)
            or type(self.read_only) is not bool
            or type(self.timeout) not in {int, float}
            or not math.isfinite(self.timeout)
            or not 0 < self.timeout <= 180
        ):
            raise ApprovalFailure("contract")
        text(self.label, 80)
        text(self.revision)
        text(self.effect_contract, 512)
        parsed = parse_arguments_json(self.schema)
        if parsed.get("type") != "object":
            raise ApprovalFailure("contract")
        object.__setattr__(self, "schema", canonical(parsed))
        if not all(
            callable(fn) for fn in (self.executor, self.validate, self.preview, self.filter_result)
        ):
            raise ApprovalFailure("contract")

    @property
    def identity(self) -> ToolIdentity:
        return ToolIdentity(
            self.name, hashlib.sha256(self.schema.encode()).hexdigest(), self.revision, self.label
        )

    @property
    def parameters(self) -> dict[str, JSONValue]:
        return parse_arguments_json(self.schema)

    def arguments(self, arguments: Mapping[str, JSONValue]) -> dict[str, JSONValue]:
        encoded = canonical(dict(arguments))
        copied = parse_arguments_json(encoded)
        self.validate(copied)  # must validate without filling defaults or rewriting values
        if canonical(copied) != encoded:
            raise ApprovalFailure("contract")
        return parse_arguments_json(encoded)

    def summary(self, arguments: Mapping[str, JSONValue]) -> str:
        encoded = canonical(dict(arguments))
        copied = parse_arguments_json(encoded)
        result = self.preview(copied)
        if canonical(copied) != encoded:
            raise ApprovalFailure("contract")
        return text(result, 512)


@dataclass(frozen=True, slots=True)
class ManagedRegistry:
    tools: tuple[ManagedTool, ...]

    def __post_init__(self) -> None:
        if not self.tools or len(self.tools) > 64 or len(self.names) != len(self.tools):
            raise ApprovalFailure("contract")

    @classmethod
    def build(cls, tools: Sequence[ManagedTool]) -> ManagedRegistry:
        return cls(tuple(tools))

    @property
    def names(self) -> frozenset[str]:
        return frozenset(tool.name for tool in self.tools)

    @property
    def identities(self) -> tuple[ToolIdentity, ...]:
        return tuple(tool.identity for tool in self.tools)

    def tool(self, name: str) -> ManagedTool:
        return next(tool for tool in self.tools if tool.name == name)
