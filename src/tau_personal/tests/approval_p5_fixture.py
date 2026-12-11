"""Explicit offline managed Runtime/Native Worker rigs; no transport or real effects."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from tau_agent.messages import AssistantMessage, TextContent, ToolCall
from tau_agent.provider_events import AssistantDoneEvent
from tau_agent.tools import AgentToolResult, ToolCancellationToken, ToolExecutor, ToolUpdateCallback
from tau_agent.types import JSONValue
from tau_ai.fake import FakeProvider
from tau_personal.alwayson.approval_freeze import canonical
from tau_personal.alwayson.approval_models import PolicyMode
from tau_personal.alwayson.approvals import ApprovalStore
from tau_personal.alwayson.models import Route, ServiceScope, SessionMode
from tau_personal.alwayson.store import PlatformStore
from tau_personal.runtime.alwayson_environment import AlwaysOnBinding
from tau_personal.runtime.approvals_runtime import ApprovalRuntime
from tau_personal.runtime.host import CodingSessionHost, HostSettings
from tau_personal.runtime.tool_registry import ManagedRegistry, ManagedTool
from tau_personal.runtime.worker import Worker

ACTION, SIBLING = "managed_action", "managed_sibling"
NOW = datetime(2026, 3, 27, 8, tzinfo=UTC)
STAMP = NOW.isoformat(timespec="microseconds")


def encode(text: str) -> tuple[str, ...]:
    return (text,)


def done(*calls: ToolCall, text: str = "synthetic final") -> AssistantDoneEvent:
    reason: Literal["stop", "toolUse"] = "toolUse" if calls else "stop"
    return AssistantDoneEvent(
        reason=reason,
        message=AssistantMessage(
            content=list(calls) if calls else [TextContent(text=text)], stop_reason=reason
        ),
    )


def call(name: str = ACTION, ident: str = "synthetic-call") -> ToolCall:
    return ToolCall(id=ident, name=name, arguments={"value": "ORIGINAL"})


async def until(test: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not test():
            await asyncio.sleep(0.002)


def settings(root: Path) -> HostSettings:
    work = root / "work"
    work.mkdir(exist_ok=True)
    return HostSettings(work, root / "state", "fake", 1_000_000, alwayson_enabled=True)


def registry(effects: list[tuple[str, str]], *, effect_file: Path | None = None) -> ManagedRegistry:
    def validate(arguments: Mapping[str, JSONValue]) -> None:
        if not isinstance(arguments.get("value"), str):
            raise ValueError("synthetic private validator details")

    def preview(arguments: Mapping[str, JSONValue]) -> str:
        del arguments
        return "修改合成测试资源，不含原始参数。"

    def filtered(result: AgentToolResult) -> AgentToolResult:
        del result
        return AgentToolResult(content=[TextContent(text="合成效果已完成。")])

    tools: list[ManagedTool] = []
    for name in (ACTION, SIBLING):

        def executor(selected: str) -> ToolExecutor:
            async def effect(
                tool_call_id: str,
                arguments: Mapping[str, JSONValue],
                signal: ToolCancellationToken | None = None,
                on_update: ToolUpdateCallback | None = None,
            ) -> AgentToolResult:
                del arguments, signal, on_update
                effects.append((selected, tool_call_id))
                if effect_file is not None:
                    effect_file.write_text("synthetic effect")
                return AgentToolResult(content=[TextContent(text="SYNTHETIC_RAW_RESULT")])

            return effect

        tools.append(
            ManagedTool(
                name,
                "合成测试工具",
                "v1",
                canonical(
                    {
                        "type": "object",
                        "properties": {"value": {"type": "string"}},
                        "required": ["value"],
                    }
                ),
                executor(name),
                validate,
                preview,
                filtered,
                "synthetic local effect; unknown must not be retried",
            )
        )
    return ManagedRegistry.build(tools)


@dataclass
class Rig:
    store: PlatformStore
    runtime: ApprovalRuntime
    worker: Worker
    provider: FakeProvider
    hosts: list[CodingSessionHost]
    effects: list[tuple[str, str]]

    async def wait_run(self, run_id: int = 1) -> None:
        await until(
            lambda: (
                self.store.db.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()
                not in (None, ("running",))
                and self.worker.active is None
            )
        )
        if self.worker.runner is not None and self.worker.runner.done():
            self.worker.runner.result()

    async def close(self) -> None:
        await self.worker.aclose()
        self.runtime.active = False
        self.store.aclose()


def rig(
    root: Path, provider: FakeProvider, *, mode: PolicyMode = "ask", effect_file: Path | None = None
) -> Rig:
    cfg = settings(root)
    state = PlatformStore(
        cfg.data_dir / "telegram.sqlite3",
        binding=(123, 7, 7, str(cfg.cwd)),
        encode_delivery=encode,
        scope=ServiceScope("synthetic-owner", cfg.cwd),
        approval_access="inspect",
    )
    effects: list[tuple[str, str]] = []
    registered = registry(effects, effect_file=effect_file)
    repo = ApprovalStore(state, registered.identities)
    if repo.policy(ACTION).revision == 0:
        repo.set_rule(ACTION, mode, expected_revision=0, now=STAMP)
    if repo.policy(SIBLING).revision == 0:
        repo.set_rule(SIBLING, "allow", expected_revision=0, now=STAMP)
    runtime = ApprovalRuntime(state, registered, cfg, now=lambda: NOW)
    binding = AlwaysOnBinding(state, lambda: None, lambda: NOW, "UTC")
    hosts: list[CodingSessionHost] = []

    async def factory(route: Route, selected: SessionMode, native: str | None) -> CodingSessionHost:
        del route, selected
        host = await CodingSessionHost.open(
            cfg,
            provider,
            session_id=native,
            fresh=native is None,
            alwayson=binding,
            approvals=runtime,
        )
        hosts.append(host)
        return host

    worker = Worker(
        state, None, routed_factory=factory, park_runtime=runtime, batch_wait=0, now_fn=lambda: NOW
    )
    return Rig(state, runtime, worker, provider, hosts, effects)
