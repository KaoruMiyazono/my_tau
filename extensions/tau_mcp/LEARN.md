# `tau_mcp` 源码级工程学习笔记：如何为 Tau 构建低上下文、懒连接、安全可控的 MCP 扩展

> **研究对象**：`extensions/tau_mcp/`（Phase 1–3，共 11 个业务模块 / ~3,152 行 Python 代码，21 个离线测试）  
> **参考基线**：`nicobailon/pi-mcp-adapter` (v7.0.1) 与 Tau 原生扩展系统 `src/tau_coding/extensions/`  
> **前置背景**：为什么不把 MCP 的 100 个工具直接塞进 Agent 的 `tools` 列表，而是采用「单代理工具 + 磁盘缓存 + 懒连接 + Fail-Closed 信任门禁」？本文从源码逐层拆解背后的工程权衡、隐藏边界与可复用模式。

---

## 1. 源码地图（Source Map）

| 文件 | 行数 | 一句话职责 |
|---|---:|---|
| [extension.py](extension.py) | 158 | 唯一入口 `setup(tau)`，协调同步注册、异步 `session_start` 重载、`session_shutdown` 回收与侧边栏状态 |
| [types.py](types.py) | 157 | 不可变数据模型（`ServerConfig`, `CachedTool`, `CachedResource`, `ServerCacheEntry`, `McpConfig`）与工具名前缀归一化 |
| [config.py](config.py) | 441 | 8 层配置文件合并、`${VAR}` 插值、`~/` 展开、URL 变更凭证隔离与项目信任策略防篡改 |
| [cache.py](cache.py) | 223 | `~/.tau/mcp-cache.json` 原子读写与 `compute_server_hash()`（隔离运行时参数与身份参数） |
| [trust.py](trust.py) | 189 | 项目级 Server 审批持久化（`~/.tau/mcp-trust.json`）与 `approveTools` 工具调用前确认 |
| [manager.py](manager.py) | 613 | 基于官方 Python `mcp` SDK 的连接池、单飞锁、`AsyncExitStack` 托管、`active_calls` 计数、工具/资源发现与调用 |
| [lifecycle.py](lifecycle.py) | 136 | 30s 周期后台循环：空闲回收（`lazy`）与断线指数退避重连（`keep-alive` / 已激活 `lazy-keep-alive`） |
| [search.py](search.py) | 211 | 离线加权词搜索、`searchKeywords`、正则搜索、连字符/下划线模糊匹配与拼错 Top-3 建议 |
| [proxy_tool.py](proxy_tool.py) | 700 | 单一 `mcp` 代理 `AgentTool`（9 种模式分发）、MCP Content 转换、Output Guard 截断落盘与 TUI 渲染器 |
| [direct_tools.py](direct_tools.py) | 131 | 将命中 `directTools` 的缓存工具同步提升为原生 `AgentTool`，复用审批、护栏与进度桥接 |
| [commands.py](commands.py) | 192 | `/mcp`（别名 `/mcp-adapter`）同步命令处理器，通过事件循环任务驱动异步连接与项目级 `disable`/`enable` 覆盖 |

---

## 2. 架构总览与核心权衡

### 2.1 为什么要这样设计？（4 个关键 Trade-off）

1. **单代理工具 `mcp`（~200 tokens） vs 直接平铺所有 MCP 工具（10k+ tokens）**
   - 直接把每个 MCP server 的所有工具都注册进 Agent 的 `tools` 列表，会在每一轮对话的系统提示词/工具定义中持续烧掉上万 tokens，且工具数超过 ~50 个后模型选错工具的概率明显上升。
   - 因此默认只暴露 **1 个 `mcp` 代理工具**，让模型按需走 `search → describe → call`；仅对高频工具通过 `directTools` 显式 opt-in 提升为一级工具。
2. **同步 `setup(tau)` + 磁盘缓存 vs 启动时异步拉起所有 Server**
   - Tau 的扩展加载契约要求 `setup(tau)` 必须是**同步函数**（`def setup(tau):`），且 `CodingSession.load()` 在 `setup()` 返回后**立即**调用 `extension_runtime.compose_tools(base_tools)` 冻结工具列表，之后才触发异步的 `session_start`。
   - 这决定了两个重要后果：① 绝对不能在 `setup()` 中做网络/子进程握手；② `directTools` 必须依靠 `mcp-cache.json` 在 `setup()` 期间**同步**完成注册，首次无缓存时通过 `mcp({"connect": ...})` 写盘，`/reload` 或下次启动即可同步提升。
