"""Owned locked temporary Service, actual Native hosts and in-memory async adapters."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from tau_agent.messages import AgentMessage, TextContent, ToolCall
from tau_agent.tools import (
    AgentTool,
    AgentToolResult,
    ToolCancellationToken,
    ToolExecutor,
    ToolUpdateCallback,
)
from tau_agent.types import JSONValue
from tau_ai.events import AssistantMessageEvent
from tau_ai.fake import FakeProvider
from tau_ai.provider import CancellationToken
from tau_personal.alwayson.approvals import ApprovalStore
from tau_personal.alwayson.models import (
    PreparedSource,
    Principal,
    Route,
    ServiceScope,
    SessionMode,
    VerifiedInbound,
)
from tau_personal.alwayson.store import PlatformStore
from tau_personal.application.cli import process_lock
from tau_personal.application.service import Service
from tau_personal.memory import MemoryConfig, MemoryScope
from tau_personal.runtime.alwayson_environment import AlwaysOnBinding
from tau_personal.runtime.approval_flow import ApprovalFlow, current_effect_key
from tau_personal.runtime.host import CodingSessionHost, HostSettings
from tau_personal.runtime.memory_consolidation import ConsolidationClient
from tau_personal.runtime.memory_gate import GateClient
from tau_personal.runtime.memory_runtime import MemoryRuntime
from tau_personal.runtime.timers import TimerLoop
from tau_personal.runtime.worker import Worker
from tau_personal.tests.approval_p5_fixture import (
    ACTION,
    NOW,
    SIBLING,
    done,
    encode,
)
from tau_personal.tests.approval_p5_fixture import (
    registry as original_registry,
)
from tau_personal.tests.service_p3_fixture import MockSender, MockSource, until

TG, WEB = "telegram:primary", "web:local"


class CountedProvider(FakeProvider):
    def __init__(self, script: Sequence[Sequence[AssistantMessageEvent]]) -> None:
        super().__init__([list(events) for events in script])
        self.active = self.peak = 0
        self.native_ids: list[str | None] = []

    def stream_response(
        self,
        *,
        model: str,
        system: str,
        messages: list[AgentMessage],
        tools: list[AgentTool],
        signal: CancellationToken | None = None,
        session_id: str | None = None,
    ) -> AsyncIterator[AssistantMessageEvent]:
        self.native_ids.append(session_id)
        stream = super().stream_response(
            model=model,
            system=system,
            messages=messages,
            tools=tools,
            signal=signal,
            session_id=session_id,
        )

        async def counted() -> AsyncIterator[AssistantMessageEvent]:
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                async for event in stream:
                    yield event
            finally:
                self.active -= 1

        return counted()


class OwnerSource(MockSource):
    def __init__(self, instance: str, workspace: Path, trace: list[str]) -> None:
        super().__init__(instance, workspace, trace=trace)
        self.capabilities = frozenset(
            {"prompt", "local_control", "approval_view", "approval_answer"}
        )
        self.private = True

    async def prepare(self) -> PreparedSource:
        prepared = await super().prepare()
        return replace(
            prepared,
            principal=Principal("transport:" + self.instance_id, self.private, self.capabilities),
        )


@dataclass
class Clock:
    value: datetime = NOW

    def now(self) -> datetime:
        return self.value

    def seconds(self) -> float:
        return self.value.timestamp()


@dataclass
class Rig:
    root: Path
    settings: HostSettings
    provider: CountedProvider
    gate: FakeProvider
    auxiliary: FakeProvider
    clock: Clock
    service: Service
    sources: dict[str, OwnerSource]
    senders: dict[str, MockSender]
    flow: ApprovalFlow | None = None
    hosts: list[tuple[Route, SessionMode, CodingSessionHost]] = field(default_factory=list)
    effects: list[tuple[str, dict[str, JSONValue], str]] = field(default_factory=list)
    siblings: list[str] = field(default_factory=list)
    trace: list[str] = field(default_factory=list)
    lock: ExitStack = field(default_factory=ExitStack)

    @property
    def store(self) -> PlatformStore:
        assert self.service.store is not None
        return self.service.store

    @property
    def worker(self) -> Worker:
        assert self.service.worker is not None
        return self.service.worker

    def route(self, instance: str) -> Route:
        return self.service.ingresses[instance].route

    async def start(self) -> None:
        self.lock.enter_context(process_lock(self.settings.data_dir))
        try:
            await self.service.start()
            await self.service.receive()
        except BaseException:
            self.lock.close()
            raise

    async def send(self, instance: str, ident: str, text: str, operation: str = "prompt") -> None:
        source = self.sources[instance]
        source.queue.put_nowait(VerifiedInbound(ident, operation, text))
        await asyncio.wait_for(source.queue.join(), 5)

    async def idle(self, calls: int) -> None:
        await until(
            lambda: (
                len(self.provider.calls) == calls
                and self.worker.active is None
                and not self.worker.batching
            )
        )
        assert not self.worker.failed

    async def parked(self) -> int:
        await until(
            lambda: (
                self.store.db.execute(
                    "SELECT 1 FROM approval_requests a JOIN runs r ON r.id=a.run_id "
                    "WHERE r.status='parked' AND a.ready_at IS NOT NULL"
                ).fetchone()
                is not None
                and self.worker.active is None
            )
        )
        return int(
            self.store.db.execute(
                "SELECT a.run_id FROM approval_requests a JOIN runs r ON r.id=a.run_id "
                "WHERE r.status='parked'"
            ).fetchone()[0]
        )

    def code(self, run: int) -> str:
        return str(
            self.store.db.execute(
                "SELECT code FROM approval_requests WHERE run_id=?", (run,)
            ).fetchone()[0]
        )

    async def recorded(self, run: int) -> None:
        await until(
            lambda: (
                self.store.db.execute("SELECT phase FROM runs WHERE id=?", (run,)).fetchone()
                == ("approval_recorded",)
            )
        )
        assert not self.worker.failed

    async def close(self) -> None:
        try:
            await self.service.aclose()
        finally:
            self.lock.close()


def make(
    root: Path,
    script: Sequence[Sequence[AssistantMessageEvent]],
    *,
    memory: bool = True,
    raw: ToolExecutor | None = None,
    count: int = 2,
) -> Rig:
    work = root / "work"
    work.mkdir(parents=True, exist_ok=True)
    mem = (
        MemoryConfig(
            root / "shared-memory",
            MemoryScope("synthetic-owner", work),
            enabled=True,
            auto_recall=True,
            consolidation_enabled=True,
        )
        if memory
        else None
    )
    cfg = HostSettings(work, root / "state", "fake", 1_000_000, alwayson_enabled=True, memory=mem)
    trace: list[str] = []
    clock, provider, gate, auxiliary = (
        Clock(),
        CountedProvider(script),
        FakeProvider([]),
        FakeProvider([]),
    )
    instances = [TG, WEB] + [f"web:extra{i}" for i in range(max(0, count - 2))]
    sources = {instance: OwnerSource(instance, cfg.cwd, trace) for instance in instances}
    senders = {instance: MockSender(instance, trace=trace) for instance in instances}

    async def bootstrap(service: Service, prepared: tuple[PreparedSource, ...]) -> None:
        del prepared
        store = PlatformStore(
            cfg.data_dir / "telegram.sqlite3",
            binding=(123, 7, 7, str(cfg.cwd)),
            scope=ServiceScope("synthetic-owner", cfg.cwd),
            encode_delivery=encode,
            approval_access="inspect",
        )
        service.store = store
        store.recover()
        if mem is not None:
            service.memory = MemoryRuntime(mem)
            await service.memory.start()
        first, sibling = original_registry([]).tools

        async def effect(
            tool_call_id: str,
            arguments: Mapping[str, JSONValue],
            signal: ToolCancellationToken | None = None,
            on_update: ToolUpdateCallback | None = None,
        ) -> AgentToolResult:
            assert provider.active == 0 and service.worker is not None
            assert service.worker.active is asyncio.current_task()
            key = current_effect_key()
            copied = json.loads(json.dumps(dict(arguments)))
            rig.effects.append((tool_call_id, copied, key))
            with (root / "synthetic-effects.jsonl").open("a") as stream:
                stream.write(json.dumps([tool_call_id, copied, key]) + "\n")
            if raw is not None:
                return await raw(tool_call_id, arguments, signal, on_update)
            return AgentToolResult(content=[TextContent(text="SYNTHETIC_PRIVATE_RAW_RESULT")])

        from tau_personal.runtime.tool_registry import ManagedRegistry

        async def sibling_effect(
            tool_call_id: str,
            arguments: Mapping[str, JSONValue],
            signal: ToolCancellationToken | None = None,
            on_update: ToolUpdateCallback | None = None,
        ) -> AgentToolResult:
            rig.siblings.append(tool_call_id)
            return AgentToolResult(content=[TextContent(text="SYNTHETIC_SIBLING")])

        registry = ManagedRegistry.build(
            [replace(first, executor=effect), replace(sibling, executor=sibling_effect)]
        )
        repo = ApprovalStore(store, registry.identities)
        if repo.policy(ACTION).revision == 0:
            repo.set_rule(
                ACTION,
                "ask",
                expected_revision=0,
                now=clock.now().isoformat(timespec="microseconds"),
            )
        if repo.policy(SIBLING).revision == 0:
            repo.set_rule(
                SIBLING,
                "allow",
                expected_revision=0,
                now=clock.now().isoformat(timespec="microseconds"),
            )
        flow = ApprovalFlow(store, registry, cfg, now=clock.now)
        rig.flow, service.approvals = flow, flow

        async def factory(route: Route, mode: SessionMode, native: str | None) -> CodingSessionHost:
            host = await CodingSessionHost.open(
                cfg,
                provider,
                session_id=native,
                fresh=native is None,
                alwayson=service.alwayson,
                approvals=flow,
                memory=service.memory,
                gate=GateClient(gate, cfg.model),
                consolidator=ConsolidationClient(auxiliary, cfg.model),
                allow_consolidation=True,
            )
            rig.hosts.append((route, mode, host))
            return host

        service.worker = Worker(
            store, None, routed_factory=factory, park_runtime=flow, now_fn=clock.now, batch_wait=0
        )
        service.timer_loop = TimerLoop(
            store,
            on_event_queued=service.worker.wake,
            now_fn=clock.now,
            routed=True,
            approvals=flow,
        )
        service.alwayson = AlwaysOnBinding(store, service.timer_loop.wake, clock.now, "UTC")

    service = Service(
        list(sources.values()),
        list(senders.values()),
        bootstrap,
        now=clock.now,
        clock=clock.seconds,
        multichannel=True,
    )
    rig = Rig(root, cfg, provider, gate, auxiliary, clock, service, sources, senders, trace=trace)
    return rig


def tool(name: str, ident: str, args: dict[str, JSONValue]) -> list[AssistantMessageEvent]:
    return [done(ToolCall(id=ident, name=name, arguments=args))]
