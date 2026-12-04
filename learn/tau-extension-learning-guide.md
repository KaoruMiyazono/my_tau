# Tau Extension 学习指南：从 `setup(tau)` 到 Harness 事件

本文带你沿当前源码看懂 `tau_coding` 的 Extension：它怎样被发现、如何把能力注册给 Tau，以及它怎样收到 Agent/Harness 的事件。目标是建立调用链，而不是把每个 API 都背下来。

> **先记住：Tau Extension 不只是订阅 Harness 事件。** 事件订阅是一个扩展点；扩展还可以注册工具、命令、提示词、Provider、UI 等能力。Harness 事件主要负责通知扩展 Agent 运行期间发生了什么。

本文依据当前源码。项目的主要分层见 [`AGENTS.md`](../AGENTS.md)：`tau_agent` 提供可复用 Agent/Harness，`tau_coding` 提供 CodingSession、CLI/TUI 和 Extension。

## 1. 今天学完应该能回答

1. Extension 从哪里被发现，入口函数是什么？
2. `tau.register_tool(...)` 怎样变成 Agent 真正可调用的工具？
3. `tau.on("turn_end", ...)` 的事件从哪里来，最后怎样到达扩展函数？
4. 哪些扩展能力不依赖 Harness 事件？
5. Extension 的信任和权限边界是什么？

## 2. 先看整体结构

```text
CodingSession.load()
  ├─ ExtensionRuntime.load()
  │    ├─ 加载内置扩展
  │    ├─ Loader 发现并导入扩展模块
  │    └─ 对每个模块调用 setup(tau)
  │          └─ tau.register_tool / tau.on / tau.add_prompt_section ...
  │
  ├─ 创建 AgentHarness（使用合并后的 tools 和 system prompt）
  └─ ExtensionRuntime.attach_harness_listener(harness.subscribe)
         │
         └─ Harness 产生 AgentEvent
              └─ ExtensionRuntime._on_agent_event()
                   └─ emit_event()
                        └─ 调用匹配的扩展 handler
```

几个对象的职责：

| 对象 | 职责 |
| --- | --- |
| `ExtensionAPI`（扩展里叫 `tau`） | 扩展安装时拿到的注册接口；如注册工具、订阅事件 |
| `ExtensionRuntime` | 管理 Extension 生命周期、注册内容、包装工具、分发事件 |
| `AgentHarness` | 跑可复用 Agent，并通过订阅者发布 Agent 事件 |
| `CodingSession` | 把扩展注册内容接入 coding session，并把 session 自己产生的事件交给 Runtime |
| `UiBridge` | 给扩展提供宿主 UI 能力；TUI 可显示真实 UI，非交互模式可使用 no-op 实现 |

Extension 实现在 `tau_coding` 层，而不是 `tau_agent` 核心。Harness 不需要知道某个扩展模块存在。

## 3. Extension 怎样加载

相关代码：

- [`extensions/loader.py`](../src/tau_coding/extensions/loader.py)：发现和导入模块。
- [`extensions/runtime.py`](../src/tau_coding/extensions/runtime.py)：调用 `setup(tau)` 并维护注册表。
- [`session.py`](../src/tau_coding/session.py)：创建 Runtime、处理信任决定并把扩展能力接到会话。

扩展入口通常长这样：

```python
from tau_coding.extensions import ExtensionAPI


def setup(tau: ExtensionAPI) -> None:
    # 在这里向 Tau 注册能力
    ...
```

Loader 导入扩展模块后，Runtime 会为它创建一个 `ExtensionAPI`，再调用 `setup(api)`。所以 `setup()` 主要是**声明/注册扩展能力**，通常不是每次用户提问都会重新执行。

常见发现位置包括用户扩展目录、显式传入的扩展路径，以及在信任和配置允许时的项目扩展目录。项目扩展在 session 启动时执行；当前加载流程会先处理可用于信任判断的扩展，项目被信任且启用了项目扩展后才加载项目目录扩展。具体开关由 `CodingSessionConfig` 和资源路径决定，不能仅凭目录里存在 `.py` 文件就断定它会运行。

