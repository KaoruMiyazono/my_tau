# C2.1 学习笔记：历史不删，模型为什么能少看一些

本文对照实现提交 `5ec8b30` 的源码与测试，解释 C2.1 的数据结构、调用链、检查点发布、取消和恢复。功能交付范围与原验收记录见 [C2.1 dev-note](../dev-notes/bot-c21-context-projection.md)。

先记住一句话：

> **压缩的是下一次给模型看的材料，不是已经发生过的历史。**

C2.1 没有接摘要模型，也没有 Telegram `/compact`。它先解决“别人已经准备好摘要时，怎样安全地采用、保存和恢复这份摘要”。

## 1. 从一个具体例子开始

假设会话已经有两轮完整对话：

```text
u1：用户提出旧任务
 a1：模型要求调用工具
  t1：工具结果
 a2：模型给出最终回答
u2：用户提出近期任务
 a3：模型给出最终回答
```

希望保留 `u2` 开始的原文，把更早的已完成部分换成简短摘要 `S1`。

发布后，有三个不同的结果：

```text
完整原消息：u1, a1, t1, a2, u2, a3       ← 没删
模型投影：  S1, u2, a3                   ← 下一次请求采用这个
持久日志：  原有所有 entry + C1 + R1     ← 反而多了两条记录
```

其中 `C1` 是压缩记录，`R1` 是来源收据。这里的符号只是示意，不是真实 ID。

这说明：

- 压缩以后磁盘文件可以更大，而模型输入更小，两者不矛盾。
- 模型不再看到旧工具结果的全部原文，不代表工具没有执行过。
- 原文可以继续用于核对、恢复和用量统计，不能仅靠摘要审计外部副作用。

## 2. 四个概念必须分开

| 概念 | 当前对应物 | 用途 |
| --- | --- | --- |
| 完整 session entries | Journal 内部的 `_entries` | 原消息、模型变更、压缩记录、收据等完整日志 |
| 完整原消息 | `agent.history_messages` | 只抽取已提交的原始 `MessageEntry.message` |
| 当前模型投影 | `agent.messages` | Harness 当前使用的上下文；压缩后可以含合成摘要 |
| 投影身份 | `agent.context_entry_ids` | 与投影消息对应的 entry ID；摘要使用压缩 entry 的 ID |

`history_messages` 不等于所有 entries：它不会把 metadata、收据或压缩记录直接当成用户消息。

`messages` 也不是整个 Provider 请求。实际请求还包含 system、工具定义、本轮新增输入等。C1 仍在实际 Provider 调用前检查完整输入。

### 两个 getter 为什么都返回快照

看 [runtime/agent.py](../src/tau_personal/runtime/agent.py) 的 `messages/history_messages`，以及 [persistence/projection.py](../src/tau_personal/persistence/projection.py) 的 `history_messages()`。

它们返回的是独立消息对象。虽然外层是 tuple，消息对象本身仍可修改，所以还需要深拷贝：

```python
snapshot = agent.messages
snapshot[0].content = "只修改这次拿到的副本"
```

这不会修改真正的 Harness 投影或权威原历史。否则，外部 UI 或 SDK 调用方改一个对象，就可能绕过写入流程改变会话。

持久化模式下，`history_messages` 只代表 Journal 已确认提交的原消息，不保证等于正在流式生成、尚未提交的内存状态。用于计划的配对读取应在 Agent 空闲且写入已确认时进行。

## 3. 先认清三层 owner

```text
PersonalAgent                         运行时 owner
  ├─ 运行/发布互斥
  ├─ 候选投影预算检查
  └─ 提交确认后更新 Harness
          ↓
SessionJournal                        持久化 owner
  ├─ 维护已提交 entries
  ├─ 验证、追加、回读核对
  └─ 拒绝不确定/部分写入
          ↓
projection.py                         无存储 I/O 的规则与转换
  ├─ 完整历史 / Tau 投影
  ├─ 计划与工具边界验证
  └─ 压缩记录、收据及恢复校验
```

底层继续复用 Tau 的 `SessionState`、`CompactionEntry` 和 `SessionStorage`。没有把整个 `CodingSession` 搬进 Bot，也没有为了压缩新增一个插件平台。

