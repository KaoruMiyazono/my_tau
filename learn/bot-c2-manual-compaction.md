# C2 学习指南：从完整历史到 Telegram `/compact`

本文对照 C2 初始实现，重点解释 **C2.2a 摘要生成**和 **C2.2b Worker/Telegram 接入**，并把它们与 C2.1 的投影基础串起来。

> 后续[异常历史压缩升级](../dev-notes/bot-exception-aware-compaction.md)已放开稳定旧跨度的失败/取消/截断限制，增加材料/start v2、generated 收据 v3 和确定性异常证据；预期拒绝也不再统一显示“原因未知”。下文关于成功旧轮次与 generated 收据 v2 的说明是历史基线；显式 SDK 手工摘要仍保留旧契约。

相关提交：

- `5ec8b30`：C2.1，完整历史与模型投影分离。
- `98f5649`：C2.2a，受预算约束的摘要请求、来源审计与 usage。
- `7754a54`：C2.2b，Worker FIFO、`/compact`、取消与投递。

这是一份源码学习材料，不是启动服务或真实账号测试指令。文中的 ID、消息和 token 数都是示意。**摘要可能产生费用，即使最后没有采用。**

## 先怎么读

- **先建立全貌**：读第 1～4 节，知道它解决什么问题、一次命令经过哪些对象。
- **再追实际代码**：读第 5～10 节，重点看预算、四条新增记录和提交确认。
- **最后检查理解**：读第 11～15 节，用测试和反例判断自己是否真的理解。

已有的 [C2.1 学习笔记](bot-c21-context-projection.md) 更详细解释了投影、检查点与重放；本篇不替换它。旧笔记中“没有摘要模型/命令”描述的是 C2.1 当时的阶段，当前完整手动路径以本篇为准。交付记录分别在 [C2.2a dev-note](../dev-notes/bot-c22a-summary-generation.md) 和 [C2.2b dev-note](../dev-notes/bot-c22b-telegram-compact.md)。

## 1. C2 到底在解决什么

一个持续工作的 Agent 会积累用户输入、助手回复、工具调用与大段工具结果。它们都值得保存，但不一定都要逐字进入下一次模型请求。

C2 的目标是：

> **保留完整历史，把较早且已完成的部分换成摘要，缩小下一次给模型的输入。**

例如原来有：

```text
u1：旧任务
 a1：助手请求工具
 t1：工具结果
 a2：助手最终回复
u2：近期任务
 a3：助手最终回复
```

压缩后：

```text
原始消息：u1, a1, t1, a2, u2, a3    ← 都还在
模型投影：S, u2, a3                 ← S 是旧部分摘要
```

两个容易误解的地方：

1. **磁盘文件会变大，模型输入却变小。**日志追加了摘要和审计记录，没把旧原文删除。
2. **摘要不是事实认证。**它可能遗漏或误解细节，不能据此断言某个工具未执行，更不能把它升级成长期可信记忆。

当前只有手动 `/compact`，没有自动高水位或后台空闲压缩。

## 2. 三个切片分别补了什么

| 切片 | 核心问题 | 做到什么 |
| --- | --- | --- |
| C2.1 | 已经有摘要，怎样安全采用？ | 完整历史/投影分离、来源快照、检查点、取消/恢复 |
| C2.2a | 摘要从哪来，费用如何记录？ | 一次无工具摘要请求、预算、来源/省略审计、未发布 usage |
| C2.2b | 用户怎样触发，怎样与其他任务并存？ | `/compact` 进入 Worker FIFO，`/cancel` 不清队列，安全结果与投递 |

**Pi/Tau 提供基础思路和原语，不等于直接搬进一个完整 CodingSession。**这里复用 Tau 的 `CompactionEntry`、`SessionState`，个人应用的预算、审计和 Telegram 调度仍放在 `tau_personal`。

## 3. 先把这些概念分清

| 概念 | 当前代码 | 含义 |
| --- | --- | --- |
| 完整日志 | `SessionJournal._entries` | 原消息、模型变更、摘要尝试、检查点和收据 |
| 完整原消息 | `agent.history_messages` | 已确认提交的原始 MessageEntry，不混入摘要合成消息 |
| 模型投影 | `agent.messages` | Harness 当前上下文，可能包含摘要和保留原文 |
| 摘要尝试 | `SummaryStart` / `SummaryFinish` | 请求准备、响应/中断、已知用量，不代表摘要已采用 |
| 压缩检查点 | `CompactionEntry` + 收据 | 指定以后用哪份摘要和保留边界重建投影 |
| 业务请求账本 | `RequestLedger` | Telegram 请求接纳/开始/终结、去重，不存完整回复 |
| 消息投递 | Telegram outbox | 要发什么、是否尝试、是否确认；不是 Agent 执行状态 |