如果多个来源发生名称冲突，Loader 有 first-loaded-wins 规则，并记录诊断。不要把“被发现”与“成功加载并完成 setup”混为一谈；可从 Runtime/session 的 diagnostics 检查加载问题。

## 4. Extension 可以扩展什么

公开接口集中在 [`extensions/api.py`](../src/tau_coding/extensions/api.py)。主要能力有：

| 能力 | 代表 API | 例子 |
| --- | --- | --- |
| Agent 工具 | `tau.register_tool(tool)` | 注册一个模型可调用的工具 |
| 斜杠命令 | `tau.register_command(...)` | 增加 `/某命令` |
| System prompt | `tau.add_prompt_guideline(...)`、`tau.add_prompt_section(...)` | 给模型增加行为指导或一段上下文 |
| 事件/Hook | `tau.on(event, handler)` | 监听轮次结束、输入、工具调用等 |
| Provider / 本地后端 | `tau.register_provider(...)`、`tau.register_local_backend(...)` | 提供动态模型或本地模型能力 |
| UI | `tau.context.ui...` | 通知、询问用户、挂载 TUI 组件或侧栏 |
| 消息显示 | `tau.register_message_renderer(...)` | 自定义扩展消息的呈现 |

因此，扩展有两类常见工作方式：

- **注册型**：setup 时把工具/命令/提示词等注册给宿主；此后由 Agent 或应用调用。
- **事件型**：通过 `tau.on(...)` 登记 handler；事件发生时由 Runtime 调用它。

二者可以同时使用，但不是同一件事。

## 5. 一条 Harness 事件是怎样到达扩展的

以订阅 `turn_end` 为例：

```python
from tau_coding.extensions import ExtensionAPI, ExtensionContext


def setup(tau: ExtensionAPI) -> None:
    def on_turn_end(event: object, context: ExtensionContext) -> None:
        print("这一轮结束了")

    tau.on("turn_end", on_turn_end)
```

完整调用链：

```text
Agent loop 产生 TurnEndEvent
  ↓
AgentHarness._run()
  ├─ await self._notify(event)     # 先通知 push 订阅者
  └─ yield event                   # 再交给 async iterator 消费方
        ↓
ExtensionRuntime._on_agent_event(event)
  ├─ 把核心 Agent 事件适配成扩展事件（必要时）
  └─ await emit_event(event)
       ├─ 找到订阅这个类型的 handlers
       ├─ 找到订阅 "agent_event" 的 handlers
       └─ 逐个调用 handler(event, fresh_context)
```

源码定位：

1. Harness 订阅和取消订阅：[`harness.py`](../src/tau_agent/harness.py) 的 `subscribe()`。
2. 产生事件时通知监听者：同文件的 `_run()`、`_notify()`。
3. 会话把 ExtensionRuntime 接到 Harness：[`session.py`](../src/tau_coding/session.py) 的 `CodingSession.load()`，以及 reload/replacement 路径。
4. Runtime 订阅 Harness：[`extensions/runtime.py`](../src/tau_coding/extensions/runtime.py) 的 `attach_harness_listener()`。
5. `tau.on()` 记录 handler、`emit_event()` 分发：同文件的 `subscribe()`、`_on_agent_event()`、`emit_event()`。

### `subscribe()` 是 push 订阅，不只是消费 async iterator

`AgentHarness` 一方面把事件作为 async iterator yield 出去，另一方面还提供 `subscribe(listener)`。ExtensionRuntime 用的是订阅 listener 这一条 push 路径。Harness 在 yield 当前事件前通知 listener；因此扩展 handler 是 Agent 运行路径的一部分。

Runtime 会 await async handler，且通常按注册顺序逐个执行。**慢 handler 会拖慢事件处理和 Agent 流程**，所以事件回调应尽量短；确实要做较慢工作时，要谨慎管理后台任务和 Extension reload/关闭期间的清理。

### 扩展收到的不总是原封不动的核心事件

大部分 Agent 事件按原类型转发。`turn_start` 和 `turn_end` 会被适配为扩展 API 的事件类型；扩展版 `turn_start` 包含零起始的 `turn_index` 和毫秒 `timestamp`，扩展版 `turn_end` 也带有 `turn_index`。