职责拆分的直接好处是：**判断切点是否合法**，不需要顺便写文件或调用模型。

## 4. 第一站：`plan_compaction()` 到底计划了什么

入口是：

```python
plan = agent.plan_compaction(first_kept_entry_id)
```

先经过 Agent 的空闲/持久化检查，再经过 Journal 的 pending/error/publication 检查，最后进入 `projection.py::plan_compaction()`。

这个函数不自动选切点，也不修复、写文件或调模型。它基于当前已提交的内存 entries 构造来源快照。

### 切点是“第一条保留消息”，不是“最后一条删除消息”

在前面的例子中，传入的是 `u2` 的 entry ID：

```text
将被摘要覆盖：u1, a1, t1, a2
第一条保留：  u2
保留后缀：    u2, a3
```

代码用 `ids.index(first_kept_entry_id)` 得到 `cut`：

- `messages[:cut]` 是待摘要材料；
- `messages[cut:]` 是保留原文。

ID 来自当前投影，而不是调用方自己猜一个数组下标。metadata 也有 entry，但不是每个 entry 都对应一条上下文消息。

### 为什么必须是原始 `UserMessage` 边界

下面这样切是不合法的：

```text
覆盖前缀：用户输入 + assistant 的工具调用
保留后缀：toolResult + 最终回答
```

虽然原日志没有删除，模型仍然拿到了一条没有对应调用的工具结果。

当前实现宁可更保守：只从原始用户消息开始保留，覆盖它之前完整的用户跨度，并检查：

1. 切点必须在当前投影中，且不能是第一条，必须有内容可覆盖。
2. 切点必须对应原始 `MessageEntry` 中的 `UserMessage`，不能是摘要合成消息。
3. 当前投影整体、待覆盖前缀、保留后缀的工具历史都必须合法。
4. 被覆盖的每个原始用户跨度以用户输入开始，以正常、非空、没有继续工具调用的 assistant 回复结束。
5. 被覆盖跨度中不能夹着 `error/aborted` 的 assistant 记录。
6. 不能只覆盖上一条摘要而没有新增原消息。

`repair_tool_history(...).changed` 在规划时是**检查信号**：一旦需要修复，就拒绝计划，而不是把修复结果偷偷当成真实工具返回。

尾部缺失结果修复仍由 Journal 的 `prepare()` 按原 G2 规则负责；修复不是重新运行工具。

### 失败跨度为什么要保留原文

如果最后一条 assistant 是 `length`、空回复、错误或中断，就没有一个已正常结束的跨度可覆盖。

可以把更早的已完成任务压缩掉，但必须把这个失败跨度和它之后的内容留在后缀。这样不会让摘要掩盖“任务到底完成没有”“工具是否已产生副作用”的不确定性。

## 5. `CompactionPlan` 为什么不只是一个消息列表

计划包含：

| 字段 | 用途 |
| --- | --- |
| `session_id` | 防止把别的会话的计划拿来发布 |
| `head_id` | 标识规划时的日志头 |
| `source_digest` | 对完整 entries 的序列化内容做指纹，检测来源变化 |
| `first_kept_entry_id` | 明确保留边界 |
| `source_entry_ids` | 本次将覆盖的投影前缀 ID |
| `_source_json` | 冻结待摘要材料，避免返回对象被改动 |

`source_digest()` 哈希的是各 entry 的 `model_dump_json()` 串联结果，不是直接读取 JSONL 文件计算原始字节哈希。它是来源一致性指纹，不是数字签名或独立的防篡改审计系统。

### 为什么 `frozen=True` 还要存 JSON

冻结 dataclass 只是不允许重新给字段赋值，不会自动冻结字段内部的消息对象。

因此计划内部存的是 JSON 字符串 tuple；每次读取 `messages_to_summarize` 都重新验证并生成独立对象：

```python
materials = plan.messages_to_summarize
materials[0].content = "修改返回值"
# 再读 plan.messages_to_summarize，仍是原来的来源快照。
```

`_source_json` 不出现在 repr 中，只是防止常见的意外打印，并不意味着加密或不可访问。计划里仍有私密材料，不能随手发日志或分享。

