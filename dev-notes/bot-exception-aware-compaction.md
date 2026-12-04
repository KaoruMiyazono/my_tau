# 异常历史压缩：实施记录

设计依据：[Tau/Pi 对照与开发设计](bot-failed-span-compaction-plan.md)。参考的是 `caa8dc1` 中 Tau 本体与本机 Pi 1.7.0，不复制其自动重试、split turn 或工具结果截断。

## A：版本兼容、稳定前缀与异常证据基础（已完成）

此提交提供新协议与校验基础，**尚未切换 `agent.compact()` 生成路径**；因此截至 A，原 Telegram 行为仍不变。

### 实现

- `persistence/projection.py`：旧政策 v1 默认不变；显式政策 v2 保持原始用户切点、新原消息要求和全部工具配对检查，但不要求每个旧跨度成功。计划冻结政策与证据，发布再比对来源。
- `persistence/evidence.py`：由已提交原始消息元数据重算累计异常，固定 JSON 编码/渲染 v1；只显示来源 ID 指纹与固定标签，不复制用户正文/路径/原始错误。失败、取消、截断、无最终回答和工具错误/结果未确认均可保留。
- `persistence/material.py`：将不可变系统提示和材料 v1/v2 放入持久化协议层，供生成与恢复共享。v1 字节语义不改；v2 加助手结束状态、独立错误字段有无及 archive_evidence。详细 HTTP 原因此版本保持 unknown，而不是跨层导入 runtime 的 D1 分类器或猜测原始错误文字。
- `persistence/summary.py`：保留 SummaryStart v1 / SummaryFinish v1；新增严格的 SummaryStart v2，绑定材料、政策、证据与渲染版本。新记录重建校验 payload digest、材料字符、粗估、thinking 省略 IDs 与来源。
- generated 收据 v3：独立校验模型正文 digest、程序异常提示、完整 artifact digest、证据摘要、来源、usage 和 attempt；不能把拼接后的文本伪装为模型原始输出。标准 Tau CompactionEntry 未改。
- SDK 显式摘要仍走旧政策/收据契约；不能在 v3 投影上用旧发布契约丢掉异常证据。
- SessionJournal 在写 started 之前校验其候选；未知版本、错 hash、错政策/渲染和改过的来源均拒绝，恢复失败不写历史。

### 相对设计的具体取舍

累计证据不信任旧摘要自然语言，也不把旧收据“没有字段”解释为没有异常。利用本应用一直保留的完整原消息，**仅重算已覆盖原文的状态元数据**；本次材料仍只有当前投影的摘要/新原文，额外元数据显式标记 `committed_original_metadata_not_hidden_body_replay`。不把隐藏旧正文重新发给模型，不复制原错误正文到收据。

这使新旧检查点混合时也可保留有证据的历史异常，不需要靠模型继承、解析旧摘要或新增长期记忆。代价是元数据重建仍随日志增长；本轮不承诺大规模存储性能。

### 验证

- 基线 projection/summary/command/boundary：96 passed。
- 新增协议/恢复测试：22 passed，包含两版往返、13 类破坏/篡改、失败跨度与先验拒写。
- personal/Telegram/相关 OpenAI：509 passed（`-W error`）。
- `TZ=UTC uv run pytest`：2756 passed，2 skipped（Windows/PowerShell 条件）。
- mypy：153 source files；目标 Ruff、格式和 diff 空白检查通过。
- 定向回归曾发现持久化层反向导入 runtime；已将版本化材料移到 persistence、直接复用 Tau 纯估算函数，布局测试恢复通过，没有放宽架构测试。

所有输入是临时 fixture，模型/Telegram 是 Fake；未读改真实配置、日志或凭证，未启停服务。已有用户注释/docstring、D1 与 extension 学习文件不修改、不纳入此提交。

## B：生成式异常历史压缩（已完成）

在 A（`80b7603`）基础上，`agent.compact()` 与 Telegram compact 的执行链选择政策 v2，记录 SummaryStart v2 / finish v1，发布收据 v3。旧显式 SDK 摘要政策不变。

- 最早 error/aborted/length、空 stop、旧问题无回答、配对工具但缺最终回答不再永久挡住旧前缀；保留最近用户跨度、全部工具配对检查、完整材料与源确认。
- 失败提示由程序从已提交原始元数据渲染，模型即使只返回普通摘要也不会抹掉提示；真实原消息全部保留。
- 重复压缩和旧 v1/v2 → v3 混合恢复验证了累计证据、不复活隐藏正文与 usage 只统计一次。
- 证据块自身超限在模型调用前拒绝；模型文本和证据的合成产物共同受原 32000 字符限额及投影预算约束。发布失败保留响应/已知 usage。
- 取消等待流清理，重开不重请求；不放开工具未配对、运行未收尾、未知写入或仅重复摘要的限制。

