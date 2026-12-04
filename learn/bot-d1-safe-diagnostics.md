# D1：安全失败诊断——代码改了什么、怎么运行

本文对照当前代码和 `dev-notes/bot-d1-safe-diagnostics.md`，说明 D1 这一轮“脱敏失败诊断”的实现。重点是弄清：错误信息从哪里来、怎样变成安全摘要、怎样显示给 Telegram/CLI，以及为什么某些细节重启后无法恢复。

## 先看结论

D1 没有替换 Provider，也没有改变 Agent 的执行/重试策略。它增加了一层**安全、有限、可关联的错误摘要**：

```text
原始模型/工具/网络错误
  → 只提取经过白名单验证的结构化字段
  → 生成 RequestDiagnostic
  → 显示请求编号、最近可确认阶段、错误类别、HTTP/API 状态
```

摘要不会把错误正文、URL、密钥、工具参数/输出或思考内容复制到 Telegram 的诊断文本里。原始错误仍可能存在私有的 Agent session 历史中；D1 不是对整个程序的全局日志脱敏。

当前提交为 `1f5f6c0 feat(personal): add safe request failure diagnostics`，相对基线 `960db66`。本轮也更新了 README、dev-notes 索引/代码布局/后续计划和 `AGENTS.md`。

## D1 涉及哪些代码

| 文件 | 作用 |
| --- | --- |
| `src/tau_personal/runtime/diagnostics.py` | 诊断类型、白名单分类、字段验证、安全文本格式化、从状态恢复粗略诊断 |
| `src/tau_personal/runtime/requests.py` | 给内存中的 `RequestOutcome` 增加可选诊断；RequestLedger 落盘格式不变 |
| `src/tau_personal/runtime/worker.py` | 追踪请求阶段，识别模型错误/工具错误，并把诊断附到 outcome 或 Worker 状态 |
| `src/tau_ai/openai_compatible.py` | 从已知的结构化 Provider 错误字段提取有限元数据，如 HTTP 状态、网络标记、明确的上下文超限代码 |
| `src/tau_personal/channels/telegram/client.py` | 区分 Telegram 网络错误、HTTP 状态和 Telegram API 错误码 |
| `src/tau_personal/channels/telegram/state.py` | 从已有的失败 outbox 事件恢复安全的消息/分段引用，不新增状态日志格式 |
| `src/tau_personal/channels/telegram/app.py` | 把诊断附加到失败回复、`/status` 和前端/投递故障处理中 |
| `src/tau_personal/application/cli.py` | CLI 遇到 `DiagnosticError` 时只显示已验证的安全摘要，不输出原始异常链 |
| `tests/test_personal_diagnostics.py` | 验证分类、隐私边界、失败恢复和原有执行语义 |

## 一条模型失败的调用链

```text
OpenAI-compatible HTTP/SSE 响应
  ↓
tau_ai/openai_compatible.py
  只归一化已知结构化字段：HTTP 状态、network、明确上下文错误码
  ↓
Provider 事件 → Agent 的 AssistantMessage.diagnostics
  ↓
runtime/worker.py：ConversationWorker._observe() 收集消息，_execute() 判定结果
  ↓
runtime/diagnostics.py：model_diagnostic() 生成 RequestDiagnostic
  ↓
runtime/requests.py：RequestOutcome.diagnostic（仅本进程内存）
  ↓
channels/telegram/app.py：_watch() 把安全摘要附到失败回复
  ↓
TelegramState.finish() → 现有 outbox → sender
```

对于 Telegram 自己的发送错误，入口不同：

```text
TelegramClient._call() 出错
  → TelegramError(kind/http_status/API code/uncertain)
  → app._send_loop() 生成投递诊断，并记录已有的 failed 状态事件
  → /status 或致命投递错误时的 CLI 安全输出
```

**诊断代码不执行 Agent、不重发模型请求，也不负责发送消息。**执行还是由原来的 Worker/Agent 负责；最终回复还是经原来的 Telegram outbox 和 sender 发送。