发布时，代码会重新构造当前计划并与传入计划比较。旧 head、不同会话、错误指纹、修改过的来源快照，都会被拒绝。计划做好后若发生了新对话，也不能继续使用旧计划。

## 6. 第二站：`publish_compaction()` 的完整路径

调用形式是：

```python
# 示意：agent 已启用 Journal，且调用方确认没有运行/排队任务并独占它。
# first_kept_entry_id 已经从空闲 Agent 的当前投影中审阅选定。
plan = agent.plan_compaction(first_kept_entry_id)
materials = plan.messages_to_summarize
# C2.1 不调用模型。reviewed_summary 是调用方准备并审阅的摘要文本。
entry = await agent.publish_compaction(plan, summary=reviewed_summary)
```

不要把示意代码直接拿去操作真实会话；本节是追调用链，不是提供无条件安全的生产压缩脚本。

```text
PersonalAgent.publish_compaction
  ├─ 拒绝 busy / 无 Journal
  ├─ 建立 _compaction_task，接管操作 owner
  └─ SessionJournal.publish_compaction
       ├─ 检查 pending / error / publishing
       ├─ compaction_batch：重新验证计划，构造两条记录
       ├─ projected_messages：算出候选模型投影
       ├─ Agent 回调：验证字符、token 预算与严格缩小
       ├─ 回读磁盘，确认没有外部新增/改动
       ├─ append_batch：发布同一批稳定 IDs
       └─ 回读，判定已提交 / 未提交 / 无法确认
  └─ owner 清理完成；确认 Journal 无错误才刷新 Harness
```

### 候选投影先检查，再写入

`PersonalAgent._validate_compacted_context()` 检查：

- 消息序列化字符不超过 `max_context_chars`；
- system、消息、工具定义的完整粗估没有超过已配置的 C1 输入预算；
- 候选粗估必须**严格小于**当前投影粗估，不能等大或更大。

摘要本身还必须是非空文本，调用方文本最多 32000 字符。32K 字符不是 token 额度，也不是“到了这个大小就一定能发布”；完整候选预算还会再次约束它。

窗口未知时，仍有字符保护和缩小检查。所有数字来自 Tau 粗估，不保证供应商 tokenizer 接受，也不保证再追加任意长度新输入仍然放得下。

发布不调用摘要模型，所以没有新增摘要 usage；未来 C2.2 必须单独记录摘要调用的真实消耗。

## 7. 两条追加记录各解决什么问题

`projection.py::compaction_batch()` 返回同一批里的两条 entry：

```text
旧日志头 H
    ↓ parent_id
CompactionEntry C
    ↓ parent_id
CustomEntry R：namespace = tau.personal.compaction
```

### `CompactionEntry`：告诉 Tau 怎样投影

包含：

- 摘要文本；
- `first_kept_entry_id`；
- `tokens_before`。

这里的 `tokens_before` 是发布前完整模型输入的粗估，不是“被覆盖部分的精确 token 数”，更不是供应商账单。

### 收据：告诉 personal reader 这次摘要覆盖了什么来源

收据只增加以下身份/指纹信息：

```text
version = 1
compaction_id
source_head_id
source_digest
source_entry_ids
```

它不再复制一次原文，也不能证明摘要语义忠实。**来源覆盖可核对，不等于摘要说的每件事都是真实的。**

恢复时，personal reader 要求压缩记录与收据相邻、成对，并重新检查父链、来源、切点和工具完整性。只有一条标准压缩记录也不够；“Tau 能解析这个类型”不代表它满足本应用的检查点契约。

例如 Tau 还兼容旧的任意 `replaces_entry_ids` 语义，但 C2.1 的 personal reader 明确拒绝。它也不接受附带模型生成 `usage/provider/model/response_provider` 的检查点，因为这轮根本没有摘要模型调用；不能提前伪装成已经实现 C2.2 的费用契约。

### 为什么不用普通 `_pending`

普通 user/assistant 消息写入失败时，Journal 会保留稳定 ID，供下一次 `flush()` 核对。

压缩发布则刻意独立：**没有提交的摘要不能排进普通 pending，等下一条用户消息到来时突然补写。**它只在本次明确的发布 owner 中提交和确认。

