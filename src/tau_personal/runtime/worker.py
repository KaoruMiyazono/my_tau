"""One supervised, bounded FIFO worker per conversation, independent of Telegram."""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from inspect import iscoroutinefunction
from typing import Literal, cast
from uuid import UUID

from tau_agent.events import (
    AgentEvent,
    MessageEndEvent,
    MessageStartEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
)
from tau_agent.messages import AssistantMessage
from tau_agent.session import SessionStorage
from tau_personal.persistence.session import SessionPersistenceError
from tau_personal.runtime.agent import ContextLimitError, PersonalAgent
from tau_personal.runtime.compaction import CompactionRejected, SummaryModelError
from tau_personal.runtime.diagnostics import (
    FailureCategory,
    FailureStage,
    RequestDiagnostic,
    model_diagnostic,
    recovered_diagnostic,
)
from tau_personal.runtime.requests import (
    AgentRequest,
    OutcomeStatus,
    RequestIdentity,
    RequestLedger,
    RequestOutcome,
)


class RequestTicket:
    """Waiting does not transfer ownership or cancellation of the underlying job."""

    def __init__(self, identity: RequestIdentity, session_id: str) -> None:
        self.identity = identity
        self.session_id = session_id
        self._future: asyncio.Future[RequestOutcome] = asyncio.get_running_loop().create_future()

    @property
    def done(self) -> bool:
        return self._future.done()

    async def wait(self) -> RequestOutcome:
        return await asyncio.shield(self._future)

    def _resolve(self, outcome: RequestOutcome) -> None:
        if not self._future.done():
            self._future.set_result(outcome)


@dataclass(frozen=True, slots=True)
class Submission:
    status: Literal["accepted", "duplicate", "full", "closed", "unavailable", "invalid", "conflict"]
    ticket: RequestTicket | None = None


@dataclass(frozen=True, slots=True)
class WorkerEvent:
    phase: Literal["queued", "started", "finished", "failed", "stopped"]
    identity: RequestIdentity | None = None
    outcome: RequestOutcome | None = None


@dataclass(slots=True)
class _Job:
    request: AgentRequest
    ticket: RequestTicket
    assistant: AssistantMessage | None = None
    cancel_requested: bool = False
    execution_started: bool = False
    stage: FailureStage = FailureStage.MODEL