## `RequestDiagnostic`：诊断数据的安全边界

主要定义在 `runtime/diagnostics.py`。

### 阶段和类别是两件事

`FailureStage` 回答“最近能确认发生在哪一段”：

- `MODEL`：模型调用或请求前检查
- `TOOL`：工具执行
- `STORAGE`：状态读取/保存
- `DELIVERY`：Telegram 发送
- `REQUEST`：请求调度

`FailureCategory` 回答“可以安全归类成什么”：

- 认证、权限、限流、上下文超限、输出上限/截断
- 网络、上游 HTTP、存储、工具错误
- 超时、取消、执行不确定、未运行、未知

因此“阶段=工具执行；类别=超时”和“阶段=模型调用；类别=上下文超限”都可以表达。

### 请求编号是什么

`request_id` 使用现有 `RequestIdentity.token`：对平台、会话 key、平台消息 ID 做 SHA-256。相同平台消息重放/恢复后仍得到同一编号；它不是 Provider request ID、Telegram update ID，也不是从错误正文里取出来的值。

编号用于把一次 Telegram 输入、Agent 请求和安全诊断关联起来，不代表有完整的分布式 tracing。

### 字段校验与文本输出

`RequestDiagnostic.__post_init__()` 限制：

- 编号必须是 64 位小写十六进制字符串。
- 阶段和类别必须来自枚举。
- HTTP 状态必须是 100–599 的真正整数（`True`、字符串、正文中的数字都不接受）。
- Telegram API 错误码必须是 400–599 的整数。
- `terminal`、`uncertain_delivery` 必须是真正的布尔值。

`status_text()` 只用固定中文标签和已验证字段生成文字。它不会拼接 `str(exception)`、模型错误正文、URL、工具参数或模型思考内容。没有 HTTP 状态时会显示“未报告/不可确认”。

几个额外标志：

- `terminal=False`：通常表示工具返回了错误，但整个 Agent 任务仍可能继续成功。
- `uncertain_delivery=True`：Telegram 可能已收到，但本地没确认；明确说明不自动重发不确定结果。
- `uncertain_delivery=False`：这一段确定失败，后续分段停止。
- `api_code` 与 `http_status` 分开：Telegram API 可以在 HTTP 200 的响应体里返回 `error_code=403`，不能把它伪装成 HTTP 403。

## 怎样分类 Provider 错误

### `openai_compatible.py` 负责归一化，不负责写用户文案

适配器只给前端提供可验证的结构化信息：

- HTTP 响应：保留实际 HTTP 状态，并检查结构化 `error.code` 是否严格等于 `context_length_exceeded` 或 `context_window_exceeded`。
- 网络异常：标记为 `failure_kind="network"`。
- Responses/SSE 错误事件：只从结构化错误对象检查已知错误码。

前端不靠搜索错误正文中的“403”“context”或 URL 来猜原因。服务器原始 body 仍可能随原始诊断保存在私有 session 中，但安全摘要不复制它。

### `model_diagnostic()` 的分类顺序

它只读取 AssistantMessage 中 `type == "provider_error"` 的结构化 `diagnostics` 字段：

1. 先从合法的 `status_code` 得到状态码分类：`401→认证`、`403→权限`、`429→限流`，其他有效 4xx/5xx 归为上游 HTTP。
2. 若没有这些优先类别，再识别适配器明确标记的 `context_limit` 或 `network`。
3. 再根据助手消息的结构化 `stop_reason` 识别 `length→输出上限`、`aborted→取消`。
4. 信息不足就归为 `UNKNOWN`。

例如普通 HTTP 400 不会自动被猜成上下文超限；只有适配器确认了已知结构化错误码，才会归到上下文超限。

## Worker 怎样知道失败发生在哪个阶段

`runtime/worker.py` 的 `_Job.stage` 初始为 `MODEL`。Agent 事件订阅器 `_observe()` 更新它：