这说明 Runtime 不只是一个透明事件总线，还可以在层间转换、补充 coding session 所需的信息。

### 两种订阅方式

```python
tau.on("turn_end", handler)       # 只接收指定类型

tau.on("agent_event", handler)    # 接收 emit_event 分发的 Agent/CodingSession 事件
```

事件名白名单定义在 `extensions/api.py` 的 `AGENT_EVENT_TYPES`、`LIFECYCLE_EVENT_TYPES` 中。写错或不认识的名字会被诊断并忽略，不应假设任意字符串都能订阅成功。

## 6. 哪些事件不是 Harness 发布的

不是所有 Extension hook 都经过 `AgentHarness.subscribe()`。

- `session_start`、`session_shutdown`：由 Runtime/CodingSession 在会话生命周期节点直接派发。
- `input`：CodingSession 处理用户输入时运行输入 hooks；handler 可以变换输入，或报告已经处理。
- `tool_call`、`tool_result`：Runtime 包装工具时，在工具执行前/后直接调用对应 hooks。
- `project_trust`：信任决策流程里调用符合条件的扩展决策器。

这些名字也在 `LIFECYCLE_EVENT_TYPES`，但属于不同的调用入口。尤其 `tool_call` / `tool_result` 不要和 Harness 的 `tool_execution_start` / `tool_execution_end` 混淆：

| 事件 | 作用 |
| --- | --- |
| `tool_call` | 工具真正执行前的 hook；可以拦截调用，也可以改参数 |
| `tool_execution_start/update/end` | Agent 运行时对工具执行进度的事件通知 |
| `tool_result` | 工具执行后的 hook；可以调整返回内容/details |

工具 hooks 有不同失败策略：`tool_call` handler 抛异常时会阻止工具执行（fail closed）；`tool_result` handler 失败会被记录，之后的结果继续流转。普通事件 handler 的异常会记入诊断，不应让单个扩展的异常直接打崩整个事件分发。

## 7. 工具是怎样接入 Agent 的

看 [`hello_tool.py`](../src/tau_coding/data/examples/extensions/hello_tool.py)：它在 `setup()` 中创建 `AgentTool` 并调用 `tau.register_tool(...)`。

之后大致经过：

```text
setup(tau)
  ↓ tau.register_tool(tool)
ExtensionRuntime._tools
  ↓ CodingSession 组装 tools/system prompt
ExtensionRuntime.compose_tools(builtin_tools)
  ├─ 合并内置工具和扩展工具
  └─ 给工具包一层 hook wrapper
AgentHarness.config.tools
  ↓ 模型发出 tool call
wrapper: tool_call hooks → tool.execute() → tool_result hooks
```

当前 Runtime 的合并规则是：扩展工具可以用同名工具覆盖内置工具；多个扩展重复注册同名扩展工具时，先注册的获胜并记录诊断。工具执行前后都会过 wrapper，所以 `tool_call` / `tool_result` hook 也能观察或控制普通内置工具调用。

注意：发给模型的 JSON Schema 是工具参数描述，不代表 Tau 自动替扩展验证了所有参数。扩展工具应自行验证参数、处理异常和取消；不要把模型提供的参数当作可信输入。

## 8. 最小可运行的事件扩展示例

这段代码只计数，不依赖 TUI：

```python
from tau_coding.extensions import ExtensionAPI, ExtensionContext


def setup(tau: ExtensionAPI) -> None:
    completed_turns = 0

    def on_turn_end(event: object, context: ExtensionContext) -> None:
        nonlocal completed_turns
        completed_turns += 1
        print(f"完成轮数：{completed_turns}")

    tau.on("turn_end", on_turn_end)
```

真实示例 [`sidebar_status.py`](../src/tau_coding/data/examples/extensions/sidebar_status.py) 订阅 `session_start`、`turn_end` 和 `session_shutdown`，在支持侧栏的 UI 上维护计数。无交互 UI 时，扩展不应假设对话框或组件一定存在；应先检查相应能力是否受支持。

