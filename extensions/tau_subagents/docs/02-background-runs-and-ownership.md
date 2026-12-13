# 第 2 篇：会话内后台任务、世代所有权与非侵入式等待

> **对应源码**：[runs.py](../runs.py)（211 行）、[extension.py](../extension.py#L204-L243) & [extension.py](../extension.py#L314-L347) & [extension.py](../extension.py#L424-L470)  
> **阅读时间**：约 6 分钟

---

## 1. 为什么不做独立守护进程，而是绑定「扩展世代」？

当模型调用 `subagent({"agent": "scout", "task": "...", "async": true})` 时，它希望立刻拿回一个 `run_id` 继续做别的事，稍后再查状态或取结果。

这里有两条路线：
- **路线 A（独立守护进程）**：像原版 `pi-subagents` 那样 `spawn` 独立后台进程，需要处理 PID 文件、跨进程 IPC、孤儿进程清理、鉴权同步。
- **路线 B（世代绑定 `asyncio.Task` + 磁盘检查点）**：`tau_subagents` 把所有活跃后台任务托管在当前 `setup(tau)` 闭包的 `BackgroundRuns` 实例里；当用户 `/reload`、`/new`、`/resume` 或退出时，Tau 触发 `session_shutdown`，`BackgroundRuns.shutdown()` 统一取消并等所有子会话 `aclose()` 清理完毕。

**核心收益**：零孤儿进程、与前台任务**共用同一把 `asyncio.Semaphore(2)`**、代码仅 211 行；跨重启续跑的问题交给第 3 篇的检查点机制解决。

---

## 2. 后台任务状态机与队列护栏

`Run` 对象（[runs.py L22-L62](../runs.py#L22-L62)）维护了清晰的 8 态模型：

```mermaid
stateDiagram-v2
    [*] --> queued: "BackgroundRuns.start()"
    queued --> running: "获得 Semaphore(2) 名额"
    queued --> stopping: "subagent_stop / shutdown"
    running --> completed: "正常返回最终文本"
    running --> error: "异常或无有效输出"
    running --> timeout: "超过 120s"
    running --> stopping: "subagent_stop / shutdown"
    stopping --> cancelled: "task.result() 抛出 CancelledError"
```

### 队列上限与永不误杀活任务的淘汰不变量

在 [runs.py L69-L70](../runs.py#L69-L70) 和 [L103-L129](../runs.py#L103-L129) 中定义了两个硬上限：
- `MAX_PENDING = 8`：排队中 + 运行中（`run.task is not None`）的任务最多 8 个，超限直接拒绝派发。
- `MAX_RETAINED = 32`：当前会话最多保留 32 条历史记录，满时执行淘汰：

```python
while len(self._runs) + len(jobs) > self.MAX_RETAINED:
    oldest = next(key for key, run in self._runs.items() if run.task is None)
    if self.store is not None:
        with suppress(OSError):
            self.store.remove(oldest)
    del self._runs[oldest]
```

**隐藏的数学不变量**：因为 `self._runs` 按插入顺序保序，且 `MAX_PENDING (8) < MAX_RETAINED (32)`，当 `len(self._runs) + len(jobs) > 32` 时，池子里至少有 `32 - 8 = 24` 条已经结束（`run.task is None`）的旧记录，所以 `next(...)` **必然能找到可淘汰项**，绝不会误删正在运行的活任务，也不会抛 `StopIteration`！

---

## 3. 观察者 vs 所有权：为什么 `wait` 绝不用 `asyncio.wait_for`？

这是 `runs.py` 里最值得记住的一段异步工程代码（[runs.py L178-L205](../runs.py#L178-L205)）：

```python
@staticmethod
async def wait(run: Run, seconds: int, signal: ToolCancellationToken | None) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while True:
        if signal is not None and signal.is_cancelled():
            raise RuntimeError("Subagent wait cancelled; the background run continues")
        task = run.task
        remaining = deadline - loop.time()
        if task is None or remaining <= 0:
            return
        # A timed-out or cancelled waiter does not own or cancel this task.
        await asyncio.wait({task}, timeout=remaining if signal is None else min(0.1, remaining))
```

对比两个标准库函数：
- ❌ `await asyncio.wait_for(task, timeout=30)`：超时时会**顺手 `cancel()` 传入的 `task`**！父代理只是想等 30 秒看看结果，结果把后台还在干活的子代理一枪毙了。
- ✅ `await asyncio.wait({task}, timeout=min(0.1, remaining))`：只观察不接管。超时返回当前状态、`signal` 取消只抛出 `wait cancelled`，后台 `task` 照常运行；同时 `timeout_seconds=0` 时 `remaining <= 0` 立刻返回，自然支持非阻塞轮询。

只有显式调用 `subagent_stop` 或触发 `session_shutdown` 时，才会走 `_request_stop(run)`（`L193-L198`）将状态置为 `"stopping"` 并调 `task.cancel()`，再 `await asyncio.wait({task})` 等待子会话跑完 `finally: await child.aclose()`。

---

## 4. `_on_done` 回调处理的两个棘手边界

看 [runs.py L146-L167](../runs.py#L146-L167)：

```python
def _on_done(self, run: Run) -> Callable[[asyncio.Task[Outcome]], None]:
    def finish(task: asyncio.Task[Outcome]) -> None:
        run.task = None
        try:
            run.status, run.output = task.result()
        except asyncio.CancelledError:
            run.status = "cancelled"
        except Exception as exc:
            run.status = "error"
            run.output = f"Child execution failed ({type(exc).__name__})."
        ...
        self.changed()
        if not self._closed and run.status != "cancelled":
            # A retired extension must never publish a late notification.
            with suppress(ExtensionError):
                self._notify(f"Subagent {run.label}")
```

1. **未获调度即被取消**：如果一个任务刚 `create_task()` 还在排队等 `Semaphore(2)`，协程体第一行都还没跑就被 `subagent_stop` 取消了，它内部不会走到 `try/except`，但 `add_done_callback` 依然会被事件循环触发，在这里把 `run.task = None` 并把 `run.status` 准确标为 `"cancelled"`。
2. **退役世代的晚点通知屏蔽**：`/reload` 时 `shutdown()` 会先置 `self._closed = True` 再取消全部任务；加上 `with suppress(ExtensionError)` 双重保护，旧世代绝不会把通知发到新世代的 UI 上，且正常完成也只发 `tau.notify()` 状态提示，**绝不自动触发新的父模型回合**。

---

## 本篇自检

1. `subagent_status` 为什么刻意设定 `include_output=False`（只返回 ID 和状态，不返回正文），而把正文留给 `subagent_wait` 和 `/subagent-runs <id>`？
2. 如果用户连续触发两次 `subagent_stop` 同一个 `run_id`，`_request_stop()` 的 `run.status != "stopping"` 判断起到了什么作用？

> 下一篇：[03-checkpoints-and-resume.md](03-checkpoints-and-resume.md) — 看看后台任务如何安全落盘，以及重启后如何防止信任降级地恢复执行。
