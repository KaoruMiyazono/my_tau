# C1：上下文粗估、预算检查与只读状态

## 1. 这次实际做了什么

后续[模型能力接入](bot-model-capabilities.md) 已为 CLI/Bot 补齐“手动窗口 → 启动能力发现 → 精确内置目录 → 未知”的解析。本文“不拉目录/不填即未知”是 C1 单切片的历史范围；直接构造 `PersonalAgentConfig` 的 SDK 仍只使用显式预算，不隐式联网。

后续 [C2.1](bot-c21-context-projection.md) 已将完整原历史与模型投影分开。C1 算法/每次 Provider 门禁保留，但计量、字符保护和状态文案现在明确对应模型输入投影；不拿隐藏原文的大小冒充当前输入。

给个人 Agent 增加“容量表”和模型请求前的预算检查：

- 复用 Tau 现有字符/token 粗估函数，计入 system、消息与工具定义。
- 配置已知窗口后，输入预算 = 配置窗口 - 回复预留；每次实际 Provider 调用前检查。
- `/status` 显示当前历史分项估算、余量与字符保护；不加载未打开的会话。
- 不猜模型窗口、不拉取远程模型目录，不修改本机真实配置。
- 不压缩、不裁切工具结果、不删历史、不自动重试，不增加摘要或其他模型调用。

它解决“目前大约用了多少、下一次模型请求是否超过本地预算”，**不直接解决超限后自动继续对话**。手动/自动 compaction 仍属于后续 C2/C3。

## 2. 怎样参考 Tau

核对了 [`tau_coding/context_window.py`](../src/tau_coding/context_window.py) 及其测试：

| 函数 | 当前 Tau 的粗估方法 |
| --- | --- |
| `estimate_text_tokens` | 字符数除以 4 向上取整，非空至少 1 |
| `estimate_message_tokens` | 消息约 4 token 固定开销 + 文本；另计 thinking、工具调用名/参数或工具名 |
| `estimate_tool_tokens` | 每工具约 16 token 固定开销 + 名称、描述、Schema |

直接导入这三个纯函数，没有复制一套算法或引入 tokenizer。

Tau 还提供 `estimate_context_usage()`，会优先采用最近成功响应的 provider usage 作为前缀锚点。C1 暂不采用这个锚点：恢复时可能换模型、system 或配置，旧 usage 未必描述本次请求。这里始终使用可解释的字符粗估，并明确标记“非计费用量”。

**误差是预期的一部分**：中文、代码、推理内容和供应商消息封装均可能偏差，尤其 4 字符/token 可能低估中文。预算通过不保证供应商一定接受；预算拒绝只表示本地估算超过配置，不冒称 tokenizer 或服务端精确结论。

## 3. 可选配置：已有文件不需要迁移

只更新公开 `tau-personal.example.toml`。真实 `tau-personal.toml` 没有读取、覆盖或添加字段。

需要有余量/上限显示时，用户自行在现有 `[model]` 下添加：

```toml
# 数字只是示例；窗口必须按你的供应商/模型说明填写。
context_window_tokens = 128000
max_output_tokens = 4096
```

- `context_window_tokens`：本应用使用的保守**总预算（输入 + 回复预留）**，不按模型名猜。不填为未知，而不是默认 128K 或无限。
- `max_output_tokens`：默认仍为原来的 4096；CLI 将其传给模型 Provider，同时用于输入预算预留。部分服务把思考 token 计入输出额度，具体按接口语义。
- 已知窗口必须大于输出预留；两者都要求正整数，不能使用 bool、带引号数字或 0 表示无限。
- 如果供应商只公布输入上限，不能把各种口径盲目相加；作为保守总预算填写会额外留出余量，有不确定性先保持窗口未知。
- 环境兼容模式可选 `TAU_PERSONAL_CONTEXT_WINDOW_TOKENS` / `TAU_PERSONAL_MAX_OUTPUT_TOKENS`。文件模式仍不混用环境值。

窗口未知时照样显示粗估值，但不显示虚假的百分比或余量；原有 `max_context_chars=200_000` 继续作为硬保护。已知大窗口也可能先撞到旧字符保护，C1 不放宽它。

这些字段只影响内存策略与 Provider 输出参数，不写进旧 session entry、不改变路由、请求身份、数据根目录或 JSONL 版本。旧代码不认识新配置字段：代码回退时需先显式移除新增配置键；不要为回退删日志。本轮未改私有配置，所以没有自动配置迁移。

直接注入 Provider 的 SDK 调用方需保证自己的输出上限与 `PersonalAgentConfig.max_output_tokens` 预留一致；包装器不会擅自修改借用 Provider 的私有配置。

## 4. 为什么在 Provider 边界检查

[`runtime/context.py`](../src/tau_personal/runtime/context.py) 提供：

- `ContextBudget`：校验预算、调用 Tau 估算函数。
- `ContextUsage`：只含数值与固定状态标签的不可变快照。
- `ContextBudgetProvider`：借用 Provider 的薄包装；不创建 Task、不拥有或关闭底层 Provider。

执行路径：

```text
Harness / Agent loop
  → 构造本次 provider-neutral 请求
      （包含当前输入、已完成工具结果和工具定义）
  → ContextBudgetProvider.stream_response
      → 粗估完整输入，记录 last_request 数值快照
      → 超预算：抛 ContextLimitError，底层 Provider 不调用
      → 未超预算/窗口未知：原参数交给原 Provider
  → 真正的模型流
```

这个边界能检查第一轮，也能检查工具结果变大后的下一轮。不是仅在 Telegram 收到消息时量一次长度，也不是在已经发送后才拦截。