尤其记住：

```text
拿到摘要 ≠ 发布检查点 ≠ 保存最终回复 ≠ Telegram 确认送达
```

这些步骤可能分别成功、失败或结果不确定，不能用一个“完成”布尔值覆盖。

## 4. 一次 `/compact` 的完整调用链

```text
用户发送 /compact
  ↓
TelegramApplication.handle_update()
  ├─ 先校验本人、私聊、非 bot、消息时间
  ├─ _action() 识别命令及本 Bot 后缀
  ├─ TelegramState.claim() 持久去重
  └─ worker.submit(AgentRequest(kind="compact", text=""))
          ↓
RequestLedger.accept() → FIFO 排队
          ↓
ConversationWorker._serve() / _execute()
  ├─ ledger.start()
  └─ await agent.compact()
          ↓
PersonalAgent.compact() / _compact()
  ├─ 恢复/核对 Journal
  ├─ 选安全边界、冻结来源
  ├─ 序列化、检查摘要请求预算
  ├─ 保存 SummaryStart
  ├─ 调用 Provider（tools=[]）
  ├─ 保存 SummaryFinish / usage
  ├─ 检查候选投影并发布检查点
  └─ 返回 CompactionResult（数值，不含摘要正文）
          ↓
Worker 结算 → RequestTicket → Telegram _watch()
          ↓
TelegramState.finish() 保存最终反馈到 outbox
          ↓
_send_loop() 发送，记录 sent / failed / uncertain
```

实际入口文件：

- [Telegram app.py](../src/tau_personal/channels/telegram/app.py)：`handle_update`、`_action`、`_watch`。
- [runtime/worker.py](../src/tau_personal/runtime/worker.py)：`submit`、`_serve`、`_execute`。
- [runtime/agent.py](../src/tau_personal/runtime/agent.py)：`compact`、`_compact`。

不要把 `handle_update()` 读成“收到命令后直接摘要”。它先完成鉴权、去重和排队；真正执行由 Worker 拥有。

## 5. 为什么 `/compact` 必须排队

假设队列里依次有：

```text
P1：普通请求，可能调用工具
K：手动压缩
P2：后续普通请求
```

顺序必须是：

```text
P1 完整执行/清理 → K 选择此刻的材料并压缩 → P2 使用新投影
```

如果前端直接调用 `agent.compact()`，可能遇到 P1 的工具还没结束、工具结果还没保存，就改变了下一轮模型输入。

因此：

- `compact` 和 `prompt` 共用有界 FIFO 与容量限制。
- **执行到压缩项时才选材料**，不是 Telegram 收到命令时就选。
- 命令本身不追加成用户 prompt，不把 `/compact` 塞进待总结历史。
- `cancel` 是队列外控制，只针对当前活动任务，不清空后面的 P2。

看 [runtime/requests.py](../src/tau_personal/runtime/requests.py)：新增的是 `kind="compact"`；它的 `text` 必须为空。与 `prompt` 分开，是为了让调度和恢复知道“这是一种操作”，而不是一条普通聊天文本。

## 6. 边界怎么选：先合法，再谈压缩率

`PersonalAgent._compact()` 从后向前寻找原始 UserMessage，尝试 `journal.plan_compaction(entry_id)`，选第一个满足规则的边界。

目前比 Pi 的完整切点能力保守：

- 至少保留最新用户跨度。
- 只在原始用户消息处切，不切在 assistant 或 toolResult 中间。
- 被覆盖的原始跨度必须以正常、非空、无工具调用的最终 assistant 回复结束。
- error、aborted、length、未回答、缺失工具结果等不能被悄悄藏起来。
- 没有新增原消息可覆盖时，不允许只把旧摘要反复再摘要。

例如：

```text
u1 → a1(tool call) → t1 → a2(final) | u2 → a3
                                  ↑ 合法边界 u2

u1 → a1(tool call) | t1 → a2
                  ↑ 不合法：调用与结果拆开了
```

如果历史里有一个失败跨度，可以把边界放在该跨度之前，压缩更早已完成的部分；不能为了腾位置把失败证据删掉。

对应源码：[persistence/projection.py](../src/tau_personal/persistence/projection.py) 的 `plan_compaction()`、`_completed_span()`。

## 7. 摘要模型到底看到了什么

重点读 [runtime/compaction.py](../src/tau_personal/runtime/compaction.py) 的 `summary_material()` 和 `SUMMARY_SYSTEM`。