原 17 项边界 characterization 已按新政策更新为正反对照，不删除覆盖。协议/异常链路文件现有 29 项（A 22 + B 新增 7），覆盖重复/混合检查点、未知容量、无重放、证据前后预算和取消。

验证：相关套件 **516 passed**（`-W error`）；UTC 全量 **2763 passed / 2 skipped**；mypy **153 source files**；目标 Ruff/格式与 diff 空白通过。旧混合检查点的小材料用例最初触发真实“不缩小”保护，已修正 fixture 使其保留尾部足够长，没有放宽缩小门禁。

本段不改 Worker/Telegram 的通用拒绝分类；准确解释仍由 C 完成。未使用真实配置、会话或服务。

## C：准确的预期拒绝反馈（已完成）

B 已提交为 `3e3fb97`。本段将拒绝原因与模型/HTTP 故障分开：

- Planner 保留 `no_old_prefix`、`summary_only`、`unsettled_tool_batch` 等原因；不再把所有 ValueError 吞成“没有完整旧轮次”。其他结构校验拒绝只转固定 `invalid_history`，不转发原始异常。
- CompactionRejected 使用固定白名单文案，不读可被修改的 exception.args。运行阶段分为 `before_attempt`、`attempt_started`、`response_received`。
- 调用前明确“未调用，本次无摘要生成用量”；流中拒绝仅说明已进入调用流程/可能有用量；响应后候选不合格说明未发布但可能已有用量。没有 HTTP 上报时不捏造 HTTP 数字或“零费用”。
- Worker 的预期拒绝仍是 `COMPACTION_REJECTED`，不创建 UNKNOWN RequestDiagnostic、不覆盖真实请求错误；确认账本完成后保存本进程的安全拒绝说明。
- Telegram 最终反馈和 `/status` 可看到最近拒绝与请求编号，但不回显模型摘要、对话、路径或原始错误。
- 重启/缓存淘汰后只从旧状态账本恢复“此前拒绝、未重跑”；不能恢复的原因、调用阶段及 HTTP/费用细节明确未知。**账本形状与语义状态值未新增**。
- 真实摘要模型错误仍走原 D1 失败诊断，存储不确定仍 fail closed；没有把基础设施失败包装为正常拒绝。

新增反馈回归 **11 项**，覆盖空/单近期轮、summary-only、响应前后拒绝、重启去重、真实模型失败分类、边界原因与异常 args 注入。A/B 新增 29 + C 新增 11，**本功能共新增 40 项测试**；原 17 项边界用例也已更新为新政策对照。

最终验证：

- 相关 personal/Telegram/OpenAI 套件：**527 passed**（`-W error`）。
- UTC 全量：**2774 passed / 2 skipped**（Windows/PowerShell）。
- mypy：**153 source files**；目标 Ruff 检查和除 Telegram 既有格式基线外的格式检查、diff 空白通过。
- 无真实会话/配置/凭证读取，无真实模型/Telegram 调用，无服务启停。

## 使用与兼容边界

- 生成式 `agent.compact()` / Telegram `/compact` 已使用新政策。仍需有旧原文、合法工具结构、稳定写入、足够输入/输出预算和更小的候选；不是所有内容都保证能压缩。
- 最近用户跨度不被压缩。固定证据只保留已记录状态，不证明任务成功、工具没执行或模型摘要准确；不构成长期记忆、审批系统或 OS 沙箱。
- 标准 CompactionEntry 与完整原始消息未改；新材料 v2 / start v2 / 收据 v3 按版本重建。旧 v1/v2 可恢复，新日志不保证旧 reader 可读；不能删日志或伪造版本降级。
- SDK 显式 `plan_compaction/publish_compaction` 仍是旧契约；v3 后不允许借旧发布路径丢掉新证据，需使用生成式接口。
- C3、split turn、自动重试、长期记忆、部署和付费实机验收仍不在本次范围。
- 未替用户重启进程；已经运行的旧 Bot 需要由用户自行停启才采用新代码。

现有用户注释/docstring 只保留在工作区，不混入功能提交；两份未跟踪学习文件也保留。