- `ToolExecutionStartEvent`：把当前阶段改成 `TOOL`。
- 新的正常 AssistantMessage 开始：阶段回到 `MODEL`。
- AssistantMessage 结束：保存一份当前 assistant 消息，供 `_execute()` 判断成功或提取模型诊断。
- `ToolExecutionEndEvent(is_error=True)`：设置一条 `terminal=False` 的工具诊断，但不立刻把整条请求判为失败。

如果工具先报错，模型之后仍然可以恢复并给出成功答案。此时成功 outcome 和回复不变，Worker 的最近诊断可以保留那条“工具错误、任务仍可能继续”的提示。

对 timeout/cancel/普通异常，Worker 使用当时最后确认的 `job.stage` 配上相应类别。它只是最近事件阶段，不保证指出根因。比如工具执行后长时间没有新事件，超时就只能报告最近可确认阶段为工具，而不能声称已确定是工具代码导致超时。

## `RequestOutcome` 加了诊断，但账本没有升级

`runtime/requests.py` 只给 `RequestOutcome` 增加：

```python
diagnostic: RequestDiagnostic | None = None
```

这个字段是**本进程内存中的结果附加信息**。D1 没把它加入 RequestLedger 的 v1 accepted/started/finished 数据结构，因为账本严格校验字段；改账本会引入旧日志迁移问题。

重启时 `recovered_diagnostic()` 只能根据已保存的 outcome status 恢复大致阶段/类别：

- `context_limit` 可以恢复为上下文超限。
- `storage_error` 可以恢复为状态存储异常。
- `interrupted`、`not_run`、`cancelled` 等可恢复对应大类。
- 不能恢复之前的 HTTP 码、原始异常、精确阶段或工具细节。

同一请求重放仍使用同一请求编号；但重启后不编造之前没有持久化的 HTTP 细节。

## Telegram 中在哪里显示

### 失败回复

`channels/telegram/app.py` 的 `_watch()` 等待 `RequestTicket`。失败时先用原有 `_FAILURES` 提示，再在有诊断时附上 `outcome.diagnostic.status_text()`，最后调用 `state.finish()` 放进原有 outbox。

如果 `state.finish()` 自己遇到 session 持久化错误，App 会生成安全的 storage/request 诊断并用 `DiagnosticError` 交给监督/CLI；不会宣称诊断已成功入队或送达。

### `/status`

`handle_update()` 的 `/status` 分支组合：

- `_context_status()`：Agent 上下文和缓存用量；
- `_diagnostic_status()`：最近执行诊断、最近前端诊断、最近投递诊断。

执行/前端诊断显式写“本进程”，因为它们不从旧私有 session 里猜测关联关系。投递诊断能从既有失败 outbox 事件恢复失败消息、ack/final 和分段、是否 uncertain；旧事件没有 HTTP 码，所以重启后 HTTP 只能显示“未报告/不可确认”。

### 防止把旧投递错误错配给后来的错误

App 记录最近投递的 `(key, index)`。若 `/status` 发现持久化的最新失败不是本进程当前那次投递，就只从旧状态生成未知类别的引用，不套用另一次错误的 HTTP 码。

`run()` 只有在致命错误确实是当前记录的投递错误时，才把它包装成 `DiagnosticError`。因此“之前发回复失败”不会错误地成为稍后 polling 409 的诊断。

## Telegram 传输字段为什么拆开

`channels/telegram/client.py` 的 `TelegramError` 新增：

- `kind="network"`：HTTPX 传输错误的固定分类，不保留异常正文。
- `http_status`：真实 HTTP 响应状态。
- `code`：Telegram API 返回的错误码或可用状态码。
- `uncertain`：远端是否可能已经完成操作。

应用展示时把 `http_status` 和 `api_code` 分开。例如 Telegram HTTP 200 + JSON `error_code=403`，应该显示 HTTP 200、API 错误码 403、类别“权限”，而不是虚构 HTTP 403。

