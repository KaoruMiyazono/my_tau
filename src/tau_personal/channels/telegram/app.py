"""Compatibility facade: Telegram commands over the single neutral Service owner."""

from __future__ import annotations

import asyncio
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

from tau_agent.provider import ModelProvider
from tau_personal.alwayson.models import PreparedSource, VerifiedInbound
from tau_personal.alwayson.schema import DEFAULT_INSTANCE
from tau_personal.alwayson.store import PlatformStore
from tau_personal.application.service import Service
from tau_personal.channels.telegram.client import TelegramClient, TelegramError
from tau_personal.channels.telegram.sender import TelegramSender
from tau_personal.channels.telegram.source import TelegramSource
from tau_personal.channels.telegram.store import ChannelStore
from tau_personal.runtime.alwayson_environment import AlwaysOnBinding
from tau_personal.runtime.diagnostics import (
    Diagnostic,
    Reason,
    SafeFailure,
    Stage,
    exception_diagnostic,
)
from tau_personal.runtime.direct_queries import WAITING_USAGE, QueryOperation
from tau_personal.runtime.host import CodingSessionHost, HostSettings, Operation, RunResult
from tau_personal.runtime.mcp_commands import run_mcp_command
from tau_personal.runtime.memory_commands import execute_command, failure_text, parse_command
from tau_personal.runtime.memory_consolidation import ConsolidationClient
from tau_personal.runtime.memory_gate import GateClient
from tau_personal.runtime.memory_runtime import MemoryRuntime
from tau_personal.runtime.session_listing import list_sessions_text
from tau_personal.runtime.timers import TimerLoop, WaitFn, iso_utc, wait_any
from tau_personal.runtime.usage_commands import read_usage
from tau_personal.runtime.waiting import cancel_waiting, format_waiting_text, list_waiting
from tau_personal.runtime.worker import EventFactory, Worker

HELP = (
    "个人 CodingSession Agent：普通文本交给原生 Tau。\n"
    "/help /status /cancel /new /compact\n"
    "/waiting [cancel t3|m12]：本地查询/取消待办，不调用模型。\n"
    "/memory list|search|stats|rules：显式本地记忆管理；rule 候选须 confirm p编号。\n"
    "/mcp status / /mcp reconnect [服务名]：本地查看或刷新只读 MCP，不调用模型。\n"
    "/session [页码]：固定短编号的会话列表；/resume 编号：排队恢复。\n"
    "/usage [1-20]：本地读取当前或最近会话的统计，默认最近 5 轮，不调用模型。\n"
    "/skill:development-workflow 任务描述：原生开发流 Skill（需先安装并启用）。\n"
    "new/compact/resume 与普通请求共用队列；/cancel 只取消当前 Agent 任务，不清空队列。\n"
    "waiting/memory/mcp/usage 使用独立本地队列，不进入原生对话；"
    "结果经 Telegram 发送并保留在渠道记录。\n"
    "定时模式须显式开启 runtime.alwayson_enabled；到期模型调用可能计费，必要时推送 Telegram。\n"
    "原生摘要/恢复可能产生额外模型用量。工具是宿主权限，不是沙箱。"
)


