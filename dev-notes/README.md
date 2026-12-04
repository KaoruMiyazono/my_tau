# my_tau 开发笔记

本目录保留二开计划、核心设计和必要的上游参考。历史设计只解释背景，行为以当前源码和测试为准。

## 当前方向

- **集成深度复盘**：[`bot-integration-depth.md`](bot-integration-depth.md)，扩展 / AgentHarness / CodingSession 三条路的能力对照与取舍；含 print 模式无头嵌入样板与切换 CodingSession 的保留/删除/坑清单。只读分析，未改代码。

- **已完成**：[`bot-exception-aware-compaction.md`](bot-exception-aware-compaction.md)，异常历史压缩 A/B/C：版本兼容、确定性证据、生成/恢复与准确拒绝反馈；含分段验证和已知限制。

- **设计基线**：[`bot-failed-span-compaction-plan.md`](bot-failed-span-compaction-plan.md)，参考 Tau/Pi 的异常历史压缩设计；实现状态以实施记录为准，不将提案直接视为已交付。

- [`bot-compact-no-boundary-regression.md`](bot-compact-no-boundary-regression.md)：离线复现 `/compact` 无安全切点；覆盖早期失败轮阻塞、正常压缩、工具错误后恢复与当前通用诊断，不改运行时策略、不读取真实会话。

- [`bot-model-capabilities.md`](bot-model-capabilities.md)：模型信息接入与维护：手动/服务端/内置目录/未知的来源、精确网关边界、总窗口展示、离线模型清单和更新流程；不自动放宽字符保护或启动压缩。

- 学习入口：[`C2：从完整历史到 /compact`](../learn/bot-c2-manual-compaction.md)，按实例、调用链、预算、usage、提交/取消、测试和自测题阅读；与交付 dev-note 分开。
- [`bot-c22b-telegram-compact.md`](bot-c22b-telegram-compact.md)：C2.2b `/compact` 排入 Worker FIFO、`/cancel` 不清队列、状态/用量/重启与投递去重；本轮按 a→b 顺序完成。
- [`bot-c22a-summary-generation.md`](bot-c22a-summary-generation.md)：C2.2a 独立摘要请求、完整材料审计、预算/取消、未发布用量记录与 v2 检查点；此切片还不开放 Telegram 命令。
- [`bot-c21-context-projection.md`](bot-c21-context-projection.md)：C2.1 完整历史/模型投影、SDK 显式摘要检查点、工具边界、原子提交/取消与重启；复用 Pi/Tau 思路，不接摘要模型或 Telegram `/compact`。
- [`bot-d1-safe-diagnostics.md`](bot-d1-safe-diagnostics.md)：D1 脱敏诊断：稳定请求编号、最近确认阶段、错误分类和 HTTP 状态；失败回复/状态/投递关联，不改重试、不改账本格式；Git 基线与开发记录。
- [`bot-cache-usage.md`](bot-cache-usage.md)：缓存字段上报标记、最近/累计用量与部分覆盖加权命中率；区分明确零值和未知，不改旧日志、不额外调模型。
- [`bot-c1-context-budget.md`](bot-c1-context-budget.md)：已实现 Tau 字符粗估复用、逐 Provider 请求预算检查、可选窗口/回复配置与 `/status`；不压缩、不删历史。
- [`bot-next-vibe-coding-policy.md`](bot-next-vibe-coding-policy.md)：下一阶段开发政策，借鉴 Akashic 的非破坏性投影、owner 与行为证据；先预算/诊断，再手动与自动压缩。
- [`bot-code-layout.md`](bot-code-layout.md)：按 application/runtime/persistence/channels 整理源码，模块迁移表、导入规则与行为不变证据。
- [`bot-config-file.md`](bot-config-file.md)：推荐启动方式：单个私有 TOML 填值、`--config` 显式加载、路径与优先级、秘密保护及 Akashic 参考取舍。
- [`bot-vibe-coding-plan.md`](bot-vibe-coding-plan.md)：`bot` 分支 personal agent 执行计划；G0–G4 与 G5 离线验收已完成；用户已反馈启动可用，系统性实机验收仍待补齐。
- [`bot-g1-harness.md`](bot-g1-harness.md)：事件驱动核心、Tau 四工具复用、取消与超时、离线验证和已知限制。
- [`bot-g2-sessions.md`](bot-g2-sessions.md)：标准 SessionEntry + JSONL 事件订阅持久化、恢复、会话映射、新会话、失败处理与上下文限制。
- [`bot-g3-worker.md`](bot-g3-worker.md)：有界队列、取消控制、持久去重、请求故障隔离、worker 监督与停机。
- [`bot-g4-telegram.md`](bot-g4-telegram.md)：Telegram 配置与启动、白名单、官方协议核对、命令、inbox/outbox 与离线验证。
- [`bot-g4-learning-guide.md`](bot-g4-learning-guide.md)：G4 源码学习路线；逐步追踪消息、工具与回复，理解状态机、去重、取消、异步关闭和测试，并附练习。
- [`bot-g5-acceptance.md`](bot-g5-acceptance.md)：真实四工具离线端到端验收、权限边界、取消/恢复证据、全量测试与实机清单。

## 保留的上游参考

- [`design/`](design/)：分层、Agent loop、工具、会话、Harness、信任边界等设计背景；不自动代表现状。
- [`architecture/`](architecture/)：核心模块与开发阶段的实现记录，供追调用链时参考。
- [`adr/`](adr/)：已有架构决策。
- [`push-based-persistence.md`](push-based-persistence.md)：Harness 事件订阅与持久化接线。
- [`tool-history-recovery.md`](tool-history-recovery.md)：工具调用历史恢复。
- [`tool-turn-finalization.md`](tool-turn-finalization.md)：工具结果与 turn 终结规则，仍被内置文档引用。
- [`release-process.md`](release-process.md)：上游发布背景，仍被 CONTRIBUTING 引用；不是本项目的发布授权。

用户文档继续保留在 [`website/content/`](../website/content/)；源码、测试和文档站没有因为目录瘦身而移除。

## 本轮精简范围

在 `bot` 分支移除未被保留内容引用的根层单项功能日志，以及：

- 根目录独立宣传页 `landing.html`；保留实际文档站。
- 上游专用的多模态验证 `TODO.md`；同步调整原有文档引用，不把它当成本分支任务。
- `plans/602-built-in-local-inference.md`：上游本地推理实施计划，不作为 personal-agent 的执行计划。
- 空的 `push-test.txt`。

保留所有业务源码、测试、许可证、依赖锁文件、开发配置、CI、示例、当前 Bot 计划，以及上述架构参考。清理轮没有改动现有 `AGENTS.md` 工作区内容，也没有进行 Bot 编码；后续实现进度以上方执行计划为准。

## 如何查看已删材料

被删文件均为 Git 已跟踪且删除前未修改的文件，可以在清理前的基线 `3931dc8` 中查看。例如：

```bash
git show 3931dc8:dev-notes/catalog-model-safety.md
git show 3931dc8:plans/602-built-in-local-inference.md
```

这里只提供只读查看方式；恢复文件、切分支或提交前，仍先检查工作区，避免覆盖新的本地修改。Git 中保留历史并不等于任意未提交文件都有备份。
