"""One execution owner: legacy admission, durable events, or independent local queries."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, cast

from tau_personal.alwayson.approval_guards import require_runtime_safe
from tau_personal.alwayson.models import EventRow, Route, SessionMode, Source
from tau_personal.alwayson.store import PlatformStore
from tau_personal.runtime.alwayson_environment import run_environment
from tau_personal.runtime.approval_flow import ApprovalFlow
from tau_personal.runtime.approvals_runtime import ApprovalRuntime
from tau_personal.runtime.diagnostics import (
    Diagnostic,
    Reason,
    SafeFailure,
    Stage,
    exception_diagnostic,
)
from tau_personal.runtime.direct_queries import QueryOperation
from tau_personal.runtime.host import CodingSessionHost, Operation, RunResult
from tau_personal.runtime.progress import MAX_PROGRESS_NOTICES, Progress, ProgressKind
from tau_personal.runtime.timers import WaitFn, is_retired_timer_note, iso_utc, utc_now, wait_any
from tau_personal.runtime.turn_prompts import MAX_TURN_CHARS, is_silent, render_turn_input

JobOperation = Operation | QueryOperation
EventFactory = Callable[[SessionMode, str | None], Awaitable[CodingSessionHost]]
RoutedFactory = Callable[[Route, SessionMode, str | None], Awaitable[CodingSessionHost]]
_AGENT_OPERATIONS = frozenset({"prompt", "compact", "new", "resume"})
_QUERY_OPERATIONS = frozenset({"waiting", "memory"})


@dataclass(frozen=True, slots=True)
class Job:
    message_id: int
    kind: JobOperation
    text: str


class Worker:
    def __init__(
        self,
        store: PlatformStore,
        factory: Callable[[], Awaitable[CodingSessionHost]] | None,
        *,
        capacity: int = 8,
        timeout: float = 180,
        resume_factory: Callable[[str], Awaitable[CodingSessionHost]] | None = None,
        query: Callable[[QueryOperation, str], Awaitable[RunResult]] | None = None,
        event_factory: EventFactory | None = None,
        routed_factory: RoutedFactory | None = None,
        park_runtime: ApprovalRuntime | None = None,
        passive: bool = False,
        on_text: Callable[[Route, int, str], None] | None = None,
        now_fn: Callable[[], datetime] = utc_now,
        wait_fn: WaitFn = wait_any,
        batch_wait: float = 3.0,
    ) -> None:
        if (
            type(capacity) is not int
            or capacity < 1
            or type(timeout) not in {int, float}
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("Worker requires a positive finite timeout and bounded capacity")
        if sum(value is not None for value in (factory, query, event_factory, routed_factory)) != 1:
            raise ValueError(
                "Worker requires exactly one agent factory, event factory or query executor"
            )
        if type(batch_wait) not in {int, float} or not math.isfinite(batch_wait) or batch_wait < 0:
            raise ValueError("Invalid batch wait")
        self.store, self.factory = store, factory
        self.park_runtime = park_runtime
        if (
            type(passive) is not bool
            or passive
            and (routed_factory is None or park_runtime is not None)
        ):
            raise ValueError("Passive mode requires a routed owner without approvals")
        self.passive, self._on_text = passive, on_text
        if (
            park_runtime is not None
            and routed_factory is None
            and not (query is not None and isinstance(park_runtime, ApprovalFlow))
        ):
            raise ValueError("Park requires a routed event owner")
        self.routed_factory = routed_factory
        self.active_route = store.default_route
        self._cached: dict[str, tuple[CodingSessionHost | None, CodingSessionHost | None]] = {}
        self._run_native_bound = False
        self.query, self.resume_factory = query, resume_factory
        self.event_factory = self._open_routed if routed_factory is not None else event_factory
        self.queue: asyncio.Queue[Job] = asyncio.Queue(maxsize=capacity)
        self.timeout = timeout
        self.host: CodingSessionHost | None = None
        self.patrol_host: CodingSessionHost | None = None
        self.active_mode: SessionMode = "main"
        self.active: asyncio.Task[RunResult] | None = None
        self.active_kind: JobOperation | Literal["approval"] | None = None
        self.active_request_id: int | None = None
        self.runner: asyncio.Task[None] | None = None
        self.closing = False
        self.failed = False
        self.batching = False
        self.last_diagnostic: Diagnostic | None = None
        self.last_diagnostic_message: int | None = None
        self.latest_progress: Progress | None = None
        self._progress_seen: set[Progress] = set()
        self._progress_count = 0
        self._now, self._wait, self.batch_wait = now_fn, wait_fn, batch_wait
        self.wake_event, self.stop_event = asyncio.Event(), asyncio.Event()
        self._run_id: int | None = None
        self._run_started = ""
        self._event_source: Source | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._approvals_recovered = False

    def start(self) -> None:
        if self.runner is not None or self.closing:
            raise RuntimeError("Worker may only be started once")
        try:
            if self.passive and (
                self.store.db.execute(
                    "SELECT 1 FROM timers WHERE status='pending' LIMIT 1"
                ).fetchone()
                or self.store.db.execute(
                    "SELECT 1 FROM events WHERE source IN ('timer','approval') "
                    "AND status IN ('pending','claimed') LIMIT 1"
                ).fetchone()
            ):
                raise ValueError("Passive mode refuses queued proactive work")
            if self.park_runtime is not None:
                self.park_runtime.check_start(self.store)
            else:
                require_runtime_safe(self.store.db, self.store.approval_access)
        except Exception as error:
            raise SafeFailure(exception_diagnostic(error, Stage.STATE)) from None
        if self.event_factory is not None:
            try:
                self.store.recover_events(
                    iso_utc(self._now()), routed=self.routed_factory is not None
                )
            except Exception as error:
                raise SafeFailure(exception_diagnostic(error, Stage.STATE)) from None
        self.runner = asyncio.create_task(
            self._run(),
            name="personal-query-owner" if self.query is not None else "personal-coding-owner",
        )

    def wake(self) -> None:
        self.wake_event.set()

    def submit(self, mid: int, kind: JobOperation, text: str) -> None:
        if self.event_factory is not None:
            raise RuntimeError("Event mode requires authorized events insertion followed by wake")
        if self.closing or self.failed or self.runner is None or self.runner.done():
            raise RuntimeError("Worker unavailable")
        if self.store.claim(mid, kind, text) != "new":
            return
        allowed = _QUERY_OPERATIONS if self.query is not None else _AGENT_OPERATIONS
        if kind not in allowed:
            self.store.finish(mid, "rejected", "此请求不属于当前执行队列；未执行。")
            return
        if self.queue.full():
            self.store.finish(mid, "rejected", "等待队列已满；本次未执行。")
            return
        if kind == "resume" and not self._valid_resume(text):
            self.store.finish(mid, "rejected", "用法：/resume 正整数编号；先用 /session 查看。")
            return
        if kind == "prompt" and (not text.strip() or len(text) > MAX_TURN_CHARS):
            self.store.finish(mid, "rejected", "输入为空或超过 16000 字符；本次未执行。")
            return
        self.store.queue(
            f"{mid}:ack",
            (
                (
                    "已接收巩固请求；单独启用并授权时可能异步调用辅助模型。"
                    if kind == "memory" and text.strip() == "consolidate"
                    else "已接收，等待本地操作；本条不调用模型。"
                )
                if self.query is not None
                else "已接收，等待执行。"
            )
            + ("摘要可能产生模型用量，即使最终未发布。" if kind == "compact" else ""),
        )
        self.queue.put_nowait(Job(mid, kind, text))

    @staticmethod
    def _valid_resume(text: str) -> bool:
        return text.isascii() and text.isdecimal() and len(text) <= 9 and int(text) > 0

    def _selected_host(self) -> CodingSessionHost | None:
        return self.patrol_host if self.active_mode == "isolated" else self.host

    def cancel(self, mid: int) -> None:
        if self.store.claim(mid, "cancel", "") != "new":
            return
        if self.active is not None and not self.active.done():
            if self.active.cancelling() == 0:
                host = self._selected_host()
                if host is not None:
                    host.cancel()
                self.active.cancel()
            reply = "已请求取消当前操作；等待队列不清空，仍需等待清理完成。"
        else:
            reply = (
                "当前没有正在执行的本地查询。"
                if self.query is not None
                else "当前没有正在执行的 Agent 操作；本地操作不受 /cancel 影响。"
            )
        self.store.finish(mid, "succeeded", reply)

    async def _open_routed(self, mode: SessionMode, native_id: str | None) -> CodingSessionHost:
        assert self.routed_factory is not None
        return await self.routed_factory(self.active_route, mode, native_id)

    async def _select_route(self, route: Route) -> None:
        if route == self.active_route:
            return
        self._cached[self.active_route.conversation_id] = (self.host, self.patrol_host)
        self.host, self.patrol_host = self._cached.pop(route.conversation_id, (None, None))
        self.active_route = route
        # At most four conversations, each main + patrol; eviction happens only after settle.
        while len(self._cached) >= 4:
            key = next(iter(self._cached))
            hosts = self._cached[key]
            for host in hosts:
                if host is not None:
                    await host.aclose()
            del self._cached[key]

    def _queue(self, key: str, text: str) -> None:
        if self.routed_factory is None:
            self.store.queue(key, text)
        else:
            self.store.queue_routed(self.active_route, key, text)

    def _bind_run(self) -> None:
        host = self._selected_host()
        if self._run_id is not None and not self._run_native_bound and host is not None:
            native_id = host.session.session_id
            if native_id is None:
                raise SafeFailure(Diagnostic(Stage.STATE, Reason.SESSION_TARGET))
            self.store.bind_run_session(self._run_id, native_id)
            self._run_native_bound = True

    def _report(self, job: Job, progress: Progress) -> None:
        if self._event_source == "timer":
            return
        self.latest_progress = progress
        if progress in self._progress_seen or self._progress_count >= MAX_PROGRESS_NOTICES:
            return
        key = f"run:{self._run_id}" if self._run_id is not None else str(job.message_id)
        try:
            self._queue(
                f"{key}:progress:{self._progress_count}",
                f"请求 #{job.message_id}：" + progress.status_text(),
            )
        except Exception as error:
            raise SafeFailure(exception_diagnostic(error, Stage.STATE)) from None
        self._progress_seen.add(progress)
        self._progress_count += 1

    def _remember_session(self) -> None:
        host = self._selected_host()
        if host is None:
            return
        native_id = host.session.session_id
        if native_id is None:
            raise SafeFailure(Diagnostic(Stage.STATE, Reason.SESSION_TARGET))
        try:
            if self.routed_factory is not None:
                other_mode: SessionMode = "main" if self.active_mode == "isolated" else "isolated"
                if native_id == self.store.native_route(self.active_route, other_mode):
                    raise SafeFailure(Diagnostic(Stage.STATE, Reason.SESSION_TARGET))
                self.store.set_native_route(self.active_route, self.active_mode, native_id)
                if self.active_route == self.store.default_route and self.active_mode == "main":
                    self.store.remember_session(native_id)
                return
            if self.event_factory is not None:
                other = (
                    self.store.current_session
                    if self.active_mode == "isolated"
                    else self.store.patrol_session
                )
                if native_id == other:
                    raise SafeFailure(Diagnostic(Stage.STATE, Reason.SESSION_TARGET))
            if self.active_mode == "isolated":
                self.store.remember_patrol_session(native_id)
            else:
                self.store.remember_session(native_id)
        except Exception as error:
            raise SafeFailure(exception_diagnostic(error, Stage.STATE)) from None

    async def _execute_scoped(self, job: Job) -> RunResult:
        with run_environment(self.store, self._run_id):
            return await self._execute(job)

    async def _execute(self, job: Job) -> RunResult:
        if self.query is not None:
            return await self.query(cast(QueryOperation, job.kind), job.text)
        self._report(job, Progress(ProgressKind.STARTED))
        target = self.store.native_session(int(job.text)) if job.kind == "resume" else None
        if job.kind == "resume" and self.active_route != self.store.default_route:
            target = None  # no cross-channel legacy aliases
        if job.kind == "resume" and (
            target is None or self.event_factory is not None and target == self.store.patrol_session
        ):
            return RunResult(
                False,
                "未切换；请用 /session 查看固定编号。",
                Diagnostic(Stage.SESSION, Reason.SESSION_TARGET),
            )
        host = self._selected_host()
        direct = (
            host is None
            and target is not None
            and (self.resume_factory is not None or self.event_factory is not None)
        )
        if host is None:
            try:
                if self.event_factory is not None:
                    selected = (
                        self.store.native_route(self.active_route, self.active_mode)
                        if self.routed_factory is not None and target is None
                        else target
                        if target is not None
                        else self.store.patrol_session
                        if self.active_mode == "isolated"
                        else self.store.current_session
                    )
                    host = await self.event_factory(self.active_mode, selected)
                    if self.active_mode == "isolated":
                        self.patrol_host = host
                    else:
                        self.host = host
                    if selected is not None and host.session.session_id != selected:
                        raise SafeFailure(Diagnostic(Stage.STATE, Reason.SESSION_TARGET))
                    if (
                        self.routed_factory is not None
                        and host.settings.alwayson_enabled == self.passive
                    ):
                        raise SafeFailure(Diagnostic(Stage.STATE, Reason.CONDITION))
                    if self.park_runtime is not None and host.approvals is not self.park_runtime:
                        raise SafeFailure(Diagnostic(Stage.STATE, Reason.RESOURCE))
                else:
                    assert self.factory is not None
                    host = (
                        await self.resume_factory(target)
                        if direct and self.resume_factory is not None and target is not None
                        else await self.factory()
                    )
                    self.host = host
            except SafeFailure as error:
                if (
                    job.kind == "resume"
                    and error.diagnostic.stage == Stage.SESSION
                    and error.diagnostic.reason in {Reason.SESSION_TARGET, Reason.MISSING_SESSION}
                ):
                    return RunResult(False, "未切换，会话保持不变。", error.diagnostic)
                raise
            self._remember_session()
        if direct:
            self._bind_run()
            return RunResult(True, f"已恢复会话 #{job.text}；未重新运行历史模型/工具。")
        if job.kind == "compact":
            self._report(job, Progress(ProgressKind.COMPACTION))
        try:
            # Rotate only before the NEXT patrol action, never discard its completed reply.
            if (
                self.active_mode == "isolated"
                and host.session.context_usage.total_tokens
                >= host.session.context_window_tokens * 0.8
            ):
                rotated = await host.execute("new")
                if not rotated.ok:
                    raise SafeFailure(
                        rotated.diagnostic or Diagnostic(Stage.SESSION, Reason.CONDITION)
                    )
                self._remember_session()
            if job.kind not in {"new", "resume"}:
                self._bind_run()
            if self._on_text is None:
                result = await host.execute(
                    cast(Operation, job.kind),
                    target if target is not None else job.text,
                    on_progress=lambda event: self._report(job, event),
                )
            else:
                result = await host.execute(
                    cast(Operation, job.kind),
                    target if target is not None else job.text,
                    on_progress=lambda event: self._report(job, event),
                    on_text=lambda text: (
                        self._on_text(self.active_route, job.message_id, text)
                        if self._on_text is not None
                        else None
                    ),
                )
            if job.kind == "resume" and result.ok:
                return RunResult(True, f"会话 #{job.text}：" + result.text)
            return result
        finally:
            # Cancellation may arrive after native adoption; keep only confirmed ownership.
            self._remember_session()
            self._bind_run()

    async def _drain_active(self) -> None:
        task = self.active
        if task is None:
            return
        if not task.done():
            if task.cancelling() == 0:
                host = self._selected_host()
                if host is not None:
                    host.cancel()
                task.cancel()
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
        if not task.cancelled():
            task.exception()

    def _parked(self) -> bool:
        return self.park_runtime is not None and self.park_runtime.outcome(self._run_id) is not None

    def _finish(self, job: Job, status: str, reply: str, *, silent: bool = False) -> None:
        if self._parked():
            return  # DB authority wins on normal/cancel/timeout/error/shutdown paths
        if self._run_id is None:
            self.store.finish(job.message_id, status, reply)
        else:
            self.store.finish_run(
                self._run_id,
                "done" if status == "succeeded" else "failed",
                max(self._run_started, iso_utc(self._now())),
                reply,
                silent,
            )

    def cancel_passive_route(self, route: Route) -> bool:
        """Request cooperative cancellation of this route only; Worker still owns drain."""
        if not self.passive:
            raise ValueError("Passive route control requires passive mode")
        task = self.active
        if self.active_route != route or task is None or task.done() or task.cancelling():
            return False
        host = self._selected_host()
        if host is not None:
            host.cancel()
        task.cancel()
        return True

    async def _process_job(self, job: Job) -> None:
        """Shared execution/deadline/drain/completion path for all admission modes."""
        self.active_kind = job.kind
        self.active_request_id = job.message_id
        self._progress_seen.clear()
        self._progress_count = 0
        if self.event_factory is None:
            self.store.started(job.message_id)
        self.active = asyncio.create_task(
            self._execute_scoped(job), name="personal-native-operation"
        )
        finished = False
        try:
            completed, _ = await asyncio.wait({self.active}, timeout=self.timeout)
            empty_reply = False
            if not completed:
                await self._drain_active()
                status, reply = (
                    "timeout",
                    (
                        "本地记忆操作超时；已等候清理，可能已提交，请先查询，未自动重做。"
                        if job.kind == "memory"
                        else "本地操作超时；已等待清理，可能已提交。未调用模型，请先查询。"
                        if self.query is not None
                        else "操作超时；已等待本地清理。外部效果/用量可能已发生。"
                    ),
                )
                self.last_diagnostic = Diagnostic(
                    Stage.REQUEST,
                    Reason.QUERY_TIMEOUT
                    if self.query is not None and job.kind != "memory"
                    else Reason.TIMEOUT,
                )
            elif self.active.cancelled():
                status, reply = (
                    "cancelled",
                    (
                        "记忆请求已取消；不代表未写入或辅助巩固未运行，请先查询，未自动重做。"
                        if job.kind == "memory"
                        else "本地操作已取消；不代表未提交，请先查询，未调用模型。"
                        if self.query is not None
                        else "操作已取消；这不表示工具未执行或模型未计费。"
                    ),
                )
                self.last_diagnostic = Diagnostic(
                    Stage.REQUEST,
                    Reason.QUERY_CANCELLED
                    if self.query is not None and job.kind != "memory"
                    else Reason.CANCELLED,
                )
            else:
                try:
                    result = self.active.result()
                except Exception as error:
                    if self._parked():
                        finished = True
                        return
                    diagnostic = exception_diagnostic(
                        error,
                        Stage.REQUEST
                        if self.query is not None
                        else Stage.COMPACTION
                        if job.kind == "compact"
                        else Stage.SESSION,
                    )
                    self.last_diagnostic, self.last_diagnostic_message = diagnostic, job.message_id
                    self._finish(
                        job,
                        "failed",
                        (
                            "本地操作失败；已停止继续执行，未自动重做。\n"
                            if self.query is not None
                            else "原生会话操作失败；已停止继续执行，未自动重试。\n"
                        )
                        + diagnostic.status_text(),
                    )
                    finished = True
                    raise SafeFailure(diagnostic) from None
                status, reply, empty_reply = (
                    "succeeded" if result.ok else "rejected",
                    result.text,
                    result.empty_reply,
                )
                if not result.ok:
                    self.last_diagnostic = result.diagnostic or Diagnostic(
                        Stage.REQUEST, Reason.UNKNOWN
                    )
            if self._parked():
                finished = True
                self.last_diagnostic = None
                return
            if status != "succeeded" and self.last_diagnostic is not None:
                self.last_diagnostic_message = job.message_id
                reply += "\n" + self.last_diagnostic.status_text()
            timer_turn = self._event_source == "timer"
            silent = timer_turn and status == "succeeded" and (empty_reply or is_silent(reply))
            if not timer_turn and not self.passive:
                reply = (
                    f"请求 #{job.message_id} "
                    + ("处理完成" if status == "succeeded" else "未正常完成")
                    + "。\n"
                    + reply
                )
            self._finish(job, status, reply, silent=silent)
            finished = True
        except asyncio.CancelledError:
            await self._drain_active()
            if self._run_id is not None and not finished and not self._parked():
                self.last_diagnostic = Diagnostic(Stage.SHUTDOWN, Reason.CANCELLED)
                self.last_diagnostic_message = job.message_id
                self._finish(
                    job,
                    "failed",
                    "停机中断：未自动重做模型或工具。\n" + self.last_diagnostic.status_text(),
                    silent=self._event_source == "timer",
                )
            raise
        finally:
            await self._drain_active()
            self.active = None
            self.active_kind = None
            self.active_request_id = None
            self.latest_progress = None

    def _event_job(self, events: list[EventRow]) -> Job:
        first = events[0]
        if first.source == "timer" or first.kind == "prompt":
            return Job(first.id, "prompt", render_turn_input(events, now=self._now()))
        if (
            first.source != "telegram"
            or first.session_mode != "main"
            or first.kind not in {"new", "compact", "resume"}
        ):
            raise ValueError("Invalid event operation")
        text = first.payload.get("text", "")
        if not isinstance(text, str) or (
            not self._valid_resume(text) if first.kind == "resume" else bool(text)
        ):
            raise ValueError("Invalid event operation arguments")
        return Job(first.id, cast(Operation, first.kind), text)

    async def _approval_host(
        self, route: Route, mode: SessionMode, native: str
    ) -> CodingSessionHost:
        await self._select_route(route)
        self.active_mode = mode
        host = self._selected_host()
        if host is None:
            host = await self._open_routed(mode, native)
            if mode == "isolated":
                self.patrol_host = host
            else:
                self.host = host
        if host.session.session_id != native or host.approvals is not self.park_runtime:
            raise SafeFailure(Diagnostic(Stage.STATE, Reason.SESSION_TARGET))
        return host

    async def _approval_step(self, flow: ApprovalFlow) -> RunResult:
        await flow.step(self._approval_host)
        return RunResult(True, "", empty_reply=True)

    async def prepare_approvals(self) -> None:
        if self.park_runtime is not None and not self._approvals_recovered:
            await self.park_runtime.recover()
            self._approvals_recovered = True

    async def _run_events(self) -> None:
        await self.prepare_approvals()
        while not self.closing and not self.stop_event.is_set():
            self.wake_event.clear()
            flow = self.park_runtime
            if isinstance(flow, ApprovalFlow) and flow.has_work():
                self.active_kind = "approval"
                self.active = asyncio.create_task(
                    self._approval_step(flow), name="personal-approval-work"
                )
                try:
                    await asyncio.shield(self.active)
                except asyncio.CancelledError:
                    owner = asyncio.current_task()
                    if owner is not None and owner.cancelling():
                        raise
                finally:
                    await self._drain_active()
                    self.active = None
                    self.active_kind = None
                    self.active_mode = "main"
                if self.closing or self.stop_event.is_set():
                    break
            first = (
                self.store.claim_routed_event()
                if self.routed_factory is not None
                else self.store.claim_next_event()
            )
            if first is None:
                if isinstance(flow, ApprovalFlow) and flow.has_work():
                    continue
                await self._wait(self.stop_event, self.wake_event, 30.0)
                continue
            if first.source == "timer" and is_retired_timer_note(first.payload.get("note")):
                self.store.mark_events([first.id], "cancelled")
                continue
            events = [first]
            admitting = False
            releasing = False
            try:
                if self.passive and (
                    first.source not in {"telegram", "web"} or first.session_mode != "main"
                ):
                    raise ValueError("Passive mode refuses generated proactive events")
                if first.batchable and not self.passive:
                    self.batching = True
                    try:
                        await self._wait(self.stop_event, asyncio.Event(), self.batch_wait)
                    finally:
                        self.batching = False
                    if not self.closing and not self.stop_event.is_set():
                        events += self.store.claim_batchable_prompts(
                            first.session_mode,
                            remaining_chars=MAX_TURN_CHARS - len(str(first.payload["text"])),
                            route=self.store.route(first.route_id) if self.routed_factory else None,
                        )
                if self.closing or self.stop_event.is_set():
                    releasing = True
                    self.store.mark_events([event.id for event in events], "pending")
                    break
                self._run_started = iso_utc(self._now())
                admitting = True
                self._run_id = self.store.start_run(
                    first.source,
                    first.session_mode,
                    [event.id for event in events],
                    self._run_started,
                )
            except BaseException:
                if not admitting and not releasing:
                    self.store.mark_events([event.id for event in events], "pending")
                raise
            self._event_source, self.active_mode = first.source, first.session_mode
            self._run_native_bound = False
            try:
                if self.routed_factory is not None:
                    await self._select_route(self.store.route(first.route_id))
                try:
                    job = self._event_job(events)
                except ValueError:
                    self.last_diagnostic = Diagnostic(Stage.REQUEST, Reason.INVALID)
                    self.last_diagnostic_message = first.id
                    self._finish(
                        Job(first.id, "prompt", ""),
                        "rejected",
                        "事件格式无效；本次未调用模型。\n" + self.last_diagnostic.status_text(),
                    )
                    continue
                if first.source in {"telegram", "web"}:
                    self._queue(
                        f"run:{self._run_id}:ack",
                        "已接收，等待执行。"
                        + (
                            "摘要可能产生模型用量，即使最终未发布。"
                            if job.kind == "compact"
                            else ""
                        ),
                    )
                await self._process_job(job)
            finally:
                self._run_id = None
                self._event_source = None
                self.active_mode = "main"

    async def _run(self) -> None:
        try:
            if self.event_factory is not None:
                await self._run_events()
            else:
                while not self.closing and not self.stop_event.is_set():
                    job = await self.queue.get()
                    try:
                        await self._process_job(job)
                    finally:
                        self.queue.task_done()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.failed = True
            raise SafeFailure(exception_diagnostic(error, Stage.REQUEST)) from None
        finally:
            self.closing = True
            while not self.queue.empty():
                queued = self.queue.get_nowait()
                self.store.finish(queued.message_id, "not_run", "请求未运行；停机不重建执行队列。")
                self.queue.task_done()

    def status_text(self) -> str:
        state = (
            "故障/关闭"
            if self.failed or self.closing
            else "消息合批中"
            if self.batching
            else self.active_kind or "就绪"
        )
        if self.query is not None:
            text = f"本地直查 {state}；等待 {self.queue.qsize()} 条；不调用模型。"
        else:
            pending = (
                self.store.db.execute(
                    "SELECT COUNT(*) FROM events WHERE status='pending'"
                ).fetchone()[0]
                if self.event_factory is not None
                else self.queue.qsize()
            )
            text = f"Agent {state}；等待 {pending} 条。"
            text += "\n" + self.host.status_text() if self.host else "尚未打开 CodingSession。"
            if self.patrol_host is not None:
                text += "\n隔离巡检会话已加载；不作为主会话历史。"
        if self.latest_progress is not None:
            text += "\n最近确认阶段：" + self.latest_progress.status_text()
        if self.last_diagnostic is not None:
            text += (
                f"\n最近未成功操作诊断（本进程，请求 #{self.last_diagnostic_message}）："
                + self.last_diagnostic.status_text()
            )
        return text

    async def _close(self) -> None:
        self.closing = True
        self.stop_event.set()
        self.wake()
        if self.runner is not None:
            self.runner.cancel()
            while not self.runner.done():
                try:
                    await asyncio.shield(self.runner)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not self.runner.cancelled():
                self.runner.exception()
        results = await asyncio.gather(
            *(
                host.aclose()
                for host in (
                    self.host,
                    self.patrol_host,
                    *(item for hosts in self._cached.values() for item in hosts),
                )
                if host is not None
            ),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                raise SafeFailure(exception_diagnostic(result, Stage.SHUTDOWN)) from None
            if isinstance(result, BaseException):
                raise result

    async def aclose(self) -> None:
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close(), name="personal-worker-close")
        cancelled = False
        while not self._close_task.done():
            try:
                await asyncio.shield(self._close_task)
            except asyncio.CancelledError:
                cancelled = True
        self._close_task.result()
        if cancelled:
            raise asyncio.CancelledError