D1 没改 sender 的重试规则：明确 429 且有 retry_after 时仍按原有最多三次策略处理；不确定发送结果不自动重发；致命 401/403/404 仍会停止前端。诊断只说明发生了什么，不会触发新的模型重试。

## CLI 为什么需要 `DiagnosticError`

如果 sender 因致命投递错误让整个前端停掉，Telegram 已无法再收到诊断。`DiagnosticError` 是一个只包含 `RequestDiagnostic` 的安全包装。

`application/cli.py::_safe_failure()` 遇到它时，只输出 `diagnostic.status_text()`，不把原异常的 URL、服务端描述或异常链直接打印出来。不是所有启动/轮询失败都会获得一个请求编号；没有真实请求身份时不伪造编号。

## 隐私与持久化边界

需要区分两种数据：

1. **权威私有历史**：SessionJournal 原本就可能保存用户正文、工具结果和 Provider 诊断原文。D1 没有清洗或重写它。
2. **新建的面向用户诊断**：只含稳定编号、固定类别/阶段、经过校验的数字状态码和有限布尔标志，不复制原文。

失败诊断文本通过既有 Telegram final outbox 保存，因此遵循已有提交和投递规则。它不是单纯显示后就丢，也不是新增诊断数据库。RequestLedger 仍只保存状态，不加 diagnostic 字段。

所以 D1 **不是**全局日志脱敏、DLP、供应商错误全文清理、重试系统或完整 tracing。

## 一个例子：模型返回 403

```text
Provider 响应：HTTP 403
  ↓
适配器在结构化诊断中记录 status_code=403
  ↓
Worker 得到未成功的 AssistantMessage
  ↓
model_diagnostic() 将其归为 stage=MODEL、category=PERMISSION
  ↓
RequestDiagnostic.status_text() 输出请求编号 + “模型调用/请求前检查” + “权限或访问限制” + HTTP 403
  ↓
Telegram _watch() 将安全摘要附到原有失败提示并放入 outbox
```

服务端 `message`、URL、API key 不会被复制到这段摘要。私有 session 仍可能有原始 Provider diagnostic，二者不是同一个安全边界。

## 测试在验证什么

`tests/test_personal_diagnostics.py` 的重点包括：

- 只使用严格合法的结构化 HTTP 整数；拒绝 `True`、`"403"`、正文中的数字。
- 分类 401、403、429、上游错误、明确上下文错误、网络异常和输出截断。
- 工具错误后模型恢复时，任务仍可成功，工具诊断标记为非终结。
- 存储、预算、超时、取消等故障保留原执行结果语义。
- 重启后的重复请求保留相同编号，但不虚构丢失的 HTTP 状态。
- 发送结果不确定时不重新运行 Agent；重启只恢复可确认的投递引用。
- Telegram API 错误码和真实 HTTP 状态分别显示。
- Telegram 回复、`/status` 和 CLI 安全输出不泄露测试中的私密正文、密钥或 URL。
- 429 仍遵守旧重试上限；诊断不触发新重试。

dev-note 记录的离线验收命令是：

```bash
uv run pytest -W error tests/test_personal_diagnostics.py
```

测试使用 MockTransport、Fake Provider/Telegram 和临时目录，不等于真实账号联调。

## 建议阅读顺序

1. `runtime/diagnostics.py`：先看数据结构、校验、分类和安全输出。
2. `runtime/worker.py`：看 `_observe()` 如何跟踪阶段，`_execute()` 如何生成 outcome。
3. `runtime/requests.py`：确认诊断只加在内存 outcome，账本 schema 不变。
4. `tau_ai/openai_compatible.py`：看适配器如何把结构化错误归一化。
5. `channels/telegram/app.py`：看 `_watch()`、`_diagnostic_status()`、`_send_loop()` 和 `run()`。
6. `channels/telegram/client.py`、`state.py`、`application/cli.py`：看 HTTP/API 状态拆分、失败引用恢复和安全 CLI 包装。
7. `tests/test_personal_diagnostics.py`：从上面列出的场景验证边界。
