# C2.1：完整历史、模型投影与压缩检查点

配套源码学习文档见 [`learn/bot-c21-context-projection.md`](../learn/bot-c21-context-projection.md)：用会话示例解释数据读面、计划/发布/恢复调用链、取消与提交确认，并附测试阅读路线。

## 1. 范围与基线

后续已完成 [C2.2a 摘要生成](bot-c22a-summary-generation.md) 与 [C2.2b Telegram 手动命令](bot-c22b-telegram-compact.md)。本文保留 C2.1 当时的范围和兼容性说明；v1 手工检查点继续可读，生成式检查点使用后续 v2 契约。

从已推送的 D1 `1f5f6c0` 开始，先核对工作区与远端，无需新增空基线提交。用户新增的 `learn/bot-d1-safe-diagnostics.md` 原样保留，不混入功能提交。

本轮只做压缩基础：

- 完整原消息与模型输入投影分开读取。
- SDK 显式指定保留边界、传入已准备的摘要文本，验证后原子发布。
- 重启恢复同一投影，继续对话不重新执行历史工具。
- 缓存累计使用完整原消息，而不是摘要后的短投影。

**没有摘要模型调用、自动切点选择、自动压缩或 Telegram `/compact`。**普通 Bot 对话不会自行产生压缩记录；只有 SDK 显式调用发布方法才会改变投影。本轮不读取/修改真实配置，不启动真实 Bot，不连接真实模型或 Telegram。

## 2. 实际参考了什么

已读本机 Pi **1.7.0** 的 `docs/compaction.md`、`session-format.md`、`sessions.md`、`examples/extensions/custom-compaction.ts`，并核对 `session-manager.js` 的 `buildContextEntries/buildSessionProjection/buildSessionContext`。

可复查的上游源码：

- [Pi session-manager.ts](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/src/core/session-manager.ts)
- [Pi compaction.ts](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/src/core/compaction/compaction.ts)

对照本仓库：

- `tau_agent/session/entries.py`：已有标准 `CompactionEntry`。
- `tau_agent/session/memory.py`：`SessionState` 已重放摘要＋`first_kept_entry_id` 起的保留消息。
- `tau_coding/session.py`：已有计划、生成、追加和刷新逻辑，仅作参考，不搬整个 CodingSession。

借鉴的是**保留日志、投影给模型、追加后恢复**，不是声称完全复刻当前 Pi。Pi 还有分支、context edit、system checkpoint、单个用户跨度拆分和自动摘要等能力；本轮不实现它们，也不复制默认窗口/水位、20K 保留量、2000 字符截断、扩展框架或切换摘要模型的示例策略。

Akashic 仍只作为非破坏性投影、完整工具批次和发布 owner 原则的参考，不成为依赖。C2.1/C2.2 的切片是本项目自己的工程安排。

## 3. 三种读面

| API | 含义 |
| --- | --- |
| `PersonalAgent.history_messages` | 持久化模式：完整、已确认提交的原始 `MessageEntry` 消息，不把摘要伪装成新用户原话 |
| `PersonalAgent.messages` | 当前 Harness 的模型输入投影；已有 API 保留，未压缩时与原消息相同 |
| `context_entry_ids` | 投影消息对应的原 entry ID；摘要对应 `CompactionEntry.id` |

这两种消息 getter 都返回独立快照，修改返回对象不会改权威历史或正在使用的投影。无持久化 SDK 的 `history_messages` 是完整内存消息，不能发布压缩检查点。

C1 token 粗估与序列化字符保护现在明确作用于**模型投影**，每次实际 Provider 请求仍经过原预算包装器。历史变大不代表每次都把隐藏原文送模型。`/status` 单列完整历史消息数、投影消息数和压缩记录数，不打印正文、摘要、路径或密钥，不加载未打开的会话。

