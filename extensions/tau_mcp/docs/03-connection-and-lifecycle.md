# 第 3 篇：单飞连接、`AsyncExitStack` 资源托管与指数退避生命周期

> **对应源码**：[manager.py](../manager.py) · [lifecycle.py](../lifecycle.py)  
> **阅读目标**：理解如何安全管理 MCP 子进程和长连接——不重复拉进程、出错不留僵尸进程、审批等待不被误杀、断线不疯狂重试。

---

## 1. 为什么要用 `AsyncExitStack` 接管官方 `mcp` SDK？

官方 Python `mcp` SDK 的 `stdio_client`、`streamable_http_client`、`sse_client`、`ClientSession` 全都是 `async with` 上下文管理器。如果直接写普通 `async with`，`connect()` 一返回，缩进结束，子进程和会话立刻就被关掉了。

因此 `McpServerManager` 给每个活跃连接配一个独立的 `AsyncExitStack`：

```mermaid
flowchart LR
    S["AsyncExitStack (挂在 LiveConnection 上)"] --> A["① devnull 文件句柄 (静默子进程 stderr)"]
    S --> B["② stdio_client / HTTP transport"]
    S --> C["③ mcp.ClientSession"]
```

- **保活**：`connect()` 返回后把 `exit_stack` 存在 `self._connections[server_name]` 里，子进程持续存活。
- **正常关闭**：`disconnect()` 调 `await asyncio.wait_for(conn.exit_stack.aclose(), timeout=3.0)`，按倒序 `③ → ② → ①` 依次优雅退出；3 秒超时兜底防止卡死的子进程把 `/reload` 拖死。
- **中途失败回滚**：如果 ② 子进程已经启动，但 ③ `session.initialize()` 超时报错，`except` 分支立即调用 `await exit_stack.aclose()`，回收已打开的子进程与文件句柄，绝不留僵尸进程。
- **为什么静默 `stderr`？** 很多开源 MCP server 会往 `stderr` 打调试日志，重定向到 `os.devnull` 能防止它们冲花 Tau 的 Textual TUI 界面。

---

## 2. 单飞锁（Single-Flight）与 `active_calls` 保护

1. **按服务器粒度的单飞锁（`_lock_for(server_name)`）**：
   - 模型有时一轮并行发出 3 个工具调用，且都指向同一个尚未连接的 `lazy` server。
   - 每个 server 独占一把 `asyncio.Lock`：第 1 个调用完成建连并放进 `_connections`，第 2、3 个进锁后直接复用 `existing` 连接，只拉起 1 次子进程；同时不同 server 之间互不阻塞。
2. **`active_calls` 覆盖审批等待期（`manager.py` `call_tool`）**：
   - 进入 `call_tool` 后立刻 `conn.active_calls += 1`，**然后再去等待 `ensure_tool_call_approved(...)` 弹窗和远程调用**，最后在 `finally` 里 `-1`。
   - 这样即使用户在危险工具确认框前停留了 5 分钟（超过 `idleTimeout`），后台 `close_idle()` 看到 `active_calls > 0` 也不会把连接误杀。

---

## 3. 四种生命周期与指数退避（`lifecycle.py`）

`McpLifecycleManager` 每 30 秒执行一次 `run_once()`，同时负责两件事：**重连保活服务器** 和 **回收空闲懒连接**。

| 生命周期 | `session_start` 启动连 | 首次调用连 | 空闲超时断开 | 断线自动重连 |
|---|:---:|:---:|:---:|:---:|
| `lazy`（默认） | 否 | 是 | 是（默认 10 分钟） | 否 |
| `lazy-keep-alive` | 否 | 是 | 否 | 是（仅首次使用激活后） |
| `eager` | 是 | 是 | 仅显式配 `idleTimeout` | 否 |
| `keep-alive` | 是 | 是 | 否 | 是 |

**指数退避公式**：
$$\text{delay} = \min\left(30 \times 2^{\text{attempts}-1},\; 300\right)\text{ 秒}$$

- 第 1 次失败等 30s → 60s → 120s → 240s → 上限 300s（5 分钟）。
- 一旦重连成功或用户手动 `/mcp connect`，`extension.py` 注册的 `_on_server_connected` 回调会立刻调用 `lifecycle.reset_backoff(server_name)` 清零退避。

---

## 本篇自检题

1. 如果 `McpServerManager` 只用一把全局 `self._lock` 而不是按 `server_name` 分锁，当 server A 连接卡住 30 秒时，调用已经连好的 server B 会怎样？
2. 为什么 `lazy-keep-alive` 需要 `mark_activated()`，而不是在 `run_once()` 里直接把它和 `keep-alive` 一视同仁？
3. 如果去掉 `disconnect()` 里的 `timeout=3.0`，且某个 `stdio` 子进程忽略 `SIGTERM`，用户执行 `/reload` 会出现什么现象？