## 8. 第三站：重启怎样恢复相同投影

入口仍是 `PersonalAgent.load()`：

```text
读取完整 entries
  → SessionJournal._validate()
      线性父链、唯一 ID、检查点与收据、隐藏的原始工具历史
  → prepare()
      核对旧写入；仅允许既有规则的尾部工具结果修复
  → projected_messages()
      SessionState.from_entries()
        → 遇到 CompactionEntry，执行 Tau 的 _apply_compaction()
  → Harness.replace_messages(journal.messages)
```

[SessionState 的重放代码](../src/tau_agent/session/memory.py) 遇到压缩记录时，把当前消息视图重建为“摘要＋边界开始的保留消息”。原 entries 仍留在日志中；这不是把旧 `MessageEntry` 从文件删掉。

收据是 metadata，不直接送入模型；摘要通过 Tau 的合成 `UserMessage` 进入投影，不是新增的原始用户发言。

### 为什么要固定摘要时间戳

Tau 每次重放会新建摘要 `UserMessage`，默认时间可能变化。

如果同一份日志每次重放都得到不同时间戳：

- `restored.messages == original.messages` 不再稳定；
- 再次规划时，冻结的材料 JSON 可能漂移；
- “来源没变，但计划比较不一样”会变得难解释。

personal 的 `projected_messages()` 因此把摘要消息时间绑定到对应 `CompactionEntry.timestamp`，转换为消息使用的毫秒单位，并深拷贝后再返回。没有为此修改 Tau 核心。

这解决计划/重放的确定性，不应被说成增加了模型事实可信度或保证 prompt cache 命中。

## 9. 最难的一段：取消不等于没有提交

这里必须分清三件事：

```text
调用方收到异常     ≠     磁盘没有改变     ≠     可以安全再追加一次
```

例如 storage 已经把两条记录完整写入，随后才抛出异常。若直接当失败重试，就可能发布重复检查点。

Journal 因此在写入后回读，并比较两个明确状态：

- 原来的 `_entries`；
- 预期的 `旧 entries + 同一批 C、R`。

| 回读结果 | 当前处理 |
| --- | --- |
| 完整等于预期状态 | 采用这次提交；即使写入时抛过异常，也不重复追加 |
| 完整等于原状态 | 不采用新投影；失败发布不进入 pending；明确取消仍向调用方传播 |
| 既不是原状态，也不是预期状态 | 视为部分写入或外部变化，拒绝采用并阻断旧 owner |
| 回读本身失败 | 提交未知，不能用旧计划盲重试；恢复读取确认后再处理 |

非取消的“确认未提交”失败会记录 Journal 错误，需要先按恢复流程核对。普通后续 `prepare/flush` 在确认原状态后可以继续，不会顺便补发摘要；完整但先前未知的检查点，也可能由新 owner 重开后确认。

### 为什么要 `shield`，还要等清理

Agent 用 `asyncio.shield()` 等待独立发布 task；调用方取消时，由 owner 决定如何取消内部 task，再等待它处理完提交确认。

Journal 的确认读取也放进独立 task，用 shield 等待。重复取消只记录“调用方已经请求取消”，不允许遗弃确认任务或提前解除 busy。

因此可能出现：

```text
写入完整提交
  → 调用方请求取消
  → 回读确认已提交
  → Journal 采用新 entries
  → Agent 刷新投影并释放 owner
  → 调用方收到 CancelledError
```

这不是自动重试，也不是忽略取消：取消仍传播，但已提交的事实不能假装没发生。

`CancelledError` 在这里被专门处理，不能只靠普通的 `except Exception` 分支推断磁盘状态。

### 为什么只写了一条就拒绝恢复

`SessionStorage.append_batch()` 的契约是整批可见或原状态不变。C、R 只出现一条，说明这份日志不满足检查点契约。

测试会故意模拟违反契约的 storage。新 reader 应拒绝并保留现场，而不是“帮忙补一个收据”、删除孤立摘要，或根据旧工具调用重新执行操作。

## 10. owner 互斥不等于已经接上 Worker 队列