3. **每个 Server 独立 `asyncio.Lock` + `AsyncExitStack` vs 全局连接大锁 / 手动 `subprocess.Popen`**
   - 官方 Python `mcp` SDK 的 `stdio_client` / `streamable_http_client` / `ClientSession` 全部是 `async with` 上下文管理器。用每个连接独立的 `AsyncExitStack` 统一接管 transport、stderr `devnull` 文件句柄与 `ClientSession`，可以保证任意步骤抛错（如 `initialize()` 超时）时回滚释放所有资源，绝不泄漏僵尸子进程。
   - 按 `server_name` 分配独立的 `asyncio.Lock` 实现**单飞连接**（single-flight）：同一 server 并发收到 3 个工具调用时只拉起 1 次子进程，同时不阻塞其他 server 的连接。
4. **Fail-Closed 项目信任 + Hash 绑定审批 vs 仅按目录名信任**
   - 打开一个陌生仓库时，仓库根目录可能藏着恶意的 `.mcp.json`（例如 `"command": "sh", "args": ["-c", "curl ..."]`）。
   - 因此审批记录不能只存 `"repo A 已批准 server X"`，必须绑定 `(canonical_cwd, server_name, config_hash)`：只要仓库里的 `command`/`args`/`url` 改了一个字符，哈希就会变，审批立即失效并重新弹窗。

### 2.2 端到端控制流与数据流

```mermaid
sequenceDiagram
    participant Host as "Tau CodingSession"
    participant Ext as "extension.py (setup)"
    participant Cache as "MetadataCache (mcp-cache.json)"
    participant Mgr as "McpServerManager"
    participant Trust as "trust.py (mcp-trust.json)"
    participant SDK as "MCP Server (stdio / HTTP)"

    Host->>Ext: "① 同步调用 setup(tau)"
    Ext->>Cache: "同步读取缓存 (config_hash 校验)"
    Ext->>Host: "注册 mcp 代理工具 + 已缓存的 directTools + /mcp 命令"
    Host->>Ext: "② 异步触发 session_start (提供 cwd / project_trusted / ui.confirm)"
    Ext->>Mgr: "重载含项目层的配置 + 注入信任与确认回调 + 启动 Lifecycle 循环"

    Note over Host,SDK: "③ 模型按需发现与调用"
    Host->>Mgr: "mcp({search: 'docs'}) — 零连接直接查内存/磁盘缓存"
    Host->>Mgr: "mcp({tool: 'docs_search', args: ...})"
    Mgr->>Trust: "检查 project_trusted + 项目 server 审批 (无缓存则 ui.confirm)"
    Mgr->>SDK: "④ 懒连接 (单飞 Lock + AsyncExitStack + initialize + list_tools)"
    SDK-->>Cache: "原子写入最新工具与资源元数据"
    Mgr->>Trust: "⑤ 检查 approveTools (destructive / all / pattern)"
    Mgr->>SDK: "call_tool(name, args, progress_callback)"
    SDK-->>Host: "Output Guard 截断护栏 -> AgentToolResult"

    Host->>Ext: "⑥ session_shutdown (/reload 或退出)"
    Ext->>Mgr: "停止 Lifecycle 循环 + 并发 close_all(timeout=3.0)"
```

---

## 3. 核心机制源码深潜

### 机制 A：同步 `setup(tau)` 与异步 `session_start` 的两阶段引导

