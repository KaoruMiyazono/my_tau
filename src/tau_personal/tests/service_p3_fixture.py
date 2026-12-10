"""Typed disposable async Source/Sender fixtures; no listener or real transport."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

from tau_agent.messages import AgentMessage, AssistantMessage, TextContent, UserMessage
from tau_agent.provider import ModelProvider
from tau_agent.provider_events import AssistantDoneEvent
from tau_agent.tools import AgentTool
from tau_ai.events import AssistantMessageEvent
from tau_ai.fake import FakeProvider
from tau_ai.provider import CancellationToken
from tau_personal.alwayson.models import (
    Delivery,
    PreparedSource,
    Principal,
    Route,
    SendOutcome,
    ServiceScope,
    SessionMode,
    VerifiedInbound,
)
from tau_personal.alwayson.ports import DeliveryEncoder, Ingress
from tau_personal.alwayson.schema import DEFAULT_INSTANCE
from tau_personal.alwayson.store import PlatformStore
from tau_personal.application.service import Service
from tau_personal.runtime.alwayson_environment import AlwaysOnBinding
from tau_personal.runtime.host import CodingSessionHost, HostSettings
from tau_personal.runtime.timers import TimerLoop
from tau_personal.runtime.worker import Worker

NOW = datetime(2026, 3, 27, 8, tzinfo=UTC)


def encode(text: str) -> tuple[str, ...]:
    return (text,)


def answer(text: str = "synthetic result") -> AssistantDoneEvent:
    return AssistantDoneEvent(
        reason="stop",
        message=AssistantMessage(content=[TextContent(text=text)], stop_reason="stop"),
    )


def texts(messages: Sequence[AgentMessage]) -> str:
    return "\n".join(
        message.text for message in messages if isinstance(message, (UserMessage, AssistantMessage))
    )


async def until(test: Callable[[], bool]) -> None:
    async with asyncio.timeout(4):
        while not test():
            await asyncio.sleep(0.005)


class BlockingProvider(FakeProvider):
    def __init__(self) -> None:
        super().__init__([])
        self.started, self.cleaning, self.release = (
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
        )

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
        del signal, session_id
        self.calls.append((model, system, list(messages), list(tools)))

        async def stream() -> AsyncIterator[AssistantMessageEvent]:
            self.started.set()
            try:
                await asyncio.Event().wait()
                yield answer()
            finally:
                self.cleaning.set()
                await self.release.wait()

        return stream()


class MockSource:
    def __init__(
        self, instance_id: str, workspace: Path, *, trace: list[str] | None = None
    ) -> None:
        self.instance_id, self.workspace = instance_id, workspace
        self.trace = trace if trace is not None else []
        self.queue: asyncio.Queue[VerifiedInbound] = asyncio.Queue()
        self.received = asyncio.Event()
        self.ingress: Ingress | None = None
        self.closed = False
        self.fail_prepare = False
        self.fail_run = False

    async def prepare(self) -> PreparedSource:
        self.trace.append("prepare:" + self.instance_id)
        if self.fail_prepare:
            raise RuntimeError("SYNTHETIC_PRIVATE_PREPARE")
        return PreparedSource(
            self.instance_id,
            "telegram" if self.instance_id.startswith("telegram:") else "web",
            Principal("synthetic-owner", True, frozenset({"prompt"})),
            "synthetic-identity",
            "7" if self.instance_id == DEFAULT_INSTANCE else "synthetic-peer",
            "7" if self.instance_id == DEFAULT_INSTANCE else "synthetic-target",
            (123, 7, 7, str(self.workspace)) if self.instance_id == DEFAULT_INSTANCE else None,
        )

    async def run(self, ingress: Ingress) -> None:
        self.ingress = ingress
        self.trace.append("receive:" + self.instance_id)
        if self.fail_run:
            raise RuntimeError("SYNTHETIC_PRIVATE_RUN")
        while not self.closed:
            message = await self.queue.get()
            try:
                await ingress.accept(message)
                self.received.set()
            finally:
                self.queue.task_done()

    async def stop_receiving(self) -> None:
        self.trace.append("stop:" + self.instance_id)
        self.closed = True

    async def aclose(self) -> None:
        self.trace.append("source-close:" + self.instance_id)
        self.closed = True


class MockSender:
    def __init__(self, instance_id: str, *, trace: list[str] | None = None) -> None:
        self.instance_id = instance_id
        self.sent: list[Delivery] = []
        self.outcomes: list[SendOutcome] = []
        self.trace = trace if trace is not None else []
        self.entered = asyncio.Event()
        self.release: asyncio.Event | None = None
        self.fail = False

    @property
    def encode_delivery(self) -> DeliveryEncoder:
        return encode

    async def send(self, delivery: Delivery) -> SendOutcome:
        assert delivery.channel_instance == self.instance_id
        self.entered.set()
        self.sent.append(delivery)
        if self.release is not None:
            await self.release.wait()
        if self.fail:
            raise RuntimeError("SYNTHETIC_PRIVATE_SEND")
        return self.outcomes.pop(0) if self.outcomes else SendOutcome("sent")

    async def aclose(self) -> None:
        self.trace.append("sender-close:" + self.instance_id)


def configured(root: Path) -> HostSettings:
    work = root / "work"
    work.mkdir(exist_ok=True)
    return HostSettings(work, root / "state", "fake", 1_000_000, alwayson_enabled=True)


def make_service(
    root: Path,
    provider: ModelProvider,
    *,
    count: int = 2,
    batch_wait: float = 0,
    trace: list[str] | None = None,
) -> tuple[Service, list[MockSource], list[MockSender]]:
    cfg = configured(root)
    instances = [DEFAULT_INSTANCE] + [f"web:mock{i}" for i in range(1, count)]
    sources = [MockSource(instance, cfg.cwd, trace=trace) for instance in instances]
    senders = [MockSender(instance, trace=trace) for instance in instances]

    async def bootstrap(service: Service, prepared: tuple[PreparedSource, ...]) -> None:
        del prepared
        service.store = PlatformStore(
            cfg.data_dir / "telegram.sqlite3",
            binding=(123, 7, 7, str(cfg.cwd)),
            encode_delivery=encode,
            scope=ServiceScope("synthetic-owner", cfg.cwd),
        )
        service.store.recover()

        async def open_host(
            route: Route, mode: SessionMode, native_id: str | None
        ) -> CodingSessionHost:
            del route, mode
            return await CodingSessionHost.open(
                cfg,
                provider,
                session_id=native_id,
                fresh=native_id is None,
                alwayson=service.alwayson,
                memory=service.memory,
            )

        service.worker = Worker(
            service.store,
            None,
            routed_factory=open_host,
            batch_wait=batch_wait,
            now_fn=lambda: NOW,
        )
        service.timer_loop = TimerLoop(
            service.store,
            routed=True,
            on_event_queued=service.worker.wake,
            now_fn=lambda: NOW,
        )
        service.alwayson = AlwaysOnBinding(
            service.store, service.timer_loop.wake, lambda: NOW, "UTC"
        )

    return (
        Service(
            sources,
            senders,
            bootstrap,
            multichannel=True,
            now=lambda: NOW,
            clock=NOW.timestamp,
        ),
        sources,
        senders,
    )