再看这些例子，分别理解不同扩展点：

- [`hello_tool.py`](../src/tau_coding/data/examples/extensions/hello_tool.py)：注册工具。
- [`prompt_section.py`](../src/tau_coding/data/examples/extensions/prompt_section.py)：添加系统提示词内容。
- [`ask_user_question.py`](../src/tau_coding/data/examples/extensions/ask_user_question.py)：工具与 UI 交互。
- [`structured_output.py`](../src/tau_coding/data/examples/extensions/structured_output.py)：检查输入并返回结构化结果。
- [`sidebar_status.py`](../src/tau_coding/data/examples/extensions/sidebar_status.py)：订阅事件并更新 UI。

## 9. 生命周期、reload 与异常

- 每个加载出来的扩展都有自己的 `ExtensionAPI` 和注册归属。
- `ExtensionRuntime` 管理一代 Extension 注册；reload 会准备新 runtime，并在切换后让旧 generation 失效。
- `tau`、`context` 或 UI facade 若在 reload 后还被旧后台任务持有，再调用时会因 generation 过期而报 `ExtensionError`；不要假设旧对象能作用于新一代 Runtime。
- Runtime 会保留卸订阅函数；切换/关闭时解除旧 Harness listener。
- 普通事件处理异常会记录为 Runtime diagnostics。异常边界按 hook 种类不同而不同，尤其工具调用前 hook 的异常会拦截工具。

## 10. 信任与安全：Extension 是代码，不是配置

Extension 是 Python 模块，导入/setup/工具执行都可能运行任意 Python 代码。它不是操作系统沙箱，也不会因为被放在 `.tau/extensions` 目录就自动受限。

- Extension 运行在 Tau 所在的宿主进程和用户权限下。
- `cwd` 是工作目录，不是文件系统权限边界。
- Project Trust 和项目扩展开关控制是否加载项目来源扩展；它们不是对已运行 Extension 做 syscall 级隔离。
- 显式传入的扩展路径也是要执行的代码，使用前应审阅来源。
- 不要把 API key、真实凭证或敏感 session 数据交给不可信扩展。

因此，Extension 的信任判断必须发生在导入/执行之前；不能寄希望于事后在 Prompt 或工具列表里限制它。

## 11. 推荐阅读顺序与练习

按这个顺序读，比一开始通读几千行 `session.py` 容易：

1. `src/tau_coding/data/examples/extensions/sidebar_status.py`：先看扩展作者写什么。
2. `src/tau_coding/extensions/api.py`：看 `ExtensionAPI.on()` 和事件类型名。
3. `src/tau_coding/extensions/runtime.py`：看 `subscribe()`、`attach_harness_listener()`、`_on_agent_event()`、`emit_event()`。
4. `src/tau_agent/harness.py`：看 `subscribe()`、`_run()`、`_notify()`。
5. `src/tau_coding/session.py`：从 `CodingSession.load()` 找 Runtime 加载和 Harness listener 安装位置。
6. `tests/test_extensions.py`：搜索 `test_agent_event_fan_out_and_wildcard`、`test_extension_turn_events_include_pi_session_metadata`、`test_raising_event_handler_is_recorded`。
7. `tests/test_tool_turn_extensions.py`：看工具、hooks 与持久化如何一起工作。

### 动手练习

1. 只沿调用链追一次 `turn_end`，每经过一个对象写一句“谁调用谁、传的是什么”。
2. 对比 `turn_end` 与 `tool_result`：它们在什么时点触发，谁调用 Runtime，返回值是否会改变工具行为？
3. 看 `sidebar_status.py`：若改为每次 `session_start` 清零，为什么需要同时订阅 `session_shutdown` 清理 UI？
4. 写一个仅做观察的 `message_end` handler，确认它能从事件的 `message` 读取什么信息；不要把私有会话内容打入公开日志。

掌握这一句就算入门：

> **`tau.on()` 是登记回调；Harness 或 CodingSession 在合适时机发事件；ExtensionRuntime 负责适配并分发。工具、命令、提示词等扩展则是另外的注册/调用路径。**