`is_running` 现在同时覆盖 `_run_task` 和 `_compaction_task`；另有 `is_compacting`。

所以同一 Agent 上：

- 对话执行时不能发布/规划；
- 发布尚未完成确认时不能接新 `run()`；
- 发布过程中不能启动第二次发布。

但 C2.1 尚未把压缩接入 `ConversationWorker`。**当前没有运行任务，不等于 Worker 没有已排队任务。**调用方必须确保排队任务也已处理妥当，并独占这个 Agent；不能从前端拿到 `app.agent` 就随意绕过 Worker 发布。

同样，单 Agent 的互斥和 storage 文件锁，不是分布式多 owner 协调协议。另一个进程/对象写同一份会话时，当前代码会尽可能检测并失败关闭，不能声称支持任意并发写入。

## 11. 再压缩一次，为什么不重新读隐藏原文

第一次发布后：

```text
完整原消息：u1, a1, ..., u2, a3
模型投影：  S1, u2, a3
```

继续对话，增加 `u3, a4`，第二次选择保留 `u3`：

```text
这次摘要材料：S1, u2, a3
保留后缀：    u3, a4
新模型投影：  S2, u3, a4
```

规划使用当前投影，不会把已隐藏的 `u1/a1/...` 全文偷偷塞回材料。`source_entry_ids` 中可以包含第一次 `CompactionEntry.id`。

只覆盖 `S1` 而没有新原消息，会被拒绝，防止无意义的“摘要再摘要”循环。即使符合结构要求，多次摘要仍可能丢失语义信息，来源 IDs 不能消除这种风险。

## 12. 哪些统计看投影，哪些必须看完整历史

| 功能 | 读取来源 | 原因 |
| --- | --- | --- |
| 当前 token 粗估、消息字符保护 | 模型投影 | 衡量本次可能送入模型的材料 |
| Provider 调用前预算 | 本次实际请求 | 包括新增输入及工具返回后的增长 |
| 业务助手缓存用量累计 | 完整已提交原消息 | 压缩不能抹去已经报告过的消耗 |
| `/status` 消息数 | 两种读面分别计数 | 不把“模型少看”误当成“历史消失” |
| 压缩记录数 | 完整 entries 中的检查点数 | 累计发布次数，不是当前投影中摘要消息数量 |

C2.1 没有摘要模型费用，也不会把合成 `UserMessage` 当成一条新的助手 usage。未来 C2.2 若增加摘要请求，必须另外纳入实际 usage，不能仅因它不在业务原消息中就漏记。

上下文变短也不保证缓存命中率更高：模型输入前缀可能改变。C1 容量估算、Provider usage、缓存命中是不同的观察面。

## 13. 兼容性与信任边界

- 旧的未压缩 personal v1 日志可以继续读，不需要迁移原消息。
- 首次追加检查点后，D1 及更早 personal reader 不认识这些 entry，会拒绝读取。
- 因此“保留原字节”不等于“任何旧程序都可无条件降级”。不要删除 C/R 或重写历史来伪造兼容。
- 收据校验结构和来源，不验证摘要是否忠实，也不提供加密、签名或秘密防泄露能力。
- 摘要会附加固定的低信任说明，再经 Tau 的摘要包装进入模型；它没有变成 system 指令，也没有变成已验证的长期事实。
- 低信任说明是提示词约定，不是防提示注入的硬隔离或 OS 沙箱。
- JSONL batch 通过临时文件和原子替换实现逻辑追加；保留原文件字节前缀，不等于存储文件永远不被替换。
- 全历史校验、哈希、重放和统计仍随日志增长；这轮没有实现磁盘瘦身或有界历史。

## 14. 用测试证明，而不是只看函数名

源码：[tests/test_personal_projection.py](../tests/test_personal_projection.py)。建议按下面顺序阅读：

