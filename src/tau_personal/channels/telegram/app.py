"""Owner-only Telegram frontend and delivery supervisor for CodingSession."""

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
from tau_personal.channels.telegram.client import TelegramClient, TelegramError
from tau_personal.channels.telegram.store import ChannelStore
from tau_personal.runtime.alwayson_environment import AlwaysOnBinding
from tau_personal.runtime.diagnostics import (
    Diagnostic,
    Reason,
    SafeFailure,
    Stage,
    exception_diagnostic,
)
from tau_personal.runtime.direct_queries import (
    HEALTH_USAGE,
    WAITING_USAGE,
    WATCH_USAGE,
    QueryOperation,
    execute_query,
    health_arguments,
)
from tau_personal.runtime.host import CodingSessionHost, HostSettings, Operation, RunResult
from tau_personal.runtime.memory_commands import (
    USAGE as MEMORY_USAGE,
)
from tau_personal.runtime.memory_commands import (
    execute_command,
    failure_text,
    parse_command,
)
from tau_personal.runtime.memory_consolidation import ConsolidationClient
from tau_personal.runtime.memory_gate import GateClient
from tau_personal.runtime.memory_runtime import MemoryRuntime
from tau_personal.runtime.session_listing import list_sessions_text
from tau_personal.runtime.timers import TimerLoop, WaitFn, iso_utc, wait_any
from tau_personal.runtime.waiting import cancel_waiting, format_waiting_text, list_waiting
from tau_personal.runtime.worker import EventFactory, Worker

