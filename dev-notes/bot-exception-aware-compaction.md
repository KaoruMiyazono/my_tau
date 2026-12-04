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

## 后续

C：准确区分预期拒绝原因和摘要调用/用量阶段。
