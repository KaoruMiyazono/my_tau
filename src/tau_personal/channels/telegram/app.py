"""Telegram private-chat frontend for the existing personal-agent runtime."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, cast

from tau_agent.provider import ModelProvider
from tau_agent.session import JsonlSessionStorage
from tau_agent.types import JSONValue
from tau_personal.channels.telegram.client import BotIdentity, TelegramError, positive_int
from tau_personal.channels.telegram.state import SendAttempt, TelegramState
from tau_personal.persistence.session import SessionPersistenceError
from tau_personal.runtime.agent import PersonalAgent, PersonalAgentConfig
from tau_personal.runtime.context import DEFAULT_MAX_OUTPUT_TOKENS, ContextBudget
from tau_personal.runtime.conversations import PersonalSessionStore
from tau_personal.runtime.diagnostics import (
    DiagnosticError,
    FailureCategory,
    FailureStage,
    RequestDiagnostic,
    http_category,
    safe_http_status,
)
from tau_personal.runtime.models import catalog_model_info, discover_model_info
from tau_personal.runtime.requests import AgentRequest, OutcomeStatus, RequestIdentity
from tau_personal.runtime.worker import ConversationWorker, RequestTicket


class TelegramStartupError(RuntimeError):
    """Safe startup-policy failure, not arbitrary server-provided text."""


class TelegramAPI(Protocol):
    async def get_me(self) -> BotIdentity: ...
    async def webhook_active(self) -> bool: ...
    async def get_updates(
        self, *, offset: int | None, timeout: int = 25
    ) -> list[dict[str, JSONValue]]: ...
    async def send_message(self, chat_id: int, text: str) -> int: ...


@dataclass(frozen=True, slots=True)
class TelegramSettings:
    user_id: int
    chat_id: int
    model: str
    cwd: Path
    data_dir: Path
    poll_timeout: int = 25
    context_window_tokens: int | None = None
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    model_base_url: str | None = field(default=None, repr=False)
    catalog_provider: str | None = None
    discover_limits: bool = False  # injected SDK providers opt in; CLI explicitly enables by config

    def __post_init__(self) -> None:
        if not positive_int(self.user_id) or not positive_int(self.chat_id):
            raise ValueError("Explicit positive owner user ID and private chat ID are required")
        if not self.model.strip() or not self.cwd.expanduser().is_dir():
            raise ValueError("Explicit model and existing workspace are required")
        if not 1 <= self.poll_timeout <= 50:
            raise ValueError("Invalid long-poll timeout")
        ContextBudget(self.context_window_tokens, self.max_output_tokens)
        if type(self.discover_limits) is not bool:
            raise ValueError("discover_limits must be a boolean")


_HELP = (
    "支持纯文本，以及 /help、/status、/cancel、/new、/compact。"
    "/compact 会排队执行，可能调用一次摘要模型并产生用量；可用 /cancel 取消当前任务。"
    "四工具以宿主用户权限执行，工作目录不是沙箱；只在明确要求时修改或执行操作。"
)
_FAILURES = {
    OutcomeStatus.COMPACTION_REJECTED: (
        "压缩未发布；该请求已处理，不会自动重试。可查看 /status 或发送新命令。"
    ),
    OutcomeStatus.MODEL_ERROR: (
        "模型未正常生成完整回复，请检查服务配置后再发送新消息。"
        "此前工具操作可能已执行，请先检查现场；未自动重跑任务。"
    ),
    OutcomeStatus.STORAGE_ERROR: (
        "会话保存失败，本次请求未正常完成。不要据此认定工具未执行；未自动重试。"
    ),
    OutcomeStatus.CONTEXT_LIMIT: (
        "上下文估算或字符保护已超限；历史未删除，未自动重试。"
        "请用 /status 查看预算，或 /new 开始新会话；此前工具操作不会回滚。"
    ),
    OutcomeStatus.TIMEOUT: "请求超时，已等待清理；已发生的外部操作不会回滚。",
    OutcomeStatus.CANCELLED: (
        "任务已取消；已发生的外部操作不会回滚。"
        "压缩若已提交也不会撤回，请用 /status 核对。"
    ),
    OutcomeStatus.FAILED: "本次请求失败，未自动重跑。可用 /status 检查状态。",
    OutcomeStatus.NOT_RUN: "该请求未运行，未自动恢复队列。需要时请发送新消息。",
    OutcomeStatus.INTERRUPTED: "请求状态不确定，未自动重跑；请先检查现场。",
    OutcomeStatus.CANCEL_REQUESTED: "已请求取消当前任务；等待队列不受影响。",
    OutcomeStatus.IDLE: "目前没有正在执行的任务；等待队列不受影响。",
}


class TelegramApplication:
    """Own polling/sending/watch tasks and workers; borrow API and Provider."""

    def __init__(
        self,
        settings: TelegramSettings,
        *,
        client: TelegramAPI,
        provider: ModelProvider,
        store: PersonalSessionStore | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.settings = settings
        self._client, self._provider = client, provider
        self._store = store if store is not None else PersonalSessionStore(settings.data_dir)
        self._clock, self._sleep = clock, sleep
        self._bot: BotIdentity | None = None
        self._state: TelegramState | None = None
        self._agent: PersonalAgent | None = None
        self._worker: ConversationWorker | None = None
        self._key = ""
        self._model_info = catalog_model_info(
            settings.model,
            base_url=settings.model_base_url,
            configured_window=settings.context_window_tokens,
            catalog_provider=settings.catalog_provider,
            output_reserve=settings.max_output_tokens,
        )
        self._started = False
        self._started_at = 0
        self._closing = False
        self._backpressure_notified = False
        self._handler_lock = asyncio.Lock()
        self._fatal = asyncio.Event()
        self.failure: BaseException | None = None
        self.last_request_error: Exception | None = None
        self.last_diagnostic: RequestDiagnostic | None = None
        self._last_delivery_diagnostic: RequestDiagnostic | None = None
        self._last_delivery_attempt: tuple[str, int] | None = None
        self._delivery_error: TelegramError | None = None
        self._sender: asyncio.Task[None] | None = None
        self._poller: asyncio.Task[None] | None = None
        self._watchers: set[asyncio.Task[None]] = set()
        self._close_task: asyncio.Task[None] | None = None

    @property
    def agent(self) -> PersonalAgent | None:
        return self._agent

    @property
    def session_id(self) -> str | None:
        return self._agent.session_id if self._agent is not None else None

    @property
    def state(self) -> TelegramState:
        if self._state is None:
            raise RuntimeError("Telegram application has not started")
        return self._state

    async def start(self) -> None:
        if self._started or self._closing:
            raise RuntimeError("Telegram application cannot start twice")
        self._started = True
        self._started_at = int(self._clock())
        self._bot = await self._client.get_me()
        if await self._client.webhook_active():
            raise TelegramStartupError("Existing webhook must be removed explicitly before polling")
        self._key = f"telegram:{self._bot.id}:{self.settings.chat_id}"
        self._store.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._state = await TelegramState.load(
            JsonlSessionStorage(self._store.root / "telegram" / f"{self._bot.id}.jsonl"),
            bot_id=self._bot.id,
            user_id=self.settings.user_id,
            chat_id=self.settings.chat_id,
        )
        self._model_info = await discover_model_info(
            self._provider,
            self.settings.model,
            self._model_info,
            enabled=self.settings.discover_limits,
            output_reserve=self.settings.max_output_tokens,
        )
        self._sender = asyncio.create_task(self._send_loop(), name="tau-telegram-sender")
        self._sender.add_done_callback(self._background_done)

    async def run(self) -> None:
        fatal: asyncio.Task[bool] | None = None
        try:
            if not self._started:
                await self.start()
            if self._poller is not None:
                raise RuntimeError("Polling already started")
            self._poller = asyncio.create_task(self._poll_loop(), name="tau-telegram-poller")
            self._poller.add_done_callback(self._background_done)
            fatal = asyncio.create_task(self._fatal.wait(), name="tau-telegram-supervisor")
            await asyncio.wait({self._poller, fatal}, return_when=asyncio.FIRST_COMPLETED)
            if (
                self.failure is not None and self.failure is self._delivery_error
                and self._last_delivery_diagnostic is not None
            ):
                raise DiagnosticError(self._last_delivery_diagnostic) from self.failure
            raise RuntimeError(
                "Telegram frontend stopped; inspect configuration/network/state"
            ) from self.failure
        finally:
            if fatal is not None:
                fatal.cancel()
                await asyncio.gather(fatal, return_exceptions=True)
            await self.aclose()

    async def handle_update(self, update: dict[str, JSONValue]) -> None:
        async with self._handler_lock:
            if self._closing:
                return
            if self.failure is not None:
                raise RuntimeError("Telegram application is unavailable")
            message = update.get("message")
            if not isinstance(message, dict):
                return
            sender, chat = message.get("from"), message.get("chat")
            # Authorization precedes any Store/Worker lookup, local claim, tool,
            # attachment handling or feedback to an untrusted sender.
            if (
                not isinstance(sender, dict)
                or not isinstance(chat, dict)
                or not positive_int(sender.get("id"))
                or sender["id"] != self.settings.user_id
                or sender.get("is_bot") is not False
                or not positive_int(chat.get("id"))
                or chat["id"] != self.settings.chat_id
                or chat.get("type") != "private"
            ):
                return
            message_id, date = message.get("message_id"), message.get("date")
            if not positive_int(message_id) or type(date) is not int or date < self._started_at:
                return
            mid = cast(int, message_id)
            text = message.get("text")
            # 看看当前是/指令还是正常的prompt
            action = self._action(text if isinstance(text, str) else None)
            if action is None:
                return
            body = text if isinstance(text, str) else ""
            if not await self.state.claim(mid, action, body):
                return
            backlog = self.state.pending_count + len(self._watchers)
            if backlog < 16:
                self._backpressure_notified = False
            if backlog >= 32 and action not in {"cancel", "new"}:
                notice = (
                    None
                    if self._backpressure_notified
                    else "发送积压较多，未调用模型；请稍后发送新消息。"
                )
                self._backpressure_notified = True
                await self.state.finish(mid, notice, "busy")
                return
            if action == "help":
                await self.state.finish(mid, _HELP, "help")
            elif action == "status":
                ready = self._worker is not None and self._worker.is_running
                active = self._worker is not None and self._worker.active_identity is not None
                working = (
                    "压缩中" if self._worker is not None and self._worker.active_kind == "compact"
                    else "执行中"
                )
                label = (working if active else "就绪") if ready else "未启动或不可用"
                pending = self._worker.pending_count if self._worker is not None else 0
                await self.state.finish(
                    mid,
                    f"Agent {label}；等待 {pending} 条。"
                    f"发送待处理 {self.state.pending_count} 条，"
                    f"失败或未确认 {self.state.failed_count} 条。\n"
                    + self._context_status() + "\n" + self._diagnostic_status(),
                    "status",
                )
            elif action == "unsupported":
                await self.state.finish(mid, "暂不支持该消息或命令。" + _HELP, "unsupported")
            elif action == "new":
                try:
                    await self._new_session()
                except Exception as exc:
                    self.last_request_error = exc
                    self.last_diagnostic = self._storage_or_unknown(mid, exc)
                    await self.state.finish(
                        mid,
                        None
                        if self.state.pending_count >= 32
                        else "新会话操作未正常完成；请检查状态，不要假定操作未发生。\n"
                        + self.last_diagnostic.status_text(),
                        "failed",
                    )
                else:
                    await self.state.finish(
                        mid,
                        None if self.state.pending_count >= 32 else "已新建会话，旧历史保留。",
                        "new",
                    )
            else:
                #  prompt、cancel、compact
                try:
                    worker = await self._get_worker()
                    identity = self._identity(mid)
                    request = AgentRequest(
                        identity,
                        "" if action in {"cancel", "compact"} else body,
                        kind=("cancel" if action == "cancel"
                              else "compact" if action == "compact" else "prompt"),
                    )
                    submission = await worker.submit(request)
                except Exception as exc:
                    self.last_request_error = exc
                    self.last_diagnostic = self._storage_or_unknown(mid, exc)
                    await self.state.finish(
                        mid, "Agent 暂不可用，未自动重跑操作。请用 /status 检查。\n"
                        + self.last_diagnostic.status_text(), "failed"
                    )
                    return
                if submission.ticket is None:
                    feedback = (
                        "队列已满，未调用模型，请稍后发送新消息。"
                        if submission.status == "full"
                        else "请求未接纳，Agent 不可用或输入无效；未自动重试。"
                    )
                    if isinstance(worker.failure, SessionPersistenceError):
                        self.last_diagnostic = self._storage_or_unknown(mid, worker.failure)
                        feedback += "\n" + self.last_diagnostic.status_text()
                    await self.state.finish(mid, feedback, submission.status)
                    return
                if action == "prompt":
                    await self.state.admit(mid)
                elif action == "compact":
                    await self.state.admit(mid, text=(
                        "已接纳手动压缩，正在处理或排队。可能产生摘要用量，即使未发布也可能计费；"
                        "/cancel 取消当前任务，不清空队列。"
                    ))
                watcher = asyncio.create_task(
                    self._watch(mid, submission.ticket), name="tau-telegram-reply"
                )
                self._watchers.add(watcher)
                watcher.add_done_callback(self._watcher_done)
    #  判断消息内容是命令还是普通文本，返回对应的动作类型 
    def _action(self, text: str | None) -> str | None:
        """判断消息内容是命令还是普通文本，返回对应的动作类型"""
        if text is None or not text.strip():
            return "unsupported"
        words = text.strip().split(maxsplit=1)
        command = words[0]
        if not command.startswith("/"):
            return "prompt"
        name, separator, username = command.partition("@")
        if separator and (
            self._bot is None or username.casefold() != self._bot.username.casefold()
        ):
            return None
        if name in {"/start", "/help"}:
            return "help"
        if len(words) > 1:
            return "unsupported"
        return {"/status": "status", "/cancel": "cancel", "/new": "new", "/compact": "compact"}.get(
            name, "unsupported"
        )

    def _bot_id(self) -> int:
        if self._bot is None:
            raise RuntimeError("Bot identity is unavailable")
        return self._bot.id

    def _identity(self, message_id: int) -> RequestIdentity:
        return RequestIdentity(f"telegram:{self._bot_id()}", self._key, f"message:{message_id}")

    def _storage_or_unknown(self, mid: int, error: BaseException) -> RequestDiagnostic:
        stored = isinstance(error, SessionPersistenceError)
        return RequestDiagnostic(
            self._identity(mid).token,
            FailureStage.STORAGE if stored else FailureStage.REQUEST,
            FailureCategory.STORAGE if stored else FailureCategory.UNKNOWN,
        )

    def _diagnostic_status(self) -> str:
        lines = []
        if self._worker is not None and self._worker.last_compaction_notice is not None:
            lines.append(
                "最近压缩未发布（预期拒绝，本进程）：\n" + self._worker.last_compaction_notice
            )
        if self._worker is not None and self._worker.last_diagnostic is not None:
            lines.append("最近执行诊断（本进程）：\n" + self._worker.last_diagnostic.status_text())
        if self.last_diagnostic is not None:
            lines.append("最近前端诊断（本进程）：\n" + self.last_diagnostic.status_text())
        delivery = self._last_delivery_diagnostic
        failed = self.state.latest_failed_delivery
        if failed is not None and self._last_delivery_attempt != (failed.key, failed.index):
            delivery = RequestDiagnostic(
                self._identity(failed.message_id).token, FailureStage.DELIVERY,
                FailureCategory.UNKNOWN, uncertain_delivery=failed.uncertain,
            )
        if delivery is not None:
            part = ""
            if failed is not None:
                kind = "接收确认" if failed.key.endswith(":ack") else "最终回复"
                part = f"（{kind}，第 {failed.index + 1} 段）"
            lines.append(f"最近投递诊断{part}：\n" + delivery.status_text())
        return "\n".join(lines) or "本进程暂无请求失败诊断；历史 HTTP 细节不自动恢复。"

    async def _get_worker(self) -> ConversationWorker:
        if self._worker is None:
            self._agent = await self._store.open(
                self._key, config=self._agent_config(), provider=self._provider
            )
            self._worker = await ConversationWorker.load(
                self._agent,
                conversation_key=self._key,
                receipt_storage=self._store.request_storage(self._key),
            )
            self._worker.start()
        return self._worker

    def _context_status(self) -> str:
        info = self._model_info.status_text(self.settings.max_output_tokens) + "\n"
        if self._agent is None:
            window = self._model_info.context_window_tokens
            return info + (
                f"上下文尚未载入；有效预算窗口 {window if window is not None else '未知'}，"
                f"回复预留 {self.settings.max_output_tokens}；/status 不加载会话或调用模型。"
                "\n用量/缓存尚未载入。"
            )
        chars, limit = self._agent.context_chars, self._agent.max_context_chars
        char_notice = "（已超限）" if chars > limit else ""
        return (
            info + self._agent.context_usage.status_text()
            + "估算来源：Tau 字符粗估，非计费用量；"
            + f"消息序列化字符 {chars}/{limit}{char_notice}。\n"
            + self._agent.cache_usage.status_text()
            + f"\n完整历史 {len(self._agent.history_messages)} 条消息，"
            + f"模型投影 {len(self._agent.messages)} 条；压缩记录 {self._agent.compaction_count}，"
            + "原历史保留。"
        )

    def _agent_config(self) -> PersonalAgentConfig:
        return PersonalAgentConfig(
            model=self.settings.model,
            cwd=self.settings.cwd,
            context_window_tokens=self._model_info.context_window_tokens,
            max_output_tokens=self.settings.max_output_tokens,
        )

    async def _new_session(self) -> None:
        if self._worker is not None:
            await self._worker.aclose()
        if self._watchers:
            await asyncio.gather(*list(self._watchers), return_exceptions=True)
        if self.failure is not None:
            raise RuntimeError("Frontend persistence is unavailable")
        self._agent = await self._store.new(
            self._key, config=self._agent_config(), provider=self._provider
        )
        self._worker = await ConversationWorker.load(
            self._agent,
            conversation_key=self._key,
            receipt_storage=self._store.request_storage(self._key),
        )
        self._worker.start()

    async def _watch(self, message_id: int, ticket: RequestTicket) -> None:
        outcome = await ticket.wait()
        text = (
            outcome.reply
            if outcome.status in {OutcomeStatus.SUCCEEDED, OutcomeStatus.COMPACTION_REJECTED}
            else _FAILURES.get(outcome.status)
        )
        text = text or "该消息已处理，未重复执行；历史结果保留在本地。"
        if outcome.diagnostic is not None:
            text += "\n" + outcome.diagnostic.status_text()
        if (
            outcome.status in {OutcomeStatus.CANCEL_REQUESTED, OutcomeStatus.IDLE}
            and self.state.pending_count >= 32
        ):
            text = None
        try:
            await self.state.finish(message_id, text, outcome.status.value)
        except SessionPersistenceError as exc:
            self.last_diagnostic = self._storage_or_unknown(message_id, exc)
            raise DiagnosticError(self.last_diagnostic) from exc

    async def _poll_loop(self) -> None:
        offset: int | None = None  # Never reuse an old cursor after a week-long idle/reset.
        delay = 1.0
        while True:
            try:
                updates = await self._client.get_updates(
                    offset=offset, timeout=self.settings.poll_timeout
                )
            except TelegramError as exc:
                if exc.code in {400, 401, 403, 404, 409}:
                    raise
                await self._sleep(float(exc.retry_after or delay))
                delay = min(delay * 2, 30)
                continue
            delay = 1
            for update in updates:
                uid = update.get("update_id")
                if type(uid) is not int or uid < 0:
                    raise TelegramError("getUpdates")
                await self.handle_update(update)
                # Only the NEXT API request confirms earlier update IDs. Worker
                # admission and inbox/outbox transitions have committed by here.
                offset = uid + 1

    async def _send_loop(self) -> None:
        attempt: SendAttempt | None = None
        try:
            while True:
                attempt = await self.state.take()
                if attempt is None:
                    await self.state.changed.wait()
                    continue
                try:
                    telegram_id = await self._client.send_message(
                        self.settings.chat_id, attempt.text
                    )
                except TelegramError as exc:
                    if exc.code == 429 and exc.retry_after is not None and attempt.attempts < 3:
                        await self.state.retry(attempt)
                        attempt = None
                        await self._sleep(float(exc.retry_after))
                        continue
                    await self.state.failed(attempt, uncertain=exc.uncertain)
                    api_code = safe_http_status(exc.code)
                    if api_code is not None and api_code < 400:
                        api_code = None
                    self._last_delivery_diagnostic = RequestDiagnostic(
                        self._identity(int(attempt.key.split(":")[0])).token,
                        FailureStage.DELIVERY,
                        FailureCategory.NETWORK if exc.kind == "network"
                        else http_category(api_code),
                        safe_http_status(exc.http_status), uncertain_delivery=exc.uncertain,
                        api_code=api_code,
                    )
                    self._last_delivery_attempt = (attempt.key, attempt.index)
                    self._delivery_error = exc
                    attempt = None
                    if exc.code in {401, 403, 404}:
                        raise
                else:
                    await self.state.sent(attempt, telegram_id)
                    attempt = None
                await self._sleep(1)
        except SessionPersistenceError as exc:
            if attempt is not None:
                mid = int(attempt.key.split(":")[0])
                self.last_diagnostic = self._storage_or_unknown(mid, exc)
                raise DiagnosticError(self.last_diagnostic) from exc
            raise
        except asyncio.CancelledError:
            if attempt is not None:
                try:
                    await self.state.failed(attempt, uncertain=True)
                except Exception as exc:
                    self._record_failure(exc)
            raise

    def _record_failure(self, error: BaseException) -> None:
        if self.failure is None:
            self.failure = error
        self._fatal.set()

    def _background_done(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            if not self._closing:
                self._record_failure(asyncio.CancelledError())
        elif (error := task.exception()) is not None:
            self._record_failure(error)
        elif not self._closing:
            self._record_failure(RuntimeError("Telegram background task exited unexpectedly"))

    def _watcher_done(self, task: asyncio.Task[None]) -> None:
        self._watchers.discard(task)
        if task.cancelled():
            if not self._closing:
                self._record_failure(asyncio.CancelledError())
        elif (error := task.exception()) is not None:
            self._record_failure(error)

    async def aclose(self) -> None:
        self._closing = True
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close(), name="tau-telegram-close")
        cancelled = False
        while not self._close_task.done():
            try:
                await asyncio.shield(self._close_task)
            except asyncio.CancelledError:
                cancelled = True
        self._close_task.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _close(self) -> None:
        if self._poller is not None:
            self._poller.cancel()
            await asyncio.gather(self._poller, return_exceptions=True)
        if self._worker is not None:
            await self._worker.aclose()
        if self._watchers:
            await asyncio.gather(*list(self._watchers), return_exceptions=True)
        if self._sender is not None:
            self._sender.cancel()
            await asyncio.gather(self._sender, return_exceptions=True)
