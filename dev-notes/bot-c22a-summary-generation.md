# C2.2a：单次摘要生成、来源审计与独立用量

## 基线与范围

后续 [C2.2b](bot-c22b-telegram-compact.md) 已在同轮接入 Worker/Telegram；本文保留 a 切片的独立实现记录。

从已推送的 `1a4ab4c` 开始，先实现 SDK `await agent.compact()`，此提交尚不开放 Telegram 命令。用户未提交的 D1 学习笔记保留不动。不启动真实 Bot、不读取真实配置、不连接真实服务，不引入自动高水位压缩。

## 流程

1. 先核对/恢复 Journal。由后向前寻找可用原始 user 边界，至少保留最新用户跨度；沿用 C2.1 完整跨度、工具配对、失败/未完成跨度不可覆盖的规则。
2. 冻结来源计划，将选中投影序列化成带 entry ID 的 JSON。提供完整文本、工具参数和结果，不截断长工具结果，不恢复已隐藏原文。thinking 明确省略并登记 IDs；非文本等不支持内容直接拒绝。
3. 摘要请求使用固定低信任摘要 system、单个材料 user 消息和 **tools=[]**，不带业务 system、工具定义或新用户任务。不会通过 Harness 工具执行循环。
4. 完整请求按 C1 粗估检查配置窗口和输出预留，并附加 32000 输入 token 粗估、128000 材料字符上限。超限不请求模型，也不偷偷缩减覆盖范围。未知模型窗口不冒称无限容量。
5. 模型调用前确认追加 `tau.personal.summary` started 元数据；只登记来源头/哈希、覆盖 IDs、payload 哈希、thinking 省略、模型、字符/输入粗估和输出预留，没有复制私密材料。payload 哈希对应固定摘要 system 与实际材料文本，不是 HTTP 报文签名；序列化 v1 不包含原 diagnostics、usage、timing 等非内容元数据。
6. 单次请求，不在应用层重试。使用独立 attempt ID 作为 session affinity，继承借用 Provider 的模型/输出配置，不拥有或关闭 Provider。CLI 原有 `max_retries=0`、`max_tokens=max_output_tokens` 不变；直接注入 Provider 的 SDK 仍须保证实际输出上限与配置预留一致。
7. finished 元数据先确认保存：结果类别、输出哈希、合法原 Usage 和可确认的输入/输出/缓存数。失败、取消、超时或摘要没有缩小也登记，不能漏掉未发布请求的已知费用。未报告不是零，无法收到 usage 的费用未知。
8. 只有正常非空、无工具调用、未截断、未超输出/字符限制的终结响应，才重建同材料计划，复用 C2.1 预算/缩小校验并原子发布。正文不自动回显到聊天。

SDK 返回 `CompactionResult`，只包含检查点/attempt ID、压缩前后估算、覆盖/保留/省略计数；没有摘要正文。没有安全切点时明确拒绝，不递归反复摘要。

## 用量与持久化

- started/finished 是标准 CustomEntry，属于同一 session 日志，但 **不进入模型投影或原始 MessageEntry 历史**。
- cache accounting 按日志顺序合并业务助手响应和 finished 摘要尝试。检查点上的 usage 不再重复相加；后续业务响应仍是最新用量，不被旧摘要遮住。
- 未完成的 started 在重启/prepare 时标记 interrupted，不重新请求模型。元数据写入失败会阻止发布；不能声称无法保存的计费信息一定可恢复。这是已知用量记录，不是精确、完整的美元账单。
- 生成式检查点使用 **收据 version 2**，关联唯一的已完成 attempt、实际材料范围、输出哈希和 Usage；v1 的 SDK 手工摘要仍可读。摘要记录和检查点分阶段提交，不伪称网络调用与文件写入跨系统原子。
- 崩溃在 finished 后、检查点前：用量保留，投影不变，不自动补发布。检查点提交/取消竞态继续按 C2.1 核对，取消不等于从未提交。
- 旧 C2.1 personal reader 会拒绝这些新增记录；不删除记录以便降级，不修改旧字节。Tau 通用 CustomEntry/CompactionEntry 协议没有改。

## 取消、错误与资源

摘要拥有单独的任务和取消 token；`is_running/is_compacting` 覆盖全过程。取消先设置 token，再取消任务并等待流关闭、用量提交及发布核对。生成阶段复用运行超时预算；清理和提交确认可能超过该预算，不能为快速返回遗弃 owner。

工具流事件或输出工具调用一律拒绝且不执行；流文本超过上限会中止读取并关闭流。原始 Provider 错误正文、思考、URL 不复制到新增审计记录或安全异常；旧私有日志不是由本轮统一清洗的。元数据只有范围/哈希，不冒称总结了未实际提供的资料，也不证明摘要语义完全忠实。

## 文件与验证

- `runtime/compaction.py`：材料序列化、固定摘要 system、上限、安全拒绝原因/结果。
- `runtime/agent.py`：独占操作、一次请求、超时/取消、持久用量、候选发布。
- `persistence/summary.py`：严格 started/finished schema 和恢复校验。
- `persistence/session.py`：元数据追加、未完成恢复、按时间排序的 accounting 读面。
- `persistence/projection.py`：v1/v2 收据验证，生成结果与来源/usage/输出哈希关联。
- `runtime/usage.py`：业务/摘要合计标签，保持未知语义。

`tests/test_personal_summary.py` 新增 16 项离线测试；相关 118 项回归通过，mypy 149 源文件通过。全量 `TZ=UTC uv run pytest`：**2631 passed, 2 skipped**（Windows 专属测试）。HTTP/Provider 均为离线对端，不是真实服务验收。下一步在同轮按顺序实现 C2.2b 的 Worker 和 Telegram 入口。