`cache_usage` 改从完整已提交历史读取。已被摘要覆盖的助手 usage 不丢失，也不会把摘要合成消息再当一次模型响应计数。C2.1 不调用摘要模型，尚无摘要费用；未来 C2.2 必须另行设计摘要 usage 的完整统计，不能静默漏计。

## 4. SDK 计划与发布

示意代码仅用于说明 API；不要拿真实数据直接试验未经审阅的摘要：

```python
# agent 是已持久化、空闲且由当前调用方独占的 PersonalAgent。
# first_kept_id 来自 context_entry_ids，必须对应原始 UserMessage 边界。
plan = agent.plan_compaction(first_kept_id)
source_messages = plan.messages_to_summarize
# C2.1 不生成摘要。调用方显式提供，测试使用固定文本。
entry = await agent.publish_compaction(plan, summary="已审阅的历史摘要文本")
```

`CompactionPlan` 是不可变的来源快照：会话 ID、当前头 ID、全日志摘要指纹、保留边界、将被覆盖的投影 ID 及其消息快照。消息以私有 JSON 字符串冻结，每次读取再产生独立对象；repr 不包含正文，但该计划仍含私密材料，不应记录或分享。

计划生成只读、无 I/O、无修复、无模型调用。发布会重新核对快照与持久前缀，旧计划、跨会话计划、修改输入快照、外部新增消息等均不能静默发布。

摘要正文非空、最多 32000 字符；投影须严格减少 Tau 粗估 token，且发布后的完整 system＋消息＋工具定义满足已配置 C1 预算和字符保护。窗口未知时仍保留字符保护。通过粗估不保证真实服务端一定接受，也不为下一条任意长度输入作保证。

摘要附有固定低信任说明，仍以 Tau 的摘要 UserMessage 形式进入模型，不提升成 system/已验证事实。SDK 无法证明摘要语义忠实；来源 IDs 证明选取范围，不冒称调用过摘要模型或读过未提供的材料。

## 5. 切点比 Pi 更保守

只保留原始用户消息边界，覆盖更早的完整用户跨度；当前最新输入与其后全部内容保留。

拒绝：

- 无覆盖前缀、未知/元数据/摘要本身边界、assistant 或 toolResult 边界。
- 任一未配对工具批次；不靠裁掉结果或伪造结果使投影合法。
- 覆盖没有最终正常非空 assistant 回复的跨度，包括 error/aborted/length/空回复；这些跨度必须原样留在后缀。更早已完成部分仍可压缩。
- 只把上一条摘要再摘要、没有新增原消息的循环。

重复压缩的输入是“上一摘要＋这次新增覆盖的完整跨度”，不会把已经隐藏的原文又悄悄塞回摘要材料。SDK 不截断工具结果；恢复时仍只允许 G2 原有的尾部缺失结果修复，绝不重跑工具。

## 6. 写入、取消与兼容性

发布一个原子 `append_batch`：

1. 标准 `CompactionEntry`：带摘要、`first_kept_entry_id`、`tokens_before`（当前完整模型输入粗估）。
2. `CustomEntry(namespace="tau.personal.compaction")` 收据：`version=1`、压缩 entry ID、来源头 ID、来源指纹、覆盖的投影 entry IDs。

收据只复制身份/哈希，不再次复制私密原文。保留原日志字节前缀、记录身份、顺序和业务账本/路由。恢复要求记录与收据成对，重新检查来源、边界、完整工具历史；裸摘要、未知版本、错误边界、旧任意 replacement-ID 语义、被摘要遮住的原始工具损坏均拒绝。C2.1 不接受附加模型生成 usage 的检查点，未来 C2.2 需显式扩展契约。

沿用 Tau 标准重放，另外把合成摘要消息时间绑定到压缩 entry 的持久时间：Tau 默认每次重放新建 UserMessage，会产生新时间戳；不固定会让重复计划和恢复比较漂移。没有因此修改 Tau 核心。

取消/故障语义：