HELP = (
    "个人 CodingSession Agent：普通文本交给原生 Tau。\n"
    "/help /status /cancel /new /compact\n"
    "/waiting [cancel t3|m12]：本地查询/取消待办，不调用模型。\n"
    "/memory list|search|stats|rules：显式本地记忆管理；rule 候选须 confirm p编号。\n"
    "/watch：本地直查采集状态，不调用模型。\n"
    "/health YYYY-MM-DD [用户编号]：本地直查健康摘要，不调用模型。\n"
    "/session [页码]：固定短编号的会话列表；/resume 编号：排队恢复。\n"
    "/skill:development-workflow 任务描述：原生开发流 Skill（需先安装并启用）。\n"
    "new/compact/resume 与普通请求共用队列；/cancel 只取消当前 Agent 任务，不清空队列/不停采集。\n"
    "watch/health 使用独立只读队列，不进入原生对话；结果经 Telegram 发送并保留在渠道记录。\n"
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
        if any(type(v) is not int or v <= 0 for v in (user_id, chat_id)):
            raise ValueError("Explicit owner/private chat required")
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
        self.consolidator, self.allow_consolidation = consolidator, allow_consolidation
        self.gate = gate
        self.settings, self.provider, self.peer = settings, provider, peer
        self.user_id, self.chat_id = user_id, chat_id
        self.clock = clock
        self.started_at = int(clock())
        self.username = ""
        self.store: ChannelStore | None = None
        self.worker: Worker | None = None
        self.query_worker: Worker | None = None
        self.sender: asyncio.Task[None] | None = None
        self.poller: asyncio.Task[None] | None = None
        self.timer_loop: TimerLoop | None = None
        self.timer_runner: asyncio.Task[None] | None = None
        self.alwayson: AlwaysOnBinding | None = None
        self.memory: MemoryRuntime | None = None
        self.event_factory = event_factory or self._open_event_host
        self.wait_fn, self.batch_wait = wait_fn, batch_wait
        self._close_task: asyncio.Task[None] | None = None
        self.factory = factory or self._open_host
        self.resume_factory = self._resume_host if factory is None else None
        self.last_delivery: TelegramError | None = None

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

    # Open a new coding session host.
    async def start(self) -> None:
        if self.store is not None or self._close_task is not None:
            raise RuntimeError("Frontend may only be started once")
        # 先鉴权
        bot_id, self.username = await self.peer.identity()
        await self.peer.ensure_polling()
        root = self.settings.data_dir
        if any(
            (root / name).exists() for name in ("routes.jsonl", "requests", "telegram", "sessions")
        ):
            raise SafeFailure(Diagnostic(Stage.STATE, Reason.LEGACY))
        try:
            self.store = ChannelStore(
                root / "telegram.sqlite3",
                binding=(bot_id, self.user_id, self.chat_id, str(self.settings.cwd.resolve())),
            )
        except Exception as error:
            raise SafeFailure(exception_diagnostic(error, Stage.STATE)) from None
        try:
            self.store.recover()
            if self.settings.memory is not None:
                self.memory = MemoryRuntime(self.settings.memory)
                await self.memory.start()
            if self.settings.alwayson_enabled:
                self.worker = Worker(
                    self.store,
                    None,
                    event_factory=self.event_factory,
                    now_fn=self._now,
                    wait_fn=self.wait_fn,
                    batch_wait=self.batch_wait,
                )
                self.timer_loop = TimerLoop(
                    self.store,
                    on_event_queued=self.worker.wake,
                    now_fn=self._now,
                    wait_fn=self.wait_fn,
                    can_queue=self._timer_capacity,
                )
                self.alwayson = AlwaysOnBinding(
                    self.store, self.timer_loop.wake, self._now, self.settings.alwayson_timezone
                )
            else:
                self.worker = Worker(self.store, self.factory, resume_factory=self.resume_factory)
            self.worker.start()
            self.query_worker = Worker(self.store, None, query=self._query)
            self.query_worker.start()
            self.sender = asyncio.create_task(self._send_loop(), name="personal-telegram-sender")
            if self.timer_loop is not None:
                self.timer_runner = asyncio.create_task(
                    self.timer_loop.run_forever(), name="personal-timer-loop"
                )
        except BaseException as error:
            try:
                await self.aclose()
            finally:
                self.store = None
            if isinstance(error, Exception):
                raise SafeFailure(exception_diagnostic(error, Stage.STATE)) from None
            raise

    async def _query(self, kind: QueryOperation, text: str) -> RunResult:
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
                    lambda service: execute_command(service, command, key=operation_key)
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
        return await execute_query(self.settings.watch_data_root, kind, text)

    def _authorized(self, message: dict[str, Any]) -> bool:
        sender, chat = message.get("from"), message.get("chat")
        return (
            isinstance(sender, dict)
            and isinstance(chat, dict)
            and type(sender.get("id")) is int
            and sender["id"] == self.user_id
            and sender.get("is_bot") is False
            and type(chat.get("id")) is int
            and chat["id"] == self.chat_id
            and chat.get("type") == "private"
            and type(message.get("date")) is int
            and message["date"] >= self.started_at
            and type(message.get("message_id")) is int
            and message["message_id"] > 0
        )

    async def handle(self, update: dict[str, Any]) -> None:
        assert self.store is not None and self.worker is not None and self.query_worker is not None
        uid = update.get("update_id")
        if type(uid) is not int or uid < 0:
            return
        message = update.get("message")
        if not isinstance(message, dict) or not self._authorized(message):
            self.store.advance(uid)
            return
        mid, text = message["message_id"], message.get("text")
        if not isinstance(text, str):
            self.store.advance(uid)
            return
        kind = "prompt"
        page = 1
        if text.startswith("/"):
            name, *args = text.split(maxsplit=1)
            base, sep, suffix = name.partition("@")
            if sep and suffix.casefold() != self.username.casefold():
                self.store.advance(uid)
                return
            kind = base[1:].casefold()
            if kind == "memory":
                try:
                    parse_command(args[0] if args else "")
                except Exception:
                    if self.store.claim(mid, "unsupported", text) == "new":
                        self.store.finish(mid, "rejected", MEMORY_USAGE)
                    self.store.advance(uid)
                    return
                text = args[0].strip()
            elif kind == "waiting" and (
                not args or re.fullmatch(r"cancel [tmr][1-9][0-9]{0,18}", args[0].strip())
            ):
                text = args[0].strip() if args else ""
            elif kind == "watch" and not args:
                text = ""
            elif kind == "health" and args and health_arguments(args[0]) is not None:
                text = " ".join(args[0].split())
            elif kind == "session" and (
                not args or re.fullmatch(r"[1-9][0-9]{0,5}", args[0].strip())
            ):
                page = int(args[0]) if args else 1
            elif kind == "resume" and args and re.fullmatch(r"[1-9][0-9]{0,8}", args[0].strip()):
                text = args[0].strip()
            elif kind == "skill:development-workflow" and args and args[0].strip():
                kind = "prompt"
                text = "/skill:development-workflow " + args[0].strip()
            elif args or kind not in {"start", "help", "status", "cancel", "new", "compact"}:
                if self.store.claim(mid, "unsupported", text) == "new":
                    reply = (
                        "用法：/session 或 /session 正整数页码；用 /resume 编号恢复。"
                        if kind == "session"
                        else "用法：/resume 正整数编号；先用 /session 查看。"
                        if kind == "resume"
                        else WAITING_USAGE
                        if kind == "waiting"
                        else WATCH_USAGE
                        if kind == "watch"
                        else HEALTH_USAGE
                        if kind == "health"
                        else "不支持此命令/参数；用 /help 查看。"
                    )
                    self.store.finish(mid, "rejected", reply)
                self.store.advance(uid)
                return
        pending, _ = self.store.counts()
        if (
            kind in {"watch", "health", "memory"}
            or kind == "prompt"
            and not self.settings.alwayson_enabled
        ) and pending >= 32:
            if self.store.claim(mid, "backpressure", text) == "new":
                self.store.finish(mid, "rejected", "发送积压；本次未执行，请稍后使用新的消息重试。")
        elif kind in {"watch", "health", "waiting", "memory"}:
            self.query_worker.submit(mid, cast(QueryOperation, kind), text)
        elif kind == "session":
            if self.store.claim(mid, "session", str(page)) == "new":
                try:
                    current = (
                        self.worker.host.session.session_id
                        if self.worker.host is not None
                        else None
                    )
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
                    reply = exception_diagnostic(error, Stage.STATE).status_text()
                    status = "rejected"
                self.store.finish(mid, status, reply)
        elif kind in {"help", "start", "status"}:
            if self.store.claim(mid, kind, "") == "new":
                reply = HELP if kind != "status" else self.status_text()
                self.store.finish(mid, "succeeded", reply)
        elif kind == "cancel":
            self.worker.cancel(mid)
        elif kind in {"prompt", "compact", "new", "resume"}:
            normalized = text if kind in {"prompt", "resume"} else ""
            if self.settings.alwayson_enabled:
                if self.store.admit_event(mid, kind, normalized, iso_utc(self._now())):
                    self.worker.wake()
            else:
                self.worker.submit(mid, cast(Operation, kind), normalized)
        self.store.advance(uid)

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
            if self.memory is not None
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
        assert self.store is not None
        delivery = self.store.take(self.clock())
        if delivery is None:
            return False
        try:
            await self.peer.send(self.chat_id, delivery.text)
        except TelegramError as error:
            self.last_delivery = error
            if error.code == 429 and error.retry_after is not None:
                self.store.retry(delivery, self.clock() + error.retry_after)
            else:
                self.store.failed(delivery, uncertain=error.uncertain)
            if error.fatal:
                raise
        else:
            self.store.sent(delivery)
        return True

    async def _send_loop(self) -> None:
        while True:
            if not await self.send_one():
                await asyncio.sleep(0.05)

    async def _poll_loop(self) -> None:
        assert self.store is not None
        delay = 1
        while True:
            try:
                updates = await self.peer.updates(self.store.offset)
            except TelegramError as error:
                if error.fatal:
                    raise
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)
                continue
            delay = 1
            for update in updates:
                await self.handle(update)
            if not updates:
                await asyncio.sleep(0.1)

    async def run(self) -> None:
        try:
            await self.start()
            assert (
                self.worker is not None
                and self.worker.runner is not None
                and self.sender is not None
                and self.query_worker is not None
                and self.query_worker.runner is not None
            )
            self.poller = asyncio.create_task(self._poll_loop(), name="personal-telegram-poller")
            supervised = {self.poller, self.sender, self.worker.runner, self.query_worker.runner}
            if self.timer_runner is not None:
                supervised.add(self.timer_runner)
            done, _ = await asyncio.wait(
                supervised,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                try:
                    task.result()
                except (SafeFailure, TelegramError):
                    raise
                except Exception as error:
                    stage = (
                        Stage.DELIVERY
                        if task is self.sender
                        else Stage.POLLING
                        if task is self.poller
                        else Stage.REQUEST
                    )
                    raise SafeFailure(exception_diagnostic(error, stage)) from None
            raise RuntimeError("A supervised frontend task stopped unexpectedly")
        finally:
            await self.aclose()

    async def _close(self) -> None:
        # Revoke tools and stop producers before draining consumers; DB closes last.
        if self.alwayson is not None:
            self.alwayson.active = False
        if self.timer_loop is not None:
            self.timer_loop.stop()
        if self.poller is not None:
            self.poller.cancel()
        producers = [task for task in (self.poller, self.timer_runner) if task is not None]
        await asyncio.gather(*producers, return_exceptions=True)
        try:
            workers = [worker for worker in (self.worker, self.query_worker) if worker is not None]
            results = await asyncio.gather(
                *(worker.aclose() for worker in workers), return_exceptions=True
            )
            for result in results:
                if isinstance(result, BaseException):
                    raise result
        except Exception as error:
            raise SafeFailure(exception_diagnostic(error, Stage.SHUTDOWN)) from None
        finally:
            if self.sender is not None:
                self.sender.cancel()
                await asyncio.gather(self.sender, return_exceptions=True)
            try:
                if self.memory is not None:
                    await self.memory.aclose()
            finally:
                if self.store is not None:
                    try:
                        self.store.aclose()
                    except Exception as error:
                        raise SafeFailure(exception_diagnostic(error, Stage.SHUTDOWN)) from None

    async def aclose(self) -> None:
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close(), name="personal-frontend-close")
        cancelled = False
        while not self._close_task.done():
            try:
                await asyncio.shield(self._close_task)
            except asyncio.CancelledError:
                cancelled = True
        self._close_task.result()
        if cancelled:
            raise asyncio.CancelledError
