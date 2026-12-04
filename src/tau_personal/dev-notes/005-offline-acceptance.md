# S5 — 四工具端到端、故障与完整回归

## 开始前计划

不继续堆新功能。用真实 SSE adapter/native CodingSession/工具和 fake Telegram 贯通；验证压缩/恢复、排队上限、超时与重复取消、存储失败、polling conflict。最后联合跑原 Tau tests 与新增 tests，确认 fork 基线外的变更只在本目录。

## 实际验证

新增 **16 项**，内部累计 **60 passed**（`-W error`）：

1. Telegram 输入 → SQLite admission → Worker → native CodingSession → 原生 OpenAI-compatible adapter → fake HTTP/SSE → 真正的 write/read/edit/bash → 原生 JSONL → Telegram outbox。五次 generation，真实临时文件/安全 Shell 效果；没有隐藏命名请求。
2. 重新打开原生会话与平台 duplicate 都不重放模型/工具，手工改变 marker 后不被覆盖。
3. 长历史 `/compact` 使用 native CompactionEntry，原 MessageEntry 内容/ID 保留，后续模型请求消费原生摘要投影；最终 Telegram 只显示计数。
4. 一 active + 八 pending；第十个输入被持久拒绝，稍后重复同 ID 不会偷偷执行；cancel 保留等待队列。
5. 超时后等待 native iterator 清理，下一请求可正常运行；重复取消 frontend close 仍等待 native cleanup 后才关闭 SQLite。
6. unexpected native failure 停止 owner，pending → not_run，原错误不回显。模型正常 error 事件只反馈固定失败，之后可恢复。
7. native 已完成、渠道 finish 提交失败时，重启请求标记 interrupted，不重新调用模型。平台状态不伪装为 native 历史提交的跨数据库事务。
8. webhook/旧状态根拒绝；polling 409 停止 supervisor 的 sender/worker，不在后台无限循环。

## 验收发现与小修复

- Worker capacity=0 会变为无界 asyncio.Queue；新增正整数/有限正 timeout 校验。
- Worker / Application start 增加单次启动保护，避免 SDK 误调用制造两个 owner。
- Host 状态容量来源沿用 native configured/live 区分，不将可选 Provider 的实时覆盖误标为手动配置；未打开 session 的 `/status` 也只读展示配置窗口/输出值，不为了显示容量加载历史。
- 内部 tests 原来没有 package，联合收集时覆盖上游 `from conftest import isolate_home`。只在本目录添加 tests/__init__.py，并改内部测试之间的包内导入；不修改上游测试。
- SSE fixture 最初假设请求字段叫 max_tokens，而原生 adapter 默认可使用 max_completion_tokens；按原生契约修正 fixture，确认实际值仍为 16384。不是修改 Provider core 来迎合测试。
- 摘要投影 fixture 最初假设英文前缀，改为断言 native 摘要内容出现在后续请求，避免绑定杜撰的文案。

## 最终结果

- personal tests：**60 passed**，全程 DNS/TCP deny fixture。
- native session/extensions/tool-turn + personal：**401 passed**（`-W error`）。
- UTC native + personal 全量：**2307 passed / 2 skipped**；跳过为原有 Windows/PowerShell updater 条件。
- 初次联合全量在收集阶段因 conftest 冲突退出；修复后完整重跑通过，未把第一次结果当通过。
- native mypy：**125 source files**；personal strict mypy：**8 source files**（不把 tests 纳入生产 strict typing）。新增目录 Ruff / format、文档与 diff 检查通过。

## Git 与范围

S1 `c27edef`、S2 `225591e`、S3 `cb14e13`、S4 `a96bf47`；本步单独提交。所有新增实现、测试、示例和 notes 在 src/tau_personal。相对 `3931dc8` 的其他 tracked 文件保持逐字不变；原生目录/根 tests/pyproject 无修改。

旧成果在个人 origin/bot `fe107e2`，已经推送并比对。新分支 personal-coding-session 的切片按用户要求先本地提交，没有擅自推送新分支、改写历史、创建 PR 或部署。旧私有 TOML/旧会话仍未迁移；新方案使用独立配置与状态目录。

## 尚未验证 / 不承诺

- 真正的 Telegram/GLM、代理稳定性、科大费用与输出上限、长时间无人值守未验收。
- native 摘要质量/stop-reason 保护/异常证据/费用统计，不等同旧方案 C2；本分支有意不重造旧协议。失败摘要仍可能收费而 native 统计不完整。
- 不支持 Telegram 交互对话框、TUI、任意扩展 slash 命令；NullUiBridge 无交互确认。
- 不保证原 wheel 包含此包；必须源码入口。不要运行旧 tau-personal console script 来误判新分支。
- 合作式取消不等于强杀或回滚；宿主工具/受信扩展不是沙箱；durable 请求去重不是工具 exactly-once。
- 真实启停、配置凭证迁移和会话迁移由用户另行决定。本次没有读真实配置/会话、连模型或操作实际 Bot。