下面的 JSON 只展示字段片段；真实材料仍包括已选前缀中的最终回复等全部文本：

```json
{
  "serialization_version": 1,
  "thinking_omitted_ids": [],
  "sources": [
    {"entry_id": "u1", "role": "user", "text": "旧任务"},
    {
      "entry_id": "a1",
      "role": "assistant",
      "text": "",
      "tool_calls": [{"id": "call1", "name": "read", "arguments": {"path": "sample.py"}}]
    },
    {
      "entry_id": "t1",
      "role": "toolResult",
      "text": "工具返回的完整文本",
      "tool_call_id": "call1",
      "tool_name": "read",
      "is_error": false
    }
  ]
}
```

注意四件事：

1. 这是一个材料 user 消息里的 JSON，不是让 Agent 继续执行旧工具调用。
2. 摘要请求没有业务工具定义，调用 Provider 时显式传 `tools=[]`，也不经过 Harness 的工具执行循环。
3. thinking 明确省略并记 IDs；原 diagnostics、usage、timing 等非内容元数据也不复制进材料。工具结果文本不会悄悄截成前若干字符；不支持的非文本内容直接拒绝。
4. 重复压缩输入是“上一摘要＋新增覆盖的投影”，不会把所有隐藏旧原文重新塞给摘要模型。

**把工具参数写在 JSON 里，不等于给模型可执行工具。**如果响应仍出现工具流事件或工具调用，程序拒绝发布，不执行它们。

## 8. 不是摘要越短越好：有两道预算检查

### 第一关：摘要请求自己能不能装下

摘要请求也占上下文：

```text
固定摘要 system + 带来源 ID 的材料 JSON + 消息封装开销
```

检查：

- 配置窗口减去输出预留后的输入预算。
- 最多 32000 输入 token 的 Tau 粗估。
- 最多 128000 材料字符。

超限就拒绝，不暗中截工具结果，也不自动拆成多轮摘要。

### 第二关：生成后的业务投影是否更小、能不能用

生成短文后，还要检查：

```text
原业务 system + 摘要 + 保留消息 + 四工具定义
```

它必须满足原 C1 字符/窗口保护，而且 token 粗估要严格小于压缩前。**摘要请求能装下，不代表保留的大工具结果加回业务上下文后也装得下。**

输出还要求正常 stop、非空、无工具调用、未超过输出/字符限制；length 截断不会被当作完整摘要。

这些检查用的是 Tau 粗估，不是精确 tokenizer。输出预留沿用 `max_output_tokens`，CLI 的 Provider 输出参数与它一致；直接注入 Provider 的 SDK 调用方必须自行保证这一点。它们不是精确美元计费的硬上限。

## 9. 为什么新增 started / finished，而不只存一个摘要

看 [persistence/summary.py](../src/tau_personal/persistence/summary.py)：

### `SummaryStart`

在请求模型前确认保存：

- 来源头、来源指纹、实际选中的投影 IDs。
- payload 哈希、thinking 省略 IDs。
- 模型、输入粗估/字符数、输出预留。

这里不复制材料原文。payload 哈希对应固定摘要 system 与材料文本，不是 HTTP 报文签名。

### `SummaryFinish`

请求结束后保存：

- attempt ID。
- response / model_error / cancelled / timeout / failed / interrupted。
- 输出哈希、合法原 Usage、可确认的输入/输出/缓存字段。

**`status="response"` 只表示拿到了合格摘要响应，不表示检查点已经发布。**例如它可能在随后“是否真的缩小”的检查中失败。

为什么要分开？因为：

```text
模型已生成摘要 → 最后发现没缩小 → 不采用摘要
```

这仍然可能已经产生费用。如果只在成功发布时登记 usage，就会少算这种请求。

这些元数据是 `CustomEntry(namespace="tau.personal.summary")`，不进入模型投影，也不伪装成原始助手回复。

## 10. 计划为什么要重建，检查点为什么是 v2

简化后的持久日志顺序：

```text
原 entries
  → S：SummaryStart
  → F：SummaryFinish
  → C：CompactionEntry
  → R：来源收据（version 2）
```

原历史没删，S/F 也不是摘要正文。C/R 作为一个原子 batch 发布。

### 为什么模型回来后要重新 plan

原计划冻结了当时的头 ID 和全日志指纹。保存 S/F 后，这两个值自然变化了，虽然模型投影和待摘要的内容没有变。

代码不会直接绕过 stale-plan 校验，而是：

1. 重新生成同一保留边界的计划。
2. 确认新旧 `source_entry_ids` 与材料消息仍一致。
3. 使用新头和指纹发布检查点。

