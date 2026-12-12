"""Authenticated-callers-only passive Web SDK; one existing Service/Worker/platform owner.

No HTTP authentication lives here. The adapter MUST validate its owner before calls.
Only current requests may call Native; no timer/approval/collector or automatic memory.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncGenerator
from contextlib import ExitStack
from dataclasses import dataclass, field
from uuid import uuid4

from tau_agent.provider import ModelProvider
from tau_personal.alwayson.models import (
    Delivery,
    PreparedSource,
    Principal,
    Route,
    SendOutcome,
    ServiceScope,
    VerifiedInbound,
)
from tau_personal.alwayson.ports import Ingress
from tau_personal.alwayson.store import PlatformStore
from tau_personal.application.cli import process_lock
from tau_personal.application.service import BoundIngress, Service
from tau_personal.runtime.host import CodingSessionHost, HostSettings
from tau_personal.runtime.web_environment import WebTools
from tau_personal.runtime.worker import Worker

INSTANCE = "web:primary"


class WebRefused(RuntimeError):
    pass


@dataclass
class Stream:
    room: str
    queue: asyncio.Queue[str] = field(default_factory=lambda: asyncio.Queue(128))
    chars: int = 0
    truncated: bool = False

    def delta(self, text: str) -> None:
        if self.chars + len(text) > 200000 or self.queue.full():
            self.truncated = True
            return
        self.chars += len(text)
        self.queue.put_nowait(text)


class Source:
    async def prepare(self) -> PreparedSource:
        return PreparedSource(
            INSTANCE,
            "web",
            Principal("authenticated-web-owner", True, frozenset({"prompt"})),
            "passive-web-v1",
            "reserved",
            "reserved",
        )

    async def run(self, ingress: Ingress) -> None:
        await asyncio.Event().wait()

    async def stop_receiving(self) -> None:
        pass

    async def aclose(self) -> None:
        pass


class Sender:
    instance_id = INSTANCE

    @staticmethod
    def encode_delivery(text: str) -> tuple[str, ...]:
        return (text,)

    async def send(self, delivery: Delivery) -> SendOutcome:
        # HTTP explicitly fetches outcomes; never claim browser receipt or auto resend.
        return SendOutcome("uncertain")

    async def aclose(self) -> None:
        pass


class PassiveWeb:
    def __init__(
        self, settings: HostSettings, provider: ModelProvider, owner: str, tools: WebTools
    ) -> None:
        if not settings.web_read_tools or settings.alwayson_enabled or settings.memory is not None:
            raise WebRefused("Passive Web requires an isolated read-only profile")
        self.settings, self.provider, self.owner, self.tools = settings, provider, owner, tools
        self.streams: dict[int, Stream] = {}
        self.health_events: set[int] = set()
        self.tools.permitted = self._health_allowed
        self.lock = ExitStack()
        self.closed = False
        self.failed = False
        self._closing = False
        self._started = False
        self._close_task: asyncio.Task[None] | None = None
        self.supervisor: asyncio.Task[None] | None = None
        self.service = Service(
            [Source()], [Sender()], self._bootstrap, multichannel=True, passive=True
        )

    @property
    def store(self) -> PlatformStore:
        if self.service.store is None or self.closed:
            raise WebRefused("Web runtime unavailable")
        return self.service.store

    async def _bootstrap(self, service: Service, prepared: tuple[PreparedSource, ...]) -> None:
        # V3 retains an unused legacy compatibility namespace; zeros do not grant Telegram identity.
        service.store = PlatformStore(
            self.settings.data_dir / "telegram.sqlite3",
            binding=(0, 0, 0, str(self.settings.cwd.resolve())),
            scope=ServiceScope(self.owner, self.settings.cwd),
            encode_delivery=Sender.encode_delivery,
        )
        service.store.recover()

        async def factory(route: Route, mode: str, native: str | None) -> CodingSessionHost:
            if mode != "main":
                raise WebRefused("Passive Web refuses patrol")
            return await CodingSessionHost.open(
                self.settings,
                self.provider,
                session_id=native,
                fresh=native is None,
                web_tools=self.tools,
            )

        service.worker = Worker(
            service.store,
            None,
            routed_factory=factory,
            passive=True,
            on_text=self._delta,
            batch_wait=0,
        )

    async def start(self) -> None:
        if self._started or self.closed:
            raise WebRefused("Web runtime may only be started once")
        self._started = True
        try:
            self.lock.enter_context(process_lock(self.settings.data_dir))
            await self.service.start()
            await self.service.receive()
            self.supervisor = asyncio.create_task(self._supervise(), name="passive-web-supervisor")
        except BaseException:
            await self.aclose()
            raise

    async def _supervise(self) -> None:
        try:
            await self.service.supervise()
        except asyncio.CancelledError:
            if not self._closing:
                self.failed = True
                self._begin_close()
            raise
        except Exception:
            self.failed = True
            self._begin_close()

    def _begin_close(self) -> asyncio.Task[None]:
        self.service.accepting = False
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close(), name="passive-web-close")
            # Observe background failure without hiding it from explicit aclose callers.
            self._close_task.add_done_callback(
                lambda task: None if task.cancelled() else task.exception()
            )
        return self._close_task

    def _health_allowed(self) -> bool:
        worker = self.service.worker
        return bool(
            not self.closed
            and not self._closing
            and self.service.accepting
            and worker is not None
            and worker.active is not None
            and not worker.active.done()
            and not worker.active.cancelling()
            and worker.active_request_id in self.health_events
        )

    def _delta(self, route: Route, event: int, text: str) -> None:
        stream = self.streams.get(event)
        if stream is not None:
            stream.delta(text)

    def route(self, room: str) -> Route:
        if not re.fullmatch(r"w_[a-f0-9]{32}", room):
            raise WebRefused("Unknown session")
        row = self.store.db.execute(
            "SELECT r.id FROM conversations c JOIN reply_routes r ON r.conversation_id=c.id "
            "WHERE c.instance_id=? AND c.peer_ref=?",
            (INSTANCE, room),
        ).fetchone()
        if row is None:
            raise WebRefused("Unknown session")
        return self.store.route(str(row[0]))

    def sessions(self) -> list[dict[str, str]]:
        rows = self.store.db.execute(
            "SELECT c.peer_ref,n.native_id FROM conversations c LEFT JOIN native_routes n "
            "ON n.conversation_id=c.id AND n.mode='main' WHERE c.instance_id=? "
            "AND c.peer_ref GLOB 'w_*' ORDER BY c.rowid DESC LIMIT 100",
            (INSTANCE,),
        ).fetchall()
        return [
            {"session_id": str(room), "title": "Web 会话", "updated_utc": "", "preview": ""}
            for room, _ in rows
        ]

    async def chat(
        self, room: str | None, key: str, message: str, *, allow_health: bool = False
    ) -> AsyncGenerator[dict[str, object], None]:
        if (
            self.closed
            or not self.service.accepting
            or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", key)
            or not message.strip()
            or len(message) > 16000
        ):
            raise WebRefused("Request unavailable or invalid")
        existing = self.store.db.execute(
            "SELECT event_id FROM ingress_receipts WHERE instance_id=? AND external_id=?",
            (INSTANCE, key),
        ).fetchone()
        if room is None and existing and existing[0] is not None:
            event = self.store.get_event(int(existing[0]))
            if event is not None:
                row = self.store.db.execute(
                    "SELECT peer_ref FROM conversations WHERE id=?", (event.conversation_id,)
                ).fetchone()
                room = str(row[0])
        if room is None:
            room = "w_" + uuid4().hex
            route = self.store.conversation(INSTANCE, room, room)
        else:
            route = self.route(room)
        prepared = self.service.ingresses[INSTANCE].prepared
        ingress = BoundIngress(self.service, prepared, route)
        receipt = await ingress.accept(VerifiedInbound(key, "prompt", message))
        if receipt.status in {"conflict", "rejected", "closed"}:
            raise WebRefused("Request refused; use a new key only for a genuinely new request")
        row = self.store.db.execute(
            "SELECT event_id FROM ingress_receipts WHERE instance_id=? AND external_id=?",
            (INSTANCE, key),
        ).fetchone()
        if row is None or row[0] is None:
            raise WebRefused("Request admission unconfirmed")
        ident = int(row[0])
        self.health_events = {
            event_id
            for event_id in self.health_events
            if (event := self.store.get_event(event_id)) is not None
            and event.status in {"pending", "claimed"}
        }
        if receipt.status == "accepted" and allow_health is True:
            self.health_events.add(ident)
        if ident in self.streams:
            raise WebRefused("Request already has an active stream")
        stream = Stream(room)
        self.streams[ident] = stream
        try:
            yield {
                "type": "accepted",
                "session_id": room,
                "request_id": key,
                "duplicate": receipt.status == "duplicate",
            }
            last_status = ""
            while not self.closed:
                while not stream.queue.empty():
                    yield {"type": "token", "text": stream.queue.get_nowait()}
                event = self.store.get_event(ident)
                if event is None:
                    raise WebRefused("Request state unavailable")
                if event.status != last_status:
                    last_status = event.status
                    yield {"type": "status", "status": event.status}
                if event.status in {"done", "failed", "cancelled"}:
                    run = self.store.db.execute(
                        "SELECT id,native_session_id FROM runs WHERE source='web' "
                        "AND conversation_id=? AND event_ids=? ORDER BY id DESC LIMIT 1",
                        (route.conversation_id, json.dumps([ident], separators=(",", ":"))),
                    ).fetchone()
                    text = (
                        "操作已取消；未重新执行。"
                        if event.status == "cancelled"
                        else "执行未确认；未自动重新请求模型。"
                    )
                    if run:
                        result = self.store.db.execute(
                            "SELECT text FROM outbox WHERE channel_instance=? "
                            "AND group_key IN (?,?) ORDER BY id DESC LIMIT 1",
                            (INSTANCE, f"run:{run[0]}:final", f"run:{run[0]}:failed"),
                        ).fetchone()
                        if result:
                            text = str(result[0])
                    yield {
                        "type": "done",
                        "session_id": room,
                        "text": text,
                        "status": event.status,
                        "stream_incomplete": stream.truncated,
                    }
                    return
                try:
                    delta = await asyncio.wait_for(stream.queue.get(), 0.25)
                    yield {"type": "token", "text": delta}
                except TimeoutError:
                    yield {"type": "ping"}
        finally:
            self.streams.pop(ident, None)
            # Disconnect stops only this view; execution has durable intent and is not regenerated.

    def cancel(self, room: str) -> None:
        route = self.route(room)
        worker = self.service.worker
        if worker is None:
            raise WebRefused("Web worker unavailable")
        worker.cancel_passive_route(route)
        rows = self.store.db.execute(
            "SELECT id FROM events WHERE conversation_id=? AND source='web' AND status='pending'",
            (route.conversation_id,),
        ).fetchall()
        for (ident,) in rows:
            self.store.mark_events([int(ident)], "cancelled")

    async def _close(self) -> None:
        self._closing = True
        try:
            if self.supervisor is not None:
                self.supervisor.cancel()
                await asyncio.gather(self.supervisor, return_exceptions=True)
            await self.service.aclose()
        finally:
            self.closed = True
            self.tools.active = False
            self.health_events.clear()
            self.lock.close()

    async def aclose(self) -> None:
        task = self._begin_close()
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        task.result()
        if cancelled:
            raise asyncio.CancelledError