- 同一 Agent 的 run 与 publication 互斥；`is_running` 包含发布阶段，另有 `is_compacting`。SDK 竞争调用明确拒绝，不追加新输入或执行工具。C2.1 尚未接入 Worker 控制队列，调用方必须先确保 Agent 空闲、没有待执行任务并独占它；C2.2 要设计排队/控制集成，不能让前端绕过 Worker。
- 取消请求先中止发布任务，再等待提交确认读取；重复取消也不能遗弃清理、提前释放 owner。
- 确认未提交：保留原投影，不把摘要放进普通 pending 队列，未来 run 不会偷偷补发发布。
- 已完整提交但 ACK 丢失：核对同一批稳定 IDs，采用一次，不重复追加。
- 取消恰好发生在完整提交之后：先采用已提交投影，再向调用方返回取消。**取消不等于未提交**，不能用旧计划盲目再试。
- 部分提交（违背 storage 原子契约）或无法读取确认：不采用半成品，旧 owner 停止执行并保留数据；完整检查点若后来可确认，重开可恢复。不可确认不代表旧日志没有发生变化。

旧未压缩 v1 日志不迁移。首次显式发布后，D1 及更早的 personal reader 会拒绝新增 entry 类型，而不是读错或删除内容；**已有检查点不能宣称可以无条件降级**。需要回退时保留文件，用支持该检查点的版本读取，不删摘要/收据或重写历史。

额外用 `git show 1f5f6c0:.../session.py` 的旧 Journal 对临时日志验证：未压缩文件旧代码可读且字节不变；新检查点旧代码拒绝且不写；新代码重开投影一致、零模型调用。不是在真实数据上做迁移试验。

## 7. 实现与验证

| 文件 | 职责 |
| --- | --- |
| `src/tau_personal/persistence/projection.py` | 来源计划、完整跨度校验、Tau 投影适配、检查点/收据生成与恢复校验 |
| `persistence/session.py` | 完整原消息读面、成对 checkpoint 读取、唯一写入与取消/提交核对 |
| `runtime/agent.py` | SDK 边界、操作互斥、候选投影预算/缩小检查、提交后更新 Harness、完整历史缓存统计 |
| `runtime/context.py` | 展示文案明确为模型输入投影，不改变估算算法 |
| `channels/telegram/app.py` | 只读状态计数；没有新增压缩命令 |
| `__init__.py` | 添加 `CompactionPlan` 导出，原公共入口保持 |

```bash
uv run pytest -W error tests/test_personal_projection.py
```

43 个新增离线场景覆盖正常/重复发布、完整原文与字节前缀、固定时间戳、来源快照防误改、完整历史缓存累计、候选缩小与预算、不合法边界、未结束跨度、成对工具批次、尾部中断修复、ACK 丢失、部分/未知提交、发布前/后的取消与重复取消、并发新输入/二次发布、外部写入、损坏检查点、只读 Telegram 状态和仍不支持 `/compact`。

最终验证：相关回归 `424 passed`（`-W error`）；全量 `TZ=UTC uv run pytest` 为 `2615 passed, 2 skipped`（Windows 专属测试）；mypy 检查 147 个源文件通过。改动范围 Ruff、独立文件格式、Markdown 链接/围栏及本轮 diff 空白检查通过；没有重排其他文件的中文注释格式基线。

另有真实 OpenAI-compatible HTTP/SSE＋Harness＋临时 Shell 写文件的链路：压缩与重开不增加模型请求，后续 Provider payload 只含摘要和保留原文，文件副作用仍只有一次。HTTP 对端全部为 MockTransport，绝不是实机模型/Telegram 验收。

本轮不提供高吞吐或有界磁盘/历史大小承诺：重放、哈希和全历史统计仍会随日志增长，当前坚持简单、单 owner 和可验证性。下一步 C2.2 再单独做摘要请求预算、取消、实际送入材料审计、摘要 usage 和 Worker `/compact` 控制集成；自动压缩仍属于后续 C3。