### v1 与 v2 的区别

- C2.1 v1：调用方显式提供摘要文本，没有摘要模型 attempt。
- C2.2 v2：关联一个已完成的摘要 attempt，校验来源、输出哈希与 Usage，防止记录错配。

对应 [projection.py](../src/tau_personal/persistence/projection.py) 的 `compaction_batch()` / `validate_compaction()`。

重建投影仍复用 Tau `SessionState`。合成摘要消息的时间绑定到持久 CompactionEntry 的时间，避免每次重放新时间戳导致快照漂移。

**旧未压缩日志和 v1 检查点仍能读；旧 personal reader 不保证能读新摘要记录或 compact 请求语义。**不应删日志行来强行降级。

## 11. 取消为什么不只是 `task.cancel()`

看 `PersonalAgent.compact()`、`cancel()` 和 Worker 的 `_execute()`。

```text
/cancel
  → Worker 标记活动请求
  → agent.cancel()
  → 先设置 summary cancellation token
  → 再取消 _summary_task
  → 等待流关闭、usage 保存、可能的提交核对
  → Worker 结算该请求，继续后续队列
```

有两种不同的 task：

- 长寿命 Worker task：负责接着执行下一项。
- 本次摘要子任务：这次取消要终止的对象。

取消摘要子任务不等于把 Worker 整个杀死。`_execute()` 会区分“本请求被取消”和“Worker 本身正被取消”。

`asyncio.shield()` 也不是“从此不能取消”：它先避免调用方取消直接遗弃子任务，让 owner 有机会先发 token，再明确取消并等待清理。

外层超时同样先记录 timeout 意图，再执行 owner 清理；重复取消不能提前释放 owner。清理可能超过预算时间，因为不能让旧写入还在跑时就接纳下一个写入者。

最重要的反例：

```text
C/R 已完整提交 → 调用方恰好取消
```

此时必须采用已提交投影，再返回取消或超时，不能假装没发生，更不能删除日志回滚。

## 12. 故障时究竟留下什么

| 故障点 | 可能留下的内容 | 程序不能做什么 |
| --- | --- | --- |
| 无安全切点/请求输入超限 | 无新模型请求；可能有常规恢复/核对动作 | 不能声称自动裁掉了原文 |
| started 后网络失败/取消 | S 与终结记录，usage 可能未知 | 不能把缺失 usage 当零费用 |
| 有合格响应，但不够短 | S/F，保留已知 usage，没有 C/R | 不能为了“压缩成功”硬发布 |
| usage 写入失败或无法确认 | 原投影，本次停止发布；可能有待核对的记录 | 不能绕过审计继续发布 |
| C/R 提交后 ACK 丢失 | 确认同一批 IDs 后采用一次 | 不能重新追加同一检查点 |
| 崩溃在 F 后、C/R 前 | 已知摘要用量，无新投影 | 不能启动后自动补发布或再请求 |
| 崩溃在只有 S 时 | 恢复为 interrupted，费用细节可能缺失 | 不能把 started 当待执行队列 |
| Telegram 发送超时 | Agent 可能已完成，outbox 结果未确认 | 不能重新摘要或重跑业务工具 |

补充一个区别：usage 普通追加丢 ACK 与 C/R 原子发布丢 ACK，不是同一段代码。前者可能要到后续 `prepare/flush` 才确认 pending 行，本次停止发布；后者有专门的发布回读核对。不要概括成“任何写入报错都会立即当成功”。

磁盘与网络不是一个事务，程序无法保证拿到所有失败请求的真实账单。它能保证的是：不把未知伪装成零、不在不安全状态下继续发布、不自动重放不确定操作。

## 13. usage 为什么没有被算两遍

看 [session.py](../src/tau_personal/persistence/session.py) 的 `accounting_messages` 与 [usage.py](../src/tau_personal/runtime/usage.py)。

个人应用按日志顺序合并：

```text
原始业务 assistant usage + 每个 finished 摘要尝试的 usage
```

这里的 accounting message 是派生统计视图，不会再追加成对话 MessageEntry，也不会发给模型。

- 隐藏旧 assistant 的原 usage 仍计入，不随投影变短而消失。
- C/R 检查点里也有 usage，但统计不会把它再加一次。
- 后续业务响应会成为最新用量，不会永远显示旧摘要响应。
- cancelled/interrupted 等没有上报时保持 unknown，不编造 `0`。
- 缓存命中率只计算信息充分的那部分，不能把这套数字当精确完整账单。

这也说明：**完整历史、模型上下文和消耗统计是三种不同的读面。**

## 14. 推荐的源码阅读顺序