不新增 Tau 核心 hook：原 `ModelProvider` 契约已经提供 system/messages/tools/signal/session_id，原循环也允许异常传回请求 owner。取消 token、session affinity 和事件流原样传递。

预算检查抛出的仍是公开的 `ContextLimitError`；`runtime.agent` 保留其导出，G3 继续结算为 `context_limit`，不是误报普通 model_error。

**不回头拒绝已经生成的最终回答**：token 预算在真正请求前检查，最后一条回答可能让未来请求超限，当前成功回答仍可交付。旧字符保护依旧按其原有位置检查，不在本轮偷偷改语义。

## 5. 什么会写、什么不会写

估算本身不会改变 messages、entry、工具内容或配置，没有摘要写入。

但正常请求/控制流程的持久化仍然存在：

- Worker 接纳与模型调用不是同一时点；请求的 user 消息可能已追加到 journal，再被预算门禁阻止。
- 工具可能已经在先前一轮执行并保存结果，然后下一轮模型请求因预算不足被拒绝；这不撤销工具操作。
- 已有历史字节/身份/顺序不变，只保留正常新增记录；不为腾空间静默删掉被拒绝输入。
- `/status` 的计量不写 Agent session，不调模型；平台命令本身仍按 G4 记入 inbox/outbox。

因此“本次 Provider 未调用”不等于“整个任务从未产生副作用”。超限说明明确保留历史、禁止自动重试，并提醒此前工具操作不回滚。

## 6. `/status` 怎样理解

后续另加了[缓存用量展示](bot-cache-usage.md)：供应商上报的最近/累计缓存数与命中率单列，不参与 C1 预算估算；未报告不冒充零命中。

尚未加载 Agent 时显示：

```text
上下文尚未载入；有效预算窗口 未知，回复预留 4096；/status 不加载会话或调用模型。
```

有当前 Agent 时，示意：

```text
当前历史粗估约 12000 tokens（系统 500 / 消息 10000 / 工具 1500）。
输入预算 27904，剩余约 15904；回复预留 4096；正常。
估算来源：Tau 字符粗估，非计费用量；消息序列化字符 45000/200000。
```

上面只是数值示例。已用估算达到输入预算 80% 时标记“接近上限”，超过时标记“估算超限”。80% 仅是 `/status` 的可见提示，不触发压缩、额外通知或模型调用。

两种读面要区分：

- `agent.context_usage`：**当前内存历史** + 当前 system/工具定义。完成后的助手回答也计入，因为未来请求需要携带它。
- `agent.last_context_request`：最近一次实际请求边界的估算，包括被本地预算拒绝的那次。它是内存态，不是历史费用账本，重启后可为空。

当前历史粗估可能比上一请求大，这是正常的。字符计数是原来的消息序列化长度，不是模型 tokenizer；超过其保护时单独标记。状态不展示用户正文、工具输出、路径、密钥或异常体。

## 7. 验证方式

新增 [`test_personal_context.py`](../tests/test_personal_context.py)，并扩展配置/打包检查。重点反例：

- system 过大、四工具定义本身挤满预算时，第一轮底层模型调用为 0。
- 真实 read 返回大文本后，仅阻止下一次模型调用；完整工具调用/结果配对保留，冷恢复字节不变。
- 恰好达到输入预算可以请求；最终回答让未来上下文变大，不把本次成功改成失败。
- 容量未知不会伪造余量，旧字符保护仍生效；历史 usage 不冒充本次字符粗估。
- `/status` 不初始化 Agent 会话，不额外调用模型，不改 session，不泄露正文/路径。
- token 门禁异常经 Worker 到 Bot 仍是 context_limit，服务保持可查询；配置字段从文件正确传到 Settings。

```bash
uv run pytest -W error tests/test_personal_context.py tests/test_personal_config.py tests/test_telegram_cli.py
uv run pytest tests/test_context_window.py tests/test_personal_agent.py tests/test_personal_sessions.py tests/test_personal_worker.py tests/test_personal_delivery.py
uv run mypy
```

这些测试使用 FakeProvider/HTTP Mock 和临时数据；本轮不读取真实密钥、不连接真实账号、不停止/重启正在运行的 Bot。

实际结果：

- 开工相关基线 174 项通过；新增 24 项上下文测试和 10 项配置测试。
- 相关 249 项以 `-W error` 通过；`TZ=UTC uv run pytest` 全量 **2482 passed、2 skipped**（Windows/PowerShell）。
- mypy 144 个源码文件通过；改动文件与排除既有讲解告警的全仓 Ruff/格式通过。既有 5 处 E501/4 个格式告警保留，未顺手修复。
- 假配置的真实 CLI `--check-config` 通过，未创建状态目录。原 `tau` 和 personal CLI version 可用，文档链接/命令语法已检查。
- 旧代码生成的临时会话/请求/outbox 可由 C1 恢复：同 session、重复输入 0 次模型调用、4 个 JSONL 原字节前缀保留，Shell 计数仍为一次。
- Tau 核心、Provider 实现、依赖锁文件未改；讲解注释保留。未改变系统时区，原生时区的既有 TUI 日期断言问题仍按 G5 记录，不能把 UTC 通过等同于修复它。
- 未做真实 Telegram/模型联调、文档站构建、commit、push 或部署。

## 8. 下一步边界

先在自己的会话中观察 `/status` 粗估是否有帮助，再单独确认 D1 安全诊断或 C2 手动压缩。C1 没有解决长期记忆、自动压缩、工具输出持久化裁剪或收费估算；不能把它当成这些能力已经存在。
