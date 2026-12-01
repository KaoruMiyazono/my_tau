# C2.2b：Worker FIFO 与 Telegram 手动压缩

## 1. 顺序与基线

本轮按用户要求连续完成两个独立切片：先提交并推送 C2.2a `98f5649`（[摘要生成与用量记录](bot-c22a-summary-generation.md)），再从该提交实现本篇的命令接入。未提交的用户 D1 学习笔记不修改、不纳入功能提交。没有启动真实 Bot、改真实配置或做线上服务验收。

## 2. 使用方式

```text
/compact
/status
/cancel
```

- `/compact`、`/compact@本Bot用户名` 支持；暂不支持额外摘要指令参数。
- 接纳反馈明确提示会排队、可能调用摘要模型，未发布也可能产生费用。
- 队列中执行到该命令时才选择材料/边界，不在接纳时捕获会过期的历史快照。
- 成功只回复压缩前后粗估、覆盖/保留/省略计数与历史保留说明，不回显摘要正文。
- 没有安全跨度、摘要过大/截断、无法缩小等，返回固定安全拒绝信息，不把命令当空用户 prompt 发送模型。
- `/status` 可显示“压缩中”、历史/投影/检查点数，以及包含摘要尝试的已知 usage；不额外调用模型或为查询加载未打开的 Agent。
- `/cancel` 只取消当前活动任务（可能是普通对话，也可能是压缩），不清空后续任务。
- `/new` 等待旧 Worker、摘要任务清理和 watcher，再切换新会话；旧历史、usage 和去重日志保留。

取消不等于未提交或免费：如果检查点已完整落盘，仍采用已提交状态，再返回取消/超时。不要据此重发原业务操作，先看状态。

## 3. 真正经过 Worker，不走前端捷径

```text
owner-only Telegram text
  → 原有绑定/时间/私聊/非 bot 检查
  → TelegramState.claim 平台去重
  → AgentRequest(kind="compact", text="")
  → RequestLedger accepted
  → 同一个有界 FIFO（普通 prompt 与 compact 共用）
  → started / ConversationWorker._execute
  → PersonalAgent.compact（C2.2a）
  → RequestOutcome / ledger finished
  → watcher / 原有 outbox / sender
```

新增 `compact` 是有序工作项，不是优先插队控制：与 prompt 共用 pending 容量和背压。cancel 仍是带身份的队列外控制。Worker 串行拥有 Agent，不在一次业务工具批次中途替换其上下文，也不让前端直接调用 SDK 绕过排队。

普通业务没有自动压缩，摘要不触发业务工具。排在后面的 prompt 使用发布后的投影；摘要失败后按原规则隔离请求，能确认安全状态时后续队列仍可继续。

## 4. 状态、失败与持久去重

- 新增 `OutcomeStatus.COMPACTION_REJECTED`，只允许 compact 请求产生，保留固定安全拒绝说明；成功仍是 succeeded + 数值回复。
- D1 增加“上下文摘要/发布”阶段。SummaryModelError 只携带固定类别/结构化 HTTP 码；403/429 等不把 Provider 原错误正文或 URL 发到聊天。
- session/usage 存储失败仍结算 storage_error；账本提交不确定仍关闭接纳并沿用 interrupted/not_run，不伪称工具没执行。
- 相同请求身份和 kind/digest 重复只找已有 ticket/状态。重启后 accepted compact → not_run，started compact → interrupted；都不重新摘要、不自动补发布。
- 结果进入 outbox 后，Telegram 超时或 ACK 丢失只影响投递，不重新执行压缩；未知结果不自动重发。原有明确 429 三次尝试上限不变。
- 请求账本仍是原 accepted/started/finished 结构，但增加 compact kind / refusal 枚举；旧 reader 会拒绝新增语义。保留旧文件，用支持该特性的版本读取，不删除行强行降级。

整合时补强了 C2.2a 的 owner 总超时：先记录 timeout 意图，再设置 summary token、取消子任务，等待流关闭和用量确认；不会为了立即返回而遗弃清理。SDK 借用 Provider 的实际输出限额仍须与配置预留匹配，CLI 已沿用该配置；这不是美元计费的硬保证。

## 5. 修改位置与验证

- `runtime/requests.py`：compact 请求/恢复状态校验，拒绝把命令当 prompt 或取消目标。
- `runtime/worker.py`：FIFO 分支、容量、active_kind、摘要安全错误映射、去重恢复。
- `runtime/diagnostics.py`：摘要阶段与拒绝状态的保守恢复。
- `channels/telegram/app.py`：命令解析、费用提示、状态和固定结果。
- `channels/telegram/state.py`：ack 可传固定提示，原事件 schema 不变。
- `runtime/agent.py`：owner 超时先发取消信号再等待清理。
- `tests/test_personal_compact_command.py`：20 个新增离线场景。

覆盖普通请求→压缩→后续请求的 FIFO、容量、取消不清队列、关停 pending compact、绑定/群聊/旧消息/编辑/命令参数过滤、全新会话拒绝、/new 清理、重启 accepted/started 去重、丢失发送 ACK 不重跑、真实 HTTP/SSE 请求无 tools、403 脱敏、usage 写入前失败/提交后丢 ACK 阻止发布及恢复不再请求。

最终验证：相关回归 **460 passed**（`-W error`），全量 `TZ=UTC uv run pytest` 为 **2651 passed, 2 skipped**（Windows 专属测试）；mypy 检查 149 个源文件通过。改动范围 Ruff、可独立检查文件格式、Markdown 链接/围栏与 diff 空白检查通过；原有中文注释格式基线保留。

所有 HTTP 对端都是 MockTransport 或 Telegram fake。历史原文、摘要正文与秘密都不用于聊天状态展示；新增审计不复制原始错误，但这不是全局日志清洗或模型成功回答的 DLP。

本轮到此完成 **手动** 路径；自动高水位/后台空闲压缩仍未实现，也未获本轮授权。