class ConversationWorker:
    """Single-process owner of a conversation's requests and control operations.

    Expected request errors become outcomes. Ledger or worker infrastructure
    errors are observable in failure and fail admissions closed. There is no
    automatic task replay, worker restart, network send or provider ownership.
    """

    def __init__(self, agent: PersonalAgent, ledger: RequestLedger, max_pending: int) -> None:
        self._agent = agent
        self._ledger = ledger
        self._max_pending = max_pending
        self._queue: deque[_Job] = deque()
        self._active: _Job | None = None
        self._pending: dict[str, RequestTicket] = {}
        self._completed: OrderedDict[str, RequestTicket] = OrderedDict()
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._runner: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._closing = False
        self._listeners: list[Callable[[WorkerEvent], None]] = []
        self.failure: BaseException | None = None
        self.last_request_error: Exception | None = None
        self.last_diagnostic: RequestDiagnostic | None = None
        self.last_compaction_notice: str | None = None
        self.last_observer_error: Exception | None = None
        self._unsubscribe = agent.subscribe(self._observe)

    @classmethod
    async def load(
        cls,
        agent: PersonalAgent,
        *,
        conversation_key: str,
        receipt_storage: SessionStorage,
        max_pending: int = 8,
    ) -> ConversationWorker:
        if not conversation_key.strip() or len(conversation_key) > 200 or max_pending < 1:
            raise ValueError("Invalid conversation key or queue capacity")
        if (
            agent.is_running
            or agent.session_id is None
            or UUID(agent.session_id).hex != agent.session_id
        ):
            raise ValueError("Worker requires an idle persistent PersonalAgent")
        ledger = await RequestLedger.load(receipt_storage, conversation_key)
        return cls(agent, ledger, max_pending)

    @property
    def is_running(self) -> bool:
        return (
            self._runner is not None
            and not self._runner.done()
            and not self._closing
            and self.failure is None
        )

    @property
    def pending_count(self) -> int:
        return len(self._queue)

    @property
    def active_identity(self) -> RequestIdentity | None:
        return self._active.request.identity if self._active is not None else None

    @property
    def active_kind(self) -> str | None:
        return self._active.request.kind if self._active is not None else None

    def subscribe(self, listener: Callable[[WorkerEvent], None]) -> Callable[[], None]:
        """Observe status synchronously; network I/O belongs outside the worker."""
        if iscoroutinefunction(listener) or iscoroutinefunction(
            getattr(listener, "__call__", None)  # noqa: B004 - inspect async callable objects
        ):
            raise TypeError(
                "Worker observers must be synchronous; await tickets for async delivery"
            )
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    def start(self) -> None:
        if self._runner is not None or self._closing or self.failure is not None:
            raise RuntimeError("Worker cannot be started twice or after shutdown")
        self._runner = asyncio.create_task(self._serve(), name="tau-personal-worker")
        self._runner.add_done_callback(self._on_done)

    async def __aenter__(self) -> ConversationWorker:
        self.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def submit(self, request: AgentRequest) -> Submission:
        """校验并接纳请求；普通任务入队后立即返回 ticket，不等待执行完成。"""
        # 将检查、账本登记和入队串行化，避免并发提交绕过去重或队列上限。
        async with self._lock:
            # Worker 尚未启动或已经关闭：当前不接收新请求。
            if self._closing or self._runner is None:
                return Submission("closed")
            # Worker 已故障或后台执行循环已结束：不能再安全接纳请求。
            if self.failure is not None or self._runner.done():
                return Submission("unavailable")
            identity = request.identity
            # 每个 Worker 只服务一个 conversation，拒绝路由到其他会话的请求。
            if identity.conversation_key != self._ledger.conversation_key:
                return Submission("invalid")
            # 同一 identity 已登记时，同内容返回原 ticket，不同内容视为 ID 冲突。
            existing = self._ledger.claims.get(identity.token)
            if existing is not None:
                if existing.digest != request.digest or existing.kind != request.kind:
                    return Submission("conflict")
                return Submission("duplicate", self._ticket(identity))
            # prompt 正文要先过 Agent 输入限制；cancel/compact 不走这项正文校验。
            if request.kind == "prompt":
                try:
                    self._agent.validate_input(request.text)
                except ValueError:
                    return Submission("invalid")
            # 普通 prompt 和 compact 占 FIFO 等待容量；cancel 是控制操作，不排进队列。
            if request.kind in {"prompt", "compact"} and len(self._queue) >= self._max_pending:
                return Submission("full")
            # cancel 若提交时有活动任务，就把该任务作为取消目标；否则结果是 IDLE。
            target = self._active if request.kind == "cancel" else None
            assert self._agent.session_id is not None
            try:
                # 先把接纳记录写入持久账本；确认后才创建 ticket 并入队/执行控制操作。
                claim = await self._ledger.accept(
                    request,
                    self._agent.session_id,
                    target.request.identity.token if target is not None else None,
                )
                ticket = RequestTicket(identity, claim.session_id)
                self._pending[identity.token] = ticket
                if request.kind == "cancel":
                    # cancel 立即处理并完成自己的 ticket，不作为普通工作排队。
                    status = OutcomeStatus.IDLE
                    if target is not None:
                        target.cancel_requested = True
                        self._agent.cancel()
                        status = OutcomeStatus.CANCEL_REQUESTED
                    await self._ledger.finish(identity, status)
                    outcome = RequestOutcome(identity, claim.session_id, status)
                    self._resolve(ticket, outcome)
                    self._emit(WorkerEvent("finished", identity, outcome))
                else:
                    # prompt/compact 进入后台 FIFO；compact 初始阶段标记为 COMPACTION。
                    self._queue.append(
                        _Job(
                            request,
                            ticket,
                            stage=FailureStage.COMPACTION
                            if request.kind == "compact"
                            else FailureStage.MODEL,
                        )
                    )
                    self._emit(WorkerEvent("queued", identity))
                    self._wake.set()
                return Submission("accepted", ticket)
            except asyncio.CancelledError as exc:
                # Admission might have reached disk. Do not keep processing with
                # an uncertain ledger cursor or replay the control operation.
                self._fail(exc)
                raise
            except Exception as exc:
                # 接纳期间发生基础设施/持久化错误时关闭后续接纳，避免账本与内存队列分叉。
                self._fail(exc)
                return Submission("unavailable")

    async def wait_stopped(self) -> None:
        if self._runner is not None:
            await asyncio.gather(asyncio.shield(self._runner), return_exceptions=True)

    async def aclose(self) -> None:
        # Close admission immediately, even before the independently owned close
        # task acquires the lock. A cancelled waiter cannot abandon cleanup.
        self._closing = True
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close(), name="tau-personal-worker-close")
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
        async with self._lock:
            if self._active is not None:
                self._active.cancel_requested = True
                self._agent.cancel()
            self._wake.set()
        await self.wait_stopped()
        self._unsubscribe()

    async def _serve(self) -> None:
        try:
            while True:
                await self._wake.wait()
                async with self._lock:
                    if self.failure is not None:
                        return
                    if self._closing:
                        while self._queue:
                            job = self._queue.popleft()
                            await self._finish(
                                job,
                                RequestOutcome(
                                    job.request.identity,
                                    job.ticket.session_id,
                                    OutcomeStatus.NOT_RUN,
                                ),
                            )
                        return
                    if not self._queue:
                        self._wake.clear()
                        continue
                    job = self._queue.popleft()
                    self._active = job
                    await self._ledger.start(job.request.identity)
                    self._emit(WorkerEvent("started", job.request.identity))
                outcome = await self._execute(job)
                async with self._lock:
                    if self.failure is not None:
                        return
                    await self._finish(job, outcome)
                    self._active = None
                    if not self._queue and not self._closing:
                        self._wake.clear()
        except asyncio.CancelledError as exc:
            # Only genuine cancellation of the worker reaches here; ordinary
            # request cancellation is converted by _execute without killing it.
            self._fail(exc)
        except Exception as exc:
            self._fail(exc)
        finally:
            self._unsubscribe()

    async def _execute(self, job: _Job) -> RequestOutcome:
        identity, session_id = job.request.identity, job.ticket.session_id
        if job.cancel_requested:
            return RequestOutcome(
                identity,
                session_id,
                OutcomeStatus.CANCELLED,
                diagnostic=recovered_diagnostic(identity.token, "cancelled"),
            )
        diagnostic: RequestDiagnostic | None = None
        try:
            job.execution_started = True
            if job.request.kind == "compact":
                result = await self._agent.compact()
                return RequestOutcome(
                    identity, session_id, OutcomeStatus.SUCCEEDED, result.status_text()
                )
            await self._agent.run(job.request.text)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            status = OutcomeStatus.CANCELLED
        except CompactionRejected as exc:
            return RequestOutcome(
                identity,
                session_id,
                OutcomeStatus.COMPACTION_REJECTED,
                reply=exc.status_text(identity.token),
            )
        except SummaryModelError as exc:
            self.last_request_error = exc
            return RequestOutcome(
                identity,
                session_id,
                OutcomeStatus.MODEL_ERROR,
                diagnostic=RequestDiagnostic(
                    identity.token, FailureStage.COMPACTION, exc.category, exc.http_status
                ),
            )
        except SessionPersistenceError as exc:
            self.last_request_error = exc
            status = OutcomeStatus.STORAGE_ERROR
        except ContextLimitError as exc:
            self.last_request_error = exc
            status = OutcomeStatus.CONTEXT_LIMIT
        except TimeoutError as exc:
            self.last_request_error = exc
            status = OutcomeStatus.TIMEOUT
        except Exception as exc:
            self.last_request_error = exc
            status = OutcomeStatus.FAILED
        else:
            message = job.assistant
            if (
                message is not None
                and message.stop_reason == "stop"
                and not message.tool_calls
                and message.text
            ):
                return RequestOutcome(identity, session_id, OutcomeStatus.SUCCEEDED, message.text)
            status = OutcomeStatus.MODEL_ERROR
            diagnostic = model_diagnostic(identity.token, message)
        if diagnostic is None:
            diagnostic = recovered_diagnostic(identity.token, status.value)
            if diagnostic is not None and status in {
                OutcomeStatus.TIMEOUT,
                OutcomeStatus.CANCELLED,
                OutcomeStatus.FAILED,
            }:
                diagnostic = RequestDiagnostic(identity.token, job.stage, diagnostic.category)
            elif (
                diagnostic is not None
                and status == OutcomeStatus.CONTEXT_LIMIT
                and job.request.kind == "compact"
            ):
                diagnostic = RequestDiagnostic(
                    identity.token, FailureStage.COMPACTION, diagnostic.category
                )
        return RequestOutcome(identity, session_id, status, diagnostic=diagnostic)

    def _observe(self, event: AgentEvent) -> None:
        job = self._active
        if job is None:
            return
        if isinstance(event, ToolExecutionStartEvent):
            job.stage = FailureStage.TOOL
        elif isinstance(event, ToolExecutionEndEvent) and event.is_error:
            self.last_diagnostic = RequestDiagnostic(
                job.request.identity.token,
                FailureStage.TOOL,
                FailureCategory.TOOL,
                terminal=False,
            )
        elif (
            isinstance(event, MessageStartEvent)
            and isinstance(event.message, AssistantMessage)
            and event.message.stop_reason not in {"aborted", "error"}
        ):
            job.stage = FailureStage.MODEL
        elif isinstance(event, MessageEndEvent) and isinstance(event.message, AssistantMessage):
            job.assistant = event.message.model_copy(deep=True)

    async def _finish(self, job: _Job, outcome: RequestOutcome) -> None:
        await self._ledger.finish(job.request.identity, outcome.status)
        if job.request.kind == "compact":
            self.last_compaction_notice = (
                outcome.reply if outcome.status == OutcomeStatus.COMPACTION_REJECTED else None
            )
        if outcome.diagnostic is not None:
            self.last_diagnostic = outcome.diagnostic
        self._resolve(job.ticket, outcome)
        self._emit(WorkerEvent("finished", job.request.identity, outcome))

    def _ticket(self, identity: RequestIdentity) -> RequestTicket:
        token = identity.token
        if token in self._pending:
            return self._pending[token]
        if token in self._completed:
            self._completed.move_to_end(token)
            return self._completed[token]
        claim = self._ledger.claims[token]
        if claim.status is None:
            raise RuntimeError("Unsettled claim has no owned ticket")
        ticket = RequestTicket(identity, claim.session_id)
        diagnostic = recovered_diagnostic(identity.token, claim.status.value)
        if (
            claim.kind == "compact"
            and diagnostic is not None
            and claim.status
            in {
                OutcomeStatus.MODEL_ERROR,
                OutcomeStatus.CONTEXT_LIMIT,
            }
        ):
            diagnostic = RequestDiagnostic(
                identity.token, FailureStage.COMPACTION, diagnostic.category
            )
        self._resolve(
            ticket,
            RequestOutcome(
                identity,
                claim.session_id,
                claim.status,
                reply=(
                    "该压缩请求此前未发布；具体原因与摘要调用/用量阶段未从状态账本恢复。"
                    "本次未重新执行摘要。\n请求编号：" + identity.token
                    if claim.status == OutcomeStatus.COMPACTION_REJECTED
                    else None
                ),
                diagnostic=diagnostic,
            ),
        )
        return ticket

    def _resolve(self, ticket: RequestTicket, outcome: RequestOutcome) -> None:
        token = ticket.identity.token
        self._pending.pop(token, None)
        ticket._resolve(outcome)
        self._completed[token] = ticket
        self._completed.move_to_end(token)
        while len(self._completed) > 256:
            self._completed.popitem(last=False)

    def _fail(self, error: BaseException) -> None:
        if self.failure is not None:
            return
        self.failure = error
        self._agent.cancel()
        for token, ticket in list(self._pending.items()):
            active = self._active is not None and self._active.request.identity.token == token
            control = self._ledger.claims[token].kind == "cancel"
            status = (
                OutcomeStatus.INTERRUPTED
                if control or active and self._active is not None and self._active.execution_started
                else OutcomeStatus.NOT_RUN
            )
            diagnostic = (
                RequestDiagnostic(
                    ticket.identity.token, FailureStage.STORAGE, FailureCategory.STORAGE
                )
                if isinstance(error, SessionPersistenceError)
                else recovered_diagnostic(ticket.identity.token, status.value)
            )
            self.last_diagnostic = diagnostic
            self._resolve(
                ticket,
                RequestOutcome(
                    ticket.identity,
                    ticket.session_id,
                    status,
                    diagnostic=diagnostic,
                ),
            )
        self._queue.clear()
        self._wake.set()
        self._emit(WorkerEvent("failed"))

    def _on_done(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            self._fail(asyncio.CancelledError())
        elif (error := task.exception()) is not None:
            self._fail(error)
        elif not self._closing and self.failure is None:
            self._fail(RuntimeError("Worker exited unexpectedly"))
        self._active = None
        self._unsubscribe()
        self._emit(WorkerEvent("stopped"))

    def _emit(self, event: WorkerEvent) -> None:
        for listener in list(self._listeners):
            try:
                result = cast(Callable[[WorkerEvent], object], listener)(event)
                if result is not None:
                    if isinstance(result, Coroutine):
                        result.close()
                    raise TypeError("Worker observers must return None, not an awaitable or value")
            except Exception as exc:
                self.last_observer_error = exc