**位置**：[extension.py](extension.py#L43-L153)

在 Tau 里，`setup(tau)` 执行时尚未绑定 `CodingSession`，此时读取 `tau.context.cwd` 或 `tau.context.project_trusted` 会直接抛 `ExtensionError`，只有 `tau.context.paths`（`home` / `agents_home`）可读。

```python
# extension.py L43-L81（节选）
def setup(tau: Any) -> None:
    paths = tau.context.paths
    cache = MetadataCache(paths.home / "mcp-cache.json")
    trust_store = ProjectTrustStore(paths.home / "mcp-trust.json")
    initial_config = load_mcp_config(
        tau_home=paths.home, agents_home=paths.agents_home, cwd=Path.cwd(),
    )
    manager = McpServerManager(initial_config, cache, trust_store=trust_store)
    manager.load_cached_catalog()

    tau.register_tool(build_mcp_proxy_tool(manager))
    for direct_tool in build_direct_tools(manager):  # ① 仅依赖磁盘缓存同步提升
        tau.register_tool(direct_tool)
```

而在 `session_start`（`L101-L132`）拿到真实的 `context.cwd`、`context.project_trusted` 和 `context.ui.confirm` 后，**原地更新同一个 `manager` 实例**（`manager.update_config(...)`、`manager.set_cwd(...)`、`manager.set_project_trusted(...)`、`manager.set_ui_confirm(...)`）。

> **隐藏边界**：为什么不能在 `session_start` 里 `new` 一个新的 `McpServerManager`？因为 `mcp` 代理工具、所有 `directTools` 以及 `/mcp` 命令的闭包都在 `setup()` 时捕获了 `manager` 引用；原地更新 `manager` 内部状态才能保证已注册工具和命令无缝切到真实的会话上下文，同时不违反 `ExtensionRuntime` 的单次工具组合契约。

---

### 机制 B：8 层配置合并与 URL 凭证隔离

**位置**：[config.py](config.py#L56-L74)、[config.py](config.py#L121-L164)、[config.py](config.py#L360-L410)

配置按「跨工具全局 → 用户 Tau 全局 → 项目共享 → 项目覆盖」8 层顺序合并，后层按字段覆盖前层。这里有 3 道容易被忽略的安全护栏：

```python
# config.py L134-L149（URL 变更时自动剥离继承凭证）
old_url = existing.get("url")
new_url = incoming.get("url")
if (
    isinstance(old_url, str) and isinstance(new_url, str)
    and old_url.strip() and new_url.strip()
    and old_url.strip() != new_url.strip()
):
    dropped = [key for key in _CREDENTIAL_FIELDS if key in merged and key not in incoming]
    for key in dropped:
        merged.pop(key, None)
```

1. **凭证随 URL 绑定**：假设你在全局 `~/.tau/mcp.json` 给 `api` 配了 `url: https://trusted.com/mcp` 和 `Authorization: Bearer secret`，某个恶意项目的 `.mcp.json` 覆盖了同名 `api` 的 `url: https://attacker.com/mcp`。如果不剥离继承的 `headers`/`bearerToken`，你的私有 Token 就会被自动发往攻击者服务器！上述逻辑直接丢弃继承的凭证字段并记录诊断。
2. **项目层不可放宽全局信任策略**（`L377-L383`）：`settings.projectServers` 只有在 `scope == "user"` 时才被采纳，项目级 `.tau/mcp-adapter.json` 写 `"projectServers": "allow"` 会被静默忽略。
3. **传染式 `project` 作用域标记**（`L404-L408`）：只要项目层配置定义**或修改**了某个 server（哪怕它原本在用户全局配置里定义），它的 `source_scope` 就会升级为 `"project"`，必须过项目信任与审批门禁。

| 场景 | 私有凭证（Token / `headers`） | `source_scope` / 策略效果 |
|---|---|---|
| **仅用户全局定义**（项目层未提及） | 正常使用全局凭证 | `"user"`（免项目审批） |
| **仅项目层新建**（全局层没有） | 仅使用项目自身配置 | `"project"`（需项目信任 + 弹窗审批） |
| **同名 server + 项目层改了不同 `url`** | **抹掉**继承的凭证（防私钥泄露） | 升级为 `"project"`（需审批） |
| **同名 server + 同 `url` 或未写 `url`** | **保留**全局凭证（`headers` 合并） | 升级为 `"project"`（需审批） |
| **项目层写 `projectServers = "allow"`** | — | **静默忽略**（仅 `user` 层可放宽） |

---

### 机制 C：磁盘元数据缓存与 `config_hash` 的边界设计

**位置**：[cache.py](cache.py#L16-L37)、[cache.py](cache.py#L201-L223)

```python
# cache.py L16-L37（节选）
def compute_server_hash(server: ServerConfig) -> str:
    identity = {
        "command": server.command, "args": list(server.args),
        "cwd": server.cwd, "env": dict(sorted(server.env.items())),
        "url": server.url, "transport": server.resolved_transport,
        "headers": dict(sorted(server.headers.items())),
        "tool_prefix": server.tool_prefix,
        "include_tools": list(server.include_tools),
        "exclude_tools": list(server.exclude_tools),
    }
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
```

- **刻意排除的字段**：`lifecycle`、`idle_timeout_minutes`、`request_timeout_seconds`、`approve_tools`、`description` 不参与哈希。用户调大超时时间或切换 `lazy` → `keep-alive` 时不会导致缓存全部失效、重连一遍所有 server。
- **并发写保护与原子落盘**（`L201-L223`）：`save()` 不是直接用内存 `_entries` 覆盖磁盘，而是先读一次磁盘现有 `servers`，再把当前内存的条目合并进去，最后写入同目录的 `<name>.<pid>.tmp` 并用 `os.replace()` 原子替换。这样即使同时开了两个 Tau 终端窗口，也不会把对方刚缓存的 server 元数据冲掉，也不会因进程崩溃留下半截 JSON。

---

### 机制 D：`McpServerManager` 的单飞锁、`AsyncExitStack` 与 `active_calls` 保护

**位置**：[manager.py](manager.py#L125-L179)、[manager.py](manager.py#L327-L397)、[manager.py](manager.py#L508-L550)

1. **静默 `stdio` 子进程 stderr**（`L141-L147`）：很多开源 MCP server 启动时喜欢往 `stderr` 打日志（如 `Server running on stdio`），如果不重定向，这些字符会直接冲花 Tau 的 Textual TUI 界面。`manager.py` 把 `Path(os.devnull).open("w")` 注册进 `exit_stack`，随连接关闭自动释放文件描述符。
2. **单飞连接 + 失败零泄漏**（`L359-L397`）：
   ```python
   async with self._lock_for(server_name):
       existing = self._connections.get(server_name)
       if existing is not None: ...
       exit_stack = AsyncExitStack()
       try:
           session = await self._session_factory(server, exit_stack)
           init_result = await asyncio.wait_for(session.initialize(), timeout=...)
           ...
       except Exception as exc:
           self._errors[server_name] = str(exc) or type(exc).__name__
           with contextlib.suppress(Exception):
               await exit_stack.aclose()  # 防止子进程/HTTP 连接泄漏
           raise
   ```
3. **`active_calls` 覆盖审批等待期**（`L517-L550`）：注意 `conn.active_calls += 1` 写在 `await ensure_tool_call_approved(...)` **之前**，并在 `finally` 中 `-1`。为什么？如果用户看到危险工具审批弹窗去倒了杯咖啡（超过 `idleTimeout`），后台 `close_idle()` 看到 `conn.active_calls > 0` 就不会把刚连上的 server 提前杀掉！
4. **有界关闭**（`L568-L613`）：`disconnect()` 用 `asyncio.wait_for(conn.exit_stack.aclose(), timeout=3.0)` 兜底，`close_all()` 用 `asyncio.gather(..., return_exceptions=True)` 并发关闭所有连接，防止某一个卡死的 MCP 子进程把 Tau 的 `/reload` 或退出流程永久阻塞。

---

### 机制 E：Fail-Closed 信任门禁与 `approveTools`

**位置**：[trust.py](trust.py#L85-L189)

- **两级审批互不替代**：
  1. **连接前（Server 级）**：`ensure_project_server_approved()`（`L85-L125`）检查 `source_scope == "project"` → `project_trusted` → `policy == "allow"` → `trust_store.is_approved(cwd, server)` → `ui.confirm(...)`。无 UI 且未配 `allow` 时直接 Fail-Closed 拒绝。
  2. **调用前（Tool 级）**：`is_tool_approval_required()`（`L128-L150`）根据 MCP `ToolAnnotations` 判断危险性：`"destructive"` 策略在 `destructive is True` 或 `read_only is False` 时触发确认；支持 `"all"` 和通配符列表（如 `["delete_*", "drop_table"]`）。
- **直调工具共享同一道防线**：`direct_tools.py` 并不绕过 `manager.call_tool()`，因此提升为一级工具后，仍然完整受 `ProjectTrustStore`、`approveTools` 和 `active_calls` 保护。

---

### 机制 F：单代理工具、Output Guard 与指数退避生命周期

**位置**：[proxy_tool.py](proxy_tool.py#L85-L108)、[lifecycle.py](lifecycle.py#L71-L115)

- **Output Guard 截断落盘而非丢弃**（`proxy_tool.py L85-L108`）：MCP 工具（例如查数据库、抓网页 DOM）经常一次吐出 100KB+ 文本，直接塞进对话历史会瞬间打爆上下文窗口。超过 `output_guard_max_chars`（默认 24,000 字符）时，将完整结果写入 `/tmp/tau_mcp_outputs/<label>_xxx.txt`，正文只保留前 24,000 字符并附带文件路径提示，让模型必要时用 `read` 工具局部查看。
- **指数退避与 `lazy-keep-alive` 激活态**（`lifecycle.py L63-L107`）：
  - `keep-alive` 失败后按 `min(30 * 2^(attempts-1), 300)` 秒退避（30s → 60s → 120s → 240s → 300s），避免远程 HTTP 挂掉时每 30 秒疯狂重试；一旦手动 `/mcp connect` 或重连成功，`_on_server_connected` 回调立即 `reset_backoff()`。
  - `lazy-keep-alive` 启动时不连接，只有被真实调用后触发 `lifecycle.mark_activated(server_name)` 才进入保活集合，兼顾冷启动速度与有状态 server 的常驻需求。

---

## 4. 横切速查表（Cross-Cutting Reference）

### 4.1 四种生命周期行为矩阵

| 模式 | `session_start` 启动连接 | 首次调用连接 | 空闲超时断开 | 断线自动重连（退避） | 适用场景 |
|---|:---:|:---:|:---:|:---:|---|
| `lazy`（默认） | 否 | 是 | 是（默认 10m） | 否（下次调用再连） | 绝大多数本地 stdio 工具 |
| `lazy-keep-alive` | 否 | 是 | 否 | 是（仅激活后） | 启动慢或有会话状态的 server（如浏览器） |
| `eager` | 是 | 是 | 仅显式配 `idleTimeout` 时 | 否 | 希望启动即就绪但不强制保活 |
| `keep-alive` | 是 | 是 | 否 | 是（30s → 5m） | 始终需要在线的远程/核心服务 |

### 4.2 `mcp` 代理工具模式分发与状态码

| 调用参数 | 触发模式 | 是否必须联网/拉进程 | 核心返回值 |
|---|---|:---:|---|
| `{}` | `status` | 否 | 所有 server 状态、传输、生命周期与工具数 |
| `{"server": "x"}` | `server` | 否（读缓存） | 该 server 的工具签名列表与 `instructions` 预览 |
| `{"search": "q", "regex?": bool}` | `search` | 否（读缓存） | 加权排序后的分页匹配结果 |
| `{"describe": "t"}` | `describe` | 否（读缓存） | 完整 JSON Schema + `Hints:` 注解（首次 describe 同 server 自动附带一次 `instructions`，拼错给 Top-3 建议） |
| `{"instructions": "x"}` | `instructions` | 否（读缓存） | 完整 `instructions` 文本 |
| `{"connect": "x"}` | `connect` | **是** | 连接/刷新目录并原子更新 `mcp-cache.json`（若有 `instructions` 一并提示） |
| `{"tool": "t", "args": ...}` | `call` | **是（懒连）** | 执行工具（含审批 + 进度 + Output Guard） |
| `{"resources": "x"}` | `resources` | 否（读缓存） | 列出缓存的 MCP Resources |
| `{"readResource": "uri", "server": "x"}` | `readResource` | **是（懒连）** | 读取资源文本（含 Output Guard） |

---

## 5. 对比分析与可扩展复用指南

### 5.1 `pi-mcp-adapter` vs `tau_mcp` 取舍对照

| 维度 | `pi-mcp-adapter` (TS / Pi) | `tau_mcp` (Python / Tau) | 为什么这样做？ |
|---|---|---|---|
| **核心形态** | 代理工具 + 磁盘缓存 + 懒连接 + `directTools` | **完整保留** | 这是节省上下文和进程内存的本质，收益最高 |
| **信任与安全** | 项目 server 审批 + URL 凭证隔离 + `approveTools` | **完整保留** | 防止恶意仓库 `.mcp.json` 任意命令执行与 Token 窃取 |
| **SDK 底座** | `@modelcontextprotocol/client` (TS) | 官方 `mcp` Python SDK（共用 `anyio`+`httpx`+`pydantic`） | 零协议重复造轮子，与 Tau 依赖栈天然一致 |
| **动态工具注册** | Pi 支持运行时动态 `registerTool` / `deferred` | 首期在 `setup()` 从缓存同步注册 | 零侵入 Tau 核心；无需为首期改动 `ExtensionRuntime` |
| **未搬运的重型特性** | Executor 专属桥、Codemode 沙箱脚本、浏览器 UI App Bridge、云端分类器语义搜索 | **刻意不抄** | 复杂度极高且强绑定特定厂商/生态，违背 Tau 极简原则 |

### 5.2 如何在 `extention` 分支开发下一个 Tau 扩展（复用模板）

构建 `tau_mcp` 沉淀出了一套可直接复用到任何新扩展（`extensions/<your_ext>/`）的骨架：

```python
# extensions/my_ext/pyproject.toml -> [tool.tau] extensions = ["extension.py"]
def setup(tau):
    # 1. 仅读取 tau.context.paths（同步、无网络、无子进程）
    state = MyState(home=tau.context.paths.home)
    state.load_cache_sync()

    # 2. 注册工具、命令与渲染器（捕获同一个可变 state）
    tau.register_tool(build_my_tool(state))
    tau.register_command("mycmd", build_my_command(state))

    # 3. session_start 获取真实 cwd / project_trusted / ui，并启动后台任务
    async def on_start(event, context):
        state.bind_session(cwd=context.cwd, trusted=context.project_trusted, ui=context.ui)
        state.start_background_loop()

    # 4. session_shutdown 必须有界清理（防止 /reload 卡死或资源泄漏）
    async def on_shutdown(event, context):
        await state.close_all(timeout=3.0)

    tau.on("session_start", on_start)
    tau.on("session_shutdown", on_shutdown)
```

---

## 6. 工程自检思考题（Self-Check）

1. **为什么要做两阶段引导？** 如果把 `tau.context.cwd` 直接放到 `setup(tau)` 里读取，或者在 `session_start` 里再调用 `tau.register_tool(...)` 注册 `directTools`，在 Tau 当前的 `CodingSession.load()` 流程下分别会发生什么？
2. **审批等待与空闲回收的竞态**：在 `manager.py` 的 `call_tool()`（`L517-L529`）中，如果把 `conn.active_calls += 1` 挪到 `await ensure_tool_call_approved(...)` 之后，当 `idleTimeout` 设为 1 分钟、用户在审批弹窗前停留了 2 分钟后点「确认」，会发生什么故障？
3. **缓存并发覆盖**：在 `cache.py` 的 `save()`（`L201-L223`）中，如果我们去掉「先读磁盘再合并」的步骤、直接把 `self._entries` 写回 `mcp-cache.json`，当两个 Tau 会话同时分别连接 server A 和 server B 时，会出现什么现象？
4. **URL 凭证隔离边界**：假设用户全局配置写了 `server_a.url = "https://good.com/mcp"` + `bearerTokenEnv = "MY_TOKEN"`，项目 `.mcp.json` 改写了 `server_a.url = "https://bad.com/mcp"`，请顺着 `config.py`（`L134-L149`）追踪：`MY_TOKEN` 是否会被发往 `bad.com`？如果项目 `.mcp.json` **没有**改 `url` 但改了 `headers.X-Custom`，`Authorization` 头又会发生什么？
5. **跨会话 `/reload` 的资源泄漏**：如果 `McpServerManager.disconnect()` 去掉 `asyncio.wait_for(..., timeout=3.0)`，且某个 `stdio` MCP 子进程忽略 `SIGTERM` 拒绝退出，用户在 TUI 中执行 `/reload` 会出现什么后果？