不要从最长的类第一行读到最后一行，沿一次请求看：

| 顺序 | 文件与函数 | 带着什么问题读 |
| --- | --- | --- |
| 1 | [app.py](../src/tau_personal/channels/telegram/app.py)：`_action/handle_update/_watch` | 命令如何鉴权、排队、反馈？ |
| 2 | [worker.py](../src/tau_personal/runtime/worker.py)：`submit/_execute/_finish` | compact 与 prompt/cancel 有什么调度差异？ |
| 3 | [agent.py](../src/tau_personal/runtime/agent.py)：`compact/_compact` | 谁拥有任务，阶段顺序是什么？ |
| 4 | [compaction.py](../src/tau_personal/runtime/compaction.py)：`summary_material` | 实际发送什么，明确不发送什么？ |
| 5 | [projection.py](../src/tau_personal/persistence/projection.py)：`plan_compaction` | 为什么这个切点合法？ |
| 6 | [summary.py](../src/tau_personal/persistence/summary.py)：`SummaryStart/SummaryFinish` | 为什么成功与费用不能绑成一个布尔值？ |
| 7 | [session.py](../src/tau_personal/persistence/session.py)：`publish_compaction/prepare/flush` | 怎样确认提交，崩溃后怎样恢复？ |
| 8 | [usage.py](../src/tau_personal/runtime/usage.py) | 为什么摘要失败仍可能出现在累计中？ |

按函数名定位，优于记住会随改动漂移的行号。下面的离线命令只跑测试，不启动真实 Bot：

```bash
uv run pytest -W error tests/test_personal_projection.py tests/test_personal_summary.py tests/test_personal_compact_command.py
```

三个测试文件分别覆盖 C2.1、C2.2a、C2.2b，共 79 个参数化测试项。源码测试证据尤其值得看：

- [test_personal_projection.py](../tests/test_personal_projection.py)：`test_real_http_provider_and_shell_restore_use_projection_without_repeating_effect`，真实临时 Shell 效果只有一次，恢复后 Provider 使用短投影。
- [test_personal_summary.py](../tests/test_personal_summary.py)：`test_failed_or_unpublished_response_still_records_usage_once`，未发布也不能丢已知费用；`test_timeout_settles_attempt_and_closes_stream`，超时清理。
- [test_personal_compact_command.py](../tests/test_personal_compact_command.py)：`test_fifo_and_restart_duplicate_do_not_regenerate_summary`、`test_summary_usage_commit_fault_blocks_publication_and_never_regenerates`、`test_lost_delivery_ack_and_restart_do_not_regenerate_or_resend_compaction`，串行、持久化和投递的不同边界。

本篇编写时再次运行上述 79 项离线测试通过，并核对了链接、代码围栏和引用的源码符号；没有重跑全量测试。

这些是离线证明。功能提交当时全量 UTC 结果为 2651 passed / 2 skipped，不等于真实服务商、真实费用和 Telegram 实机验收已经完成。

## 15. 看完后自测

先不看答案，尝试用自己的话解释：

1. 压缩后文件为什么可以更大？
2. 为什么不能切在 toolResult 前面？
3. 摘要响应是正常 stop，就一定会采用吗？
4. finished 的 response 能证明 Telegram 已收到回复吗？
5. 取消后发现压缩记录数增加，是不是一定有 bug？
6. 发送 ACK 丢失，为什么不能再跑一次 `/compact` 的后台任务？
7. 为什么不能只统计 `agent.messages` 里的 usage？
8. C2 能不能直接叫“长期记忆”？

<details>
<summary>参考答案</summary>

1. 新增了摘要、尝试审计与收据，原日志没有删除；变小的是模型投影。
2. 会把工具调用与结果拆开，形成不合法或缺少证据的上下文。
3. 不一定。还可能不够短、候选业务投影超预算、材料变更或持久化失败。
4. 不能。它只说明摘要响应阶段，之后还有检查点、请求结算、outbox 与网络发送。
5. 不一定。可能完整提交先于取消，确认后应采用它，不能伪造回滚。
6. 模型/检查点可能已经完成，再跑会重复计费和改变状态；发送重试不能变成任务重放。
7. 旧业务消息可能被摘要隐藏，还会漏掉失败或未发布的摘要尝试；统计应看完整 accounting 读面。
8. 不能。它是可能有误的会话摘要，不是跨会话事实认证或知识库。

</details>

最后用一句话概括本次新增点：

> **C2 不只是“找模型写摘要”，而是把材料边界、请求预算、费用记录、发布确认、取消恢复和消息投递放进一条可解释的状态链。**