| 测试 | 重点看什么断言 |
| --- | --- |
| `test_checkpoint_preserves_original_bytes_cache_and_future_model_input` | 文件保留旧字节前缀、原消息不变、缓存累计不变、Provider 后续只收到投影 |
| `test_repeated_compaction_uses_previous_summary_not_hidden_originals` | 第二次只用上一摘要＋新增完整跨度，没有把隐藏原文重新送入 |
| `test_stale_foreign_or_tampered_plan_is_rejected` | 改 head/digest/session/材料或追加新输入，都不能沿用旧计划 |
| `test_context_limits_apply_to_projection_not_archived_history` | 完整历史可很大，但投影仍须独立满足预算 |
| `test_commit_reconciliation_does_not_duplicate_or_replay` | 提交前失败、提交后丢确认、部分提交分别处理 |
| `test_cancel_waits_for_reconciliation_and_new_input_cannot_race` | 取消不遗弃确认，期间新输入/二次发布不能抢 owner |
| `test_restore_rejects_corrupt_or_unsupported_checkpoints_without_writes` | 缺收据、错来源、隐藏工具损坏等拒绝恢复，不写坏现场 |
| `test_unknown_commit_read_failure_blocks_old_owner_but_reload_can_confirm` | 旧 owner 不猜测，重开可确认完整检查点 |
| `test_real_http_provider_and_shell_restore_use_projection_without_repeating_effect` | 实际适配器与临时 Shell 的链路中，副作用只有一次 |
| `test_telegram_status_distinguishes_full_history_and_projection_without_compact_command` | 状态只报数，不泄露摘要，`/compact` 仍未支持 |

复现本切片的定向测试：

```bash
uv run pytest -W error tests/test_personal_projection.py
```

HTTP 对端是 MockTransport；Shell 只操作测试临时目录。这里的“真实链路”指实际适配器/Harness/工具代码，不是连接真实模型或 Telegram 账号。

本次仅补学习文档，没有修改功能实现；已核对文档链接、代码路径和上述测试函数，并实际运行这组定向测试：`43 passed`。本次未重新运行全量测试，也未做线上验收。

## 15. 推荐阅读路线与自测题

按这条最短路线，先理解一次正常发布，再读故障分支：

1. [runtime/agent.py](../src/tau_personal/runtime/agent.py)：三个 getter、`plan_compaction/publish_compaction`。
2. [persistence/projection.py](../src/tau_personal/persistence/projection.py)：`CompactionPlan`、切点、`compaction_batch`。
3. [persistence/session.py](../src/tau_personal/persistence/session.py)：`publish_compaction` 的三种回读结果和 `_validate`。
4. [Tau session/memory.py](../src/tau_agent/session/memory.py)：`SessionState.from_entries/_apply_compaction`。
5. 回到 Agent 的 `finally`，追踪 `_compaction_task` 清理和 Harness 更新。
6. 最后对照上面的测试，不先陷进全部错误分支。

读完后尝试不看代码回答：

- 为什么只调用 `harness.replace_messages([summary, ...])`，重启或下一次 `prepare()` 后可能失效？
- 为什么 tuple 与冻结 dataclass 仍不足以保护内部消息对象？
- 为什么切点是第一条保留的用户消息，而不是一条看起来方便的 toolResult？
- 为什么可以收到 `CancelledError`，但重开已经看到摘要？
- 为什么原消息条数、投影条数、压缩记录数不能共用一个计数？
- 为什么内容未删除，不等于旧版本就能读新检查点？
- 为什么不能直接在 Telegram handler 里绕过 Worker 调 SDK 发布？

与 Pi/Tau 的关系也要说准确：重放时以摘要替换旧上下文的机制已经存在于 Tau；personal 增加的是更保守的边界、来源收据与发布 owner。Pi 的核对路径和本轮没有照搬的能力，见 dev-note 的参考说明，不把本项目自己的 C2.1/C2.2 切片说成 Pi 官方阶段。

## 一分钟复述

> C2.1 把完整原历史和模型输入投影分开，复用 Tau 的 CompactionEntry 和 SessionState。先用已提交日志生成不可变计划，限定已完成的完整跨度，再检查候选摘要确实缩小且满足预算。压缩记录与来源收据作为同一批追加，回读确认后才切换 Harness；取消也必须完成提交核对。重启重建相同投影，完整原文与业务用量仍保留，工具不会因恢复而重跑。它还没有生成摘要或开放 Telegram `/compact`，下一阶段才处理摘要请求与 Worker 控制集成。
