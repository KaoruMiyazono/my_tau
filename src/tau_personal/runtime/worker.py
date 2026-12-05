"""A bounded channel request owner, delegating every agent operation to the host."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from tau_personal.channels.telegram.store import ChannelStore
from tau_personal.runtime.host import CodingSessionHost, Operation, RunResult


@dataclass(frozen=True, slots=True)
class Job:
    message_id: int
    kind: Operation
    text: str


class Worker:
    def __init__(
        self,
        store: ChannelStore,
        factory: Callable[[], Awaitable[CodingSessionHost]],
        *,
        capacity: int = 8,
        timeout: float = 180,
    ) -> None:
        if (
            type(capacity) is not int
            or capacity < 1
            or type(timeout) not in {int, float}
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("Worker requires a positive finite timeout and bounded capacity")
        self.store, self.factory = store, factory
        self.queue: asyncio.Queue[Job] = asyncio.Queue(maxsize=capacity)
        self.timeout = timeout
        self.host: CodingSessionHost | None = None
        self.active: asyncio.Task[RunResult] | None = None
        self.active_kind: Operation | None = None
        self.runner: asyncio.Task[None] | None = None
        self.closing = False
        self.failed = False

    def start(self) -> None:
        if self.runner is not None or self.closing:
            raise RuntimeError("Worker may only be started once")
        self.runner = asyncio.create_task(self._run(), name="personal-coding-owner")

    def submit(self, mid: int, kind: Operation, text: str) -> None:
        if self.closing or self.failed or self.runner is None or self.runner.done():
            raise RuntimeError("Worker unavailable")
        if self.store.claim(mid, kind, text) != "new":
            return
        if self.queue.full():
            self.store.finish(mid, "rejected", "等待队列已满；本次未执行。")
            return
        if kind == "prompt" and (not text.strip() or len(text) > 16000):
            self.store.finish(mid, "rejected", "输入为空或超过 16000 字符；本次未执行。")
            return
        self.store.queue(
            f"{mid}:ack",
            "已接收，等待执行。"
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
            reply = "当前没有正在执行的操作。"
        self.store.finish(mid, "succeeded", reply)

    async def _execute(self, job: Job) -> RunResult:
        if self.host is None:
            self.host = await self.factory()
        return await self.host.execute(job.kind, job.text)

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
                            "操作超时；已等待本地清理。外部效果/用量可能已发生。",
                        )
                    elif self.active.cancelled():
                        status, reply = "cancelled", "操作已取消；这不表示工具未执行或模型未计费。"
                    else:
                        try:
                            result = self.active.result()
                        except Exception:
                            self.store.finish(
                                job.message_id,
                                "failed",
                                "原生会话操作失败；详细错误未转发。已停止继续执行，未自动重试。",
                            )
                            raise RuntimeError("Native session requires attention") from None
                        status = "succeeded" if result.ok else "rejected"
                        reply = result.text
                    self.store.finish(job.message_id, status, reply)
                finally:
                    await self._drain_active()
                    self.active = None
                    self.active_kind = None
                    self.queue.task_done()
        except asyncio.CancelledError:
            raise
        except Exception:
            self.failed = True
            raise RuntimeError("Request owner stopped; raw failure withheld") from None
        finally:
            self.closing = True
            while not self.queue.empty():
                queued = self.queue.get_nowait()
                self.store.finish(queued.message_id, "not_run", "请求未运行；停机不重建执行队列。")
                self.queue.task_done()

    def status_text(self) -> str:
        state = "故障/关闭" if self.failed or self.closing else self.active_kind or "就绪"
        text = f"Agent {state}；等待 {self.queue.qsize()} 条。"
        return text + ("\n" + self.host.status_text() if self.host else "尚未打开 CodingSession。")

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