class Application:
    def __init__(
        self,
        settings: HostSettings,
        provider: ModelProvider,
        peer: TelegramClient,
        *,
        user_id: int,
        chat_id: int,
        clock: Callable[[], float] = time.time,
        factory: Callable[[], Awaitable[CodingSessionHost]] | None = None,
        event_factory: EventFactory | None = None,
        wait_fn: WaitFn = wait_any,
        batch_wait: float = 3.0,
        gate: GateClient | None = None,
        consolidator: ConsolidationClient | None = None,
        allow_consolidation: bool = False,
    ) -> None:
        if (settings.alwayson_enabled and factory is not None) or (
            not settings.alwayson_enabled and event_factory is not None
        ):
            raise ValueError("Use a mode-aware factory only with always-on enabled")
        if (
            settings.memory
            and settings.memory.auto_recall
            and settings.memory.gate_enabled
            and (gate is None or gate.model != settings.model)
        ):
            raise SafeFailure(Diagnostic(Stage.MEMORY, Reason.RESOURCE))
        if (
            settings.memory
            and settings.memory.consolidation_enabled
            and (
                allow_consolidation is not True
                or consolidator is None
                or consolidator.model != settings.model
            )
        ):
            raise SafeFailure(Diagnostic(Stage.MEMORY, Reason.RESOURCE))
        self.settings, self.provider, self.peer = settings, provider, peer
        self.user_id, self.chat_id, self.clock = user_id, chat_id, clock
        self.gate, self.consolidator, self.allow_consolidation = (
            gate,
            consolidator,
            allow_consolidation,
        )
        self.event_factory = event_factory or self._open_event_host
        self.factory = factory or self._open_host
        self.resume_factory = self._resume_host if factory is None else None
        self.wait_fn, self.batch_wait = wait_fn, batch_wait
        self.source = TelegramSource(
            peer,
            user_id=user_id,
            chat_id=chat_id,
            workspace=str(settings.cwd.resolve()),
            clock=clock,
        )
        self.delivery_adapter = TelegramSender(peer, chat_id)
        self.service = Service(
            [self.source],
            [self.delivery_adapter],
            self._assemble,
            local_handler=self._accept,
            clock=clock,
            now=self._now,
        )

    @property
    def _close_task(self) -> asyncio.Task[None] | None:
        return self.service._close_task

    @property
    def store(self) -> PlatformStore | None:
        return self.service.store

    @property
    def worker(self) -> Worker | None:
        return self.service.worker

    @property
    def query_worker(self) -> Worker | None:
        return self.service.query_worker

    @property
    def sender(self) -> asyncio.Task[None] | None:
        return self.service.sender

    @property
    def poller(self) -> asyncio.Task[None] | None:
        return self.service.pollers[0] if self.service.pollers else None

    @property
    def timer_loop(self) -> TimerLoop | None:
        return self.service.timer_loop

    @property
    def timer_runner(self) -> asyncio.Task[None] | None:
        return self.service.timer_runner

    @property
    def alwayson(self) -> AlwaysOnBinding | None:
        return self.service.alwayson

    @property
    def memory(self) -> MemoryRuntime | None:
        return self.service.memory

    @property
    def username(self) -> str:
        return self.source.username

    @property
    def started_at(self) -> int:
        return self.source.started_at

    @property
    def last_delivery(self) -> TelegramError | None:
        return self.delivery_adapter.last_error

    async def _open_host(self) -> CodingSessionHost:
        assert self.store is not None
        return await CodingSessionHost.open(
            self.settings,
            self.provider,
            session_id=self.store.current_session,
            fresh=self.store.current_session is None and self.store.patrol_session is not None,
            memory=self.memory,
            gate=self.gate,
            consolidator=self.consolidator,
            allow_consolidation=self.allow_consolidation,
        )

    async def _resume_host(self, native_id: str) -> CodingSessionHost:
        return await CodingSessionHost.open(
            self.settings,
            self.provider,
            session_id=native_id,
            memory=self.memory,
            gate=self.gate,
            consolidator=self.consolidator,
            allow_consolidation=self.allow_consolidation,
        )

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self.clock(), UTC)

    async def _open_event_host(self, mode: str, native_id: str | None) -> CodingSessionHost:
        del mode
        return await CodingSessionHost.open(
            self.settings,
            self.provider,
            session_id=native_id,
            fresh=native_id is None,
            alwayson=self.alwayson,
            memory=self.memory,
            gate=self.gate,
            consolidator=self.consolidator,
            allow_consolidation=self.allow_consolidation,
        )

    def _timer_capacity(self) -> bool:
        assert self.store is not None
        return self.store.event_backlog() < 8 and self.store.counts()[0] < 32

    async def _assemble(self, service: Service, prepared: tuple[PreparedSource, ...]) -> None:
        binding = prepared[0].legacy_binding
        assert binding is not None
        root = self.settings.data_dir
        if any(
            (root / name).exists() for name in ("routes.jsonl", "requests", "telegram", "sessions")
        ):
            raise SafeFailure(Diagnostic(Stage.STATE, Reason.LEGACY))
        service.store = ChannelStore(root / "telegram.sqlite3", binding=binding)
        service.store.recover()
        if self.settings.memory is not None:
            service.memory = MemoryRuntime(self.settings.memory)
            await service.memory.start()
        if self.settings.alwayson_enabled:
            service.worker = Worker(
                service.store,
                None,
                timeout=self.settings.turn_timeout_seconds,
                event_factory=self.event_factory,
                now_fn=self._now,
                wait_fn=self.wait_fn,
                batch_wait=self.batch_wait,
            )
            service.timer_loop = TimerLoop(
                service.store,
                on_event_queued=service.worker.wake,
                now_fn=self._now,
                wait_fn=self.wait_fn,
                can_queue=self._timer_capacity,
            )
            service.alwayson = AlwaysOnBinding(
                service.store, service.timer_loop.wake, self._now, self.settings.alwayson_timezone
            )
        else:
            service.worker = Worker(
                service.store,
                self.factory,
                timeout=self.settings.turn_timeout_seconds,
                resume_factory=self.resume_factory,
            )
        service.query_worker = Worker(service.store, None, query=self._query)

    async def start(self) -> None:
        if self.service.started or self.service._close_task is not None:
            raise RuntimeError("Frontend may only be started once")
        try:
            await self.service.start()
        except (SafeFailure, TelegramError):
            raise
        except Exception as error:
            raise SafeFailure(exception_diagnostic(error, Stage.STATE)) from None

    async def _query(self, kind: QueryOperation, text: str) -> RunResult:
        if kind == "usage":
            assert self.store is not None
            host = self.worker.host if self.worker is not None else None
            return await read_usage(
                self.settings,
                text,
                current_id=host.session.session_id if host is not None else None,
                visible=self.store.legacy_session_visible,
            )
        if kind == "mcp":
            host = self.worker.host if self.worker is not None else None
            return await run_mcp_command(self.settings, host, text)
        if kind == "memory":
            if self.memory is None:
                return RunResult(False, "记忆未启用；未调用模型，未创建记忆库。")
            try:
                command = parse_command(text)
                if command.action == "consolidate":
                    host = self.worker.host if self.worker is not None else None
                    reply = (
                        await host.request_consolidation()
                        if host is not None
                        else "尚无当前原生会话；未打开历史、未调用蒸馏模型。"
                    )
                    return RunResult(True, reply + "\n此命令不进入原生对话；结果保留在 Telegram。")
                operation_key = "local-command:" + uuid4().hex
                reply = await self.memory.call(
                    lambda s: execute_command(s, command, key=operation_key)
                )
                return RunResult(
                    True,
                    "本地记忆操作；不调用模型/不进入原生对话，结果保留在 Telegram 渠道记录。\n"
                    + reply,
                )
            except Exception as error:
                return RunResult(
                    False, failure_text(error), Diagnostic(Stage.MEMORY, Reason.STORAGE)
                )
        if kind == "waiting":
            assert self.store is not None
            notice = (
                "本地待办操作（未调用模型、不进入原生对话；经 Telegram 发送并保留渠道记录）。\n"
            )
            if not text:
                return RunResult(
                    True,
                    notice
                    + format_waiting_text(
                        list_waiting(self.store), self.settings.alwayson_timezone
                    ),
                )
            if re.fullmatch(r"cancel [tmr][1-9][0-9]{0,18}", text):
                return RunResult(
                    True,
                    notice
                    + cancel_waiting(
                        self.store,
                        text.split()[1],
                        wake=self.timer_loop.wake if self.timer_loop else None,
                    ),
                )
            return RunResult(False, WAITING_USAGE, Diagnostic(Stage.REQUEST, Reason.INVALID))
        return RunResult(False, "不支持此本地操作。", Diagnostic(Stage.REQUEST, Reason.INVALID))

    def _authorized(self, message: dict[str, Any]) -> bool:
        return self.source.authorized(message)

    async def handle(self, update: dict[str, Any]) -> None:
        if self.service.accepting:
            await self.source.handle(update, self.service.ingresses[DEFAULT_INSTANCE])

    async def _accept(self, message: VerifiedInbound) -> None:
        assert self.store is not None and self.worker is not None and self.query_worker is not None
        mid, kind, text, page = (
            int(message.external_id),
            message.operation,
            message.text,
            message.page,
        )
        if message.rejection is not None:
            if self.store.claim(mid, "unsupported", text) == "new":
                self.store.finish(mid, "rejected", message.rejection)
            return
        pending, _ = self.store.counts()
        if (
            kind in {"memory", "mcp", "usage"}
            or kind == "prompt"
            and not self.settings.alwayson_enabled
        ) and pending >= 32:
            if self.store.claim(mid, "backpressure", text) == "new":
                self.store.finish(mid, "rejected", "发送积压；本次未执行，请稍后使用新的消息重试。")
        elif kind in {"waiting", "memory", "mcp", "usage"}:
            self.query_worker.submit(mid, cast(QueryOperation, kind), text)
        elif kind == "session":
            if self.store.claim(mid, "session", str(page)) == "new":
                try:
                    current = self.worker.host.session.session_id if self.worker.host else None
                    reply = list_sessions_text(
                        self.settings,
                        numbers_for=self.store.session_numbers,
                        visible=self.store.legacy_session_visible,
                        page=page,
                        current_id=current,
                    )
                    status = "succeeded"
                except sqlite3.Error as error:
                    raise SafeFailure(exception_diagnostic(error, Stage.STATE)) from None
                except Exception as error:
                    reply, status = (
                        exception_diagnostic(error, Stage.STATE).status_text(),
                        "rejected",
                    )
                self.store.finish(mid, status, reply)
        elif kind in {"help", "start", "status"}:
            if self.store.claim(mid, kind, "") == "new":
                self.store.finish(
                    mid, "succeeded", HELP if kind != "status" else self.status_text()
                )
        elif kind == "cancel":
            self.worker.cancel(mid)
        elif kind in {"prompt", "compact", "new", "resume"}:
            normalized = text if kind in {"prompt", "resume"} else ""
            if self.settings.alwayson_enabled:
                if self.store.admit_event(mid, kind, normalized, iso_utc(self._now())):
                    self.worker.wake()
            else:
                self.worker.submit(mid, cast(Operation, kind), normalized)

    def status_text(self) -> str:
        assert self.store is not None and self.worker is not None
        pending, failed = self.store.counts()
        text = self.worker.status_text() + f"\n发送待处理 {pending}；失败或未确认 {failed}。"
        if self.query_worker is not None:
            text += "\n" + self.query_worker.status_text()
        if self.worker.host is None:
            text += (
                f"\n配置窗口 {self.settings.context_window_tokens} tokens；"
                f"输出设置 {self.settings.max_output_tokens}；尚未加载原生用量。"
            )
        text += "\n主动定时模式：" + (
            "已开启（可能有模型用量/Telegram 通知）。"
            if self.settings.alwayson_enabled
            else "关闭；已有任务未删除。"
        )
        text += "\n长期记忆：" + (
            (
                "已启用自动召回；门控可能增加同主模型费用，无自动巩固。"
                if self.memory.config.auto_recall
                else "已启用，仅显式操作；无自动召回/巩固。"
            )
            if self.memory
            else "关闭。"
        )
        if (
            self.memory is not None
            and self.memory.config.auto_recall
            and self.settings.alwayson_enabled
        ):
            text += "\n主动模式的主/巡检模板输入暂不自动召回。"
        if self.timer_loop is not None and self.timer_loop.blocked:
            text += "\n定时入队因队列/投递积压暂缓；不会忙循环或补发历史风暴。"
        if self.last_delivery is not None:
            text += (
                "\n最近发送诊断（本进程）："
                + self.last_delivery.diagnostic.status_text()
                + f"送达未确认 {self.last_delivery.uncertain}。未自动重发不明结果。"
            )
        return text

    async def send_one(self) -> bool:
        try:
            return await self.service.send_one()
        except SafeFailure:
            if self.last_delivery is not None and self.last_delivery.fatal:
                raise self.last_delivery from None
            raise

    async def run(self) -> None:
        try:
            await self.start()
            await self.service.receive()
            await self.service.supervise()
        except SafeFailure:
            if self.last_delivery is not None and self.last_delivery.fatal:
                raise self.last_delivery from None
            raise
        except TelegramError:
            raise
        except Exception as error:
            raise SafeFailure(exception_diagnostic(error, Stage.REQUEST)) from None
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        await self.service.aclose()
