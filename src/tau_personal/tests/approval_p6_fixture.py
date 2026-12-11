"""Temporary Native+V3+single Worker P6 rigs, all effects and credentials synthetic."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

from tau_agent.messages import TextContent
from tau_agent.tools import AgentToolResult, ToolCancellationToken, ToolExecutor, ToolUpdateCallback
from tau_agent.types import JSONValue
from tau_ai.fake import FakeProvider
from tau_personal.alwayson.approval_models import ApprovalActor
from tau_personal.alwayson.approvals import ApprovalStore
from tau_personal.alwayson.models import (
    Principal,
    Route,
    ServiceScope,
    SessionMode,
    VerifiedInbound,
)
from tau_personal.alwayson.store import PlatformStore
from tau_personal.runtime.alwayson_environment import AlwaysOnBinding
from tau_personal.runtime.approval_controls import ApprovalControls
from tau_personal.runtime.approval_flow import ApprovalFlow, current_effect_key
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.runtime.tool_registry import ManagedRegistry
from tau_personal.runtime.worker import Worker
from tau_personal.tests.approval_p5_fixture import (
    ACTION,
    NOW,
    SIBLING,
    STAMP,
    Rig,
    call,
    done,
    encode,
    settings,
    until,
)
from tau_personal.tests.approval_p5_fixture import (
    registry as original_registry,
)


@dataclass
class FlowRig:
    base: Rig
    flow: ApprovalFlow
    controls: ApprovalControls
    binding: AlwaysOnBinding
    calls: list[tuple[str, dict[str, JSONValue], str]] = field(default_factory=list)

    @property
    def code(self) -> str:
        return str(
            self.base.store.db.execute(
                "SELECT code FROM approval_requests WHERE run_id=1"
            ).fetchone()[0]
        )

    def actor(self, route: Route | None = None) -> ApprovalActor:
        return ApprovalActor(
            "synthetic-owner",
            Principal(
                "synthetic-transport-owner", True, frozenset({"approval_answer", "approval_view"})
            ),
            route or self.base.store.default_route,
        )

    async def park(self) -> None:
        self.base.worker.start()
        self.controls.start()
        self.base.store.admit_event(1, "prompt", "synthetic protected request", STAMP)
        self.base.worker.wake()
        await self.base.wait_run()
        assert self.flow.repo.get(1).ready

    async def answer(self, operation: str = "approve", external: str = "2") -> None:
        result = await self.controls.submit(
            self.actor(),
            VerifiedInbound(
                external, operation, "r1" if operation == "approval_cancel" else self.code
            ),
        )
        assert result.status == "accepted"

    async def recorded(self) -> None:
        await until(
            lambda: (
                self.base.store.db.execute("SELECT phase FROM runs WHERE id=1").fetchone()
                == ("approval_recorded",)
            )
        )
        assert not self.base.worker.failed

    async def close(self) -> None:
        await self.controls.aclose()
        await self.base.close()


def rig(
    root: Path,
    provider: FakeProvider | None = None,
    *,
    raw: ToolExecutor | None = None,
    effect_file: Path | None = None,
) -> FlowRig:
    cfg = settings(root)
    provider = provider or FakeProvider([[done(call())]])
    store = PlatformStore(
        cfg.data_dir / "telegram.sqlite3",
        binding=(123, 7, 7, str(cfg.cwd)),
        encode_delivery=encode,
        scope=ServiceScope("synthetic-owner", cfg.cwd),
        approval_access="inspect",
    )
    effects: list[tuple[str, str]] = []
    calls: list[tuple[str, dict[str, JSONValue], str]] = []

    async def effect(
        tool_call_id: str,
        arguments: Mapping[str, JSONValue],
        signal: ToolCancellationToken | None = None,
        on_update: ToolUpdateCallback | None = None,
    ) -> AgentToolResult:
        calls.append((tool_call_id, dict(arguments), current_effect_key()))
        if effect_file is not None:
            with effect_file.open("a") as stream:
                stream.write("synthetic-effect\n")
        if raw is not None:
            return await raw(tool_call_id, arguments, signal, on_update)
        return AgentToolResult(content=[TextContent(text="SYNTHETIC_PRIVATE_RAW_RESULT")])

    first, sibling = original_registry(effects).tools
    registry = ManagedRegistry.build([replace(first, executor=effect), sibling])
    repo = ApprovalStore(store, registry.identities)
    if repo.policy(ACTION).revision == 0:
        repo.set_rule(ACTION, "ask", expected_revision=0, now=STAMP)
    if repo.policy(SIBLING).revision == 0:
        repo.set_rule(SIBLING, "allow", expected_revision=0, now=STAMP)
    flow = ApprovalFlow(store, registry, cfg, now=lambda: NOW)
    hosts: list[CodingSessionHost] = []
    binding = AlwaysOnBinding(store, lambda: None, lambda: NOW, "UTC")

    async def factory(route: Route, mode: SessionMode, native: str | None) -> CodingSessionHost:
        del route, mode
        host = await CodingSessionHost.open(
            flow.settings,
            provider,
            session_id=native,
            fresh=native is None,
            alwayson=binding,
            approvals=flow,
        )
        hosts.append(host)
        return host

    worker = Worker(
        store, None, routed_factory=factory, park_runtime=flow, batch_wait=0, now_fn=lambda: NOW
    )
    binding.wake = worker.wake
    base = Rig(store, flow, worker, provider, hosts, effects)
    controls = ApprovalControls(flow, worker.wake)
    return FlowRig(base, flow, controls, binding, calls)
