"""Bounded request owner in exactly one mode: native Agent or local read-only queries."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import cast

from tau_personal.channels.telegram.store import ChannelStore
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

JobOperation = Operation | QueryOperation
_AGENT_OPERATIONS = frozenset({"prompt", "compact", "new", "resume"})
_QUERY_OPERATIONS = frozenset({"watch", "health"})


@dataclass(frozen=True, slots=True)
class Job:
    message_id: int
    kind: JobOperation
    text: str


class Worker:
    def __init__(
        self,
        store: ChannelStore,
        factory: Callable[[], Awaitable[CodingSessionHost]] | None,
        *,
        capacity: int = 8,
        timeout: float = 180,
        resume_factory: Callable[[str], Awaitable[CodingSessionHost]] | None = None,
        query: Callable[[QueryOperation, str], Awaitable[RunResult]] | None = None,
    ) -> None:
        if (
            type(capacity) is not int
            or capacity < 1
            or type(timeout) not in {int, float}
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("Worker requires a positive finite timeout and bounded capacity")
        if (factory is None) == (query is None):
            raise ValueError("Worker requires exactly one agent factory or query executor")
        self.store, self.factory = store, factory
        self.query = query
        self.resume_factory = resume_factory
        self.queue: asyncio.Queue[Job] = asyncio.Queue(maxsize=capacity)
        self.timeout = timeout
        self.host: CodingSessionHost | None = None
        self.active: asyncio.Task[RunResult] | None = None
        self.active_kind: JobOperation | None = None
        self.runner: asyncio.Task[None] | None = None
        self.closing = False
        self.failed = False
        self.last_diagnostic: Diagnostic | None = None
        self.last_diagnostic_message: int | None = None
        self.latest_progress: Progress | None = None
        self._progress_seen: set[Progress] = set()
        self._progress_count = 0

    def start(self) -> None:
        if self.runner is not None or self.closing:
            raise RuntimeError("Worker may only be started once")
        self.runner = asyncio.create_task(
            self._run(),
            name="personal-query-owner" if self.query is not None else "personal-coding-owner",
        )

    def submit(self, mid: int, kind: JobOperation, text: str) -> None:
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
        if kind == "resume" and not (
            text.isascii() and text.isdecimal() and len(text) <= 9 and int(text) > 0
        ):
            self.store.finish(mid, "rejected", "用法：/resume 正整数编号；先用 /session 查看。")
            return
        if kind == "prompt" and (not text.strip() or len(text) > 16000):
            self.store.finish(mid, "rejected", "输入为空或超过 16000 字符；本次未执行。")
            return
        self.store.queue(
            f"{mid}:ack",
            (
                "已接收，等待本地只读查询；本条请求不调用模型。"
                if self.query is not None
                else "已接收，等待执行。"
            )
            + ("摘要可能产生模型用量，即使最终未发布。" if kind == "compact" else ""),
        )
        self.queue.put_nowait(Job(mid, kind, text))

    def cancel(self, mid: int) -> None:
        if self.store.claim(mid, "cancel", "") != "new":
            return
        if self.active is not None:
            if self.host is not None:
                self.host.cancel()
            self.active.cancel()
            reply = "已请求取消当前操作；等待队列不清空，仍需等待清理完成。"
        else:
            reply = (
                "当前没有正在执行的本地查询。"
                if self.query is not None
                else "当前没有正在执行的 Agent 操作；本地直查与后台采集不受 /cancel 影响。"
            )
        self.store.finish(mid, "succeeded", reply)

    def _report(self, job: Job, progress: Progress) -> None:
        self.latest_progress = progress
        if progress in self._progress_seen or self._progress_count >= MAX_PROGRESS_NOTICES:
            return
        try:
            self.store.queue(
                f"{job.message_id}:progress:{self._progress_count}",
                f"请求 #{job.message_id}：" + progress.status_text(),
            )
        except Exception as error:
            raise SafeFailure(exception_diagnostic(error, Stage.STATE)) from None
        self._progress_seen.add(progress)
        self._progress_count += 1

    def _remember_session(self) -> None:
        if self.host is None:
            return
        native_id = self.host.session.session_id
        if native_id is None:
            raise SafeFailure(Diagnostic(Stage.STATE, Reason.SESSION_TARGET))
        try:
            self.store.remember_session(native_id)
        except Exception as error:
            raise SafeFailure(exception_diagnostic(error, Stage.STATE)) from None

    async def _execute(self, job: Job) -> RunResult:
        if self.query is not None:
            return await self.query(cast(QueryOperation, job.kind), job.text)
        assert self.factory is not None
        self._report(job, Progress(ProgressKind.STARTED))
        target = self.store.native_session(int(job.text)) if job.kind == "resume" else None
        if job.kind == "resume" and target is None:
            return RunResult(
                False,
                "未切换；请用 /session 查看固定编号。",
                Diagnostic(Stage.SESSION, Reason.SESSION_TARGET),
            )
        direct = self.host is None and target is not None and self.resume_factory is not None
        if self.host is None:
            try:
                self.host = (
                    await self.resume_factory(target)
                    if direct and self.resume_factory is not None and target is not None
                    else await self.factory()
                )
            except SafeFailure as error:
                if job.kind == "resume" and error.diagnostic.reason in {
                    Reason.SESSION_TARGET,
                    Reason.MISSING_SESSION,
                }:
                    return RunResult(False, "未切换，会话保持不变。", error.diagnostic)
                raise
            self._remember_session()
        if direct:
            return RunResult(True, f"已恢复会话 #{job.text}；未重新运行历史模型/工具。")
        if job.kind == "compact":
            self._report(job, Progress(ProgressKind.COMPACTION))
        try:
            result = await self.host.execute(
                cast(Operation, job.kind),
                target if target is not None else job.text,
                on_progress=lambda event: self._report(job, event),
            )
            if job.kind == "resume" and result.ok:
                return RunResult(True, f"会话 #{job.text}：" + result.text)
            return result
        finally:
            # Cancellation may arrive after native adoption; retain the confirmed current owner.
            self._remember_session()

    async def _drain_active(self) -> None:
        task = self.active
        if task is None:
            return
        if self.host is not None:
            self.host.cancel()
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

    async def _run(self) -> None:
        try:
            while not self.closing:
                job = await self.queue.get()
                self.active_kind = job.kind
                self._progress_seen.clear()
                self._progress_count = 0
                self.store.started(job.message_id)
                self.active = asyncio.create_task(
                    self._execute(job), name="personal-native-operation"
                )
                try:
                    completed, _ = await asyncio.wait({self.active}, timeout=self.timeout)
                    if not completed:
                        await self._drain_active()
                        status, reply = (
                            "timeout",
                            "本地查询超时；已等待读取清理，未调用模型，未自动重查。"
                            if self.query is not None
                            else "操作超时；已等待本地清理。外部效果/用量可能已发生。",
                        )
                        self.last_diagnostic = Diagnostic(
                            Stage.REQUEST,
                            Reason.QUERY_TIMEOUT if self.query is not None else Reason.TIMEOUT,
                        )
                    elif self.active.cancelled():
                        status, reply = (
                            "cancelled",
                            (
                                "本地查询已取消；已开始的只读读取可能已执行，未调用模型。"
                                if self.query is not None
                                else "操作已取消；这不表示工具未执行或模型未计费。"
                            ),
                        )
                        self.last_diagnostic = Diagnostic(
                            Stage.REQUEST,
                            Reason.QUERY_CANCELLED if self.query is not None else Reason.CANCELLED,
                        )
                    else:
                        try:
                            result = self.active.result()
                        except Exception as error:
                            diagnostic = exception_diagnostic(
                                error,
                                Stage.REQUEST
                                if self.query is not None
                                else Stage.COMPACTION
                                if job.kind == "compact"
                                else Stage.SESSION,
                            )
                            self.last_diagnostic, self.last_diagnostic_message = (
                                diagnostic,
                                job.message_id,
                            )
                            self.store.finish(
                                job.message_id,
                                "failed",
                                (
                                    "本地查询失败；已停止继续执行，未自动重查。\n"
                                    if self.query is not None
                                    else "原生会话操作失败；已停止继续执行，未自动重试。\n"
                                )
                                + diagnostic.status_text(),
                            )
                            raise SafeFailure(diagnostic) from None
                        status = "succeeded" if result.ok else "rejected"
                        reply = result.text
                        if not result.ok:
                            self.last_diagnostic = result.diagnostic or Diagnostic(
                                Stage.REQUEST, Reason.UNKNOWN
                            )
                    if status != "succeeded" and self.last_diagnostic is not None:
                        self.last_diagnostic_message = job.message_id
                        reply += "\n" + self.last_diagnostic.status_text()
                    completion = "处理完成" if status == "succeeded" else "未正常完成"
                    reply = f"请求 #{job.message_id} {completion}。\n" + reply
                    self.store.finish(job.message_id, status, reply)
                finally:
                    await self._drain_active()
                    self.active = None
                    self.active_kind = None
                    self.latest_progress = None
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
        state = "故障/关闭" if self.failed or self.closing else self.active_kind or "就绪"
        if self.query is not None:
            text = f"本地直查 {state}；等待 {self.queue.qsize()} 条；不调用模型。"
        else:
            text = f"Agent {state}；等待 {self.queue.qsize()} 条。"
            text += "\n" + self.host.status_text() if self.host else "尚未打开 CodingSession。"
        if self.latest_progress is not None:
            text += "\n最近确认阶段：" + self.latest_progress.status_text()
        if self.last_diagnostic is not None:
            text += (
                f"\n最近未成功操作诊断（本进程，请求 #{self.last_diagnostic_message}）："
                + self.last_diagnostic.status_text()
            )
        return text

    async def aclose(self) -> None:
        self.closing = True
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
        if self.host is not None:
            await self.host.aclose()
